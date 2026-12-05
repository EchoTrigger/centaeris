use super::*;

#[tokio::test]
async fn query_loop_record_recovery_reuses_execution_context_without_duplicate_ids() {
    assert_runtime_context_recovery(false).await;
}

#[tokio::test]
async fn query_loop_record_recovery_rejects_conflicting_execution_context_identity() {
    assert_runtime_context_recovery(true).await;
}

async fn assert_runtime_context_recovery(conflicting_context: bool) {
    let queue = Arc::new(InputQueue::default());
    for (id, message, sequence) in [
        ("initial-user", "  initial body\n", 1),
        ("user-update", "  retained update\n", 2),
    ] {
        queue.add(
            TurnInputPayload::UserSupplement {
                supplement_id: id.into(),
                message: message.into(),

                attachments: Vec::new(),
            },
            sequence,
        );
    }
    let failing_queue = Arc::new(AckOnceFailQueue {
        queue: queue.clone(),
        fail_next_ack: AtomicBool::new(true),
        ack_attempts: Mutex::new(vec![]),
    });
    let journal = Arc::new(RecoveryJournal::default());
    journal.records.lock().unwrap().extend(
        crate::session::started_agent_run_records(
            "active-input",
            "input-turn",
            "input-run",
            "  initial body\n",
            1,
        )
        .unwrap(),
    );
    let store = AgentRuntimeTestStore::new();
    let workspace_root = temp_dir_path("record_recovery_execution_context");
    std::fs::create_dir_all(&workspace_root).unwrap();
    let model = IntakeModelClient {
        requests: Mutex::new(vec![]),
        control: None,
    };
    let execution_context_id = "msg:active-input:input-turn:execution_context";
    let legacy_id = "msg:active-input:input-turn:agent_instructions";
    let legacy_instructions =
        "# Instructions for this Agent\n\n<INSTRUCTIONS>\nOld configured prompt.\n</INSTRUCTIONS>";
    let mut original_context = None;
    for (token, first_attempt) in [("first-claim", true), ("recovered-claim", false)] {
        let records = journal.records.lock().unwrap().clone();
        let mut restored =
            crate::session::restore_runtime_snapshot_from_session_records("active-input", &records)
                .unwrap();
        if conflicting_context && !first_attempt {
            for message in &mut restored.messages {
                if message.message_id == execution_context_id {
                    message.content = "conflicting execution context".into();
                }
            }
            restored.context_window = restored.messages.clone();
        }
        SessionManager::new(store.clone())
            .save_session(&restored)
            .unwrap();
        let captured = journal.clone();
        let control = TurnControl::new_durable_inputs(
            failing_queue.clone(),
            input_binding(token),
            Arc::new(move |turn, inputs| captured.materialize(turn, inputs, Some("initial-user"))),
        )
        .unwrap();
        let tools = ToolLayer::new().with_cwd(workspace_root.clone()).unwrap();
        let engine = AgentRuntime::new(
            std::sync::Arc::new(store.clone()),
            store.clone(),
            tools,
            AgentRuntimeConfig {
                enable_prompt_compaction: false,
                agent_instructions: "Keep the accepted input context.".into(),
                ..Default::default()
            },
            ToolConcurrencyCoordinator::new(1),
        );
        let mut request = input_run("active-input");
        request.agent_run_identity = Some(input_identity());
        request.initial_input = AgentRunInitialInput::UserInput {
            input_id: "initial-user".into(),
            message: "  initial body\n".into(),

            attachments: Vec::new(),
        };
        let result = engine
            .process_turn_loop_online_with_model_client_stream_controlled_and_tool_safe_point_async(
                request,
                &model,
                &StaticModelSessionConfigStore {
                    config: Some(ModelSessionConfig::default()),
                },
                &mut |_| {},
                &|| Ok(None),
                &control,
                &mut |point| {
                    if let ToolSafePoint::ModelRequestStarted(started) = point {
                        if first_attempt {
                            let mut old_start = started.clone();
                            let user_index = old_start.observations.iter().position(|observation| {
                                matches!(observation, ModelObservationV1::ContextMessage { message }
                                    if message.message_id == execution_context_id)
                            }).expect("execution context observation") + 1;
                            old_start.observations.insert(
                                user_index,
                                ModelObservationV1::ContextMessage {
                                    message: crate::model::prepared_prompt::ModelMessageV1 {
                                        message_id: legacy_id.into(),
                                        role:
                                            crate::model::prepared_prompt::ModelMessageRoleV1::User,
                                        content: legacy_instructions.into(),
                                        tool_calls: vec![],
                                        tool_call_id: None,
                                        reasoning_content: None,
                                    },
                                },
                            );
                            journal.commit_main(&old_start, &store)?;
                        } else {
                            journal.commit_main(&started, &store)?;
                        }
                    }
                    Ok(())
                },
            )
            .await;
        if first_attempt {
            assert!(result.unwrap_err().contains("injected_input_ack_failure"));
            let facts = journal.read_facts();
            assert_eq!(facts.len(), 1);
            assert_eq!(input_ids(&facts[0]), ["initial-user", "user-update"]);
            let mut committed = compacted_context_tests::observed_context(&facts[0]);
            assert!(committed
                .iter()
                .any(|message| message.content == legacy_instructions));
            committed.retain(|message| message.message_id != legacy_id);
            original_context = Some(committed);
            assert!(original_context
                .as_ref()
                .unwrap()
                .iter()
                .any(|message| { message.message_id == execution_context_id }));
            assert!(model.requests.lock().unwrap().is_empty());
        } else if conflicting_context {
            assert!(result.unwrap_err().contains(&format!(
                "prepared_prompt_message_id_duplicate:{execution_context_id}"
            )));
            assert!(model.requests.lock().unwrap().is_empty());
            assert_eq!(journal.read_facts().len(), 1);
        } else {
            assert_eq!(result.unwrap().stop, AgentRunStop::Finalized);
            let requests = model.requests.lock().unwrap();
            assert_eq!(requests.len(), 1);
            assert!(requests[0]
                .prepared_prompt
                .system_prompt
                .as_deref()
                .unwrap()
                .ends_with("# Agent Prompt\n\nKeep the accepted input context."));
            assert_eq!(
                &requests[0].prepared_prompt.messages,
                original_context.as_ref().unwrap()
            );
            assert_eq!(
                requests[0]
                    .prepared_prompt
                    .messages
                    .iter()
                    .filter(|message| { message.message_id == execution_context_id })
                    .count(),
                1
            );
            assert_eq!(
                requests[0]
                    .prepared_prompt
                    .messages
                    .iter()
                    .map(|message| { &message.message_id })
                    .collect::<std::collections::HashSet<_>>()
                    .len(),
                requests[0].prepared_prompt.messages.len()
            );
            for id in ["initial-user", "user-update"] {
                assert_eq!(
                    journal
                        .read_facts()
                        .iter()
                        .flat_map(input_ids)
                        .filter(|read| read == id)
                        .count(),
                    1
                );
            }
        }
    }
}

