use super::*;
use crate::model::prepared_prompt::{ModelMessageRoleV1, ModelMessageV1};
use crate::session::{restore_runtime_snapshot_from_session_records, SessionLogRecord};

fn recovery_tool_facts(session: &SessionStateSnapshot, run: &str) -> Vec<SessionLogRecord> {
    let mut records = Vec::new();
    for (index, message) in session.messages.iter().enumerate() {
        let Some(ModelMessageSemanticsV1::ToolResult {
            tool_call_id,
            tool_name,
            ..
        }) = session.model_semantics.get(&message.message_id)
        else {
            continue;
        };
        let call = ToolCallEnvelope {
            id: tool_call_id.clone(),
            name: tool_name.clone(),
            args_json: "{}".into(),
        };
        let turn = format!("accepted-tool-{index}");
        records.push(
            canonical_tool_call_record(
                &session.session_id,
                &turn,
                run,
                &call,
                "centaeris.builtin",
                &format!("sha256:{}", "0".repeat(64)),
                "fixture",
                index as i64 + 2,
            )
            .unwrap(),
        );
        let result = ToolExecutionResult {
            tool_call_id: call.id.clone(),
            tool_name: call.name.clone(),
            status: "ok".into(),
            content: message.content.clone(),
            details: json!({}),
            facts: vec![],
            error: None,
            started_at_ms: 2,
            completed_at_ms: 3,
            latency_ms: 1,
            parallel_group: None,
            transition_reason: None,
        };
        records.push(
            canonical_tool_result_record(
                &session.session_id,
                &turn,
                run,
                &call,
                &result,
                index as i64 + 2,
            )
            .unwrap(),
        );
    }
    records
}

