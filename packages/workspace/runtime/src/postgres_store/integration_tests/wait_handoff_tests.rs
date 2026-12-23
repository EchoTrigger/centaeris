use super::*;
use crate::wait_recovery::WaitHandoff;
mod question_history_tests;
mod question_owner_tests;
use centaeris_core::execution::{ExecutionWorkspaceGeneration, ExecutionWorkspaceGenerationV1};
use centaeris_core::runtime::contracts::{
    CheckpointKindV1, ProviderTokenUsageV1, RecoveryWorkspaceSnapshotV1, RuntimeAgentRunIdentityV1,
    RuntimeAwaitJobCheckpointV1, RuntimeJobWaitV1, RuntimeRecoveryCheckpointV1,
    RUNTIME_RECOVERY_CHECKPOINT_SCHEMA_V1,
};
use centaeris_core::session::state::SessionStateSnapshot;
use centaeris_core::session::AgentRunSessionState;

struct Fixture {
    store: PostgresRuntimeStore,
    state: AgentRunSessionState,
    fence: RuntimeJobLeaseFence,
    checkpoint: CheckpointRecord,
    handoff: WaitHandoff,
}

const RUN: &str = "agent_run_wait_handoff";
const SESSION: &str = "session_wait_handoff";
const TURN: &str = "turn_pg_fenced_terminal";

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_wait_handoff_prepared_completion_reopens_reply_and_marker_together() {
    use centaeris_core::session::manager::SessionManager;
    use centaeris_core::session::state::CompletedTurnProjectionV1;

    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let mut f = fixture();
    let now = crate::now_ms().unwrap();
    let text = "Reply that survived a lost receipt.\n";
    let assistant = f
        .state
        .assistant(TURN, text, Vec::new(), "done", now)
        .unwrap()
        .unwrap();
    let mut snapshot = crate::load_recovery_session_state(&f.store, SESSION, 8)
        .unwrap()
        .snapshot;
    let projection = CompletedTurnProjectionV1::new(
        &RuntimeAgentRunIdentityV1 {
            agent_run_id: RUN.into(),
            execution_id: "execution_wait_handoff".into(),
            authorization_digest: format!("sha256:{}", "a".repeat(64)),
        },
        "finalized".into(),
        TURN.into(),
        Vec::new(),
    )
    .unwrap();
    snapshot.completed_turn = Some(projection.clone());
    let log = f.store.session_log(
        "workspace_wait_handoff".into(),
        SESSION.into(),
        "wait once".into(),
    );
    let stale_fence = RuntimeJobLeaseFence {
        lease_owner: "stale completion owner".into(),
        ..f.fence.clone()
    };
    let load_reply = |store: &PostgresRuntimeStore| {
        store.with_client(|client| {
            let rows = client.query(
                "SELECT payload #>> '{payload,modelMarkdown}' FROM app_core_sessionevent WHERE session_id=$1 AND agent_run_id=$2 AND payload->>'type'='assistant_message'",
                &[&SESSION, &RUN],
            ).map_err(|error| error.to_string())?;
            Ok(rows.iter().map(|row| row.get::<_, String>(0)).collect::<Vec<_>>())
        }).unwrap()
    };
    assert!(log
        .append_prepared_completion_with_source_snapshot(
            RUN,
            std::slice::from_ref(&assistant),
            &stale_fence,
            snapshot.clone()
        )
        .is_err());
    assert!(load_reply(&f.store).is_empty());
    assert!(SessionManager::new(f.store.clone())
        .load_session(SESSION)
        .unwrap()
        .is_none_or(|state| state.completed_turn.is_none()));
    log.append_prepared_completion_with_source_snapshot(RUN, &[assistant], &f.fence, snapshot)
        .unwrap();
    let reopened = PostgresRuntimeStore::new(&test_url()).unwrap();
    assert_eq!(load_reply(&reopened), vec![text]);
    assert_eq!(
        SessionManager::new(reopened)
            .load_session(SESSION)
            .unwrap()
            .unwrap()
            .completed_turn,
        Some(projection)
    );
}

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_source_checkpoint_reuses_bounded_state_and_rejects_changed_sources_or_gaps() {
    use centaeris_core::session::manager::SessionManager;
    use centaeris_core::session::state::{ChatMessage, MessageRole, ModelMessageSemanticsV1};
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    for mode in [
        "unchanged",
        "source_mutation",
        "observation_mutation",
        "external_append",
    ] {
        let mut f = fixture();
        f.store
            .with_client(|db| {
                db.batch_execute(super::super::runtime::session_source::CANONICAL_TRIGGER_DDL)
                    .map_err(|error| error.to_string())
            })
            .unwrap();
        let log = f.store.session_log(
            "workspace_wait_handoff".into(),
            SESSION.into(),
            "wait once".into(),
        );
        let revision = f.store.session_source_revision(SESSION).unwrap();
        let (recovery, observations) =
            crate::load_recovery_session_state_with_observations(&f.store, SESSION, 8).unwrap();
        let mut snapshot = recovery.snapshot;
        log.bind_verified_session_source(
            super::super::SessionSourceWitness {
                sequence: 8,
                mutation_revision: revision,
            },
            Some(observations),
        )
        .unwrap();
        let progress = f
            .state
            .event_for_turn(
                TURN,
                SessionRecordType::PhaseEvent,
                serde_json::json!({"stage":"model_process_summary","message":"verified progress"}),
                crate::now_ms().unwrap(),
            )
            .unwrap();
        log.append_session_records_with_runtime_job_lease_blocking(RUN, &[progress], &f.fence)
            .unwrap();
        if mode == "unchanged" {
            let mut event = f.store.with_client(|db| {
                let row = db.query_one("SELECT payload::text FROM public.app_core_sessionevent WHERE session_id=$1 AND sequence=4",&[&SESSION]).map_err(|error| error.to_string())?;
                let wire = serde_json::from_str(&row.get::<_,String>(0)).map_err(|error| error.to_string())?;
                let mut hydrator = super::super::SessionWireHydrator::default();
                crate::recovery_read::validate_for_replay(wire,|wire|hydrator.hydrate_record(db,wire))
            }).unwrap();
            event.event_id.push_str(":warm");
            event.payload["requestId"] = "warm-source-request".into();
            let event = f.state.record(event).unwrap();
            log.append_session_records_with_runtime_job_lease_blocking(RUN, &[event], &f.fence)
                .unwrap();
            assert_eq!(
                log.cold_append_observation().latest_model_ancestor_loads,
                0,
                "unchanged verified source carries the observation epoch without reloading earlier events"
            );
            snapshot = SessionStateSnapshot::new(SESSION.into(), crate::now_ms().unwrap());
        } else if mode == "source_mutation" {
            f.store.with_client(|db| db.execute("UPDATE public.app_core_sessionevent SET payload=jsonb_set(payload,'{payload,text}',to_jsonb('changed'::text)) WHERE session_id=$1 AND sequence=2",&[&SESSION])
                .map(|_| ()).map_err(|error| error.to_string())).unwrap();
        } else if mode == "observation_mutation" {
            f.store.with_client(|db| db.execute("UPDATE public.app_core_sessionevent SET payload=jsonb_set(payload,'{payload,observations,observationDigest}',to_jsonb('damaged'::text)) WHERE session_id=$1 AND sequence=4",&[&SESSION])
                .map(|count| assert!(count>0)).map_err(|error| error.to_string())).unwrap();
        } else if mode == "external_append" {
            let event = f.state.event_for_turn("other-source-turn",SessionRecordType::PhaseEvent,serde_json::json!({"stage":"model_process_summary","message":"external progress"}),crate::now_ms().unwrap()).unwrap();
            f.store
                .session_log(
                    "workspace_wait_handoff".into(),
                    SESSION.into(),
                    "wait once".into(),
                )
                .append_session_records_with_runtime_job_lease_blocking(RUN, &[event], &f.fence)
                .unwrap();
        }
        let now = crate::now_ms().unwrap();
        let assistant = f
            .state
            .assistant(TURN, "Finished", Vec::new(), "done", now)
            .unwrap()
            .unwrap();
        let message = ChatMessage {
            message_id: format!("message:{TURN}:assistant"),
            role: MessageRole::Assistant,
            content: "Finished".into(),
            created_at_ms: now,
            metadata: Default::default(),
        };
        snapshot
            .model_semantics
            .insert(message.message_id.clone(), ModelMessageSemanticsV1::Plain);
        snapshot.messages.push(message.clone());
        snapshot.context_window.push(message);
        snapshot.updated_at_ms = now;
        let snapshot = SessionManager::new(f.store.clone())
            .save_session_owned(snapshot)
            .unwrap();
        let ended = f
            .state
            .end_execution(
                TURN,
                "execution_wait_handoff",
                "completed",
                "agent_run_completed",
                false,
                None,
                Vec::new(),
                now,
            )
            .unwrap();
        let completed = f
            .state
            .record(
                centaeris_core::session::completed_agent_run_record(
                    SESSION,
                    TURN,
                    RUN,
                    "finalized",
                    now,
                )
                .unwrap(),
            )
            .unwrap();
        let terminal = log.append_terminal_with_source_snapshot(
            RUN,
            &[assistant, ended, completed],
            &f.fence,
            snapshot,
        );
        if mode == "external_append" {
            assert!(terminal
                .expect_err("a foreign append invalidates the existing Run ledger")
                .contains("sequence gap"));
            assert!(f
                .store
                .load_session_source_checkpoint(SESSION, 10)
                .unwrap()
                .is_none());
            continue;
        }
        let receipt = terminal.unwrap();
        let head = receipt.last_sequence().unwrap();
        let checkpoint = f
            .store
            .load_session_source_checkpoint(SESSION, head)
            .unwrap();
        if mode == "unchanged" {
            let (warm, witness) = checkpoint.expect("verified contiguous append seeds warm state");
            assert_eq!(witness.sequence, head);
            let cold = crate::load_recovery_session_state(&f.store, SESSION, head as i32)
                .unwrap()
                .snapshot;
            assert_eq!(
                serde_json::to_value(&warm.context_window).unwrap(),
                serde_json::to_value(&cold.context_window).unwrap()
            );
            assert_eq!(warm.model_semantics, cold.model_semantics);
            f.store.with_client(|db| db.execute("UPDATE public.app_core_sessionevent SET payload=jsonb_set(payload,'{payload,text}',to_jsonb('late mutation'::text)) WHERE session_id=$1 AND sequence=2",&[&SESSION])
                .map(|_| ()).map_err(|error| error.to_string())).unwrap();
            assert!(f
                .store
                .load_session_source_checkpoint(SESSION, head)
                .unwrap()
                .is_none());
        } else {
            assert!(
                checkpoint.is_none(),
                "{mode} must not publish a source proof"
            );
            if mode == "observation_mutation" {
                assert!(
                    crate::load_recovery_session_state(&f.store, SESSION, head as i32)
                        .err()
                        .expect("cold replay must reject altered ordered observation bytes")
                        .contains("digest mismatch")
                );
            }
        }
    }
}

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_legacy_wait_handoff_upgrade_restores_full_history_and_sole_source_order() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    for missing_current in [false, true] {
        let mut f = fixture();
        let source = super::session_history_tests::compacted_snapshot(SESSION);
        f.store
            .save_agent_runtime_snapshot(SESSION, &serde_json::to_string(&source).unwrap(), 1)
            .unwrap();
        let mut legacy = serde_json::to_value(&source).unwrap();
        legacy.as_object_mut().unwrap().remove("history");
        f.handoff.snapshot_json = legacy.to_string();
        let original_attachment = f.handoff.snapshot_json.clone();
        let mut payload: RuntimeRecoveryCheckpointV1 =
            serde_json::from_str(&f.checkpoint.payload_json).unwrap();
        payload.checkpoint_id = f.handoff.checkpoint_id().unwrap();
        f.checkpoint.checkpoint_id = payload.checkpoint_id.clone();
        f.checkpoint.payload_json = serde_json::to_string(&payload).unwrap();
        append(&mut f).unwrap();
        let original_payload = f.checkpoint.payload_json.clone();
        f.store
            .with_client(|db| {
                super::super::schema::restore_session_history_fixture(db);
                if missing_current {
                    db.execute(
                        "DELETE FROM runtime.session_runtime_snapshots WHERE session_id=$1",
                        &[&SESSION],
                    )
                    .map_err(|error| error.to_string())?;
                }
                Ok(())
            })
            .unwrap();
        let upgraded = PostgresRuntimeStore::new(&test_url()).unwrap();
        let sealed = upgraded
            .load_wait_handoff(&payload.checkpoint_id)
            .unwrap()
            .unwrap();
        assert_eq!(sealed.snapshot_json, original_attachment);
        let recovery = upgraded
            .load_recovery_checkpoint_by_id(&payload.checkpoint_id)
            .unwrap()
            .unwrap();
        assert_eq!(recovery.payload_json, original_payload);
        let source = sealed.validate(&payload).unwrap();
        assert_eq!(
            source.messages.len(),
            302,
            "legacy attachment must carry all original bodies into restore"
        );
        if let Some(raw) = upgraded.load_agent_runtime_snapshot(SESSION).unwrap() {
            let current = serde_json::from_str(&raw).unwrap();
            sealed
                .validate_replay(&upgraded, &sealed.wait_checkpoint, &current)
                .unwrap();
        }
        centaeris_core::runtime::restore_wait_recovery_snapshot(&upgraded, &source).unwrap();
        let bounded: SessionStateSnapshot = serde_json::from_str(
            &upgraded
                .load_agent_runtime_snapshot(SESSION)
                .unwrap()
                .unwrap(),
        )
        .unwrap();
        assert_eq!(bounded.messages.len(), 2);
        let recent = upgraded
            .load_session_history_page(
                SESSION,
                None,
                2,
                centaeris_core::session::history::SessionHistorySelectionV1::OriginalUserRequests,
            )
            .unwrap();
        assert_eq!(
            recent
                .iter()
                .map(|record| record.entry.message.message_id.as_str())
                .collect::<Vec<_>>(),
            ["tail", "cold-0299"]
        );
        let rows = upgraded.with_client(|db| db.query_one("SELECT count(*) FROM runtime.session_message_history_entries WHERE session_id=$1", &[&SESSION])
            .map(|row| row.get::<_, i64>(0)).map_err(|error| error.to_string())).unwrap();
        assert_eq!(rows, 302);
    }
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_question_wait_handoff_preserves_bound_snapshot_and_rejects_schema_relabeling() {
    let _guard = TEST_LOCK.lock().unwrap();
    let mut fixture = question_fixture();
    let recovery: RuntimeRecoveryCheckpointV1 =
        serde_json::from_str(&fixture.checkpoint.payload_json).unwrap();
    let snapshot: SessionStateSnapshot =
        serde_json::from_str(&fixture.handoff.snapshot_json).unwrap();
    let handoff = &fixture.handoff;
    handoff.validate(&recovery).unwrap();
    handoff
        .validate_replay(&fixture.store, &handoff.wait_checkpoint, &snapshot)
        .unwrap();
    let mut wrong = handoff.clone();
    wrong.schema = "workspace.runtime_job_wait_handoff.v1".into();
    assert!(wrong.validate(&recovery).is_err());
    let mut wrong = handoff.clone();
    wrong.wait_checkpoint.payload_json = serde_json::to_string(
        &RuntimeAwaitJobCheckpointV1::new(
            &RuntimeAgentRunIdentityV1 {
                agent_run_id: recovery.agent_run_id.clone(),
                execution_id: recovery.execution_id.clone(),
                authorization_digest: recovery.authorization_digest.clone(),
            },
            TURN,
            vec![RuntimeJobWaitV1 {
                tool_call_id: "other".into(),
                source_tool_name: "read".into(),
                tool_definition_digest: recovery.authorization_digest.clone(),
                job_id: "job".into(),
                job_kind: "provider.poll".into(),
            }],
        )
        .unwrap(),
    )
    .unwrap();
    assert!(wrong.validate(&recovery).is_err());

    append(&mut fixture).expect("commit question without a source job");
    let reopened = PostgresRuntimeStore::new(&test_url()).unwrap();
    assert_eq!(
        reopened.load_wait_handoff(&recovery.checkpoint_id).unwrap(),
        Some(fixture.handoff.clone())
    );
    append(&mut fixture).expect("replay question handoff");
    assert_eq!(
        count(&fixture, "SELECT COUNT(*) FROM app_core_sessionevent"),
        9
    );
    assert_eq!(
        count(&fixture, "SELECT COUNT(*) FROM runtime.runtime_job_waiters"),
        0
    );
}