#[tokio::test]
async fn agent_prompt_replaces_forked_legacy_context_after_compaction() {
    use crate::model::prepared_prompt::{ModelMessageRoleV1, ModelMessageV1};
    use crate::session::fork::SessionFork;
    use crate::session::{
        canonical_session_record, completed_agent_run_record, sealed_assistant_message_record,
        SessionRecordType,
    };

    let quote =
        "# Instructions for this Agent\n\n<INSTRUCTIONS>\nOld configured prompt.\n</INSTRUCTIONS>";
    let store = AgentRuntimeTestStore::new();
    let engine = AgentRuntime::new_for_test_with_tools(
        store.clone(),
        stream_execution_boundary_tool_layer(Arc::new(AtomicUsize::new(0))),
        AgentRuntimeConfig {
            agent_instructions: "Use the replacement prompt.".into(),
            enable_prompt_compaction: false,
            ..Default::default()
        },
    );
    let model = super::tool_context_tests::ToolThenFailModel {
        requests: Mutex::new(vec![]),
    };
    let mut run = input_run("active-input");
    run.agent_run_identity = Some(input_identity());
    run.initial_input = AgentRunInitialInput::UserMessage(quote.into());
    let run_id = "input-run";
    let mut records =
        crate::session::started_agent_run_records("active-input", "input-turn", run_id, quote, 1)
            .unwrap()
            .to_vec();
    let mut latest = None;
    let mut replay_cache_key = None;
    let error = engine
        .process_turn_loop_online_with_model_client_stream_cancellable_and_tool_safe_point_async(
            run,
            &model,
            &StaticModelSessionConfigStore {
                config: Some(ModelSessionConfig::default()),
            },
            &mut |_| {},
            &|| Ok(None),
            &mut |point| {
                match point {
                    ToolSafePoint::ModelRequestStarted(mut started) => {
                        let (user_index, user) = started
                            .observations
                            .iter()
                            .enumerate()
                            .find_map(|(index, observation)| match observation {
                                ModelObservationV1::ContextMessage { message }
                                    if message.content == quote =>
                                {
                                    Some((index, message.clone()))
                                }
                                _ => None,
                            })
                            .expect("the committed user quotation anchors the request");
                        let legacy = ModelMessageV1 {
                            message_id: format!(
                                "msg:active-input:{}:agent_instructions",
                                started.turn_id
                            ),
                            role: ModelMessageRoleV1::User,
                            content: quote.into(),
                            tool_calls: vec![],
                            tool_call_id: None,
                            reasoning_content: None,
                        };
                        started.observations.insert(
                            user_index,
                            ModelObservationV1::ContextMessage {
                                message: legacy.clone(),
                            },
                        );
                        replay_cache_key = legacy_prompt_cache_key(&started, None);
                        started.provider_prompt_cache_key =
                            legacy_prompt_cache_key(&started, Some(quote));
                        records.extend(canonical_model_request_started_records(
                            run_id, &started, 2,
                        )?);
                        latest = Some((legacy, user));
                    }
                    ToolSafePoint::DurableToolCall {
                        session_id,
                        turn_id,
                        agent_run_id,
                        call,
                        provider_id,
                        tool_contract_digest,
                        recorded_at_ms,
                    } => records.push(canonical_tool_call_record(
                        &session_id,
                        &turn_id,
                        &agent_run_id,
                        &call,
                        &provider_id,
                        &tool_contract_digest,
                        &call.name,
                        recorded_at_ms,
                    )?),
                    ToolSafePoint::DurableReceipt {
                        session_id,
                        turn_id,
                        agent_run_id,
                        call,
                        result,
                    } => records.push(canonical_tool_result_record(
                        &session_id,
                        &turn_id,
                        &agent_run_id,
                        &call,
                        &result,
                        result.completed_at_ms,
                    )?),
                    _ => {}
                }
                Ok(())
            },
        )
        .await
        .unwrap_err();
    assert!(error.contains("injected_tool_continuation_provider_failure"));
    let requests = records
        .iter()
        .filter(|record| record.event_type == SessionRecordType::ModelRequestStarted)
        .collect::<Vec<_>>();
    assert_eq!(requests.len(), 2);
    assert_ne!(requests[0].turn_id, requests[1].turn_id);
    let (legacy, user) = latest.unwrap();

    for (compacted, replay, recover_output) in [
        (false, false, false),
        (true, false, false),
        (false, true, false),
        (false, false, true),
    ] {
        let mut source = records.clone();
        if replay {
            let main = source.last_mut().unwrap();
            main.payload["promptCacheKey"] = json!(replay_cache_key);
            let observations = main.payload["observations"].as_array_mut().unwrap();
            let quote = observations
                .iter_mut()
                .find(|observation| observation["message"]["messageId"] == legacy.message_id)
                .unwrap();
            quote["message"]["messageId"] = json!("msg:active-input:previous:user_replay:0");
        }
        if recover_output {
            let main = source.last_mut().unwrap();
            let observations = main.payload["observations"].as_array_mut().unwrap();
            let context_index = observations
                .iter()
                .position(|observation| observation["message"]["messageId"] == legacy.message_id)
                .unwrap();
            let context = observations.remove(context_index);
            let insertion = observations
                .iter()
                .rposition(|observation| observation["kind"] == "message")
                .unwrap()
                + 1;
            let partial = ModelMessageV1 {
                message_id: "message:retry-turn:output-token-recovery-assistant".into(),
                role: ModelMessageRoleV1::Assistant,
                content: "Partial answer".into(),
                tool_calls: vec![],
                tool_call_id: None,
                reasoning_content: None,
            };
            let retry = ModelMessageV1 {
                message_id: crate::runtime::driver_user_message_id("active-input", "retry-turn"),
                role: ModelMessageRoleV1::User,
                content: "Continue the partial answer.".into(),
                tool_calls: vec![],
                tool_call_id: None,
                reasoning_content: None,
            };
            observations.splice(
                insertion..insertion,
                [
                    context,
                    json!(ModelObservationV1::ContextMessage { message: partial }),
                    json!(ModelObservationV1::ContextMessage { message: retry }),
                ],
            );
        }
        if compacted {
            let summary = ModelMessageV1 {
                message_id: "old-summary".into(),
                role: ModelMessageRoleV1::System,
                content: "Earlier work was summarized.".into(),
                tool_calls: vec![],
                tool_call_id: None,
                reasoning_content: None,
            };
            source.push(
                canonical_session_record(
                    "event-legacy-compaction",
                    SessionRecordType::Compaction,
                    "active-input",
                    Some("input-turn".into()),
                    Some(run_id.into()),
                    3,
                    json!({
                        "compactionId": "old-compaction",
                        "summaryMessageId": summary.message_id,
                        "summaryMarkdown": summary.content,
                        "firstKeptMessageId": legacy.message_id,
                        "createdReason": "context_pressure_threshold_reached",
                        "contextObservations": [
                            ModelObservationV1::ContextMessage { message: summary },
                            ModelObservationV1::ContextMessage { message: legacy.clone() },
                            ModelObservationV1::ContextMessage { message: user.clone() },
                        ],
                    }),
                )
                .unwrap(),
            );
        }
        source.push(
            sealed_assistant_message_record(
                "active-input",
                "input-turn",
                run_id,
                "Earlier answer.",
                "done",
                3,
            )
            .unwrap(),
        );
        source.push(
            completed_agent_run_record("active-input", "input-turn", run_id, "final_response", 4)
                .unwrap(),
        );
        source.extend(
            crate::session::started_agent_run_records(
                "active-input",
                "next-turn",
                "next-run",
                "Next question",
                5,
            )
            .unwrap(),
        );
        let openings = HashSet::from([("next-run".into(), "next-turn".into())]);
        let fork =
            SessionFork::before_latest_user_turn("active-input", &source, &openings).unwrap();
        let child = match (compacted, replay, recover_output) {
            (true, _, _) => "compacted-fork",
            (_, true, _) => "fork-with-quotation-replay",
            (_, _, true) => "fork-with-output-recovery",
            _ => "legacy-fork",
        };
        let history = fork.rebase(child).unwrap();
        let raw = history
            .records
            .iter()
            .rev()
            .find(|record| record.event_type == SessionRecordType::ModelRequestStarted)
            .unwrap();
        let observed_context = compacted_context_tests::observed_context(raw);
        let quoted_messages = observed_context
            .iter()
            .filter(|message| message.content == quote)
            .collect::<Vec<_>>();
        assert_eq!(
            quoted_messages.len(),
            2,
            "fork keeps the historical request"
        );
        let legacy_index = usize::from(recover_output);
        assert!(quoted_messages[legacy_index]
            .message_id
            .starts_with("evt_v1_message:sha256:"));

        let restored =
            crate::session::restore_runtime_snapshot_from_session_records(child, &history.records)
                .unwrap();
        SessionManager::new(store.clone())
            .save_session(&restored)
            .unwrap();
        let request = engine
            .build_generate_driver_request(child, "new-turn", "Follow up", 0)
            .unwrap();
        let prepared = &request.prepared_prompt;
        assert!(prepared
            .system_prompt
            .as_deref()
            .unwrap()
            .ends_with("# Agent Prompt\n\nUse the replacement prompt."));
        let kept = prepared
            .messages
            .iter()
            .filter(|message| message.content == quote)
            .collect::<Vec<_>>();
        if replay {
            let retained = kept
                .iter()
                .map(|message| message.message_id.as_str())
                .collect::<HashSet<_>>();
            assert_eq!(
                retained,
                quoted_messages
                    .iter()
                    .map(|message| message.message_id.as_str())
                    .collect()
            );
        } else {
            assert_eq!(
                kept.len(),
                1,
                "only the user-authored quotation is included"
            );
            assert_eq!(
                kept[0].message_id,
                quoted_messages[1 - legacy_index].message_id
            );
        }
        if compacted {
            assert!(prepared
                .messages
                .iter()
                .any(|message| message.content == "Earlier work was summarized."));
        }
    }
}

