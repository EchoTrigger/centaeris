//! Bounded control leases on the canonical lifecycle Job.
use super::*;
use centaeris_core::session::reliability::{ClaimDueRuntimeJobsRequest, RuntimeJobRecord};
use postgres::GenericClient;

pub(super) const DDL: &str = r#"
ALTER TABLE runtime.runtime_jobs ADD COLUMN lease_purpose text NOT NULL DEFAULT 'execute' CHECK(lease_purpose IN('execute','control'));
ALTER TABLE runtime.runtime_jobs ADD COLUMN lease_control_stage text;
ALTER TABLE runtime.runtime_jobs ADD CONSTRAINT runtime_jobs_control_stage_check CHECK((lease_purpose='execute' AND lease_control_stage IS NULL) OR (lease_purpose='control' AND lease_control_stage IN('advance','cleanup') AND lease_control_stage IS NOT NULL));
CREATE FUNCTION runtime.protect_lifecycle_lease_purpose() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
 IF OLD.lease_owner IS NOT NULL AND NEW.lease_owner=OLD.lease_owner AND
 (NEW.lease_purpose IS DISTINCT FROM OLD.lease_purpose OR NEW.lease_control_stage IS DISTINCT FROM OLD.lease_control_stage)
 THEN RAISE EXCEPTION 'lifecycle lease purpose is immutable'; END IF;
 RETURN NEW;
END;
$$;
CREATE TRIGGER lifecycle_lease_purpose_facts BEFORE UPDATE ON runtime.runtime_jobs FOR EACH ROW EXECUTE FUNCTION runtime.protect_lifecycle_lease_purpose();
"#;

// The ordinary and control schedulers share durable eligibility.
pub(super) const PENDING: &str = "EXISTS(SELECT 1 FROM runtime.runtime_events c WHERE c.session_id=j.session_id AND c.task_id=substring(j.job_id FROM 21) AND c.event_id IN('agent_run_cancel_requested:'||c.task_id,'agent_run_control_pending:'||c.task_id) AND j.idempotency_key=j.job_id||':'||(c.payload_json::jsonb->>'authorizationDigest'))";
const TERMINAL: &str = r#"(EXISTS(SELECT 1 FROM public.app_core_agentrun r WHERE r.id=substring(j.job_id FROM 21) AND r.session_id=j.session_id AND r."preAdmissionCancelledAt" IS NOT NULL) OR EXISTS(SELECT 1 FROM public.app_core_sessionevent e WHERE e.agent_run_id=substring(j.job_id FROM 21) AND e.session_id=j.session_id AND NOT e.session_level AND e.payload->>'type' IN('agent_run_completed','agent_run_failed','agent_run_interrupted')) OR EXISTS(SELECT 1 FROM runtime.runtime_events e WHERE e.event_id='agent_run_pre_admission_failure:'||substring(j.job_id FROM 21) AND e.session_id=j.session_id))"#;