fn fail_question_run(f: &mut Fixture) -> Result<(), String> {
    let now = crate::now_ms()?;
    let records = [
        f.state.end_execution(
            TURN,
            "execution_wait_handoff",
            "failed",
            "runtime_internal_error",
            false,
            None,
            vec![],
            now,
        )?,
        f.state
            .fail(TURN, "runtime_internal_error", "Request failed", now)?,
    ];
    f.store
        .session_log(
            "workspace_wait_handoff".into(),
            SESSION.into(),
            "wait once".into(),
        )
        .append_session_records_with_runtime_job_lease_blocking(RUN, &records, &f.fence)?;
    Ok(())
}

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_question_failure_consumes_wait_atomically_and_replays() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let mut f = question_fixture();
    let mut db = Client::connect(&test_url(), NoTls).unwrap();
    super::question_wait_notifications::install_presentation_spy(&mut db);
    db.batch_execute("UPDATE runtime.presentation_wait_control SET reject=true")
        .unwrap();
    let before = f.state.clone();
    assert!(fail_question_run(&mut f).is_err());
    assert_eq!(count(&f, "SELECT count(*) FROM app_core_sessionevent"), 8);
    assert_eq!(
        count(
            &f,
            "SELECT count(*) FROM runtime.checkpoints WHERE kind='wait'"
        ),
        1
    );
    db.batch_execute("UPDATE runtime.presentation_wait_control SET reject=false")
        .unwrap();
    f.state = before;
    fail_question_run(&mut f).unwrap();
    assert!(f.store.load_latest_checkpoint(SESSION).unwrap().is_none());
    f.store
        .repair_terminal_runtime_job_waits(SESSION, RUN)
        .unwrap();
    assert_eq!(count(&f,"SELECT count(*) FROM runtime.runtime_events WHERE event_type='runtime_wait_changed.v1' AND payload_json::jsonb->>'status'='abandoned'"),1);
    assert_eq!(
        count(&f, "SELECT count(*) FROM runtime.presentation_wait_calls"),
        1
    );
    assert_eq!(count(&f, "SELECT count(*) FROM app_core_sessionevent"), 10);
    let mut later: RuntimeRecoveryCheckpointV1 =
        serde_json::from_str(&f.checkpoint.payload_json).unwrap();
    later.agent_run_id = "agent_run_later".into();
    let live = question_checkpoint(&later);
    f.store.save_checkpoint(live.clone()).unwrap();
    f.store
        .repair_terminal_runtime_job_waits(SESSION, RUN)
        .unwrap();
    assert_eq!(f.store.load_latest_checkpoint(SESSION).unwrap(), Some(live));
}