#[tokio::test]
async fn forked_agent_prompt_replay_recognizes_a_durable_host_event_anchor() {
    use crate::model::prepared_prompt::{ModelMessageRoleV1, ModelMessageV1};
    use crate::session::host_event_input::host_event_input_record;

    let session_id = "active-input";
    let run_id = "input-run";
    let notification = native_input("forked-notification");
    let store = AgentRuntimeTestStore::new();
    let engine = AgentRuntime::new_for_test(
        store.clone(),
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            ..Default::default()
        },
    );
    let model = IntakeModelClient {
        requests: Mutex::new(vec![]),
        control: None,
    };
    let mut run = input_run(session_id);
    run.agent_run_identity = Some(input_identity());
    run.initial_input = AgentRunInitialInput::HostEvent(notification.clone());
    let mut records =
        vec![host_event_input_record(session_id, "input-turn", run_id, &notification, 1).unwrap()];
    let old_body =
        "# Instructions for this Agent\n\n<INSTRUCTIONS>\nOld hosted prompt.\n</INSTRUCTIONS>";
    engine
        .process_turn_loop_online_with_model_client_stream_cancellable_and_tool_safe_point_async(
            run,
            &model,
            &StaticModelSessionConfigStore { config: Some(ModelSessionConfig::default()) },
            &mut |_| {},
            &|| Ok(None),
            &mut |point| {
                if let ToolSafePoint::ModelRequestStarted(mut started) = point {
                    let anchor = started.observations.iter().position(|observation| matches!(
                        observation,
                        ModelObservationV1::ContextMessage { message } if message.message_id == notification.message_id
                    )).expect("native host notification must anchor the request");
                    started.observations.insert(anchor, ModelObservationV1::ContextMessage {
                        message: ModelMessageV1 {
                            message_id: format!("evt_v1_message:sha256:{}", "b".repeat(64)),
                            role: ModelMessageRoleV1::User,
                            content: old_body.into(),
                            tool_calls: vec![],
                            tool_call_id: None,
                            reasoning_content: None,
                        },
                    });
                    started.provider_prompt_cache_key = legacy_prompt_cache_key(&started, Some(old_body));
                    let mut request_records = canonical_model_request_started_records(run_id, &started, 2)?;
                    request_records[0].event_id = format!("evt_v1_fork_event:sha256:{}", "c".repeat(64));
                    records.extend(request_records);
                }
                Ok(())
            },
        )
        .await
        .unwrap();
    let snapshot =
        crate::session::restore_runtime_snapshot_from_session_records(session_id, &records)
            .unwrap();
    SessionManager::new(store).save_session(&snapshot).unwrap();
    let request = engine
        .build_generate_driver_request(session_id, "follow-up", "Follow up", 0)
        .unwrap();
    assert!(request
        .prepared_prompt
        .messages
        .iter()
        .any(|message| message.message_id == notification.message_id));
    assert!(request
        .prepared_prompt
        .messages
        .iter()
        .all(|message| message.content != old_body));
}

fn legacy_prompt_cache_key(
    started: &ModelRequestStartedV1,
    legacy_context: Option<&str>,
) -> Option<String> {
    let mut system = None;
    let mut tools = &[][..];
    for observation in &started.observations {
        match observation {
            ModelObservationV1::SystemPrompt { content } => system = Some(content.as_str()),
            ModelObservationV1::ToolCatalog { tool_definitions } => tools = tool_definitions,
            _ => {}
        }
    }
    build_provider_prompt_cache_key(
        system,
        tools,
        None,
        None,
        legacy_context.map(stable_text_hash).as_deref(),
        true,
    )
    .unwrap()
}