#[tokio::test]
async fn query_loop_canonical_main_recovery_keeps_compacted_chain_anchor_and_closed_batch() {
    for host_event in [false, true] {
        let session_id = if host_event {
            "recover-compacted-host"
        } else {
            "recover-compacted-user"
        };
        let run = "accepted-chain-run";
        let host = crate::session::host_event_input::HostEventInput::new(
            session_id,
            "accepted-event".into(),
            "opaque://approved".into(),
            "Continue the accepted objective.".into(),
        )
        .unwrap();
        let mut records = if host_event {
            vec![crate::session::host_event_input::host_event_input_record(
                session_id, "initial", run, &host, 1,
            )
            .unwrap()]
        } else {
            crate::session::started_agent_run_records(
                session_id,
                "initial",
                run,
                "  Continue the accepted objective. [image:manual-user-image]\n",
                1,
            )
            .unwrap()
            .to_vec()
        };
        // Use canonical accepted input facts to create the anchor, not test-invented metadata.
        let mut session =
            restore_runtime_snapshot_from_session_records(session_id, &records).unwrap();
        let anchor = session.messages[0].clone();
        assert!(crate::runtime::context_window::is_reliable_tool_chain_user_anchor(&anchor));
        let handler = MessageHandler::new(MessageHandlerConfig::default());
        for call in ["completed-old-a", "completed-old-b"] {
            append_prompt_test_tool_group(&handler, &mut session, &[call]);
            session.messages.last_mut().unwrap().content =
                "confirmed closed historical evidence ".repeat(700);
        }
        append_prompt_test_tool_group(
            &handler,
            &mut session,
            &["latest-parallel-a", "latest-parallel-b"],
        );
        records.extend(recovery_tool_facts(&session, run));
        handler.refresh_context_window(&mut session);
        let store = AgentRuntimeTestStore::new();
        let manager = SessionManager::new(store.clone());
        manager.save_session(&session).unwrap();
        let engine = AgentRuntime::new_for_test(store.clone(), large_context_compaction_config());
        let prepared = engine
            .build_generate_driver_request_with_async_driver_and_runtime_scope(
                session_id,
                "main-after-compaction",
                &mut TurnInput::ToolContinuation {
                    objective: "continue".into(),
                },
                10,
                PromptCompactionScopeV1::main(),
                None,
                None,
                &TestPromptCompactionAsyncDriver,
                None,
            )
            .await
            .unwrap();
        let saved = manager.load_or_create_session(session_id).unwrap();
        let stats: Value =
            serde_json::from_str(&saved.metadata["prompt_compaction_stats_json"]).unwrap();
        assert!(
            stats["decision"]["pressure"]["estimatedInputTokens"]
                .as_u64()
                .unwrap()
                >= stats["trigger_input_tokens"].as_u64().unwrap(),
            "fixture must reach real pressure"
        );
        let summary = saved
            .context_window
            .iter()
            .find(|message| {
                message.metadata.get("kind").map(String::as_str) == Some("context_compaction")
            })
            .expect("closed batches in the same accepted input must compact before recovery")
            .clone();
        assert!(prepared
            .prepared_prompt
            .messages
            .iter()
            .any(|message| message.message_id == anchor.message_id
                && message.content == anchor.content));
        let request = ModelClientRequest {
            session_id: prepared.session_id.clone(),
            turn_id: prepared.turn_id.clone(),
            loop_index: prepared.loop_index,
            provider_prompt_cache_key: prepared.provider_prompt_cache_key.clone(),
            provider_prompt_cache_retention: prepared.provider_prompt_cache_retention.clone(),
            system_prompt_manifest_json: prepared.system_prompt_manifest_json.clone(),
            compression_stats_json: prepared.compression_stats_json.clone(),
            context_token_estimate: prepared.context_token_estimate,
            prepared_prompt: prepared.prepared_prompt.clone(),
            session_config: ModelSessionConfig::default(),
        };
        let started = ModelRequestStartedV1::from_request(
            ModelRequestPurposeV1::Main,
            &request,
            prepared.observations.clone(),
            engine
                .agent_composition_environment()
                .unwrap()
                .resolve_request(&request)
                .unwrap(),
        )
        .unwrap();
        records.extend(canonical_model_request_started_records(run, &started, 100).unwrap());
        let committed_before = serde_json::to_vec(&records).unwrap();
        // This is the actual server/local canonical-main reducer, not a snapshot clone.
        let restored = restore_runtime_snapshot_from_session_records(session_id, &records).unwrap();
        let restored_anchor = restored
            .messages
            .iter()
            .find(|message| message.message_id == anchor.message_id)
            .unwrap();
        assert_eq!(restored_anchor.content, anchor.content);
        assert!(
            crate::runtime::context_window::is_reliable_tool_chain_user_anchor(restored_anchor)
        );
        if host_event {
            assert_eq!(
                crate::session::host_event_input::host_event_origin(session_id, restored_anchor)
                    .unwrap(),
                Some(host.clone())
            );
        } else {
            assert_eq!(
                restored_anchor
                    .metadata
                    .get(MESSAGE_SEMANTIC_KIND_META_KEY)
                    .map(String::as_str),
                Some(MESSAGE_SEMANTIC_USER_REQUEST)
            );
        }
        assert!(restored
            .messages
            .iter()
            .any(|message| message.message_id == summary.message_id
                && message.content == summary.content));
        assert!(restored.messages.iter().all(|message| !message
            .content
            .contains("confirmed closed historical evidence")));
        let reopened_store = AgentRuntimeTestStore::new();
        SessionManager::new(reopened_store.clone())
            .save_session(&restored)
            .unwrap();
        // With no compaction driver available, successful continuation proves no regenerated summary is required.
        let reopened = AgentRuntime::new_for_test(reopened_store, AgentRuntimeConfig::default());
        let continued = reopened
            .build_generate_driver_request_with_runtime_scope(
                session_id,
                "main-after-recovery",
                &TurnInput::ToolContinuation {
                    objective: "continue".into(),
                },
                11,
                PromptCompactionScopeV1::main(),
            )
            .unwrap();
        assert!(continued
            .prepared_prompt
            .messages
            .iter()
            .any(|message| message.message_id == summary.message_id
                && message.content == summary.content));
        assert_eq!(
            continued
                .prepared_prompt
                .messages
                .iter()
                .filter(|message| message.message_id == anchor.message_id)
                .count(),
            1
        );
        assert_eq!(
            continued
                .prepared_prompt
                .messages
                .iter()
                .filter_map(|message| message.tool_call_id.as_deref())
                .collect::<Vec<_>>(),
            vec!["latest-parallel-a", "latest-parallel-b"]
        );
        assert_eq!(
            serde_json::to_vec(&records).unwrap(),
            committed_before,
            "recovery must not append/replay accepted tool effects or regenerate compaction"
        );
        let mut manual_records = records.clone();
        let mut observations =
            crate::model::prepared_prompt::project_session_messages_to_model_messages(
                &saved,
                &saved.context_window,
            )
            .unwrap()
            .into_iter()
            .map(|message| ModelObservationV1::ContextMessage { message })
            .collect::<Vec<_>>();
        let tool_message_id = saved
            .context_window
            .iter()
            .find(|message| message.role == MessageRole::Tool)
            .unwrap()
            .message_id
            .clone();
        let tool_image = crate::model::prepared_prompt::ModelInputImageSourceRefV1::InputRef {
            input_ref: "manual-tool-image".into(),
            content_type: "image/png".into(),
            placeholder: "[tool image]".into(),
        };
        observations.push(ModelObservationV1::InputImage {
            image: crate::model::prepared_prompt::ModelInputImageObservationV1 {
                message_id: tool_message_id.clone(),
                source: tool_image.clone(),
            },
        });
        if !host_event {
            manual_records
                .iter_mut()
                .find(|record| record.event_type == SessionRecordType::UserMessage)
                .unwrap()
                .payload["attachments"] = json!([{
                "inputRef":"manual-user-image", "displayName":"input.png", "contentType":"image/png", "placeholder":"[image:manual-user-image]"
            }]);
            observations.push(ModelObservationV1::InputImage {
                image: crate::model::prepared_prompt::ModelInputImageObservationV1 {
                    message_id: anchor.message_id.clone(),
                    source: crate::model::prepared_prompt::ModelInputImageSourceRefV1::InputRef {
                        input_ref: "manual-user-image".into(),
                        content_type: "image/png".into(),
                        placeholder: "[image:manual-user-image]".into(),
                    },
                },
            });
        }
        let manual = crate::session::canonical_session_record(
            "manual-context-commit",
            SessionRecordType::Compaction,
            session_id,
            Some("manual-context-turn".into()),
            Some(run.into()),
            101,
            json!({
                "compactionId": summary.metadata["compaction_id"],
                "summaryMessageId": summary.message_id,
                "summaryMarkdown": summary.content,
                "firstKeptMessageId": summary.metadata.get("first_kept_message_id"),
                "createdReason": "context_pressure_threshold_reached",
                "contextObservations": observations,
            }),
        )
        .unwrap();
        manual_records.push(manual);
        let manual_restored =
            restore_runtime_snapshot_from_session_records(session_id, &manual_records).unwrap();
        assert_eq!(
            crate::model::prepared_prompt::project_session_messages_to_model_messages(
                &manual_restored,
                &manual_restored.context_window
            )
            .unwrap(),
            crate::model::prepared_prompt::project_session_messages_to_model_messages(
                &saved,
                &saved.context_window
            )
            .unwrap(),
            "manual context retains replay, causal anchor and the complete tool batch",
        );
        let tool_image_sources: Vec<crate::model::prepared_prompt::ModelInputImageSourceRefV1> =
            serde_json::from_str(
                &manual_restored
                    .messages
                    .iter()
                    .find(|message| message.message_id == tool_message_id)
                    .unwrap()
                    .metadata[crate::runtime::keys::metadata::MODEL_INPUT_IMAGE_SOURCES],
            )
            .unwrap();
        assert_eq!(tool_image_sources, vec![tool_image]);
        let manual_anchor = manual_restored
            .messages
            .iter()
            .find(|message| message.message_id == anchor.message_id)
            .unwrap();
        if host_event {
            assert_eq!(
                crate::session::host_event_input::host_event_origin(session_id, manual_anchor)
                    .unwrap(),
                Some(host)
            );
        } else {
            assert!(!manual_anchor
                .metadata
                .contains_key(crate::runtime::keys::metadata::MODEL_INPUT_IMAGES));
            let image_sources: Vec<crate::model::prepared_prompt::ModelInputImageSourceRefV1> =
                serde_json::from_str(
                    &manual_anchor.metadata
                        [crate::runtime::keys::metadata::MODEL_INPUT_IMAGE_SOURCES],
                )
                .unwrap();
            assert_eq!(image_sources.len(), 1);
        }
    }
}