fn admit_after_question(f: &Fixture, head: u64) -> Result<(), String> {
    const NEXT: &str = "agent_run_next";
    let now = crate::now_ms()?;
    let mut state = AgentRunSessionState::new(SESSION, NEXT)?;
    let events = state.start("turn_new", "new message", vec![], now)?;
    let plan = centaeris_core::runtime::contracts::NewUserTurnClosurePlanV1 {
        session_id: SESSION.into(),
        expected_session_sequence: head,
        trigger_agent_run_id: NEXT.into(),
        trigger_turn_id: "turn_new".into(),
        evidence_preconditions: vec![],
        closures: vec![],
    };
    let fence = RuntimeJobLeaseFence {
        job_id: format!("agent_run.lifecycle:{NEXT}"),
        job_kind: "agent_run.lifecycle".into(),
        lease_owner: "next-owner".into(),
    };
    let mut next_job = job(&fence.job_id, "next-admission");
    next_job.job_kind = fence.job_kind.clone();
    next_job.session_id = Some(SESSION.into());
    f.store
        .schedule_runtime_job(ScheduleRuntimeJobRequest { job: next_job })
        .unwrap();
    f.store.with_client(|db| db.execute("UPDATE runtime.runtime_jobs SET status='running',lease_owner=$1,lease_expires_at_ms=$2 WHERE job_id=$3",&[&fence.lease_owner,&(now+60000),&fence.job_id]).map_err(|e|e.to_string())).unwrap();
    f.store
        .session_log(
            "workspace_wait_handoff".into(),
            SESSION.into(),
            "new message".into(),
        )
        .append_new_user_turn_admission_blocking(NEXT, &events, &[], &plan, &fence)?;
    Ok(())
}

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_question_admission_only_recovers_verified_terminal_owner() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    for scenario in ["live", "wrong_digest", "failed"] {
        let mut f = question_fixture();
        let mut db = Client::connect(&test_url(), NoTls).unwrap();
        if scenario != "live" {
            // Restore the precise old state: a committed failed run with an outstanding wait.
            db.execute("DELETE FROM runtime.checkpoints WHERE kind='wait'", &[])
                .unwrap();
            fail_question_run(&mut f).unwrap();
            f.store
                .save_checkpoint(f.handoff.wait_checkpoint.clone())
                .unwrap();
        }
        if scenario == "wrong_digest" {
            db.execute("UPDATE app_core_sessionevent SET payload=jsonb_set(payload,'{payload,authorizationDigest}',to_jsonb($1::text)) WHERE payload->>'type'='agent_run_execution_started'", &[&format!("sha256:{}","b".repeat(64))]).unwrap();
        }
        let head = if scenario == "live" { 8 } else { 10 };
        let outcome = admit_after_question(&f, head);
        if scenario == "failed" {
            outcome.unwrap();
            assert!(PostgresRuntimeStore::new(&test_url())
                .unwrap()
                .load_latest_checkpoint(SESSION)
                .unwrap()
                .is_none());
            assert_eq!(count(&f,"SELECT count(*) FROM app_core_sessionevent WHERE payload->>'type'='user_message'"),2);
            assert_eq!(count(&f,"SELECT count(*) FROM app_core_sessionevent WHERE payload->'payload'->>'toolName'='request_user_input'"),0);
        } else {
            assert!(outcome.is_err(), "{scenario}");
            assert_eq!(
                count(&f, "SELECT count(*) FROM app_core_sessionevent"),
                head as i64
            );
            assert_eq!(
                f.store.load_latest_checkpoint(SESSION).unwrap(),
                Some(f.handoff.wait_checkpoint.clone())
            );
        }
    }
}

fn question_checkpoint(recovery: &RuntimeRecoveryCheckpointV1) -> CheckpointRecord {
    let result = centaeris_core::model::GenerateResult {
        content: "Question".into(),
        tool_calls: vec![centaeris_core::model::ToolCallEnvelope {
            id: "question-handoff-call".into(),
            name: "request_user_input".into(),
            args_json: serde_json::json!({"question":"Which?\u{0000}","options":["One","Two"]})
                .to_string(),
        }],
        reasoning_content: None,
        continuation_reasoning_content: None,
        input_tokens: None,
        total_tokens: None,
        prompt_cache_hit_tokens: None,
        prompt_cache_miss_tokens: None,
    };
    let question = centaeris_core::runtime::question::QuestionCheckpoint::new(
        &RuntimeAgentRunIdentityV1 {
            agent_run_id: recovery.agent_run_id.clone(),
            execution_id: recovery.execution_id.clone(),
            authorization_digest: recovery.authorization_digest.clone(),
        },
        TURN,
        &result,
    )
    .unwrap();
    CheckpointRecord {
        checkpoint_id: format!("checkpoint:{}", question.continuation_id),
        kind: CheckpointKindV1::Wait,
        session_id: SESSION.into(),
        turn_id: TURN.into(),
        status: "paused_question".into(),
        done_reason: Some("question".into()),
        updated_at_ms: recovery.created_at_ms,
        payload_json: serde_json::to_string(&question).unwrap(),
    }
}

enum WaitScenario {
    Job,
    Compaction,
    Question,
}

fn question_fixture() -> Fixture {
    fixture_for(WaitScenario::Question)
}

fn fixture() -> Fixture {
    fixture_for(WaitScenario::Job)
}