// A terminal Job is recoverable only for its original, still-held resource
// responsibility. Legacy terminal receipts can reconstruct the missing intent.
const RECOVERABLE_CLEANUP: &str = r#"EXISTS(
 SELECT 1 FROM public.app_core_agentrun r
 JOIN public.app_core_agentrunauthorization a ON a.agent_run_id=r.id
 JOIN public.app_core_sessionenvironment e ON e.id=r.environment_id
 WHERE j.job_id='agent_run.lifecycle:'||r.id AND j.session_id=r.session_id
 AND j.payload_ref='record:agent_run:'||r.id AND j.idempotency_key=j.job_id||':'||a.digest
 AND a.payload->>'agentRunId'=r.id AND a.payload->>'sessionId'=r.session_id
 AND a.payload->>'workspaceId'=r.workspace_id
 AND e.session_id=r.session_id AND e.controller_run_id=r.id
 AND NOT e.controller_released AND e.controller_epoch>0 AND e.controller_purpose IN('execute','cleanup')
 AND (r."preAdmissionCancelledAt" IS NOT NULL
  OR EXISTS(SELECT 1 FROM public.app_core_sessionevent t WHERE t.agent_run_id=r.id
   AND t.session_id=r.session_id AND t.workspace_id=r.workspace_id AND NOT t.session_level
   AND t.payload->>'type' IN('agent_run_completed','agent_run_failed','agent_run_interrupted'))
  OR (r."preAdmissionCancelledAt" IS NULL
   AND NOT EXISTS(SELECT 1 FROM public.app_core_sessionevent t WHERE t.agent_run_id=r.id AND NOT t.session_level)
   AND EXISTS(SELECT 1 FROM runtime.runtime_events f WHERE f.event_id='agent_run_pre_admission_failure:'||r.id
    AND f.session_id=r.session_id AND f.task_id=r.id AND f.visibility='internal'
    AND f.event_type='runtime.agent_run.pre_admission_failure.v1' AND f.at_ms>0 AND f.at_ms<=253402300799999
    AND f.payload_json::jsonb->>'schema'=f.event_type
    AND f.payload_json::jsonb->>'workspaceId'=r.workspace_id
    AND f.payload_json::jsonb->>'sessionId'=r.session_id AND f.payload_json::jsonb->>'agentRunId'=r.id
    AND f.payload_json::jsonb->>'authorizationDigest'=a.digest AND f.payload_json::jsonb->>'jobId'=j.job_id
    AND f.payload_json::jsonb->'failedAtMs'=to_jsonb(f.at_ms)
    AND length(btrim(f.payload_json::jsonb->>'leaseOwner'))>0)))
 AND NOT EXISTS(SELECT 1 FROM runtime.runtime_events p WHERE p.event_id='agent_run_control_pending:'||r.id
  AND (p.session_id IS DISTINCT FROM r.session_id OR p.task_id IS DISTINCT FROM r.id
   OR p.event_type IS DISTINCT FROM 'runtime.agent_run.control_pending.v1' OR p.visibility IS DISTINCT FROM 'internal'
   OR p.payload_json::jsonb->>'schema' IS DISTINCT FROM 'runtime.agent_run.control_pending.v1'
   OR p.payload_json::jsonb->>'agentRunId' IS DISTINCT FROM r.id
   OR p.payload_json::jsonb->>'authorizationDigest' IS DISTINCT FROM a.digest)))"#;

fn control_candidates(stage: &str) -> String {
    control_candidates_at(
        stage,
        "AND j.run_at_ms<=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint AND COALESCE(j.lease_reclaim_not_before_ms,j.run_at_ms)<=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint",
    )
}

fn control_candidates_at(stage: &str, due: &str) -> String {
    let queued = format!("j.status='queued' {due} AND {PENDING} AND ({TERMINAL})=$2");
    let eligible = if stage == "cleanup" {
        format!("({queued}) OR (j.status IN('failed','dead_lettered') AND {RECOVERABLE_CLEANUP})")
    } else {
        queued
    };
    format!(
        "j.job_kind='agent_run.lifecycle' AND ($1::text IS NULL OR j.job_id=$1) AND j.last_error IS DISTINCT FROM 'workspace_preservation_blocked' AND ({eligible})"
    )
}

fn cleanup_binding(
    tx: &mut impl GenericClient,
    id: &str,
) -> Result<(String, String, String), String> {
    let row = tx.query_one("SELECT r.id,r.workspace_id,r.session_id,a.digest,a.payload::text FROM runtime_jobs j JOIN public.app_core_agentrun r ON j.job_id='agent_run.lifecycle:'||r.id JOIN public.app_core_agentrunauthorization a ON a.agent_run_id=r.id WHERE j.job_id=$1", &[&id]).map_err(|e| e.to_string())?;
    let run: String = row.get(0);
    let workspace: String = row.get(1);
    let session: String = row.get(2);
    let digest: String = row.get(3);
    let authorization: crate::agent_run_authorization::WorkspaceAgentRunAuthorization =
        serde_json::from_str(&row.get::<_, String>(4)).map_err(|e| e.to_string())?;
    if authorization.workspace_id != workspace || authorization.session_id != session {
        return Err("cleanup recovery authorization binding mismatch".into());
    }
    authorization
        .checked_binding(&run)?
        .verify_digest_binding(&digest)?;
    // A malformed pre-admission receipt never becomes cleanup authority merely
    // because its event ID exists. This also rejects conflicting Session history.
    super::pre_admission_failure::has_pre_admission_failure(
        tx, &workspace, &session, &run, &digest,
    )?;
    Ok((run, session, digest))
}