#[derive(Debug)]
struct RecoveryFinalModel {
    requests: AtomicUsize,
}
impl ModelClient for RecoveryFinalModel {
    fn generate<'a>(
        &'a self,
        _request: &'a ModelClientRequest,
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(async move {
            self.requests.fetch_add(1, Ordering::SeqCst);
            Ok(ModelClientResponse {
                request_timings: None,
                generate_result: GenerateResult {
                    content: "continuation accepted".into(),
                    tool_calls: vec![],
                    continuation_reasoning_content: None,
                    reasoning_content: None,
                    input_tokens: None,
                    total_tokens: None,
                    prompt_cache_hit_tokens: None,
                    prompt_cache_miss_tokens: None,
                },
                provider_request_id: None,
                provider_latency_ms: None,
                provider_attempts: 1,
            })
        })
    }
}

#[tokio::test]
async fn query_loop_async_compaction_and_main_share_one_durable_boundary_before_provider_call() {
    let session_id = "async-compaction-canonical-boundary";
    let store = AgentRuntimeTestStore::new();
    let manager = SessionManager::new(store.clone());
    manager
        .save_session(&model_prompt_compaction_session(session_id))
        .unwrap();
    let engine_config = AgentRuntimeConfig {
        model_context_tokens: 11000,
        model_max_output_tokens: 1024,
        prompt_compaction_trigger_headroom_tokens: u32::MAX,
        prompt_compaction_user_replay_tokens: 30,
        prompt_compaction_summary_max_tokens: 1024,
        ..Default::default()
    };
    let engine = AgentRuntime::new_for_test(store.clone(), engine_config);
    let model = RecoveryFinalModel {
        requests: AtomicUsize::new(0),
    };
    let config = StaticModelSessionConfigStore {
        config: Some(ModelSessionConfig::default()),
    };
    let composition = engine.agent_composition_environment().unwrap();
    let mut sequence = AgentRunSessionState::new(session_id, "accepted-run").unwrap();
    let durable = Mutex::new(Vec::new());
    let lost_ack = AtomicBool::new(true);
    let conflict_ack = AtomicBool::new(true);
    let observed_starts = Mutex::new(Vec::new());
    let mut commit = |point| {
        if let ToolSafePoint::ModelRequestStarted(started) = point {
            observed_starts.lock().unwrap().push(started.clone());
            let expected = engine.compaction_ack_snapshot(
                started.prompt_compaction.as_deref(),
                started.request_id(),
            )?;
            let mut candidate = sequence.clone();
            let records = candidate.record_model_request_started(&started, 100)?;
            if started.purpose() == ModelRequestPurposeV1::Main {
                assert_eq!(
                    model.requests.load(Ordering::SeqCst),
                    1,
                    "only summary provider call may precede main durable acknowledgment"
                );
                let types = records
                    .iter()
                    .map(|record| record.event.event_type)
                    .collect::<Vec<_>>();
                if lost_ack.load(Ordering::SeqCst) {
                    assert_eq!(
                        types,
                        vec![
                            SessionRecordType::Compaction,
                            SessionRecordType::ModelRequestStarted
                        ],
                        "async summary and observing main must commit together"
                    );
                    assert_eq!(
                        records[0].event.payload["summaryMarkdown"],
                        "continuation accepted"
                    );
                } else {
                    assert_eq!(
                        types,
                        vec![SessionRecordType::ModelRequestStarted],
                        "ack loss retry must not duplicate committed compaction"
                    );
                }
            }
            durable.lock().unwrap().extend(records);
            sequence = candidate;
            if started.purpose() == ModelRequestPurposeV1::Main
                && lost_ack.swap(false, Ordering::SeqCst)
            {
                return Err("canonical_batch_commit_ack_lost".into());
            }
            if started.purpose() == ModelRequestPurposeV1::Main
                && conflict_ack.swap(false, Ordering::SeqCst)
            {
                let mut future = manager.load_or_create_session(session_id)?;
                future
                    .metadata
                    .insert("future_controller_fact".into(), "preserve".into());
                manager.save_session(&future)?;
            }
            engine.acknowledge_compaction_after_safe_point(
                started.prompt_compaction.as_deref(),
                expected.as_ref(),
            )?;
        }
        Ok(())
    };
    let dispatcher = ToolSafePointDispatcher {
        sink: Mutex::new(&mut commit),
    };
    let driver = ModelClientGenerateDriver::new_with_tool_safe_point(
        &model,
        &config,
        &dispatcher,
        &composition,
        Some("accepted-run"),
    );
    let prepare = || TurnInput::UserMessage("Continue the approved task.".into());
    let request = engine
        .build_generate_driver_request_with_async_driver_and_runtime_scope(
            session_id,
            "main-with-summary",
            &mut prepare(),
            0,
            PromptCompactionScopeV1::main(),
            None,
            Some(&dispatcher),
            &driver,
            None,
        )
        .await
        .unwrap();
    assert_eq!(
        model.requests.load(Ordering::SeqCst),
        1,
        "summary must be generated by actual ModelClientGenerateDriver"
    );
    let pending = manager.load_or_create_session(session_id).unwrap();
    let pending_receipt = super::super::prompt_compaction_commit::active_commit(&pending)
        .unwrap()
        .expect("successful summary has a durable source identity");
    assert!(!pending_receipt.acknowledged);
    let pending_value = serde_json::to_value(&pending).unwrap();
    let blocked = engine
        .compact_session_online_with_model_client_and_tool_safe_point_async(
            session_id,
            "manual-cannot-hide-pending",
            &model,
            &config,
            &mut |_| Err("must not dispatch".into()),
        )
        .await
        .unwrap_err();
    assert!(
        blocked.contains("manual compaction cannot replace an unacknowledged automatic summary")
    );
    assert!(
        serde_json::to_value(manager.load_or_create_session(session_id).unwrap()).unwrap()
            == pending_value,
        "refused manual compaction must preserve the snapshot"
    );
    assert_eq!(model.requests.load(Ordering::SeqCst), 1);
    {
        let mut fenced = |_: ToolSafePoint| Err("task_controller_fenced".into());
        let fence_dispatcher = ToolSafePointDispatcher {
            sink: Mutex::new(&mut fenced),
        };
        let fence_driver = ModelClientGenerateDriver::new_with_tool_safe_point(
            &model,
            &config,
            &fence_dispatcher,
            &composition,
            Some("accepted-run"),
        );
        assert!(fence_driver
            .generate_next_async(&request)
            .await
            .unwrap_err()
            .message
            .contains("task_controller_fenced"));
        assert_eq!(model.requests.load(Ordering::SeqCst), 1);
        assert!(
            !super::super::prompt_compaction_commit::active_commit(
                &manager.load_or_create_session(session_id).unwrap()
            )
            .unwrap()
            .unwrap()
            .acknowledged
        );
        let foreign_driver = ModelClientGenerateDriver::new_with_tool_safe_point(
            &model,
            &config,
            &fence_dispatcher,
            &composition,
            Some("foreign-run"),
        );
        let error = engine
            .build_generate_driver_request_with_async_driver_and_runtime_scope(
                session_id,
                "foreign-run-main",
                &mut TurnInput::UserMessage("New Run cannot hide pending summary.".into()),
                0,
                PromptCompactionScopeV1::main(),
                None,
                Some(&fence_dispatcher),
                &foreign_driver,
                None,
            )
            .await
            .unwrap_err();
        assert!(error.contains("unacknowledged compaction receipt belongs to another AgentRun"));
        assert_eq!(model.requests.load(Ordering::SeqCst), 1);
    }
    let error = driver.generate_next_async(&request).await.unwrap_err();
    assert!(error.message.contains("canonical_batch_commit_ack_lost"));
    assert_eq!(
        model.requests.load(Ordering::SeqCst),
        1,
        "no main provider call after unacknowledged batch"
    );
    let retry = engine
        .build_generate_driver_request_with_async_driver_and_runtime_scope(
            session_id,
            "main-with-summary",
            &mut prepare(),
            0,
            PromptCompactionScopeV1::main(),
            None,
            Some(&dispatcher),
            &driver,
            None,
        )
        .await
        .unwrap();
    assert_eq!(
        model.requests.load(Ordering::SeqCst),
        1,
        "repeated preparation must reuse the persisted summary"
    );
    let retry_receipt = retry.prompt_compaction.as_ref().unwrap();
    assert_eq!(retry_receipt.event.event_id, pending_receipt.event.event_id);
    assert_eq!(retry_receipt.event.at_ms, pending_receipt.event.at_ms);
    assert_eq!(
        retry_receipt.source.request_id,
        pending_receipt.source.request_id
    );
    let conflict = driver.generate_next_async(&retry).await.unwrap_err();
    assert!(conflict
        .message
        .contains("snapshot changed after safe point"));
    assert_eq!(
        model.requests.load(Ordering::SeqCst),
        1,
        "CAS conflict must block the main provider"
    );
    assert_eq!(
        manager.load_or_create_session(session_id).unwrap().metadata["future_controller_fact"],
        "preserve"
    );
    driver.generate_next_async(&retry).await.unwrap();
    assert_eq!(model.requests.load(Ordering::SeqCst), 2);
    let acknowledged = manager.load_or_create_session(session_id).unwrap();
    assert!(
        super::super::prompt_compaction_commit::active_commit(&acknowledged)
            .unwrap()
            .unwrap()
            .acknowledged
    );
    {
        let records = durable.lock().unwrap();
        assert_eq!(
            records
                .iter()
                .filter(|record| record.event.event_type == SessionRecordType::Compaction)
                .count(),
            1
        );
        assert_eq!(
            records
                .iter()
                .filter(
                    |record| record.event.event_type == SessionRecordType::ModelRequestStarted
                        && record.event.payload["purpose"] == "compaction"
                )
                .count(),
            1
        );
        let mut replayed = AgentRunSessionState::new(session_id, "accepted-run").unwrap();
        for record in records.iter() {
            replayed.restore(record.clone()).unwrap();
        }
        let starts = observed_starts.lock().unwrap();
        let started = starts.last().unwrap();
        let canonical_records = records
            .iter()
            .map(|record| record.event.clone())
            .collect::<Vec<_>>();
        let mut reconstructed =
            restore_runtime_snapshot_from_session_records(session_id, &canonical_records).unwrap();
        let receipt = started.prompt_compaction.as_ref().unwrap();
        assert!(
            super::super::prompt_compaction_commit::active_commit(&reconstructed)
                .unwrap()
                .is_none()
        );
        assert!(
            super::super::prompt_compaction_commit::matches_reconstructed_main_proof(
                &mut reconstructed,
                started.request_id(),
                receipt
            )
            .unwrap(),
            "nonadjacent idempotent receipt must be proven by canonical source and current main"
        );
        assert!(
            !super::super::prompt_compaction_commit::matches_reconstructed_main_proof(
                &mut reconstructed,
                "another-main-request",
                receipt
            )
            .unwrap()
        );
        let original_context = std::mem::replace(
            &mut reconstructed.context_window[0].content,
            "changed model-visible context".into(),
        );
        assert!(
            !super::super::prompt_compaction_commit::matches_reconstructed_main_proof(
                &mut reconstructed,
                started.request_id(),
                receipt,
            )
            .unwrap(),
            "persistence normalization must not hide a changed model-visible context"
        );
        reconstructed.context_window[0].content = original_context;
        reconstructed.metadata.insert(
            "future_controller_fact".into(),
            "same-body-new-state".into(),
        );
        assert!(
        !super::super::prompt_compaction_commit::matches_reconstructed_main_proof(
            &mut reconstructed,
            started.request_id(),
            receipt
        )
        .unwrap(),
        "same messages with future controller metadata must never satisfy the reconstruction proof"
    );
        assert_eq!(
            replayed
                .record_model_request_started(started, 201)
                .unwrap()
                .iter()
                .map(|record| record.event.event_type)
                .collect::<Vec<_>>(),
            vec![SessionRecordType::ModelRequestStarted],
            "replayed authority must reconcile the identical compaction receipt"
        );
        for field in ["request", "turn", "prompt"] {
            let mut invalid = started.clone();
            let source = &mut invalid.prompt_compaction.as_mut().unwrap().source;
            match field {
                "request" => source.request_id.push_str("wrong"),
                "turn" => source.request_turn_id.push_str("wrong"),
                _ => source.prompt_sha256.push_str("wrong"),
            }
            assert!(replayed
                .record_model_request_started(&invalid, 202)
                .unwrap_err()
                .contains("not durably bound"));
        }
    }
    let other_model = RecoveryFinalModel {
        requests: AtomicUsize::new(0),
    };
    let mut accept_new = |point| {
        if let ToolSafePoint::ModelRequestStarted(started) = point {
            assert!(
                started.prompt_compaction.is_none(),
                "new Run observes acknowledged old summary without changing its attribution"
            );
            let mut new_run = AgentRunSessionState::new(session_id, "next-run").unwrap();
            new_run.record_model_request_started(&started, 200)?;
        }
        Ok(())
    };
    let new_dispatcher = ToolSafePointDispatcher {
        sink: Mutex::new(&mut accept_new),
    };
    let new_driver = ModelClientGenerateDriver::new_with_tool_safe_point(
        &other_model,
        &config,
        &new_dispatcher,
        &composition,
        Some("next-run"),
    );
    let error = new_driver.generate_next_async(&request).await.unwrap_err();
    assert!(error
        .message
        .contains("unacknowledged compaction receipt belongs to another AgentRun"));
    assert_eq!(other_model.requests.load(Ordering::SeqCst), 0);
    let accepted = engine
        .build_generate_driver_request_with_async_driver_and_runtime_scope(
            session_id,
            "next-run-main",
            &mut TurnInput::UserMessage("Next accepted objective.".into()),
            0,
            PromptCompactionScopeV1::main(),
            None,
            Some(&new_dispatcher),
            &new_driver,
            None,
        )
        .await
        .unwrap();
    new_driver.generate_next_async(&accepted).await.unwrap();
    assert_eq!(other_model.requests.load(Ordering::SeqCst), 1);
}