fn fixture_for(scenario: WaitScenario) -> Fixture {
    let compaction = matches!(scenario, WaitScenario::Compaction);
    let url = test_url();
    reset_store(&url);
    let store = PostgresRuntimeStore::new(&url).unwrap();
    store.with_client(|db| db.batch_execute(r#"
        DROP TABLE IF EXISTS public.app_core_sessionevent CASCADE;
        DROP TABLE IF EXISTS public.app_core_session CASCADE;
        CREATE TABLE public.app_core_session(id text PRIMARY KEY,workspace_id text NOT NULL);
        CREATE TABLE public.app_core_sessionevent("eventId" text PRIMARY KEY,workspace_id text NOT NULL,session_id text NOT NULL,agent_run_id text NOT NULL,sequence integer NOT NULL,agent_run_sequence integer,session_level boolean NOT NULL DEFAULT false,projects_to_agent_run_stream boolean NOT NULL,payload jsonb NOT NULL,"createdAtMs" bigint NOT NULL,"insertedAt" timestamptz NOT NULL DEFAULT clock_timestamp(),UNIQUE(session_id,sequence),UNIQUE(agent_run_id,agent_run_sequence));
        INSERT INTO public.app_core_session VALUES('session_wait_handoff','workspace_wait_handoff');
        "#).map_err(|e|e.to_string())).unwrap();
    let now = crate::now_ms().unwrap();
    let mut lifecycle = job(&format!("agent_run.lifecycle:{RUN}"), "wait-handoff-lease");
    lifecycle.job_kind = "agent_run.lifecycle".into();
    lifecycle.session_id = Some(SESSION.into());
    lifecycle.run_at_ms = now;
    store
        .schedule_runtime_job(ScheduleRuntimeJobRequest {
            job: lifecycle.clone(),
        })
        .unwrap();
    let owner = store
        .claim_due_runtime_jobs(ClaimDueRuntimeJobsRequest {
            now_ms: now,
            worker_id: "wait-handoff-worker".into(),
            job_id: Some(lifecycle.job_id.clone()),
            job_kind: None,
            session_id: None,
            limit: 1,
            lease_ms: 600000,
        })
        .unwrap()
        .remove(0)
        .lease_owner
        .unwrap();
    store
        .start_runtime_job(StartRuntimeJobRequest {
            job_id: lifecycle.job_id.clone(),
            lease_owner: owner.clone(),
            started_at_ms: now,
        })
        .unwrap();
    let fence = RuntimeJobLeaseFence {
        job_id: lifecycle.job_id,
        job_kind: "agent_run.lifecycle".into(),
        lease_owner: owner,
    };
    let digest = format!("sha256:{}", "a".repeat(64));
    let composition = centaeris_core::extension::composition::resolve_agent_composition(
        centaeris_core::extension::composition::AgentCompositionInputsV1 {
            prompt_digest: digest.clone(),
            model_binding: centaeris_core::extension::composition::ResolvedModelBindingV1 {
                provider_id: "test-provider".into(),
                model_name: "test-model".into(),
                wire_protocol: "test-wire".into(),
                config_digest: digest.clone(),
            },
            skill_catalog_digest: digest.clone(),
            plugin_activation_digest: digest.clone(),
            hook_composition_digest: digest.clone(),
            execution_profile_digest: digest.clone(),
            policy_version: "test-v1".into(),
        },
        std::iter::empty(),
    )
    .unwrap();
    let mut state = AgentRunSessionState::new(SESSION, RUN).unwrap();
    let mut records = state.start(TURN, "wait once", vec![], now).unwrap();
    records.push(
        state
            .start_execution(TURN, "execution_wait_handoff", &digest, None, now)
            .unwrap(),
    );
    records.push(state.record(session_record(RUN,SESSION,4,SessionRecordType::ModelRequestStarted,serde_json::json!({
        "requestId":"request_wait_handoff","purpose":if compaction { "compaction" } else { "main" },"loopIndex":0,"toolChoice":{"type":"none"},"maxOutputTokens":1024,"promptCacheKey":null,"promptCacheRetention":null,"preparedPromptSchema":"prepared_prompt.v1","contextTokenEstimate":0,"contextTokenBreakdown":{"systemPromptTokens":0,"systemToolTokens":0,"mcpToolTokens":0,"skillsTokens":0,"messageTokens":0,"mcpTools":[]},"agentComposition":composition,"observations":if compaction { serde_json::json!([{"kind":"compaction_prompt","message":{"messageId":"wait-compaction-prompt","role":"user","content":"Summarize earlier context."}}]) } else { serde_json::json!([]) }}),now).event).unwrap());
    let mut payload = RuntimeRecoveryCheckpointV1 {
        schema: RUNTIME_RECOVERY_CHECKPOINT_SCHEMA_V1.into(),
        checkpoint_id: "checkpoint:before_wait_handoff".into(),
        session_id: SESSION.into(),
        agent_run_id: RUN.into(),
        execution_id: "execution_wait_handoff".into(),
        authorization_digest: digest.clone(),
        session_sequence: 5,
        model_request_id: "request_wait_handoff".into(),
        workspace_snapshot: RecoveryWorkspaceSnapshotV1 {
            object_ref: None,
            snapshot_sha256: String::new(),
            snapshot_size_bytes: 0,
            expanded_size_bytes: 0,
            file_count: 0,
        },
        workspace_generation: ExecutionWorkspaceGeneration::Known {
            token: ExecutionWorkspaceGenerationV1 {
                instance_epoch: "fixture-host".into(),
                generation: 1,
            },
        },
        created_at_ms: now,
    };
    let initial = CheckpointRecord {
        checkpoint_id: payload.checkpoint_id.clone(),
        kind: CheckpointKindV1::Recovery,
        session_id: SESSION.into(),
        turn_id: TURN.into(),
        status: "committed".into(),
        done_reason: None,
        updated_at_ms: now,
        payload_json: serde_json::to_string(&payload).unwrap(),
    };
    store.save_checkpoint(initial.clone()).unwrap();
    records.push(state.checkpoint_ref(&initial).unwrap());
    records.push(
        state
            .provider_usage_record(TURN, &ProviderTokenUsageV1::default(), now)
            .unwrap()
            .unwrap(),
    );
    let call = centaeris_core::model::ToolCallEnvelope {
        id: "wait-call".into(),
        name: "durable_fixture_work".into(),
        args_json: "{}".into(),
    };
    records.push(
        state
            .record_tool_call(TURN, &call, "test.poll", &digest, "durable fixture", now)
            .unwrap()
            .unwrap(),
    );
    records.extend(
        state
            .record_tool_result(
                TURN,
                &call,
                &centaeris_core::tool::layer::ToolExecutionResult {
                    tool_call_id: call.id.clone(),
                    tool_name: call.name.clone(),
                    status: "ok".into(),
                    content: "background accepted".into(),
                    details: serde_json::json!({}),
                    facts: vec![],
                    error: None,
                    started_at_ms: now,
                    completed_at_ms: now,
                    latency_ms: 0,
                    parallel_group: None,
                    transition_reason: None,
                },
                now,
            )
            .unwrap(),
    );
    let receipt = store
        .session_log(
            "workspace_wait_handoff".into(),
            SESSION.into(),
            "wait once".into(),
        )
        .append_session_records_with_runtime_job_lease_blocking(RUN, &records, &fence)
        .unwrap();
    state.set_committed_session_sequence(receipt.records.last().unwrap().sequence);
    assert_eq!(state.committed_session_sequence(), 8);
    assert!(!state.tool_ledger_is_checkpointed());
    let wait = if matches!(scenario, WaitScenario::Question) {
        question_checkpoint(&payload)
    } else {
        let mut source = job("source_wait_handoff", "source_wait_handoff");
        source.job_kind = "provider.poll".into();
        source.session_id = Some(SESSION.into());
        store
            .schedule_runtime_job(ScheduleRuntimeJobRequest { job: source })
            .unwrap();
        let wait_payload = RuntimeAwaitJobCheckpointV1::new(
            &RuntimeAgentRunIdentityV1 {
                agent_run_id: RUN.into(),
                execution_id: payload.execution_id.clone(),
                authorization_digest: digest.clone(),
            },
            TURN,
            vec![RuntimeJobWaitV1 {
                tool_call_id: call.id,
                source_tool_name: call.name,
                tool_definition_digest: digest,
                job_id: "source_wait_handoff".into(),
                job_kind: "provider.poll".into(),
            }],
        )
        .unwrap();
        CheckpointRecord {
            checkpoint_id: format!("checkpoint:{}", wait_payload.continuation_id),
            kind: CheckpointKindV1::Wait,
            session_id: SESSION.into(),
            turn_id: TURN.into(),
            status: "waiting".into(),
            done_reason: Some("runtime_job".into()),
            updated_at_ms: now,
            payload_json: serde_json::to_string(&wait_payload).unwrap(),
        }
    };
    store.save_checkpoint(wait.clone()).unwrap();
    let mut snapshot = SessionStateSnapshot::new(SESSION.into(), now);
    snapshot.metadata.insert(
        "opaque-core-state".into(),
        "durable pending snapshot".into(),
    );
    store
        .save_agent_runtime_snapshot(SESSION, &serde_json::to_string(&snapshot).unwrap(), now)
        .unwrap();
    payload.session_sequence = 9;
    let handoff = WaitHandoff::new(&payload, wait, &snapshot).unwrap();
    payload.checkpoint_id = handoff.checkpoint_id().unwrap();
    let checkpoint = CheckpointRecord {
        checkpoint_id: payload.checkpoint_id.clone(),
        payload_json: serde_json::to_string(&payload).unwrap(),
        ..initial
    };
    Fixture {
        store,
        state,
        fence,
        checkpoint,
        handoff,
    }
}

fn append(f: &mut Fixture) -> Result<centaeris_core::session::SessionCommitReceipt, String> {
    let mut next = f.state.clone();
    let event = next.checkpoint_ref(&f.checkpoint).unwrap();
    f.store
        .session_log(
            "workspace_wait_handoff".into(),
            SESSION.into(),
            "wait once".into(),
        )
        .append_wait_handoff(RUN, &[event], &f.checkpoint, &f.fence, &f.handoff)
}

fn previous_input_usage_fixture() -> (Fixture, String) {
    let mut f = fixture();
    let mut source = super::session_history_tests::compacted_snapshot(SESSION);
    source
        .metadata
        .insert("opaque-core-state".into(), "retained".into());
    f.store
        .save_agent_runtime_snapshot(SESSION, &serde_json::to_string(&source).unwrap(), 73)
        .unwrap();
    let expected = f
        .store
        .load_agent_runtime_snapshot(SESSION)
        .unwrap()
        .unwrap();
    let mut previous: serde_json::Value = serde_json::from_str(&expected).unwrap();
    previous["history"]["promptUsageAnchor"] = serde_json::json!({
        "schema": "runtime.prompt_usage_anchor.v1",
        "bindingDigest": format!("sha256:{}", "a".repeat(64)),
        "messages": [{"digest": format!("sha256:{}", "b".repeat(64)), "estimatedTokens": 0}],
        "actualInputTokens": 987
    });
    f.handoff.snapshot_json = previous.to_string();
    f.handoff.migrate_prompt_usage_anchor().unwrap();
    let mut payload: RuntimeRecoveryCheckpointV1 =
        serde_json::from_str(&f.checkpoint.payload_json).unwrap();
    payload.checkpoint_id = f.handoff.checkpoint_id().unwrap();
    f.checkpoint.checkpoint_id = payload.checkpoint_id.clone();
    f.checkpoint.payload_json = serde_json::to_string(&payload).unwrap();
    append(&mut f).unwrap();
    f.handoff.normalized_snapshot_json = None;
    f.store.with_client(|db| {
        super::super::schema::restore_legacy_observation_fixture(db);
        let mut tx = db.transaction().map_err(|error| error.to_string())?;
        tx.execute("UPDATE runtime.session_runtime_snapshots SET snapshot_json=$1 WHERE session_id=$2", &[&f.handoff.snapshot_json, &SESSION]).map_err(|error| error.to_string())?;
        tx.execute("INSERT INTO runtime.session_source_checkpoints(session_id,source_sequence,mutation_revision,snapshot_json,observations_json) VALUES($1,9,COALESCE((SELECT revision FROM runtime.session_source_mutations WHERE session_id=$1),0),$2,'{}')", &[&SESSION, &f.handoff.snapshot_json]).map_err(|error| error.to_string())?;
        tx.execute("UPDATE runtime.checkpoints SET wait_handoff_json=$2 WHERE checkpoint_id=$1", &[&f.checkpoint.checkpoint_id,&serde_json::to_string(&f.handoff).unwrap()]).map_err(|error| error.to_string())?;
        tx.batch_execute("DROP TABLE runtime.subagent_job_bindings; DELETE FROM runtime.schema_migrations WHERE version>=25;").map_err(|error| error.to_string())?;
        tx.commit().map_err(|error| error.to_string())
    }).unwrap();
    (f, expected)
}

fn usage_migration_facts(f: &Fixture) -> Vec<String> {
    f.store.with_client(|db| {
        let mut facts = Vec::new();
        for query in [
            "SELECT row_to_json(s)::text FROM runtime.schema_migrations s ORDER BY version",
            "SELECT row_to_json(s)::text FROM runtime.session_runtime_snapshots s ORDER BY session_id",
            "SELECT row_to_json(s)::text FROM runtime.session_source_checkpoints s ORDER BY session_id",
            "SELECT row_to_json(s)::text FROM runtime.checkpoints s ORDER BY checkpoint_id",
            "SELECT row_to_json(s)::text FROM public.app_core_sessionevent s WHERE payload->>'type'<>'model_request_started' ORDER BY session_id,sequence",
            "SELECT row_to_json(s)::text FROM runtime.session_message_history_entries s ORDER BY session_id,record_id",
            "SELECT row_to_json(s)::text FROM runtime.session_message_history_heads s ORDER BY session_id,position",
        ] {
            facts.extend(db.query(query, &[]).map_err(|error| error.to_string())?.into_iter().map(|row| row.get::<_,String>(0)));
        }
        Ok(facts)
    }).unwrap()
}

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_input_usage_anchor_upgrade_preserves_sealed_receipts_and_all_snapshot_carriers() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let (f, expected) = previous_input_usage_fixture();
    let before = usage_migration_facts(&f);
    let upgraded = PostgresRuntimeStore::new(&test_url()).unwrap();
    let sealed = upgraded
        .load_wait_handoff(&f.checkpoint.checkpoint_id)
        .unwrap()
        .unwrap();
    assert_eq!(sealed.snapshot_json, f.handoff.snapshot_json);
    assert_eq!(sealed.checkpoint_id().unwrap(), f.checkpoint.checkpoint_id);
    let (write, legacy) = sealed.normalized_snapshot().unwrap();
    assert!(!legacy);
    let expected_value = serde_json::from_str::<serde_json::Value>(&expected).unwrap();
    assert_eq!(
        serde_json::from_str::<serde_json::Value>(write.snapshot_json()).unwrap(),
        expected_value
    );
    assert_eq!(
        upgraded
            .load_recovery_checkpoint_by_id(&f.checkpoint.checkpoint_id)
            .unwrap()
            .unwrap(),
        f.checkpoint
    );
    upgraded
        .with_client(|db| {
            for table in ["session_runtime_snapshots", "session_source_checkpoints"] {
                let raw: String = db
                    .query_one(
                        &format!("SELECT snapshot_json FROM runtime.{table} WHERE session_id=$1"),
                        &[&SESSION],
                    )
                    .map_err(|error| error.to_string())?
                    .get(0);
                assert_eq!(
                    serde_json::from_str::<serde_json::Value>(&raw).unwrap(),
                    expected_value
                );
            }
            Ok(())
        })
        .unwrap();
    let after = usage_migration_facts(&f);
    let preserved = |facts: &[String]| {
        facts
            .iter()
            .filter(|raw| {
                let value: serde_json::Value = serde_json::from_str(raw).unwrap();
                value.get("snapshot_json").is_none()
                    && value.get("wait_handoff_json").is_none()
                    && value
                        .get("version")
                        .and_then(serde_json::Value::as_i64)
                        .is_none_or(|version| version < 25)
            })
            .cloned()
            .collect::<Vec<_>>()
    };
    assert_eq!(
        preserved(&after),
        preserved(&before),
        "history, canonical events, and prior migration timestamps must remain exact"
    );
    upgraded.with_client(|db| {
        let row = db.query_one("SELECT updated_at_ms FROM runtime.session_runtime_snapshots WHERE session_id=$1", &[&SESSION]).map_err(|error| error.to_string())?;
        assert_eq!(row.get::<_,i64>(0), 73);
        let mut source_before: serde_json::Value = before.iter().map(|raw| serde_json::from_str::<serde_json::Value>(raw).unwrap()).find(|value| value.get("source_sequence").is_some()).unwrap();
        let source_after: String = db.query_one("SELECT row_to_json(s)::text FROM runtime.session_source_checkpoints s WHERE session_id=$1", &[&SESSION]).map_err(|error| error.to_string())?.get(0);
        let mut source_after: serde_json::Value = serde_json::from_str(&source_after).unwrap();
        source_after["snapshot_json"] = source_before["snapshot_json"].clone();
        assert!(source_before.as_object_mut().unwrap().remove("observations_json").is_some());
        assert_eq!(source_after, source_before);
        Ok(())
    }).unwrap();
    drop(upgraded);
    drop(PostgresRuntimeStore::new(&test_url()).unwrap());
    assert_eq!(
        usage_migration_facts(&f),
        after,
        "reopening a current store must be idempotent"
    );
}

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_input_usage_anchor_upgrade_rolls_back_on_damaged_anchor_or_receipt() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    for damage in ["anchor", "receipt"] {
        let (mut f, _) = previous_input_usage_fixture();
        if damage == "anchor" {
            let mut previous: serde_json::Value =
                serde_json::from_str(&f.handoff.snapshot_json).unwrap();
            previous["history"]["promptUsageAnchor"]["unexpected"] = true.into();
            f.handoff.snapshot_json = previous.to_string();
            f.store.with_client(|db| db.execute("UPDATE runtime.checkpoints SET wait_handoff_json=$2 WHERE checkpoint_id=$1", &[&f.checkpoint.checkpoint_id,&serde_json::to_string(&f.handoff).unwrap()]).map(|_| ()).map_err(|error| error.to_string())).unwrap();
        } else {
            f.store.with_client(|db| db.execute("UPDATE public.app_core_sessionevent SET payload=jsonb_set(payload,'{payload,payloadSha256}',to_jsonb('sha256:' || repeat('0',64))) WHERE session_id=$1 AND sequence=9", &[&SESSION]).map(|_| ()).map_err(|error| error.to_string())).unwrap();
        }
        let before = usage_migration_facts(&f);
        let error = PostgresRuntimeStore::new(&test_url()).unwrap_err();
        assert!(
            error.contains(if damage == "anchor" {
                "decode input usage anchor"
            } else {
                "reference binding mismatch"
            }),
            "{error}"
        );
        assert_eq!(
            usage_migration_facts(&f),
            before,
            "{damage} must roll back every carrier and migration receipt"
        );
        assert_eq!(observation_versions(&f), (1..=24).collect::<Vec<_>>());
    }
}

