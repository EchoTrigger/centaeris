use centaeris_core::runtime::contracts::{
    CheckpointRecord, EventVisibility, RuntimeEvent, RuntimeWaitChangedV1, RuntimeWaitStatusV1,
    RUNTIME_WAIT_CHANGED_SCHEMA_V1,
};
use centaeris_core::runtime::question::{QuestionCheckpoint, QuestionResponse, RESPONSE_SCHEMA};
use centaeris_core::session::reliability::WakeRuntimeJobRequest;
use postgres::GenericClient;

use super::{runtime::append_runtime_event_idempotent, PostgresRuntimeStore};

fn insert_waiter(
    client: &mut impl GenericClient,
    record: &CheckpointRecord,
    owner: &str,
    digest: &str,
    verified_body: bool,
) -> Result<(), String> {
    let inserted = client.execute(
        "INSERT INTO runtime.question_waiters(checkpoint_id,session_id,agent_run_id,authorization_digest,payload_digest)
         VALUES($1,$2,$3,$4,sha256(convert_to($5,'UTF8'))) ON CONFLICT(checkpoint_id) DO NOTHING",
        &[&record.checkpoint_id,&record.session_id,&owner,&digest,&verified_body.then_some(record.payload_json.as_str())],
    ).map_err(|e| format!("index question owner failed: {e}"))?;
    if inserted == 0 && client.query_opt(
        "SELECT 1 FROM runtime.question_waiters WHERE checkpoint_id=$1 AND session_id=$2 AND agent_run_id=$3 AND authorization_digest=$4
         AND payload_digest=sha256(convert_to($5,'UTF8'))",
        &[&record.checkpoint_id,&record.session_id,&owner,&digest,&record.payload_json],
    ).map_err(|e|e.to_string())?.is_none() {
        return Err("question checkpoint owner conflict".into());
    }
    Ok(())
}

pub(super) fn index_wait(
    client: &mut impl GenericClient,
    record: &CheckpointRecord,
) -> Result<(), String> {
    let wait = QuestionCheckpoint::from_checkpoint(record)?;
    insert_waiter(
        client,
        record,
        &wait.agent_run_id,
        &wait.authorization_digest,
        true,
    )
}

pub(super) fn migrate_waiters(tx: &mut postgres::Transaction<'_>) -> Result<(), String> {
    // Runtime payloads are JSON text and may contain escaped NULs. Never cast to jsonb.
    tx.batch_execute("LOCK TABLE runtime.checkpoints IN SHARE ROW EXCLUSIVE MODE")
        .map_err(|e| e.to_string())?;
    let rows = tx.query(
        "SELECT checkpoint_id,kind,session_id,turn_id,status,done_reason,updated_at_ms,payload_json
         FROM runtime.checkpoints WHERE kind='wait' AND done_reason='question'",
        &[],
    ).map_err(|e|e.to_string())?;
    for row in rows {
        let record = super::runtime::row_to_checkpoint(&row)?;
        let continuation = record
            .checkpoint_id
            .strip_prefix("checkpoint:")
            .ok_or("invalid historical question checkpoint")?;
        let event = tx.query_opt(
            "SELECT payload_json FROM runtime.runtime_events WHERE event_id=$1 AND session_id=$2 AND task_id=$3 AND event_type=$4",
            &[&format!("runtime_wait:{continuation}:waiting"), &record.session_id, &record.turn_id, &RUNTIME_WAIT_CHANGED_SCHEMA_V1],
        ).map_err(|e|e.to_string())?.ok_or("historical question waiting event missing")?;
        let changed: RuntimeWaitChangedV1 = serde_json::from_str(event.get(0))
            .map_err(|_| "invalid historical question waiting event")?;
        changed.validate()?;
        if changed.continuation_id != continuation
            || changed.status != RuntimeWaitStatusV1::Waiting
            || changed.transition_reason != "await_question"
        {
            return Err("historical question waiting event mismatch".into());
        }
        let facts = tx.query_one(
            "SELECT DISTINCT payload #>> '{payload,authorizationDigest}' FROM public.app_core_sessionevent
             WHERE session_id=$1 AND agent_run_id=$2 AND payload->>'type'='agent_run_execution_started'",
            &[&record.session_id,&changed.agent_run_id],
        ).map_err(|e|format!("historical question execution identity unavailable: {e}"))?;
        let digest: String = facts
            .get::<_, Option<String>>(0)
            .ok_or("historical question authorization missing")?;
        let verified = match QuestionCheckpoint::from_checkpoint(&record) {
            Ok(wait)
                if wait.agent_run_id != changed.agent_run_id
                    || wait.authorization_digest != digest =>
            {
                return Err("historical question owner mismatch".into())
            }
            Ok(_) => true,
            Err(_) => {
                // The waiting event and execution establish ownership independently.
                // A missing digest quarantines a damaged body, even for a live run.
                // Only a subsequent verified terminal transaction can consume it.
                if let Ok(body) = serde_json::from_str::<serde_json::Value>(&record.payload_json) {
                    if body
                        .get("agentRunId")
                        .is_some_and(|id| id != &changed.agent_run_id)
                        || body
                            .get("authorizationDigest")
                            .is_some_and(|value| value != &digest)
                    {
                        return Err("historical question owner mismatch".into());
                    }
                }
                false
            }
        };
        insert_waiter(tx, &record, &changed.agent_run_id, &digest, verified)?;
    }
    Ok(())
}

