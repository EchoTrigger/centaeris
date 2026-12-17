use super::*;
use crate::postgres_store::schema::restore_unindexed_question_fixture;
use centaeris_core::runtime::contracts::{
    RuntimeWaitChangedV1, RuntimeWaitStatusV1, RUNTIME_WAIT_CHANGED_SCHEMA_V1,
};
use centaeris_core::runtime::question::QuestionCheckpoint;

fn record_waiting_event(f: &Fixture) {
    let record = &f.handoff.wait_checkpoint;
    let wait = QuestionCheckpoint::from_checkpoint(record).unwrap();
    let changed = RuntimeWaitChangedV1 {
        schema: RUNTIME_WAIT_CHANGED_SCHEMA_V1.into(),
        continuation_id: wait.continuation_id,
        agent_run_id: wait.agent_run_id,
        status: RuntimeWaitStatusV1::Waiting,
        transition_reason: "await_question".into(),
        at_ms: record.updated_at_ms,
    };
    f.store
        .append_event_idempotent(RuntimeEvent {
            event_id: format!("runtime_wait:{}:waiting", changed.continuation_id),
            session_id: SESSION.into(),
            task_id: Some(TURN.into()),
            event_type: changed.schema.clone(),
            at_ms: changed.at_ms,
            visibility: EventVisibility::Internal,
            payload_json: serde_json::to_string(&changed).unwrap(),
        })
        .unwrap();
}

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_question_upgrade_requires_correlated_history_and_preserves_exact_bytes() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let f = question_fixture();
    let mut db = Client::connect(&test_url(), NoTls).unwrap();
    restore_unindexed_question_fixture(&mut db);
    assert!(PostgresRuntimeStore::new(&test_url()).is_err());
    assert_eq!(
        count(&f, "SELECT max(version) FROM runtime.schema_migrations"),
        28
    );
    assert!(db
        .query_one(
            "SELECT to_regclass('runtime.question_waiters') IS NULL",
            &[]
        )
        .unwrap()
        .get::<_, bool>(0));
    record_waiting_event(&f);
    let update_digest = "UPDATE app_core_sessionevent SET payload=jsonb_set(payload,'{payload,authorizationDigest}',to_jsonb($1::text)) WHERE payload->>'type'='agent_run_execution_started'";
    db.execute(update_digest, &[&format!("sha256:{}", "b".repeat(64))])
        .unwrap();
    assert!(PostgresRuntimeStore::new(&test_url()).is_err());
    assert_eq!(
        count(&f, "SELECT max(version) FROM runtime.schema_migrations"),
        28
    );
    db.execute(update_digest, &[&format!("sha256:{}", "a".repeat(64))])
        .unwrap();
    let reopened = PostgresRuntimeStore::new(&test_url()).unwrap();
    assert_eq!(
        reopened.load_question_checkpoint(SESSION, RUN).unwrap(),
        Some(f.handoff.wait_checkpoint)
    );
    assert!(reopened
        .load_question_checkpoint(SESSION, "another_run")
        .unwrap()
        .is_none());
    assert!(reopened
        .load_question_checkpoint("another_session", RUN)
        .unwrap()
        .is_none());
}

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_corrupt_question_isolated_only_for_verified_terminal_history() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    for terminal in [false, true] {
        let mut f = question_fixture();
        let mut db = Client::connect(&test_url(), NoTls).unwrap();
        if terminal {
            db.execute("DELETE FROM runtime.checkpoints WHERE kind='wait'", &[])
                .unwrap();
            fail_question_run(&mut f).unwrap();
            f.store
                .save_checkpoint(f.handoff.wait_checkpoint.clone())
                .unwrap();
        }
        record_waiting_event(&f);
        restore_unindexed_question_fixture(&mut db);
        db.execute(
            "UPDATE runtime.checkpoints SET payload_json='private_damaged_body' WHERE kind='wait'",
            &[],
        )
        .unwrap();
        let store = PostgresRuntimeStore::new(&test_url()).unwrap();
        assert!(store.load_question_checkpoint(SESSION, RUN).is_err());
        assert!(store
            .load_question_checkpoint(SESSION, "another_run")
            .unwrap()
            .is_none());
        if !terminal {
            assert!(admit_after_question(&f, 8).is_err());
            assert_eq!(
                count(
                    &f,
                    "SELECT count(*) FROM runtime.question_waiters WHERE payload_digest IS NULL"
                ),
                1
            );
            let log = store.session_log(
                "workspace_wait_handoff".into(),
                SESSION.into(),
                "wait once".into(),
            );
            assert!(log.pending_question(RUN).unwrap().is_none());
            fail_question_run(&mut f).unwrap();
        }
        admit_after_question(&f, 10).unwrap();
        assert_eq!(
            count(&f, "SELECT count(*) FROM runtime.question_waiters"),
            0
        );
        assert_eq!(count(&f,"SELECT count(*) FROM runtime.runtime_events WHERE event_type='runtime.question.invalid_payload.v1' AND payload_json NOT LIKE '%private_damaged_body%'"),1);
    }
}

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_control_interruption_only_accepts_exact_question_closure() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    for recorded_call in [false, true] {
        control_interruption(recorded_call, None);
    }
    control_interruption(false, Some("answer"));
    control_interruption(false, Some("skip"));
}

