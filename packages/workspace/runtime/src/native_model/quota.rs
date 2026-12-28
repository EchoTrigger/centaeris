//! Hosted quota admission. Locks are held only until the attempt is recorded.
//! The authority statement uses a fresh snapshot after all waits.
use super::{Authority, Dispatch, LazyLock, SubagentDispatch};
use postgres::{IsolationLevel, Row, Transaction};
use sha2::{Digest, Sha256};
use std::time::SystemTime;

const DENIED: &str = "native_model_authority_denied";
const UNAVAILABLE: &str = "native_model_authority_unavailable";
const QUOTA_UNAVAILABLE: &str = "model_quota_unavailable";
const GROUPS_CHANGED: &str = "quota_groups_changed";

#[cfg(test)]
mod tests;

static ADMISSION_SQL: LazyLock<String> = LazyLock::new(|| {
    include_str!("../../../api/app_core/native_model_authority.sql")
        .replace(
            "/* model_execution_authority */",
            include_str!("../../../api/app_core/model_execution_authority.sql"),
        )
        .replace(
            "/* dispatch_columns */",
            ", quota_time.at, limits.*",
        )
        .replace(
            "/* dispatch_quotas */",
            concat!(
                "CROSS JOIN (SELECT statement_timestamp() AS at, false AS expiry) quota_time CROSS JOIN LATERAL (",
                include_str!("../../../api/app_core/model_quota_admission.sql"),
                "\n) limits"
            ),
        )
        .replace(
            "/* model_quota_window */",
            include_str!("../../../api/app_core/model_quota_window.sql"),
        )
});

// The workspace SHARE lock pins quota edits. Only requests from this member
// or sharing a budget must queue behind one another. Identity changes and
// expirations can still invalidate the candidate list while waiting.
fn lock_scopes(tx: &mut Transaction<'_>, dispatch: &Dispatch) -> Result<Vec<String>, String> {
    let owner = &dispatch.owner;
    // All joins here start with a single workspace or Run. Keep PostgreSQL
    // from searching join permutations while other attempts queue on the row.
    tx.batch_execute("SET LOCAL lock_timeout = '3s'; SET LOCAL join_collapse_limit = 1")
        .map_err(|_| UNAVAILABLE)?;
    tx.query_opt(
        "SELECT id FROM public.app_core_workspace WHERE id=$1 AND status='active' FOR SHARE",
        &[&owner.workspace_id],
    )
    .map_err(|_| UNAVAILABLE)?
    .ok_or(DENIED)?;
    let member: String = tx
        .query_opt(
            r#"SELECT m.id FROM public.app_core_workspacemembership m
           JOIN public.app_core_agentrun r ON r.membership_ref=m.id
           WHERE r.id=$1 AND r.workspace_id=$2 AND m.workspace_id=r.workspace_id
             AND r.user_id=m.user_id AND m.user_id::text=$3 AND r."modelConfig_id"=$4
           FOR NO KEY UPDATE OF m"#,
            &[
                &owner.agent_run_id,
                &owner.workspace_id,
                &owner.user_id,
                &owner.model_config_ref,
            ],
        )
        .map_err(|_| UNAVAILABLE)?
        .ok_or(DENIED)?
        .get(0);
    let rules = tx.query(
        r#"SELECT q.id FROM public.app_core_modelquota q
           JOIN public.app_core_workspacegroup g ON g.id=q.group_id AND g.workspace_id=q.workspace_id
           JOIN public.app_core_modelconfig m ON m.id=$3
           WHERE q.workspace_id=$1 AND q.scope='shared' AND q.enabled
             AND (q."familyId" IS NULL OR q."familyId"=m."familyId")
             AND (g.kind='all_members' OR EXISTS (
                 SELECT 1 FROM public.app_core_effective_group_membership e
                 WHERE e.workspace_id=$1 AND e.membership_id=$2 AND e.group_id=g.id))
           ORDER BY q.id FOR NO KEY UPDATE OF q"#,
        &[&owner.workspace_id, &member, &owner.model_config_ref],
    ).map_err(|_| QUOTA_UNAVAILABLE)?;
    Ok(rules.iter().map(|row| row.get(0)).collect())
}

