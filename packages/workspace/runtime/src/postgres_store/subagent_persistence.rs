use centaeris_core::runtime::subagent::SUBAGENT_RUN_JOB_KIND;
use centaeris_core::session::reliability::AGENT_RUN_LIFECYCLE_JOB_KIND;
use centaeris_core::session::RuntimeJobLeaseFence;
use postgres::Transaction;

use super::runtime::lock_current_append_lease;
use super::PostgresRuntimeStore;

#[derive(Debug, Clone)]
pub(super) enum SubagentPersistenceScope {
    Execution {
        parent_session_id: String,
        execution_session_id: String,
        fence: RuntimeJobLeaseFence,
    },
    TerminalProjection {
        parent_session_id: String,
    },
}

impl SubagentPersistenceScope {
    pub(super) fn pin_execution(
        &self,
        tx: &mut Transaction<'_>,
        session: &str,
        parent: &str,
    ) -> Result<(), String> {
        let Self::Execution {
            parent_session_id,
            execution_session_id,
            fence,
        } = self
        else {
            return Err("subagent projection cannot execute".into());
        };
        if parent_session_id != session || fence.job_kind != SUBAGENT_RUN_JOB_KIND {
            return Err("subagent execution scope rejected".into());
        }
        let row = tx
            .query_opt(
                "SELECT b.cancel_on_parent_cancel FROM runtime.runtime_jobs j
             JOIN runtime.subagent_job_bindings b USING (job_id)
             WHERE j.job_id=$1 AND j.session_id=$2 AND j.job_kind='subagent.run'
             AND j.status='running' AND j.lease_owner=$3 AND j.lease_purpose='execute'
             AND b.child_session_id=$4 AND b.parent_agent_run_id=$5 FOR SHARE OF j,b",
                &[
                    &fence.job_id,
                    &session,
                    &fence.lease_owner,
                    execution_session_id,
                    &parent,
                ],
            )
            .map_err(|e| e.to_string())?
            .ok_or("subagent execution binding rejected")?;
        // Check the database clock and cancellation markers after taking the lock.
        let cancelled = super::reliability::subagent_job_cancellation_requested(tx, &fence.job_id)?;
        let live = tx
            .query_one(
                "SELECT lease_expires_at_ms > (EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint
             AND NOT ($2 AND EXISTS (SELECT 1 FROM runtime.runtime_events WHERE event_id=$3))
             FROM runtime.runtime_jobs WHERE job_id=$1",
                &[
                    &fence.job_id,
                    &row.get::<_, bool>(0),
                    &format!("agent_run_cancel_requested:{parent}"),
                ],
            )
            .map_err(|e| e.to_string())?
            .get::<_, Option<bool>>(0);
        if cancelled || live != Some(true) {
            return Err("subagent execution lease rejected".into());
        }
        Ok(())
    }
}

impl PostgresRuntimeStore {
    /// Child turns can share a Session, but each accepted Job has its own
    /// durable tool receipts even when the executing lease is replaced.
    pub(crate) fn child_execution_identity(&self) -> Option<(&str, &str)> {
        match self.subagent_persistence_scope.as_ref()? {
            SubagentPersistenceScope::Execution {
                execution_session_id,
                fence,
                ..
            } if fence.job_kind == SUBAGENT_RUN_JOB_KIND => {
                Some((execution_session_id, &fence.job_id))
            }
            _ => None,
        }
    }

    /// A hosted child writes its output ticket before the supervisor can
    /// receive Start. Read the complete ledger, including released tickets,
    /// under the replacement lease. A missing Host task alone proves nothing.
    pub(crate) fn child_command_tickets(
        &self,
        kind: &str,
        consumer: &str,
    ) -> Result<Vec<String>, String> {
        let (session, job) = self
            .child_execution_identity()
            .ok_or("missing child execution")?;
        self.with_subagent_persistence_transaction(Some(session), |tx| {
            let rows = tx
                .query(
                    "SELECT payload_json FROM runtime.runtime_events
                 WHERE session_id=$1 AND task_id=$2 AND event_type=$3
                 AND payload_json::jsonb->>'consumerId'=$4 LIMIT 2",
                    &[&session, &job, &kind, &consumer],
                )
                .map_err(|e| e.to_string())?;
            Ok(rows.into_iter().map(|row| row.get(0)).collect())
        })
    }