fn count(f: &Fixture, query: &str) -> i64 {
    f.store
        .with_client(|db| {
            db.query_one(query, &[])
                .map(|r| r.get(0))
                .map_err(|e| e.to_string())
        })
        .unwrap()
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_wait_handoff_crash_before_commit_preserves_uncovered_ledger() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let mut f = fixture();
    f.store.with_client(|db|db.batch_execute("CREATE FUNCTION public.reject_wait_handoff() RETURNS trigger LANGUAGE plpgsql AS $$ BEGIN IF NEW.payload->'payload'->>'checkpointId' LIKE 'waitcp:%' THEN RAISE EXCEPTION 'injected before checkpoint commit'; END IF; RETURN NEW; END $$; CREATE TRIGGER reject_wait_handoff BEFORE INSERT ON public.app_core_sessionevent FOR EACH ROW EXECUTE FUNCTION public.reject_wait_handoff();").map_err(|e|e.to_string())).unwrap();
    assert!(append(&mut f).is_err());
    assert!(f
        .store
        .load_recovery_checkpoint_by_id(&f.checkpoint.checkpoint_id)
        .unwrap()
        .is_none());
    assert!(f
        .store
        .load_wait_handoff(&f.checkpoint.checkpoint_id)
        .unwrap()
        .is_none());
    assert_eq!(count(&f, "SELECT COUNT(*) FROM app_core_sessionevent"), 8);
    assert_eq!(
        count(&f, "SELECT COUNT(*) FROM runtime.runtime_job_waiters"),
        1
    );
    f.store.with_client(|db|db.batch_execute("DROP TRIGGER reject_wait_handoff ON public.app_core_sessionevent; DROP FUNCTION public.reject_wait_handoff();").map_err(|e|e.to_string())).unwrap();
    append(&mut f).unwrap();
    assert_eq!(
        f.store
            .load_wait_handoff(&f.checkpoint.checkpoint_id)
            .unwrap(),
        Some(f.handoff.clone())
    );
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_wait_handoff_lost_ack_reopens_immutable_snapshot() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let mut f = fixture();
    drop(append(&mut f).unwrap()); // A successful commit whose response was lost.
    f.store
        .save_agent_runtime_snapshot(
            SESSION,
            &session_snapshot_fixture(SESSION, "unrelatedMutableState"),
            crate::now_ms().unwrap(),
        )
        .unwrap();
    let reopened = PostgresRuntimeStore::new(&test_url()).unwrap();
    let sealed = reopened
        .load_wait_handoff(&f.checkpoint.checkpoint_id)
        .unwrap()
        .expect("immutable wait state survived lost ack");
    assert_eq!(sealed, f.handoff);
    assert_eq!(append(&mut f).unwrap().records.len(), 1);
    assert_eq!(count(&f, "SELECT COUNT(*) FROM app_core_sessionevent"), 9);
    assert_eq!(
        count(&f, "SELECT COUNT(*) FROM runtime.runtime_job_waiters"),
        1
    );
    assert_eq!(
        count(
            &f,
            "SELECT COUNT(*) FROM app_core_sessionevent WHERE payload->>'type'='model_request_started'"
        ),
        1
    );
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_wait_handoff_expired_or_reclaimed_lease_publishes_nothing() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let mut f = fixture();
    f.store
        .with_client(|db| {
            db.execute(
                "UPDATE runtime.runtime_jobs SET lease_expires_at_ms=0 WHERE job_id=$1",
                &[&f.fence.job_id],
            )
            .map(|_| ())
            .map_err(|e| e.to_string())
        })
        .unwrap();
    assert_eq!(
        append(&mut f).unwrap_err(),
        RUNTIME_JOB_LEASE_FENCE_REJECTED
    );
    f.store.with_client(|db|db.execute("UPDATE runtime.runtime_jobs SET lease_owner='replacement-owner',lease_expires_at_ms=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint+600000 WHERE job_id=$1",&[&f.fence.job_id]).map(|_|()).map_err(|e|e.to_string())).unwrap();
    assert_eq!(
        append(&mut f).unwrap_err(),
        RUNTIME_JOB_LEASE_FENCE_REJECTED
    );
    assert!(f
        .store
        .load_recovery_checkpoint_by_id(&f.checkpoint.checkpoint_id)
        .unwrap()
        .is_none());
    assert_eq!(count(&f, "SELECT COUNT(*) FROM app_core_sessionevent"), 8);
    assert_eq!(
        count(&f, "SELECT COUNT(*) FROM runtime.runtime_job_waiters"),
        1
    );
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_wait_handoff_duplicate_recovery_uses_one_checkpoint() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let mut f = fixture();
    let receipt = append(&mut f).unwrap();
    assert_eq!(append(&mut f).unwrap(), receipt);
    assert_eq!(
        f.store
            .load_wait_handoff(&f.checkpoint.checkpoint_id)
            .unwrap(),
        Some(f.handoff.clone())
    );
    let mut reopened = AgentRunSessionState::new(SESSION, RUN).unwrap();
    let records = f.store.with_client(|db| {
        let rows = db.query("SELECT agent_run_sequence,payload::text FROM app_core_sessionevent ORDER BY sequence",&[]).map_err(|e|e.to_string())?;
        let mut wires = rows.iter().map(|row|serde_json::from_str::<serde_json::Value>(&row.get::<_,String>(1))).collect::<Result<Vec<_>,_>>().map_err(|e|e.to_string())?;
        super::super::runtime::hydrate_session_wire_values(db,&mut wires)?;
        rows.iter().zip(wires).map(|(row,wire)|Ok(SequencedSessionRecord {sequence:row.get::<_,i32>(0) as u64,event:centaeris_core::session::parse_wire_record(&wire).map_err(|e|e.to_string())?.event})).collect::<Result<Vec<_>,String>>()
    }).unwrap();
    for record in records {
        reopened.restore(record).unwrap();
    }
    assert!(reopened.tool_ledger_is_checkpointed());
    reopened
        .end_execution(
            TURN,
            "execution_wait_handoff",
            "lost",
            "execution_environment_lost",
            true,
            Some(&f.checkpoint.checkpoint_id),
            vec![],
            crate::now_ms().unwrap(),
        )
        .unwrap();
    reopened
        .reserve_execution_recovery(
            TURN,
            &f.checkpoint.checkpoint_id,
            5,
            crate::now_ms().unwrap(),
        )
        .unwrap();
    reopened
        .start_execution(
            TURN,
            "execution_replacement",
            &format!("sha256:{}", "a".repeat(64)),
            Some(&f.checkpoint.checkpoint_id),
            crate::now_ms().unwrap(),
        )
        .unwrap();
    assert!(reopened.has_used_recovery_checkpoint(&f.checkpoint.checkpoint_id));
    assert_eq!(
        count(
            &f,
            "SELECT COUNT(*) FROM app_core_sessionevent WHERE payload->>'type'='tool_call'"
        ),
        1
    );
    assert_eq!(
        count(
            &f,
            "SELECT COUNT(*) FROM runtime.runtime_jobs WHERE job_kind='provider.poll'"
        ),
        1
    );
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_wait_handoff_attachment_tampering_fails_closed() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let mut f = fixture();
    append(&mut f).unwrap();
    let payload: RuntimeRecoveryCheckpointV1 =
        serde_json::from_str(&f.checkpoint.payload_json).unwrap();
    let mut corrupt = f.handoff.clone();
    corrupt.snapshot_json = "{}".into();
    assert!(corrupt.validate(&payload).is_err());
    corrupt = f.handoff.clone();
    corrupt.wait_checkpoint.payload_json = corrupt
        .wait_checkpoint
        .payload_json
        .replace("source_wait_handoff", "another_source_job");
    assert!(corrupt.validate(&payload).is_err());
    let mut altered = serde_json::to_value(&payload).unwrap();
    altered["createdAtMs"] = serde_json::json!(payload.created_at_ms + 1);
    let altered = serde_json::to_string(&altered).unwrap();
    f.store
        .with_client(|db| {
            db.execute(
                "UPDATE runtime.checkpoints SET payload_json=$2 WHERE checkpoint_id=$1",
                &[&f.checkpoint.checkpoint_id, &altered],
            )
            .map(|_| ())
            .map_err(|e| e.to_string())
        })
        .unwrap();
    assert!(f
        .store
        .load_wait_handoff(&f.checkpoint.checkpoint_id)
        .unwrap_err()
        .contains("reference binding"));
    f.store
        .with_client(|db| {
            db.execute(
                "UPDATE runtime.checkpoints SET payload_json=$2 WHERE checkpoint_id=$1",
                &[&f.checkpoint.checkpoint_id, &f.checkpoint.payload_json],
            )
            .map(|_| ())
            .map_err(|e| e.to_string())
        })
        .unwrap();
    f.store
        .with_client(|db| {
            db.execute(
                "UPDATE runtime.checkpoints SET wait_handoff_json=NULL WHERE checkpoint_id=$1",
                &[&f.checkpoint.checkpoint_id],
            )
            .map(|_| ())
            .map_err(|e| e.to_string())
        })
        .unwrap();
    assert!(WaitHandoff::is_wait_checkpoint(&f.checkpoint.checkpoint_id));
    assert!(f
        .store
        .load_wait_handoff(&f.checkpoint.checkpoint_id)
        .unwrap()
        .is_none());
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_wait_handoff_source_change_rolls_back_publication() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let mut f = fixture();
    f.store.with_client(|db|db.execute("UPDATE runtime.runtime_jobs SET session_id='another_session' WHERE job_id='source_wait_handoff'",&[]).map(|_|()).map_err(|e|e.to_string())).unwrap();
    assert!(append(&mut f)
        .unwrap_err()
        .contains("source job or receipt binding"));
    assert!(f
        .store
        .load_recovery_checkpoint_by_id(&f.checkpoint.checkpoint_id)
        .unwrap()
        .is_none());
    assert_eq!(count(&f, "SELECT COUNT(*) FROM app_core_sessionevent"), 8);
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_wait_handoff_model_anchor_is_reobserved_before_publication() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let mut f = fixture();
    assert_eq!(
        f.store.latest_model_request_id(SESSION, RUN, TURN).unwrap(),
        f.handoff.model_request_id
    );
    for (session, run, turn) in [
        ("another-session", RUN, TURN),
        (SESSION, "another-run", TURN),
        (SESSION, RUN, "another-turn"),
    ] {
        assert_eq!(
            f.store
                .latest_model_request_id(session, run, turn)
                .unwrap_err(),
            "wait handoff has no real model request"
        );
    }
    for (request, purpose, error) in [
        (
            "changed-model-request",
            "main",
            "wait handoff model request changed",
        ),
        (
            "request_wait_handoff",
            "other",
            "stored model observation sequence or digest mismatch",
        ),
    ] {
        f.store
            .with_client(|db| {
                db.execute(
                    "UPDATE app_core_sessionevent SET payload=jsonb_set(jsonb_set(payload,'{payload,requestId}',to_jsonb($1::text)),'{payload,purpose}',to_jsonb($2::text)) WHERE session_id=$3 AND sequence=4",
                    &[&request, &purpose, &SESSION],
                )
                .map(|_| ())
                .map_err(|e| e.to_string())
            })
            .unwrap();
        assert_eq!(append(&mut f).unwrap_err(), error);
        assert!(f
            .store
            .load_recovery_checkpoint_by_id(&f.checkpoint.checkpoint_id)
            .unwrap()
            .is_none());
        assert_eq!(count(&f, "SELECT COUNT(*) FROM app_core_sessionevent"), 8);
        assert_eq!(
            count(&f, "SELECT COUNT(*) FROM runtime.runtime_job_waiters"),
            1
        );
    }
    f.store
        .with_client(|db| {
            db.execute(
                "UPDATE app_core_sessionevent SET payload=jsonb_set(jsonb_set(payload,'{payload,requestId}',to_jsonb($1::text)),'{payload,purpose}',to_jsonb($2::text)) WHERE session_id=$3 AND sequence=4",
                &[&"request_wait_handoff", &"main", &SESSION],
            )
            .map(|_| ())
            .map_err(|e| e.to_string())
        })
        .unwrap();
    append(&mut f).unwrap();
    assert_eq!(count(&f, "SELECT COUNT(*) FROM app_core_sessionevent"), 9);

    // A legal non-main request passes the same real append/CAS/schema path.
    // It still cannot authorize publication of a wait anchored to a main prompt.
    drop(f);
    let mut non_main = fixture_for(WaitScenario::Compaction);
    assert_eq!(
        non_main
            .store
            .latest_model_request_id(SESSION, RUN, TURN)
            .unwrap_err(),
        "wait handoff has no real model request"
    );
    assert_eq!(
        append(&mut non_main).unwrap_err(),
        "wait handoff model request missing"
    );
    assert!(non_main
        .store
        .load_recovery_checkpoint_by_id(&non_main.checkpoint.checkpoint_id)
        .unwrap()
        .is_none());
    assert_eq!(
        count(&non_main, "SELECT COUNT(*) FROM app_core_sessionevent"),
        8
    );
    assert_eq!(
        count(
            &non_main,
            "SELECT COUNT(*) FROM runtime.runtime_job_waiters"
        ),
        1
    );
}