fn record_cleanup_recovery(
    tx: &mut impl GenericClient,
    id: &str,
    owner: &str,
    now: i64,
) -> Result<(), String> {
    let (run, _, digest) = cleanup_binding(tx, id)?;
    mark_terminal_pending(tx, &run)?;
    tx.execute("INSERT INTO runtime_events(event_id,session_id,task_id,event_type,at_ms,visibility,payload_json) SELECT 'agent_run_cleanup_recovered:'||job_id||':'||$2::text,session_id,job_id,'runtime.agent_run.cleanup_recovered.v1',$3::bigint,'internal',json_build_object('schema','runtime.agent_run.cleanup_recovered.v1','agentRunId',$4::text,'jobId',job_id,'authorizationDigest',$5::text,'leaseOwner',$2::text,'previousStatus',status,'retryCount',retry_count,'maxRetries',max_retries,'previousError',last_error,'previousUpdatedAtMs',updated_at_ms,'recoveredAtMs',$3::bigint,'deadLetterIds',COALESCE((SELECT json_agg(dead_letter_id ORDER BY dead_letter_id) FROM dead_letters WHERE original_job_id=$1),'[]'::json))::text FROM runtime_jobs WHERE job_id=$1", &[&id,&owner,&now,&run,&digest]).map_err(|error| {
        error.as_db_error().map_or_else(
            || format!("record cleanup recovery failed: {error}"),
            |cause| format!("record cleanup recovery failed: SQLSTATE={} cause={}", cause.code().code(), cause.message()),
        )
    })?;
    Ok(())
}

fn lock_preservation_target(tx: &mut impl GenericClient, id: &str) -> Result<String, String> {
    let (run, session, _) = cleanup_binding(tx, id)?;
    // Match the established Session -> Run -> Environment -> Job order. A repair
    // cannot race successor admission or transfer responsibility to a new owner.
    tx.query_opt(
        "SELECT id FROM public.app_core_session WHERE id=$1 FOR UPDATE",
        &[&session],
    )
    .map_err(|error| error.to_string())?
    .ok_or("workspace_preservation_session_missing")?;
    let environment: String = tx.query_opt("SELECT environment_id FROM public.app_core_agentrun WHERE id=$1 AND session_id=$2 AND status IN('completed','failed','cancelled') FOR UPDATE", &[&run, &session])
        .map_err(|error| error.to_string())?
        .ok_or("workspace_preservation_terminal_required")?
        .get(0);
    tx.query_opt("SELECT id FROM public.app_core_sessionenvironment WHERE id=$1 AND session_id=$2 AND controller_run_id=$3 AND NOT controller_released AND controller_purpose IN('execute','cleanup') FOR UPDATE", &[&environment, &session, &run])
        .map_err(|error| error.to_string())?
        .ok_or("workspace_preservation_controller_required")?;
    let target = tx.query_one(&format!("SELECT EXISTS(SELECT 1 FROM runtime_jobs j WHERE j.job_id=$1 AND j.job_kind='agent_run.lifecycle' AND {RECOVERABLE_CLEANUP}) AND EXISTS(SELECT 1 FROM runtime.execution_instances i JOIN runtime.resident_sandboxes s ON s.execution_id=i.allocation_execution_id AND s.instance_id=i.instance_id AND s.environment_id=i.environment_id AND s.host_id=i.host_id WHERE i.agent_run_id=$2 AND i.environment_id=$3 AND i.session_id=$4) AND NOT EXISTS(SELECT 1 FROM public.app_core_agentrunenvironmentrelease WHERE agent_run_id=$2)") , &[&id, &run, &environment, &session])
        .map_err(|error| error.to_string())?
        .get::<_, bool>(0);
    if !target {
        return Err("workspace_preservation_target_rejected".into());
    }
    Ok(run)
}

pub(super) fn mark_terminal_pending(tx: &mut impl GenericClient, run: &str) -> Result<(), String> {
    tx.execute("INSERT INTO runtime.runtime_events(event_id,session_id,task_id,event_type,at_ms,visibility,payload_json) SELECT 'agent_run_control_pending:'||$1,session_id,$1,'runtime.agent_run.control_pending.v1',(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint,'internal',json_build_object('schema','runtime.agent_run.control_pending.v1','agentRunId',$1,'authorizationDigest',substring(idempotency_key FROM length(job_id)+2))::text FROM runtime.runtime_jobs WHERE job_id='agent_run.lifecycle:'||$1 AND job_kind='agent_run.lifecycle' AND session_id IS NOT NULL ON CONFLICT(event_id) DO NOTHING", &[&run]).map_err(|e|e.to_string())?;
    Ok(())
}