impl Authority {
    pub(super) fn reserve(
        &self,
        dispatch: &Dispatch,
        fingerprint: [u8; 32],
        child: Option<&SubagentDispatch>,
    ) -> Result<(), String> {
        if dispatch.owner.agent_run_id != self.agent_run_id {
            return Err(DENIED.to_owned());
        }
        let accepted = self
            .store
            .with_client(|db| {
                for _ in 0..2 {
                    let mut tx = db
                        .build_transaction()
                        .isolation_level(IsolationLevel::ReadCommitted)
                        .start()
                        .map_err(|_| UNAVAILABLE)?;
                    let locked = lock_scopes(&mut tx, dispatch)?;
                    let row = self.verify(&mut tx, child)?;
                    let shared: Vec<String> = row.get("shared_ids");
                    if shared.iter().any(|id| !locked.contains(id)) {
                        // Never take an additional rule lock out of order.
                        tx.rollback().map_err(|_| QUOTA_UNAVAILABLE)?;
                        continue;
                    }
                    // A full budget is an ordinary read-only result. Return the
                    // healthy connection to the pool even when the caller must stop.
                    let accepted = admit(&mut tx, dispatch, &fingerprint, &row, &shared)?;
                    tx.commit().map_err(|_| QUOTA_UNAVAILABLE)?;
                    return Ok(accepted);
                }
                Err(GROUPS_CHANGED.into())
            })
            .map_err(|reason| match reason.as_str() {
                DENIED
                | "native_model_dispatch_duplicate"
                | "native_model_dispatch_conflict"
                | QUOTA_UNAVAILABLE => reason,
                GROUPS_CHANGED => QUOTA_UNAVAILABLE.to_owned(),
                _ => UNAVAILABLE.to_owned(),
            })?;
        if accepted {
            Ok(())
        } else {
            Err("model_quota_exhausted".into())
        }
    }

    fn verify(
        &self,
        tx: &mut Transaction<'_>,
        child: Option<&SubagentDispatch>,
    ) -> Result<Row, String> {
        let row = tx
            .query_opt(
                ADMISSION_SQL.as_str(),
                &[
                    &self.agent_run_id,
                    &self.authorization_ref,
                    &self.authorization_digest,
                    &self.lease_owner,
                    &self.provider_id,
                    &child.map(|c| c.job_id.as_str()),
                    &child.map(|c| c.lease_owner.as_str()),
                ],
            )
            .map_err(|_| UNAVAILABLE)?
            .ok_or(DENIED)?;
        let session: Option<&str> = row.get(1);
        let stamp: &str = row.get(0);
        if child.map(|c| c.session_id.as_str()) != session
            || format!("sha256:{:x}", Sha256::digest(stamp.as_bytes())) != self.digest
        {
            return Err(DENIED.into());
        }
        Ok(row)
    }
}

fn admit(
    tx: &mut Transaction<'_>,
    dispatch: &Dispatch,
    fingerprint: &[u8; 32],
    row: &Row,
    shared: &[String],
) -> Result<bool, String> {
    let owner = &dispatch.owner;
    let fingerprint = fingerprint
        .iter()
        .map(|b| format!("{b:02x}"))
        .collect::<String>();
    if let Some(prior) = tx
        .query_opt(
            r#"SELECT "requestFingerprint"=$2 AND "agentRunId"=$3 AND "modelConfig_id"=$4
             AND "workspaceId"=$5 AND "userId"::text=$6
           FROM public.app_core_modelrunlog WHERE id=$1"#,
            &[
                &dispatch.id,
                &fingerprint,
                &owner.agent_run_id,
                &owner.model_config_ref,
                &owner.workspace_id,
                &owner.user_id,
            ],
        )
        .map_err(|_| QUOTA_UNAVAILABLE)?
    {
        return Err(if prior.get::<_, Option<bool>>(0) == Some(true) {
            "native_model_dispatch_duplicate"
        } else {
            "native_model_dispatch_conflict"
        }
        .into());
    }
    if (row.get::<_, bool>("has_limits") && !dispatch.has_request_id)
        || row.get::<_, bool>("incomplete")
    {
        return Err(QUOTA_UNAVAILABLE.into());
    }
    if row.get::<_, bool>("exhausted") {
        return Ok(false);
    }
    let at: SystemTime = row.get("at");
    let tokens = i64::try_from(dispatch.estimated_tokens).map_err(|_| QUOTA_UNAVAILABLE)?;
    let inserted = tx
        .execute(
            r#"INSERT INTO public.app_core_modelrunlog
           (id,"agentRunId","modelConfig_id",status,error,"createdAt","workspaceId","userId",
            "admittedAt","sharedQuotaIds","requestFingerprint","estimatedTokens")
           VALUES ($1,$2,$3,'pending','',$4,$5,$6::text::bigint,$4,$7,$8,$9)
           ON CONFLICT (id) DO NOTHING"#,
            &[
                &dispatch.id,
                &owner.agent_run_id,
                &owner.model_config_ref,
                &at,
                &owner.workspace_id,
                &owner.user_id,
                &shared,
                &fingerprint,
                &tokens,
            ],
        )
        .map_err(|_| QUOTA_UNAVAILABLE)?;
    if inserted != 1 {
        return Err("native_model_dispatch_conflict".into());
    }
    Ok(true)
}
