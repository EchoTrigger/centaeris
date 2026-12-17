use super::*;
use centaeris_core::model::prepared_prompt::project_session_messages_to_model_messages;

#[test]
#[ignore = "requires exclusively owned disposable PostgreSQL"]
fn postgres_stopped_question_is_in_next_prompt_but_cannot_resume() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let mut f = question_fixture();
    let log = f.store.session_log(
        "workspace_wait_handoff".into(),
        SESSION.into(),
        "wait once".into(),
    );
    let now = crate::now_ms().unwrap();
    let digest = format!("sha256:{}", "a".repeat(64));
    let mut records = crate::terminal_question_records(&log, &mut f.state, &digest, now).unwrap();
    assert_eq!(records.len(), 2);
    assert!(
        crate::terminal_question_records(&log, &mut f.state, &digest, now)
            .unwrap()
            .is_empty()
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
    log.append_session_records_with_runtime_job_lease_blocking(RUN, &records, &f.fence)
        .unwrap();
    assert!(log.pending_question(RUN).unwrap().is_none());
    admit_after_question(&f, 12).unwrap();
    let reopened = PostgresRuntimeStore::new(&test_url()).unwrap();
    let snapshot = crate::load_recovery_session_state(&reopened, SESSION, 14)
        .unwrap()
        .snapshot;
    let messages =
        project_session_messages_to_model_messages(&snapshot, &snapshot.context_window).unwrap();
    let calls: Vec<_> = messages
        .iter()
        .flat_map(|m| &m.tool_calls)
        .filter(|c| c.name == "request_user_input")
        .collect();
    assert_eq!(calls.len(), 1);
    let question: serde_json::Value = serde_json::from_str(&calls[0].args_json).unwrap();
    assert_eq!(question["options"], serde_json::json!(["One", "Two"]));
    let results: Vec<_> = messages
        .iter()
        .filter(|m| m.tool_call_id.as_ref() == Some(&calls[0].id))
        .collect();
    assert_eq!(results.len(), 1);
    let details: serde_json::Value = serde_json::from_str(&results[0].content).unwrap();
    assert_eq!(details["action"], "aborted");
    assert!(details.get("answer").is_none());
    assert_eq!(messages.last().unwrap().content, "new message");
}