impl PostgresRuntimeStore {
    /// Park only this terminal Run's original, still-held cleanup responsibility.
    /// The environment and its resident charge remain untouched until preservation
    /// and the ordinary immutable release receipts succeed.
    pub(crate) fn block_workspace_preservation(&self, id: &str, owner: &str) -> Result<(), String> {
        self.with_execution_control_client(|client| {
            let mut tx = client.transaction().map_err(|error| error.to_string())?;
            super::resource_commit::require_durable_resource_commit(&mut tx)?;
            let run = lock_preservation_target(&mut tx, id)?;
            let row = tx.query_opt(
                "SELECT 1 FROM runtime_jobs WHERE job_id=$1 AND status='running' AND lease_owner=$2 AND lease_expires_at_ms>(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint AND (lease_purpose='execute' OR (lease_purpose='control' AND lease_control_stage='cleanup')) AND ($3::text IS NULL OR lease_host_id=$3) FOR UPDATE",
                &[&id, &owner, &self.dispatch_host_id()],
            ).map_err(|error| error.to_string())?;
            if row.is_none() {
                return Err("workspace_preservation_block_lease_rejected".into());
            }
            mark_terminal_pending(&mut tx, &run)?;
            tx.execute("UPDATE runtime_jobs SET status='queued',last_error='workspace_preservation_blocked',updated_at_ms=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint,lease_owner=NULL,lease_expires_at_ms=NULL WHERE job_id=$1", &[&id]).map_err(|error| error.to_string())?;
            tx.execute("UPDATE public.app_core_agentrun SET \"transitionReason\"='workspace_preservation_blocked' WHERE id=$1", &[&run]).map_err(|error| error.to_string())?;
            tx.commit().map_err(|error| error.to_string())
        })
    }

    /// Explicit repair acknowledgement resumes the same cleanup Job. It never
    /// clears a live lease, resets execution/retry history or creates a new Run.
    pub(crate) fn retry_workspace_preservation(&self, id: &str) -> Result<(), String> {
        self.with_execution_control_client(|client| {
            let mut tx = client.transaction().map_err(|error| error.to_string())?;
            super::resource_commit::require_durable_resource_commit(&mut tx)?;
            let run = lock_preservation_target(&mut tx, id)?;
            let row = tx.query_opt("SELECT 1 FROM runtime_jobs WHERE job_id=$1 AND status='queued' AND last_error='workspace_preservation_blocked' AND lease_owner IS NULL AND lease_expires_at_ms IS NULL FOR UPDATE", &[&id]).map_err(|error| error.to_string())?;
            if row.is_none() {
                return Err("workspace_preservation_retry_rejected".into());
            }
            tx.execute("UPDATE runtime_jobs SET status='queued',last_error=NULL,run_at_ms=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint,updated_at_ms=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint,lease_reclaim_not_before_ms=NULL,lease_purpose='control',lease_control_stage='cleanup' WHERE job_id=$1", &[&id]).map_err(|error| error.to_string())?;
            tx.execute("UPDATE public.app_core_agentrun SET \"transitionReason\"='runtime_session_terminal_committed' WHERE id=$1 AND \"transitionReason\"='workspace_preservation_blocked'", &[&run]).map_err(|error| error.to_string())?;
            tx.commit().map_err(|error| error.to_string())
        })
    }