pub(super) enum WaitRead {
    Resume,
    Close,
    Lock,
}

pub(super) fn load_wait(
    client: &mut impl GenericClient,
    session_id: &str,
    run_id: &str,
    purpose: WaitRead,
) -> Result<Option<(CheckpointRecord, QuestionCheckpoint)>, String> {
    let suffix = if matches!(purpose, WaitRead::Lock) {
        " FOR UPDATE OF c,w"
    } else {
        ""
    };
    let Some(row) = client.query_opt(
        &format!("SELECT c.checkpoint_id,c.kind,c.session_id,c.turn_id,c.status,c.done_reason,c.updated_at_ms,c.payload_json,w.authorization_digest,
                  w.payload_digest IS NOT DISTINCT FROM sha256(convert_to(c.payload_json,'UTF8'))
          FROM runtime.question_waiters w JOIN runtime.checkpoints c USING(checkpoint_id,session_id)
          WHERE w.session_id=$1 AND w.agent_run_id=$2{suffix}"),
        &[&session_id,&run_id],
    ).map_err(|e|format!("load question wait failed: {e}"))? else {return Ok(None)};
    if !row.get::<_, bool>(9) {
        if matches!(purpose, WaitRead::Close) {
            return Ok(None);
        }
        return Err("question wait payload changed".into());
    }
    let record = super::runtime::row_to_checkpoint(&row)?;
    let wait = QuestionCheckpoint::for_owner(&record, session_id, run_id, row.get(8))?;
    Ok(Some((record, wait)))
}

pub(super) fn accepted_response(
    client: &mut impl GenericClient,
    session: &str,
    wait: &QuestionCheckpoint,
) -> Result<Option<QuestionResponse>, String> {
    let event_id = centaeris_core::runtime::question::response_event_id(&wait.continuation_id);
    let row = client
        .query_opt(
            "SELECT payload_json FROM runtime.runtime_events
         WHERE event_id=$1 AND session_id=$2 AND task_id=$3 AND event_type=$4",
            &[&event_id, &session, &wait.turn_id, &RESPONSE_SCHEMA],
        )
        .map_err(|e| e.to_string())?;
    row.map(|row| {
        let response: QuestionResponse =
            serde_json::from_str(row.get(0)).map_err(|_| "invalid accepted question response")?;
        response.validate_binding(wait)?;
        Ok(response)
    })
    .transpose()
}

pub(super) fn validate_control_closure(
    tx: &mut impl GenericClient,
    session: &str,
    run: &str,
    digest: &str,
    events: &[centaeris_core::session::SequencedSessionRecord],
) -> Result<(), String> {
    let (checkpoint, wait) = load_wait(tx, session, run, WaitRead::Lock)?
        .ok_or("control lease requires a pending question")?;
    let (call, result) = match events {
        [call, result] => (Some(&call.event), &result.event),
        [result] => (None, &result.event),
        _ => return Err("control lease cannot append execution records".into()),
    };
    let [expected_call, expected_result] =
        centaeris_core::runtime::question::terminal_question_records(
            &checkpoint,
            session,
            run,
            digest,
            result.created_at_ms,
            accepted_response(tx, session, &wait)?.as_ref(),
        )?;
    if *result != expected_result || call.is_some_and(|event| *event != expected_call) {
        return Err("control lease question closure mismatch".into());
    }
    if call.is_none() {
        let row = tx.query_opt(
            r#"SELECT payload::text FROM public.app_core_sessionevent
               WHERE "eventId"=$1 AND agent_run_id=$2 AND session_id=$3 AND payload->>'type'='tool_call'"#,
            &[&expected_call.event_id, &run, &session],
        ).map_err(|e|e.to_string())?.ok_or("control question has no recorded tool call")?;
        let mut wire =
            serde_json::from_str(row.get(0)).map_err(|_| "invalid stored question event")?;
        super::session_payload::decode(&mut wire)?;
        let stored = centaeris_core::session::parse_wire_record(&wire)
            .map_err(|_| "invalid recorded question tool call")?;
        if stored.event != expected_call {
            return Err("control question recorded tool call mismatch".into());
        }
    }
    Ok(())
}

impl PostgresRuntimeStore {
    pub(crate) fn respond_to_question(
        &self,
        session_id: &str,
        job_id: &str,
        response: &QuestionResponse,
        now: i64,
    ) -> Result<&'static str, String> {
        response.validate()?;
        self.with_client(|client| {
            let mut tx = client.transaction().map_err(|error| error.to_string())?;
            // Serialize the operation before looking up its durable receipt, including replays
            // after the original wait was consumed or the original Job became terminal.
            tx.query_one("SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                &[&format!("question:{}:{}", response.agent_run_id, response.operation_id)])
                .map_err(|error| error.to_string())?;
            let rows = tx.query(
                "SELECT event_id,session_id,payload_json FROM runtime_events WHERE event_type=$1 AND (event_id=$2 OR session_id=$3)",
                &[&RESPONSE_SCHEMA,&response.event_id(),&session_id],
            ).map_err(|error| error.to_string())?;
            for row in rows {
                // Runtime text events may contain JSON escapes such as U+0000, which
                // PostgreSQL JSONB rejects. Decode response text with the Core codec.
                let existing: QuestionResponse = serde_json::from_str(&row.get::<_,String>(2)).map_err(|error| error.to_string())?;
                if row.get::<_,String>(0) != response.event_id()
                    && (existing.agent_run_id != response.agent_run_id || existing.operation_id != response.operation_id) {
                    continue;
                }
                if row.get::<_,String>(1) != session_id || existing != *response {
                    return Err("question_response_idempotency_conflict".into());
                }
                tx.commit().map_err(|error| error.to_string())?;
                return Ok("existing");
            }
            super::turn_supplement::validate_active_job(&mut tx,&response.agent_run_id,job_id,
                session_id,&response.authorization_digest,None,true).map_err(|error| error.to_string())?;
            let (_,wait) = load_wait(&mut tx,session_id,&response.agent_run_id,WaitRead::Lock)?.ok_or("question_wait_not_found")?;
            response.validate_binding(&wait)?;
            append_runtime_event_idempotent(&mut tx,&RuntimeEvent {
                event_id:response.event_id(),session_id:session_id.into(),task_id:Some(wait.turn_id),
                event_type:RESPONSE_SCHEMA.into(),at_ms:now,visibility:EventVisibility::Internal,
                payload_json:serde_json::to_string(response).map_err(|error| error.to_string())?,
            })?;
            // Reuse the durable wake receipt so an answer racing a running step's yield
            // remains runnable; a bare run_at_ms update would lose that wake.
            super::reliability::wake_runtime_job_in_transaction(&mut tx,&WakeRuntimeJobRequest {
                job_id:job_id.into(),source_job_id:response.event_id(),woken_at_ms:now,
                transition_reason:"question_response".into(),
            })?;
            tx.query_one("SELECT public.workspace_presentation_bump_v1($1)", &[&format!("session:{session_id}:state")])
                .map_err(|error| format!("notify question response presentation failed: {error}"))?;
            tx.commit().map_err(|error| error.to_string())?;
            Ok("accepted")
        })
    }
}