fn observation_versions(f: &Fixture) -> Vec<i64> {
    f.store
        .with_client(|db| {
            db.query(
                "SELECT version FROM runtime.schema_migrations ORDER BY version",
                &[],
            )
            .map(|rows| rows.iter().map(|row| row.get(0)).collect())
            .map_err(|error| error.to_string())
        })
        .unwrap()
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_completion_delivery_upgrade_preserves_records_and_accepts_core_observation_kind() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let mut f = fixture();
    append(&mut f).unwrap();
    let public_events = hydrated_events(&f);
    f.store
        .with_client(|db| {
            super::retained_instance_tests::downgrade_to_eight(db);
            Ok(())
        })
        .unwrap();
    f.store.with_client(|db| db.batch_execute(
        "DELETE FROM runtime.schema_migrations WHERE version>=5;
         DROP TABLE runtime.execution_instances; DROP TABLE runtime.resident_sandboxes;
         ALTER TABLE runtime.runtime_jobs DROP COLUMN lease_reclaim_count;
         ALTER TABLE runtime.runtime_jobs DROP COLUMN lease_reclaim_not_before_ms;
         ALTER TABLE runtime.model_observation_contents DROP CONSTRAINT model_observation_contents_kind_check;
         ALTER TABLE runtime.model_observation_contents ADD CONSTRAINT model_observation_contents_kind_check CHECK(kind IN('system_prompt','message','input_image','tool_catalog','compaction_prompt','input_uptake'));"
    ).map_err(|error| error.to_string())).unwrap();
    let mut expected = legacy_retained_rows(&f);
    assert!(expected
        .insert("runtime.prewarm_slots".into(), "[]".into())
        .is_none());
    let upgraded = PostgresRuntimeStore::new(&test_url()).unwrap();
    assert_eq!(
        observation_versions(&f),
        (1..=super::super::schema::STORE_SCHEMA_VERSION).collect::<Vec<_>>()
    );
    assert_eq!(legacy_retained_rows(&f), expected);
    assert_eq!(hydrated_events(&f), public_events);
    upgraded
        .with_client(|db| {
            assert!(db
                .query_one(
                    "SELECT to_regclass('runtime.model_observation_contents') IS NULL",
                    &[],
                )
                .map_err(|error| error.to_string())?
                .get::<_, bool>(0));
            Ok(())
        })
        .unwrap();
    let after = retained_rows(&f);
    let _reopened = PostgresRuntimeStore::new(&test_url()).unwrap();
    assert_eq!(retained_rows(&f), after);
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_completion_delivery_upgrade_rejects_unknown_legacy_constraint_without_changes() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let f = fixture();
    f.store
        .with_client(|db| {
            super::retained_instance_tests::downgrade_to_eight(db);
            Ok(())
        })
        .unwrap();
    f.store.with_client(|db| db.batch_execute(
        "DELETE FROM runtime.schema_migrations WHERE version>=5;
         DROP TABLE runtime.execution_instances; DROP TABLE runtime.resident_sandboxes;
         ALTER TABLE runtime.runtime_jobs DROP COLUMN lease_reclaim_count;
         ALTER TABLE runtime.runtime_jobs DROP COLUMN lease_reclaim_not_before_ms;
         ALTER TABLE runtime.model_observation_contents DROP CONSTRAINT model_observation_contents_kind_check;
         ALTER TABLE runtime.model_observation_contents ADD CONSTRAINT model_observation_contents_kind_check CHECK(kind<>'unknown');"
    ).map_err(|error| error.to_string())).unwrap();
    let before = retained_rows(&f);
    assert!(PostgresRuntimeStore::new(&test_url()).is_err());
    assert_eq!(observation_versions(&f), [1, 2, 3, 4]);
    assert_eq!(retained_rows(&f), before);
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_current_schema_reopen_retains_sealed_wait_handoff() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let mut f = fixture();
    append(&mut f).unwrap();
    let before = retained_rows(&f);
    let reopened = PostgresRuntimeStore::new(&test_url()).unwrap();
    assert_eq!(
        observation_versions(&f),
        (1..=super::super::schema::STORE_SCHEMA_VERSION).collect::<Vec<_>>()
    );
    assert_eq!(retained_rows(&f), before);
    assert_eq!(
        reopened
            .load_wait_handoff(&f.checkpoint.checkpoint_id)
            .unwrap(),
        Some(f.handoff.clone())
    );
}