fn control_interruption(recorded_call: bool, accepted: Option<&str>) {
    let mut f = question_fixture();
    let mut db = Client::connect(&test_url(), NoTls).unwrap();
    let log = f.store.session_log(
        "workspace_wait_handoff".into(),
        SESSION.into(),
        "wait once".into(),
    );
    let now = crate::now_ms().unwrap();
    let digest = format!("sha256:{}", "a".repeat(64));
    if let Some(action) = accepted {
        use centaeris_core::runtime::question::{QuestionResponse, RESPONSE_SCHEMA};
        let wait = QuestionCheckpoint::from_checkpoint(&f.handoff.wait_checkpoint).unwrap();
        let response = QuestionResponse {
            schema: RESPONSE_SCHEMA.into(),
            agent_run_id: RUN.into(),
            authorization_digest: digest.clone(),
            continuation_id: wait.continuation_id,
            question_id: wait.question_id,
            operation_id: "before-stop".into(),
            action: action.into(),
            answer: (action == "answer").then(|| "Two".into()),
        };
        db.execute("UPDATE runtime.runtime_jobs SET idempotency_key=job_id||':'||$1,payload_ref='record:agent_run:'||$2 WHERE job_id=$3", &[&digest,&RUN,&f.fence.job_id]).unwrap();
        assert_eq!(
            f.store
                .respond_to_question(SESSION, &f.fence.job_id, &response, now)
                .unwrap(),
            "accepted"
        );
    }
    let mut records = crate::terminal_question_records(&log, &mut f.state, &digest, now).unwrap();
    let result: serde_json::Value =
        serde_json::from_str(records[1].event.payload["modelContent"].as_str().unwrap()).unwrap();
    assert_eq!(result["action"], accepted.unwrap_or("aborted"));
    assert_eq!(
        result["answer"].as_str(),
        (accepted == Some("answer")).then_some("Two")
    );
    records.push(
        f.state
            .end_execution(
                TURN,
                "execution_wait_handoff",
                "cancelled",
                "cancelled",
                false,
                None,
                vec![],
                now,
            )
            .unwrap(),
    );
    records.push(
        f.state
            .interrupt(TURN, "cancelled", "AgentRun cancelled by user.", false, now)
            .unwrap(),
    );
    if recorded_call {
        log.append_session_records_with_runtime_job_lease_blocking(RUN, &records[..1], &f.fence)
            .unwrap();
        records.remove(0);
    }
    f.fence.lease_owner = "question-controller".into();
    db.execute("UPDATE runtime.runtime_jobs SET lease_owner=$1,lease_purpose='control',lease_control_stage='advance',idempotency_key=job_id||':'||$2 WHERE job_id=$3", &[&f.fence.lease_owner,&digest,&f.fence.job_id]).unwrap();
    f.store
        .append_event_idempotent(RuntimeEvent {
            event_id: format!("agent_run_cancel_requested:{RUN}"),
            session_id: SESSION.into(),
            task_id: Some(RUN.into()),
            event_type: "agent_run_cancel_requested".into(),
            at_ms: now,
            visibility: EventVisibility::Internal,
            payload_json: serde_json::json!({"authorizationDigest":digest}).to_string(),
        })
        .unwrap();
    let mut forged = records.clone();
    forged[0].event.event_id.push_str("-forged");
    assert!(log
        .append_session_records_with_runtime_job_lease_blocking(RUN, &forged, &f.fence)
        .is_err());
    assert_eq!(
        count(&f, "SELECT count(*) FROM runtime.question_waiters"),
        1
    );
    for _ in 0..2 {
        log.append_session_records_with_runtime_job_lease_blocking(RUN, &records, &f.fence)
            .unwrap();
    }
    assert_eq!(
        count(&f, "SELECT count(*) FROM runtime.question_waiters"),
        0
    );
    assert_eq!(count(&f, "SELECT count(*) FROM app_core_sessionevent"), 12);
}