    pub(crate) fn control_job_wait(
        &self,
        stage: &str,
        max_wait: std::time::Duration,
    ) -> Result<std::time::Duration, String> {
        if !matches!(stage, "advance" | "cleanup") {
            return Err("control stage invalid".into());
        }
        self.with_execution_control_client(|client| {
            let affinity = super::execution_capacity::host_affinity("$3");
            let row = client.query_one(
                &format!("SELECT (EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint, MIN(CASE WHEN j.status='queued' THEN GREATEST(j.run_at_ms,COALESCE(j.lease_reclaim_not_before_ms,j.run_at_ms)) ELSE 0 END) FROM runtime_jobs j WHERE {} AND {affinity}", control_candidates_at(stage, "")),
                &[&None::<String>, &(stage == "cleanup"), &self.dispatch_host_id()],
            ).map_err(|e| e.to_string())?;
            let now: i64 = row.get(0);
            let due: Option<i64> = row.get(1);
            // A due row can be locked by another claimant. Keep the existing
            // bounded recheck in that case instead of spinning on the same row.
            Ok(due.map(|at| std::time::Duration::from_millis(at.saturating_sub(now).max(250) as u64))
                .unwrap_or(max_wait).min(max_wait))
        })
    }

    pub(crate) fn verify_lifecycle_completion(&self, id: &str) -> Result<(), String> {
        self.with_client(|client| {
            let mut tx = client.transaction().map_err(|e| e.to_string())?;
            require_lifecycle_completion(&mut tx, id)
        })
    }
    pub(crate) fn control_ready(&self, stage: &str) -> Result<bool, String> {
        if !matches!(stage, "advance" | "cleanup") {
            return Err("control stage invalid".into());
        }
        self.with_execution_control_client(|client| {
            let affinity = super::execution_capacity::host_affinity("$3");
            client
                .query_one(
                    &format!(
                        "SELECT EXISTS(SELECT 1 FROM runtime_jobs j WHERE {} AND {affinity})",
                        control_candidates(stage)
                    ),
                    &[
                        &None::<String>,
                        &(stage == "cleanup"),
                        &self.dispatch_host_id(),
                    ],
                )
                .map(|row| row.get(0))
                .map_err(|e| e.to_string())
        })
    }
    pub(crate) fn claim_control_jobs(
        &self,
        req: ClaimDueRuntimeJobsRequest,
        stage: &str,
    ) -> Result<Vec<RuntimeJobRecord>, String> {
        if !matches!(stage, "advance" | "cleanup")
            || req.job_kind.as_deref() != Some("agent_run.lifecycle")
        {
            return Err("control claim invalid".into());
        }
        self.with_execution_control_client(|client| {
            let mut tx=client.transaction().map_err(|e|e.to_string())?;
            super::resource_commit::require_durable_resource_commit(&mut tx)?;
            let host = self.dispatch_host_id();
            let affinity = super::execution_capacity::host_affinity("$4");
            let rows=tx.query(&format!("SELECT j.job_id,j.status FROM runtime_jobs j WHERE {} AND {affinity} ORDER BY j.run_at_ms,j.created_at_ms,j.job_id FOR UPDATE OF j SKIP LOCKED LIMIT $3",control_candidates(stage)), &[&req.job_id,&(stage=="cleanup"),&(req.limit as i64),&host]).map_err(|e|e.to_string())?;
            let now=tx.query_one("SELECT (EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint",&[]).map_err(|e|e.to_string())?.get::<_,i64>(0);
            let until=now.saturating_add(i64::try_from(req.lease_ms).map_err(|_|"lease overflow")?);
            let mut jobs=vec![];
            for row in rows {
                let id:String=row.get(0);
                let owner:String=tx.query_one("SELECT gen_random_uuid()::text", &[]).map_err(|e|e.to_string())?.get(0);
                if row.get::<_,String>(1)!="queued" {
                    record_cleanup_recovery(&mut tx,&id,&owner,now)?;
                }
                tx.execute("UPDATE runtime_jobs SET status='leased',lease_owner=$5,lease_expires_at_ms=$2,heartbeat_at_ms=$3,updated_at_ms=$3,lease_purpose='control',lease_control_stage=$4,lease_host_id=$6 WHERE job_id=$1", &[&id,&until,&now,&stage,&owner,&host]).map_err(|e|e.to_string())?;
                jobs.push(super::reliability::load_job(&mut tx,&id)?.ok_or("claimed control Job missing")?);
            }
            tx.commit().map_err(|e|e.to_string())?; Ok(jobs)
        })
    }
    pub(crate) fn start_control_job(&self, id: &str, owner: &str) -> Result<(), String> {
        self.with_execution_control_client(|client| {
            let changed=client.execute("UPDATE runtime_jobs SET status='running',updated_at_ms=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint WHERE job_id=$1 AND job_kind='agent_run.lifecycle' AND status='leased' AND lease_owner=$2 AND lease_purpose='control' AND ($3::text IS NULL OR lease_host_id=$3) AND lease_expires_at_ms>(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint", &[&id,&owner,&self.dispatch_host_id()]).map_err(|e|e.to_string())?;
            if changed!=1 {return Err("control start rejected".into());} Ok(())
        })
    }
    pub(crate) fn require_execute_lease(&self, id: &str, owner: &str) -> Result<(), String> {
        self.with_client(|client| {
            let valid=client.query_opt("SELECT 1 FROM runtime_jobs WHERE job_id=$1 AND lease_owner=$2 AND status IN('leased','running') AND lease_purpose='execute' AND ($3::text IS NULL OR job_kind<>'agent_run.lifecycle' OR lease_host_id=$3) AND lease_expires_at_ms>(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint", &[&id,&owner,&self.dispatch_host_id()]).map_err(|e|e.to_string())?;
            if valid.is_none() {return Err("ordinary execution lease rejected".into());} Ok(())
        })
    }
    pub(crate) fn require_control_lease(
        &self,
        control: &crate::contract::AgentRunControl,
        id: &str,
        owner: &str,
    ) -> Result<(), String> {
        self.with_execution_control_client(|client| {
            let valid=client.query_opt("SELECT 1 FROM runtime_jobs WHERE job_id=$1 AND job_id='agent_run.lifecycle:'||$3 AND job_kind='agent_run.lifecycle' AND lease_owner=$2 AND status='running' AND lease_purpose='control' AND session_id=$4 AND idempotency_key=job_id||':'||$5 AND payload_ref='record:agent_run:'||$3 AND ($6::text IS NULL OR lease_host_id=$6) AND lease_expires_at_ms>(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint", &[&id,&owner,&control.agent_run_id,&control.authorization.session_id,&control.authorization_digest,&self.dispatch_host_id()]).map_err(|e|e.to_string())?;
            if valid.is_none() { return Err("control lease rejected".into()); } Ok(())
        })
    }
}