    /// Keep Core's ordinary writes under the same authority as this delivery.
    /// The view shares connection pools; it does not borrow another Job's lease.
    pub(crate) fn hosted_execution_view(
        &self,
        parent_session_id: &str,
        execution_session_id: &str,
        fence: RuntimeJobLeaseFence,
    ) -> Result<Self, String> {
        let target_matches_kind = match fence.job_kind.as_str() {
            AGENT_RUN_LIFECYCLE_JOB_KIND => execution_session_id == parent_session_id,
            SUBAGENT_RUN_JOB_KIND => execution_session_id != parent_session_id,
            _ => false,
        };
        if parent_session_id.trim().is_empty()
            || execution_session_id.trim().is_empty()
            || fence.job_id.trim().is_empty()
            || fence.lease_owner.trim().is_empty()
            || !target_matches_kind
        {
            return Err("hosted_persistence_execution_scope_invalid".into());
        }
        let mut view = self.clone();
        view.subagent_persistence_scope = Some(SubagentPersistenceScope::Execution {
            parent_session_id: parent_session_id.into(),
            execution_session_id: execution_session_id.into(),
            fence,
        });
        Ok(view)
    }

    /// Terminal child notifications may update their surviving parent Session.
    /// They no longer hold a running child lease, and must not recreate a purge.
    pub(crate) fn subagent_terminal_projection_view(
        &self,
        parent_session_id: &str,
    ) -> Result<Self, String> {
        if parent_session_id.trim().is_empty() {
            return Err("hosted_persistence_projection_scope_invalid".into());
        }
        let mut view = self.clone();
        view.subagent_persistence_scope = Some(SubagentPersistenceScope::TerminalProjection {
            parent_session_id: parent_session_id.into(),
        });
        Ok(view)
    }

    /// Call inside the transaction that performs the write. The Session -> Job
    /// lock order matches Session log appends and permanent Session erasure.
    pub(super) fn lock_subagent_persistence_write(
        &self,
        tx: &mut Transaction<'_>,
        session_id: Option<&str>,
    ) -> Result<(), String> {
        let Some(scope) = &self.subagent_persistence_scope else {
            return Ok(());
        };
        let (parent_session_id, target_session_id) = match scope {
            SubagentPersistenceScope::Execution {
                parent_session_id,
                execution_session_id,
                ..
            } => (parent_session_id, execution_session_id),
            SubagentPersistenceScope::TerminalProjection { parent_session_id } => {
                (parent_session_id, parent_session_id)
            }
        };
        if session_id.is_some_and(|session_id| session_id != target_session_id) {
            return Err("hosted_persistence_session_scope_rejected".into());
        }
        let active = tx
            .query_opt(
                "SELECT status='active' AND \"purgedAt\" IS NULL FROM public.app_core_session WHERE id=$1 FOR UPDATE",
                &[parent_session_id],
            )
            .map_err(|error| format!("lock hosted persistence Session failed: {error}"))?
            .is_some_and(|row| row.get::<_, bool>(0));
        if !active {
            return Err("hosted_persistence_session_unavailable".into());
        }
        if let SubagentPersistenceScope::Execution { fence, .. } = scope {
            lock_current_append_lease(tx, parent_session_id, fence)?;
        }
        Ok(())
    }

    pub(super) fn with_subagent_persistence_transaction<T: Send>(
        &self,
        session_id: Option<&str>,
        write: impl FnOnce(&mut Transaction<'_>) -> Result<T, String> + Send,
    ) -> Result<T, String> {
        self.with_client(|client| {
            let mut tx = client
                .transaction()
                .map_err(|error| format!("begin hosted persistence write failed: {error}"))?;
            self.lock_subagent_persistence_write(&mut tx, session_id)?;
            let result = write(&mut tx)?;
            tx.commit()
                .map_err(|error| format!("commit hosted persistence write failed: {error}"))?;
            Ok(result)
        })
    }

    /// The scoped child snapshot is durable before readers receive its hint.
    /// Call inside the already-fenced snapshot transaction, including CAS.
    pub(super) fn notify_subagent_snapshot(&self, tx: &mut Transaction<'_>) -> Result<(), String> {
        if let Some(SubagentPersistenceScope::Execution {
            parent_session_id,
            fence,
            ..
        }) = &self.subagent_persistence_scope
        {
            if fence.job_kind == SUBAGENT_RUN_JOB_KIND {
                let key = format!("session:{parent_session_id}:subagents");
                tx.query_one("SELECT public.workspace_presentation_bump_v1($1)", &[&key])
                    .map_err(|error| {
                        format!("record subagent snapshot presentation change failed: {error}")
                    })?;
            }
        }
        Ok(())
    }
}