fn retained_rows(f: &Fixture) -> std::collections::BTreeMap<String, String> {
    f.store.with_client(|db| {
        let mut tables = db.query("SELECT tablename FROM pg_tables WHERE schemaname='runtime' AND tablename<>'schema_migrations' ORDER BY tablename", &[])
            .map_err(|error| error.to_string())?.iter()
            .map(|row| format!("runtime.{}", row.get::<_, String>(0))).collect::<Vec<_>>();
        tables.push("public.app_core_sessionevent".into());
        tables.into_iter().map(|table| {
            let rows = db.query_one(&format!("SELECT COALESCE(jsonb_agg(to_jsonb(t) ORDER BY to_jsonb(t)::text),'[]')::text FROM {table} t"), &[])
                .map_err(|error| error.to_string())?.get::<_, String>(0);
            Ok((table, rows))
        }).collect()
    }).unwrap()
}

fn legacy_retained_rows(f: &Fixture) -> std::collections::BTreeMap<String, String> {
    let mut rows = retained_rows(f);
    rows.remove("runtime.model_observation_contents");
    rows.remove("runtime.model_observation_manifests");
    rows.remove("runtime.session_source_mutations");
    rows.remove("public.app_core_sessionevent");
    rows.remove("runtime.session_message_history_entries");
    rows.remove("runtime.session_message_history_heads");
    if let Some(bindings) = rows.remove("runtime.subagent_job_bindings") {
        assert_eq!(bindings, "[]");
    }
    if let Some(inputs) = rows.remove("runtime.runtime_turn_supplement_inputs") {
        assert_eq!(inputs, "[]", "migration must not invent attachment grants");
    }
    if let Some(owners) = rows.remove("runtime.question_waiters") {
        assert_eq!(owners, "[]", "job waits must not acquire question owners");
    }
    for table in [
        "runtime.session_source_mutations",
        "runtime.session_source_checkpoints",
    ] {
        if let Some(rows) = rows.remove(table) {
            assert_eq!(
                rows, "[]",
                "migration must not invent verified source checkpoints"
            );
        }
    }
    let snapshots = f.store.with_client(|db| {
        let has_history: bool = db.query_one("SELECT EXISTS(SELECT 1 FROM runtime.schema_migrations WHERE version=23)", &[])
            .map_err(|error| error.to_string())?.get(0);
        let stored = db.query("SELECT session_id,snapshot_json,updated_at_ms FROM runtime.session_runtime_snapshots ORDER BY session_id", &[])
            .map_err(|error| error.to_string())?;
        let mut snapshots = Vec::new();
        for row in stored {
            let session_id: String = row.get(0);
            let mut snapshot: serde_json::Value = if has_history {
                let snapshot = serde_json::from_str(&row.get::<_, String>(1)).map_err(|error| error.to_string())?;
                serde_json::to_value(super::super::runtime::session_history::hydrate_session_history(db, &session_id, snapshot)?)
                    .map_err(|error| error.to_string())?
            } else {
                serde_json::from_str(&row.get::<_, String>(1)).map_err(|error| error.to_string())?
            };
            snapshot.as_object_mut().ok_or("snapshot fixture must be an object")?.remove("history");
            snapshots.push(serde_json::json!({"session_id":session_id,"snapshot_json":snapshot,"updated_at_ms":row.get::<_,i64>(2)}));
        }
        Ok(serde_json::Value::Array(snapshots).to_string())
    }).unwrap();
    rows.insert("runtime.session_runtime_snapshots".into(), snapshots);
    if let Some(images) = rows.remove("runtime.session_model_input_images") {
        assert_eq!(
            images, "[]",
            "schema migration must not invent historical image pixels"
        );
    }
    if let Some(clock) = rows.remove("runtime.resident_capacity_clock") {
        let clock: serde_json::Value = serde_json::from_str(&clock).unwrap();
        assert_eq!(
            clock,
            serde_json::json!([{"singleton":true,"generation":0,"changed_at_ms":0}])
        );
    }
    if let Some(waiters) = rows.remove("runtime.resident_capacity_waiters") {
        assert_eq!(
            waiters, "[]",
            "migration must not invent capacity wait evidence"
        );
    }
    if let Some(attempts) = rows.remove("runtime.environment_creation_attempts") {
        assert_eq!(
            attempts, "[]",
            "forward migration must not invent creation evidence"
        );
    }
    if let Some(completions) = rows.remove("runtime.environment_provision_completions") {
        assert_eq!(
            completions, "[]",
            "forward migration must not invent provision completion evidence"
        );
    }
    if let Some(completions) = rows.remove("runtime.environment_maintenance_completions") {
        assert_eq!(
            completions, "[]",
            "forward migration must not invent maintenance completion evidence"
        );
    }
    if let Some(retirements) = rows.remove("runtime.environment_retirements") {
        assert_eq!(
            retirements, "[]",
            "forward migration must not invent environment retirement evidence"
        );
    }
    if let Some(receipts) = rows.remove("runtime.agent_run_cleanup_receipts") {
        assert_eq!(
            receipts, "[]",
            "forward migration must not invent cleanup evidence"
        );
    }
    if let Some(instances) = rows.remove("runtime.execution_instances") {
        assert_eq!(
            instances, "[]",
            "forward migration must not invent physical allocations"
        );
    }
    if let Some(residents) = rows.remove("runtime.resident_sandboxes") {
        assert_eq!(
            residents, "[]",
            "forward migration must start without invented resident facts"
        );
    }
    for table in [
        "runtime.provider_creation_operations",
        "runtime.provider_run_cleanup_receipts",
        "runtime.provider_environment_bindings",
        "runtime.provider_environment_run_uses",
        "runtime.provider_environment_retirements",
        "runtime.provider_environment_power_operations",
        "runtime.provider_environment_provision_completions",
        "runtime.provider_environment_maintenance_completions",
        "runtime.runsc_environment_power",
    ] {
        if let Some(evidence) = rows.remove(table) {
            assert_eq!(evidence, "[]", "migration must not invent {table} evidence");
        }
    }
    if let Some(deployment) = rows.remove("runtime.sandbox_deployment") {
        let deployment: Vec<serde_json::Value> = serde_json::from_str(&deployment).unwrap();
        assert_eq!(deployment.len(), 1);
        assert_eq!(deployment[0]["singleton"], true);
        assert!(deployment[0]["deployment_id"]
            .as_str()
            .is_some_and(|id| !id.is_empty()));
    }
    let jobs = rows.get_mut("runtime.runtime_jobs").unwrap();
    let mut values: Vec<serde_json::Value> = serde_json::from_str(jobs).unwrap();
    for value in &mut values {
        let value = value.as_object_mut().unwrap();
        if let Some(purpose) = value.remove("lease_purpose") {
            assert_eq!(
                purpose, "execute",
                "historical leases retain execution authority"
            );
        }
        if let Some(stage) = value.remove("lease_control_stage") {
            assert!(stage.is_null());
        }
        if let Some(host) = value.remove("lease_host_id") {
            assert!(host.is_null(), "migration must not invent a lease host");
        }
        if let Some(count) = value.remove("lease_reclaim_count") {
            assert_eq!(count, 0);
        }
        if let Some(deadline) = value.remove("lease_reclaim_not_before_ms") {
            assert!(deadline.is_null());
        }
    }
    *jobs = serde_json::to_string(&values).unwrap();
    rows
}