pub(super) fn require_control_records(
    tx: &mut impl GenericClient,
    fence: &centaeris_core::session::RuntimeJobLeaseFence,
    events: &[centaeris_core::session::SequencedSessionRecord],
    replay: bool,
) -> Result<(), String> {
    let row = tx
        .query_opt(
            "SELECT lease_purpose,session_id,idempotency_key FROM runtime_jobs WHERE job_id=$1 AND lease_owner=$2",
            &[&fence.job_id, &fence.lease_owner],
        )
        .map_err(|e| e.to_string())?
        .ok_or("append lease missing")?;
    if row.get::<_, String>(0) == "control" {
        use centaeris_core::session::SessionRecordType;
        let terminal_start = events
            .iter()
            .position(|item| {
                matches!(
                    item.event.event_type,
                    SessionRecordType::AgentRunExecutionEnded
                        | SessionRecordType::AgentRunInterrupted
                )
            })
            .ok_or("control lease cannot append execution records")?;
        let (closure, terminal) = events.split_at(terminal_start);
        if terminal.iter().any(|item| {
            !matches!(
                item.event.event_type,
                SessionRecordType::AgentRunExecutionEnded | SessionRecordType::AgentRunInterrupted
            )
        }) {
            return Err("control lease cannot append execution records".into());
        }
        if !closure.is_empty() {
            if !matches!(terminal.last(), Some(item) if item.event.event_type == SessionRecordType::AgentRunInterrupted)
            {
                return Err("control lease requires terminal interruption for a question".into());
            }
            // Exact replays have already matched every durable event, including
            // the terminal. Their original pending checkpoint has been consumed.
            if !replay {
                let session = row
                    .get::<_, Option<&str>>(1)
                    .ok_or("control session missing")?;
                let run = fence
                    .job_id
                    .strip_prefix("agent_run.lifecycle:")
                    .ok_or("control job mismatch")?;
                let digest = row
                    .get::<_, &str>(2)
                    .strip_prefix(&format!("{}:", fence.job_id))
                    .ok_or("control job authorization mismatch")?;
                super::question::validate_control_closure(tx, session, run, digest, closure)?;
            }
        }
        let pending = tx
            .query_one(
                &format!("SELECT {PENDING} FROM runtime_jobs j WHERE j.job_id=$1"),
                &[&fence.job_id],
            )
            .map_err(|e| e.to_string())?
            .get::<_, bool>(0);
        if !pending {
            return Err("control terminal evidence missing".into());
        }
    }
    Ok(())
}