#[tokio::test]
async fn query_loop_manual_compaction_preserves_its_bool_contract_without_automatic_pending_receipt(
) {
    let session_id = "manual-summary-followed-by-new-run";
    let store = AgentRuntimeTestStore::new();
    let manager = SessionManager::new(store.clone());
    let mut original = model_prompt_compaction_session(session_id);
    let old_prompt_body = "Superseded Agent Prompt instructions.";
    let legacy = ChatMessage {
        message_id: format!("msg:{session_id}:old-turn:agent_instructions"),
        role: MessageRole::User,
        content: format!(
            "# Instructions for this Agent\n\n<INSTRUCTIONS>\n{old_prompt_body}\n</INSTRUCTIONS>"
        ),
        created_at_ms: 1,
        metadata: JsonMap::new(),
    };
    original
        .model_semantics
        .insert(legacy.message_id.clone(), ModelMessageSemanticsV1::Plain);
    original.messages.insert(0, legacy);
    refresh_session_context_window(&mut original);
    manager.save_session(&original).unwrap();
    let engine = AgentRuntime::new_for_test(
        store,
        AgentRuntimeConfig {
            model_context_tokens: 11000,
            model_max_output_tokens: 1024,
            prompt_compaction_summary_max_tokens: 1024,
            ..Default::default()
        },
    );
    let model = RecoveryFinalModel {
        requests: AtomicUsize::new(0),
    };
    let config = StaticModelSessionConfigStore {
        config: Some(ModelSessionConfig::default()),
    };
    let old_run =
        Mutex::new(AgentRunSessionState::new(session_id, "existing-finished-run").unwrap());
    let records = Mutex::new(Vec::new());
    let compacted = engine
        .compact_session_online_with_model_client_and_event_sink_async(
            session_id,
            "manual-request",
            &model,
            &config,
            &mut |point| {
                let ToolSafePoint::ModelRequestStarted(started) = point else {
                    return Err("unexpected manual safe point".into());
                };
                assert_eq!(started.purpose(), ModelRequestPurposeV1::Compaction);
                assert!(started.observations.iter().all(|observation| !matches!(
                    observation,
                    ModelObservationV1::CompactionPrompt { message }
                        if message.content.contains(old_prompt_body)
                )));
                records.lock().unwrap().extend(
                    old_run
                        .lock()
                        .unwrap()
                        .record_model_request_started(&started, 100)?
                        .into_iter()
                        .map(|record| record.event),
                );
                Ok(())
            },
            &mut |event| {
                if let Some(record) = old_run.lock().unwrap().record_runtime_event(&event)? {
                    records.lock().unwrap().push(record.event);
                }
                Ok(())
            },
        )
        .await
        .unwrap();
    assert!(compacted);
    assert_eq!(model.requests.load(Ordering::SeqCst), 1);
    let saved = manager.load_or_create_session(session_id).unwrap();
    assert!(saved.context_window.iter().any(|message| message
        .metadata
        .get("kind")
        .map(String::as_str)
        == Some("context_compaction")));
    assert!(
        super::super::prompt_compaction_commit::active_commit(&saved)
            .unwrap()
            .is_none(),
        "manual does not claim the automatic durable receipt protocol"
    );
    let restored =
        restore_runtime_snapshot_from_session_records(session_id, &records.lock().unwrap())
            .unwrap();
    assert_eq!(
        crate::model::prepared_prompt::project_session_messages_to_model_messages(
            &restored,
            &restored.context_window,
        )
        .unwrap(),
        crate::model::prepared_prompt::project_session_messages_to_model_messages(
            &saved,
            &saved.context_window,
        )
        .unwrap(),
        "canonical manual context restores the exact committed model messages",
    );
    manager.save_session(&restored).unwrap();
    let mut new_run = AgentRunSessionState::new(session_id, "next-accepted-run").unwrap();
    let mut commit = |point| {
        if let ToolSafePoint::ModelRequestStarted(started) = point {
            assert!(started.prompt_compaction.is_none());
            new_run.record_model_request_started(&started, 101)?;
        }
        Ok(())
    };
    let dispatcher = ToolSafePointDispatcher {
        sink: Mutex::new(&mut commit),
    };
    let composition = engine.agent_composition_environment().unwrap();
    let driver = ModelClientGenerateDriver::new_with_tool_safe_point(
        &model,
        &config,
        &dispatcher,
        &composition,
        Some("next-accepted-run"),
    );
    let request = engine
        .build_generate_driver_request_with_async_driver_and_runtime_scope(
            session_id,
            "next-accepted-turn",
            &mut TurnInput::UserMessage("Continue after manual compaction.".into()),
            0,
            PromptCompactionScopeV1::main(),
            None,
            Some(&dispatcher),
            &driver,
            None,
        )
        .await
        .unwrap();
    assert!(request
        .prepared_prompt
        .messages
        .iter()
        .any(|message| message.content == "continuation accepted"));
    driver.generate_next_async(&request).await.unwrap();
    assert_eq!(model.requests.load(Ordering::SeqCst), 2);

    manager.save_session(&original).unwrap();
    let before_failure =
        serde_json::to_value(manager.load_or_create_session(session_id).unwrap()).unwrap();
    let rejected = engine
        .compact_session_online_with_model_client_and_event_sink_async(
            session_id,
            "manual-commit-fails",
            &model,
            &config,
            &mut |_| Ok(()),
            &mut |_| Err("manual context commit failed".into()),
        )
        .await
        .unwrap_err();
    assert_eq!(rejected, "manual context commit failed");
    assert_eq!(
        serde_json::to_value(manager.load_or_create_session(session_id).unwrap()).unwrap(),
        before_failure,
        "failed manual fact commit must not replace the saved context",
    );

    let mut newer = original.clone();
    newer.messages.push(ChatMessage {
        message_id: "concurrent-user-input".into(),
        role: MessageRole::User,
        content: "User input accepted after manual context commit.".into(),
        created_at_ms: 102,
        metadata: JsonMap::new(),
    });
    newer.model_semantics.insert(
        "concurrent-user-input".into(),
        ModelMessageSemanticsV1::Plain,
    );
    refresh_session_context_window(&mut newer);
    let canonical_newer = crate::session::history::prepare_session_snapshot_write(
        &serde_json::to_string(&newer).unwrap(),
    )
    .unwrap();
    let conflict = engine
        .compact_session_online_with_model_client_and_event_sink_async(
            session_id,
            "manual-cache-conflict",
            &model,
            &config,
            &mut |_| Ok(()),
            &mut |_| manager.save_session(&newer),
        )
        .await
        .unwrap_err();
    assert_eq!(
        conflict,
        "manual compaction snapshot changed before cache commit"
    );
    assert_eq!(
        serde_json::to_value(manager.load_or_create_session(session_id).unwrap()).unwrap(),
        serde_json::from_str::<Value>(canonical_newer.snapshot_json()).unwrap(),
        "manual compaction must preserve a newer snapshot written after its fact commit",
    );
}