fn hydrated_events(f: &Fixture) -> Vec<serde_json::Value> {
    f.store
        .with_client(|db| {
            let rows = db
                .query(
                    "SELECT payload::text FROM public.app_core_sessionevent ORDER BY sequence",
                    &[],
                )
                .map_err(|error| error.to_string())?;
            let mut wires = rows
                .iter()
                .map(|row| serde_json::from_str::<serde_json::Value>(&row.get::<_, String>(0)))
                .collect::<Result<Vec<_>, _>>()
                .map_err(|error| error.to_string())?;
            super::super::runtime::hydrate_session_wire_values(db, &mut wires)?;
            for wire in &wires {
                centaeris_core::session::parse_wire_record(wire)
                    .map_err(|error| error.to_string())?;
            }
            Ok(wires)
        })
        .unwrap()
}

fn seed_retained_observations(f: &Fixture) {
    let template = hydrated_events(f)[3]["payload"].clone();
    let log = f.store.session_log(
        "workspace_wait_handoff".into(),
        SESSION.into(),
        "wait once".into(),
    );
    for (index, observations) in [
        serde_json::json!([
            {"kind":"system_prompt","content":"  retained system prompt\n"},
            {"kind":"message","message":{"messageId":"retained-message","role":"user","content":"  retained original body\n"}},
            {"kind":"input_image","image":{"messageId":"retained-message","source":{"sourceKind":"inputRef","inputRef":"retained-image","contentType":"image/png","placeholder":"[retained image]"}}},
            {"kind":"tool_catalog","toolDefinitions":[{"name":"retained_tool","description":"retained catalog","inputSchema":{"type":"object"}}]}
        ]),
        serde_json::json!([
            {"kind":"system_prompt","content":"  retained system prompt\n"},
            {"kind":"message","message":{"messageId":"retained-next-message","role":"user","content":"  retained next body\n"}},
            {"kind":"input_image","image":{"messageId":"retained-next-message","source":{"sourceKind":"inputRef","inputRef":"retained-image","contentType":"image/png","placeholder":"[retained image]"}}},
            {"kind":"tool_catalog","toolDefinitions":[{"name":"retained_tool","description":"retained catalog","inputSchema":{"type":"object"}}]}
        ]),
        serde_json::json!([{"kind":"compaction_prompt","message":{"messageId":"retained-compaction","role":"user","content":"  retained compaction body\n"}}]),
    ].into_iter().enumerate() {
        let mut payload = template.clone();
        payload["requestId"] = serde_json::json!(format!("retained-request-{index}"));
        payload["purpose"] = serde_json::json!(if index == 2 { "compaction" } else { "main" });
        payload["observations"] = observations;
        let record = session_record(RUN, SESSION, 9 + index as u64, SessionRecordType::ModelRequestStarted, payload, crate::now_ms().unwrap());
        log.append_session_records_with_runtime_job_lease_blocking(RUN, &[record], &f.fence).unwrap();
    }
    let events = hydrated_events(f);
    let kinds = events
        .iter()
        .filter_map(|wire| wire["payload"]["observations"].as_array())
        .flatten()
        .filter_map(|observation| observation["kind"].as_str())
        .collect::<std::collections::HashSet<_>>();
    assert_eq!(kinds.len(), 5);
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_current_schema_reopens_observations_and_checkpoint_owners() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let f = fixture();
    seed_retained_observations(&f);
    let supported_versions = observation_versions(&f);
    let before = retained_rows(&f);
    let hydrated_before = hydrated_events(&f);
    for _ in 0..3 {
        PostgresRuntimeStore::new(&test_url()).unwrap();
        assert_eq!(observation_versions(&f), supported_versions);
        assert_eq!(retained_rows(&f), before);
        assert_eq!(hydrated_events(&f), hydrated_before);
    }
    let mut payload = hydrated_before[3]["payload"].clone();
    payload["requestId"] = serde_json::json!("retained-new-uptake");
    payload["observations"] =
        serde_json::json!([{"kind":"input_uptake","inputIds":["retained-input"]}]);
    let record = session_record(
        RUN,
        SESSION,
        12,
        SessionRecordType::ModelRequestStarted,
        payload,
        crate::now_ms().unwrap(),
    );
    f.store
        .session_log(
            "workspace_wait_handoff".into(),
            SESSION.into(),
            "wait once".into(),
        )
        .append_session_records_with_runtime_job_lease_blocking(RUN, &[record], &f.fence)
        .unwrap();
    PostgresRuntimeStore::new(&test_url()).unwrap();
    assert_eq!(
        hydrated_events(&f).last().unwrap()["payload"]["observations"][0]["inputIds"],
        serde_json::json!(["retained-input"])
    );
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_current_schema_rejects_unsupported_versions_and_drift_without_writes() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    for (ddl, expected_error) in [
        (
            "DELETE FROM runtime.schema_migrations WHERE version>1",
            "schema version mismatch",
        ),
        (
            "DELETE FROM runtime.schema_migrations WHERE version>2",
            "schema version mismatch",
        ),
        (
            "DELETE FROM runtime.schema_migrations WHERE version>3",
            "schema version mismatch",
        ),
        ("unsupported_next_version", "schema version mismatch"),
        (
            "DELETE FROM runtime.schema_migrations WHERE version=2",
            "schema version mismatch",
        ),
        (
            "CREATE TABLE runtime.unknown_observation_shape(id text)",
            "table set mismatch",
        ),
        (
            "DROP INDEX runtime.idx_checkpoints_wait_handoff",
            "index set mismatch",
        ),
        (
            "ALTER TABLE runtime.checkpoints DROP COLUMN wait_handoff_json",
            "table definition mismatch",
        ),
    ] {
        let mut f = fixture();
        append(&mut f).unwrap();
        let ddl = if ddl == "unsupported_next_version" {
            format!(
                "INSERT INTO runtime.schema_migrations VALUES({},0)",
                observation_versions(&f).last().copied().unwrap() + 1
            )
        } else {
            ddl.to_string()
        };
        f.store
            .with_client(|db| db.batch_execute(&ddl).map_err(|error| error.to_string()))
            .unwrap();
        let versions = observation_versions(&f);
        let before = retained_rows(&f);
        let shape = f.store.with_client(|db| db.query("SELECT table_name,column_name,data_type,is_nullable FROM information_schema.columns WHERE table_schema='runtime' ORDER BY table_name,ordinal_position", &[])
            .map(|rows| rows.iter().map(|row| (row.get::<_, String>(0), row.get::<_, String>(1), row.get::<_, String>(2), row.get::<_, String>(3))).collect::<Vec<_>>()).map_err(|error| error.to_string())).unwrap();
        let error =
            PostgresRuntimeStore::new(&test_url()).expect_err("unsupported schema must reject");
        assert!(error.contains(expected_error), "{ddl}: {error}");
        assert_eq!(observation_versions(&f), versions);
        assert_eq!(retained_rows(&f), before);
        let after_shape = f.store.with_client(|db| db.query("SELECT table_name,column_name,data_type,is_nullable FROM information_schema.columns WHERE table_schema='runtime' ORDER BY table_name,ordinal_position", &[])
            .map(|rows| rows.iter().map(|row| (row.get::<_, String>(0), row.get::<_, String>(1), row.get::<_, String>(2), row.get::<_, String>(3))).collect::<Vec<_>>()).map_err(|error| error.to_string())).unwrap();
        assert_eq!(after_shape, shape);
    }
}