pub(super) fn require_lifecycle_completion(
    tx: &mut impl GenericClient,
    id: &str,
) -> Result<(), String> {
    let row = tx
        .query_one(
            "SELECT job_kind,session_id,idempotency_key FROM runtime_jobs WHERE job_id=$1",
            &[&id],
        )
        .map_err(|e| e.to_string())?;
    if row.get::<_, String>(0) != "agent_run.lifecycle" {
        return Ok(());
    }
    let run = id
        .strip_prefix("agent_run.lifecycle:")
        .ok_or("lifecycle Job binding invalid")?;
    let session: Option<String> = row.get(1);
    let key: String = row.get(2);
    let digest = key
        .strip_prefix(&format!("{id}:"))
        .ok_or("lifecycle digest missing")?;
    let terminal=tx.query_one(r#"SELECT EXISTS(SELECT 1 FROM public.app_core_agentrun r WHERE r.id=$1 AND r.session_id=$2 AND r."preAdmissionCancelledAt" IS NOT NULL) OR EXISTS(SELECT 1 FROM public.app_core_sessionevent e WHERE e.agent_run_id=$1 AND e.session_id=$2 AND NOT e.session_level AND e.payload->>'type' IN('agent_run_completed','agent_run_failed','agent_run_interrupted')) OR EXISTS(SELECT 1 FROM runtime_events e WHERE e.event_id='agent_run_pre_admission_failure:'||$1 AND e.session_id=$2)"#, &[&run,&session]).map_err(|e|e.to_string())?.get::<_,bool>(0);
    if !terminal {
        return Err("lifecycle terminal receipt required".into());
    }
    let no_effects=tx.query_opt("SELECT payload_json FROM runtime_events WHERE event_id='agent_run_no_effects:'||$1 AND session_id=$2 AND task_id=$1", &[&run,&session]).map_err(|e|e.to_string())?;
    if let Some(row) = no_effects {
        let value: serde_json::Value =
            serde_json::from_str(&row.get::<_, String>(0)).map_err(|e| e.to_string())?;
        if value["schema"] == "runtime.agent_run.no_effects.v1"
            && value["authorizationDigest"] == digest
            && value["agentRunId"] == run
            && value["jobId"] == id
            && value["scope"] == "noEffectsForRun"
            && value["sessionId"].as_str() == session.as_deref()
            && value["cleanupReceiptId"] == format!("cleanup:noEffects:{run}")
            && value["releaseReceiptId"] == format!("release:noOperation:{run}")
        {
            return Ok(());
        }
        return Err("lifecycle no-effects receipt invalid".into());
    }
    let complete=tx.query_one("SELECT EXISTS(SELECT 1 FROM runtime.agent_run_cleanup_receipts c JOIN public.app_core_agentrunenvironmentrelease r ON r.agent_run_id=c.agent_run_id AND r.environment_id=c.environment_id AND r.authorization_digest=c.authorization_digest WHERE c.agent_run_id=$1 AND c.authorization_digest=$2 AND c.cleanup_complete AND r.controller_epoch>=c.controller_epoch)", &[&run,&digest]).map_err(|e|e.to_string())?.get::<_,bool>(0);
    if !complete {
        return Err("lifecycle cleanup and release receipts required".into());
    }
    Ok(())
}

impl PostgresRuntimeStore {
    /// Prove this Run owns no physical or Session effects; never acquire another controller.
    pub(crate) fn confirm_no_effects(
        &self,
        control: &crate::contract::AgentRunControl,
        job: &str,
        owner: &str,
    ) -> Result<Option<serde_json::Value>, String> {
        let run = &control.agent_run_id;
        self.with_execution_control_client(|client| {
            let mut tx=client.transaction().map_err(|e|e.to_string())?;
            super::resource_commit::require_durable_resource_commit(&mut tx)?;
            tx.query_opt("SELECT id FROM public.app_core_session WHERE id=$1 AND workspace_id=$2 FOR UPDATE", &[&control.authorization.session_id,&control.authorization.workspace_id]).map_err(|e|e.to_string())?.ok_or("no-effects Session missing")?;
            // Session serialization prevents admission or controller changes while proving absence.
            let rows=tx.query_opt("SELECT r.environment_id,e.controller_run_id,e.controller_released FROM public.app_core_agentrun r JOIN public.app_core_sessionenvironment e ON e.id=r.environment_id WHERE r.id=$1 AND r.session_id=$2 FOR SHARE OF r,e", &[&run,&control.authorization.session_id]).map_err(|e|e.to_string())?.ok_or("no-effects Run missing")?;
            let current=tx.query_opt("SELECT 1 FROM runtime_jobs WHERE job_id=$1 AND lease_owner=$2 AND job_kind='agent_run.lifecycle' AND lease_purpose='control' AND status='running' AND lease_expires_at_ms>(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint FOR SHARE", &[&job,&owner]).map_err(|e|e.to_string())?;
            if current.is_none() {return Err("no-effects lease rejected".into());}
            let has_effects=tx.query_one("SELECT EXISTS(SELECT 1 FROM public.app_core_sessionevent WHERE agent_run_id=$1 AND NOT session_level) OR EXISTS(SELECT 1 FROM runtime.execution_instances WHERE agent_run_id=$1)", &[&run]).map_err(|e|e.to_string())?.get::<_,bool>(0);
            let owns_controller=rows.get::<_,Option<String>>(1).as_deref()==Some(run.as_str()) && !rows.get::<_,bool>(2);
            // A bound preparation failure requires full cleanup and an environment
            // release even when authorization was denied before allocating a controller.
            if has_effects || owns_controller || super::pre_admission_failure::has_pre_admission_failure(
                &mut tx, &control.authorization.workspace_id, &control.authorization.session_id,
                run, &control.authorization_digest,
            )? {
                return Ok(None);
            }
            let payload=serde_json::json!({"schema":"runtime.agent_run.no_effects.v1","agentRunId":run,"sessionId":control.authorization.session_id,"environmentId":rows.get::<_,String>(0),"authorizationDigest":control.authorization_digest,"jobId":job,"scope":"noEffectsForRun","cleanupReceiptId":format!("cleanup:noEffects:{run}"),"releaseReceiptId":format!("release:noOperation:{run}")});
            let event=format!("agent_run_no_effects:{run}");
            tx.execute("INSERT INTO runtime_events(event_id,session_id,task_id,event_type,at_ms,visibility,payload_json) VALUES($1,$2,$3,'runtime.agent_run.no_effects.v1',(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint,'internal',$4) ON CONFLICT(event_id) DO NOTHING", &[&event,&control.authorization.session_id,&run,&payload.to_string()]).map_err(|e|e.to_string())?;
            let stored:serde_json::Value=serde_json::from_str(&tx.query_one("SELECT payload_json FROM runtime_events WHERE event_id=$1", &[&event]).map_err(|e|e.to_string())?.get::<_,String>(0)).map_err(|e|e.to_string())?;
            if stored!=payload {return Err("no-effects receipt conflict".into());}
            tx.commit().map_err(|e|e.to_string())?; Ok(Some(stored))
        })
    }
}

#[cfg(test)]
pub(super) fn restore_previous_fixture(db: &mut postgres::Client) {
    super::capacity_wait::restore_previous_fixture(db);
    let version: i64 = db
        .query_one("SELECT max(version) FROM runtime.schema_migrations", &[])
        .unwrap()
        .get(0);
    if version < 15 {
        return;
    }
    assert_eq!(
        db.query_one(
            "SELECT count(*) FROM runtime.runtime_jobs WHERE lease_purpose='control'",
            &[]
        )
        .unwrap()
        .get::<_, i64>(0),
        0,
        "cannot discard control lease evidence"
    );
    db.batch_execute("DROP TRIGGER lifecycle_lease_purpose_facts ON runtime.runtime_jobs; DROP FUNCTION runtime.protect_lifecycle_lease_purpose(); ALTER TABLE runtime.runtime_jobs DROP COLUMN lease_purpose, DROP COLUMN lease_control_stage; DELETE FROM runtime.schema_migrations WHERE version=15;").unwrap();
}