#[tokio::test]
async fn compaction_rebuilds_ordered_host_messages_against_the_new_context() {
    struct RunReplayDriver {
        context: &'static str,
        projections: Mutex<Vec<Vec<String>>>,
    }

    impl AsyncGenerateDriver for RunReplayDriver {
        fn prepare_main_messages(
            &self,
            messages: &[ModelMessageV1],
        ) -> Result<Option<Vec<ModelMessageV1>>, String> {
            self.projections.lock().unwrap().push(
                messages
                    .iter()
                    .map(|message| message.message_id.clone())
                    .collect(),
            );
            let mut messages = messages.to_vec();
            messages.push(ModelMessageV1 {
                message_id: "example-request-context".into(),
                role: ModelMessageRoleV1::User,
                content: self.context.into(),
                tool_calls: Vec::new(),
                tool_call_id: None,
                reasoning_content: None,
            });
            Ok(Some(messages))
        }

        fn durable_agent_run_id(&self) -> Option<&str> {
            Some("current-run")
        }

        fn generate_next_async<'a>(
            &'a self,
            request: &'a GenerateDriverRequest,
        ) -> GenerateDriverFuture<'a, GenerateDriverOutcome> {
            TestPromptCompactionAsyncDriver.generate_next_async(request)
        }

        fn generate_prompt_compaction_summary_async<'a>(
            &'a self,
            request: &'a ModelCompactionSummaryCandidateRequest,
        ) -> GenerateDriverPromptCompactionFuture<'a> {
            TestPromptCompactionAsyncDriver.generate_prompt_compaction_summary_async(request)
        }
    }

    let (session_id, run, turn) = ("replayed-material", "current-run", "initial-turn");
    let user = "Repeat exactly this question.";
    let context = "Context appended to the model request.";
    let mut records = crate::session::started_agent_run_records(
        session_id,
        "earlier-turn",
        "earlier-run",
        user,
        1,
    )
    .unwrap()
    .to_vec();
    records.push(
        crate::session::sealed_assistant_message_record(
            session_id,
            "earlier-turn",
            "earlier-run",
            "Answer",
            "done",
            2,
        )
        .unwrap(),
    );
    records.push(
        crate::session::completed_agent_run_record(
            session_id,
            "earlier-turn",
            "earlier-run",
            "final_response",
            3,
        )
        .unwrap(),
    );
    records
        .extend(crate::session::started_agent_run_records(session_id, turn, run, user, 4).unwrap());
    records.push(
        crate::session::turn_supplement_record(
            session_id,
            "steer-turn",
            run,
            "steer-1",
            "Follow this later clarification.",
            5,
        )
        .unwrap(),
    );
    let mut session = restore_runtime_snapshot_from_session_records(session_id, &records).unwrap();
    let handler = MessageHandler::new(MessageHandlerConfig::default());
    for call in ["large-old-a", "large-old-b"] {
        append_prompt_test_tool_group(&handler, &mut session, &[call]);
        session.messages.last_mut().unwrap().content =
            "confirmed closed historical evidence ".repeat(700);
    }
    append_prompt_test_tool_group(&handler, &mut session, &["latest"]);
    records.extend(recovery_tool_facts(&session, run));
    handler.refresh_context_window(&mut session);
    let store = AgentRuntimeTestStore::new();
    let manager = SessionManager::new(store.clone());
    manager.save_session(&session).unwrap();

    let mut config = large_context_compaction_config();
    let driver = RunReplayDriver {
        context,
        projections: Mutex::new(Vec::new()),
    };
    let engine = AgentRuntime::new_for_test(store, config.clone());
    let mut continuation = TurnInput::ToolContinuation {
        objective: "continue".into(),
    };
    let prepared = engine
        .build_generate_driver_request_with_async_driver_and_runtime_scope(
            session_id,
            "compacted-turn",
            &mut continuation,
            10,
            PromptCompactionScopeV1::main(),
            None,
            None,
            &driver,
            None,
        )
        .await
        .unwrap();
    let saved = manager.load_or_create_session(session_id).unwrap();
    let replay_for = |source_id: &str| {
        saved
            .context_window
            .iter()
            .find(|message| {
                crate::model::prompt::compaction::user_replay_source(message) == Some(source_id)
            })
            .expect("compaction kept the source only as a replay")
            .message_id
            .as_str()
    };
    let earlier_replay = replay_for("message:earlier-turn:user");
    let current_replay = replay_for("message:initial-turn:user");
    let messages = &prepared.prepared_prompt.messages;
    assert!(messages
        .iter()
        .all(|message| message.message_id != "message:initial-turn:user"));
    assert!(messages
        .iter()
        .any(|message| message.message_id == earlier_replay && message.content == user));
    let current = messages
        .iter()
        .position(|message| message.message_id == current_replay)
        .unwrap();
    assert_eq!(messages[current].content, user);
    assert_eq!(messages.last().unwrap().content, context);
    let projections = driver.projections.into_inner().unwrap();
    let [initial, rebuilt] = projections.as_slice() else {
        panic!("expected initial and post-compaction projections");
    };
    assert!(initial.iter().any(|id| id == "message:initial-turn:user"));
    assert!(rebuilt.iter().any(|id| id == current_replay));
    let request = ModelClientRequest {
        session_id: prepared.session_id.clone(),
        turn_id: prepared.turn_id.clone(),
        loop_index: prepared.loop_index,
        provider_prompt_cache_key: prepared.provider_prompt_cache_key.clone(),
        provider_prompt_cache_retention: prepared.provider_prompt_cache_retention.clone(),
        system_prompt_manifest_json: prepared.system_prompt_manifest_json.clone(),
        compression_stats_json: prepared.compression_stats_json.clone(),
        context_token_estimate: prepared.context_token_estimate,
        prepared_prompt: prepared.prepared_prompt,
        session_config: ModelSessionConfig::default(),
    };
    let mut started = ModelRequestStartedV1::from_request(
        ModelRequestPurposeV1::Main,
        &request,
        prepared.observations,
        engine
            .agent_composition_environment()
            .unwrap()
            .resolve_request(&request)
            .unwrap(),
    )
    .unwrap();
    started.request_only_message_ids = prepared.request_only_message_ids;
    records.extend(canonical_model_request_started_records(run, &started, 100).unwrap());
    let recovered =
        crate::session::recovery::recover_session_records(session_id, &records).unwrap();
    assert!(recovered
        .snapshot
        .messages
        .iter()
        .all(|message| message.content != context));
    let reopened_store = AgentRuntimeTestStore::new();
    SessionManager::new(reopened_store.clone())
        .save_session(&recovered.snapshot)
        .unwrap();
    config.enable_prompt_compaction = false;
    let reopened = AgentRuntime::new_for_test(reopened_store, config);
    let continued = reopened
        .build_generate_driver_request_with_async_driver_and_runtime_scope(
            session_id,
            "recovered-turn",
            &mut continuation,
            11,
            PromptCompactionScopeV1::main(),
            None,
            None,
            &TestPromptCompactionAsyncDriver,
            None,
        )
        .await
        .unwrap();
    let messages = continued.prepared_prompt.messages;
    let current = messages
        .iter()
        .position(|message| message.message_id == current_replay)
        .unwrap();
    assert_eq!(messages[current].content, user);
    assert!(messages.iter().all(|message| message.content != context));
}
