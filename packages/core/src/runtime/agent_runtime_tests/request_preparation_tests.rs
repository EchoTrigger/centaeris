use super::*;
use crate::execution::{
    run_policy_scoped_execution_file_system_operation, ExecutionCancellationProbe,
    ExecutionCommandRequest, ExecutionError, ExecutionFileSystemError, ExecutionFileSystemOutput,
    ExecutionFileSystemRequest, ExecutionHostBinding, ExecutionHostCommandOutput,
    ExecutionHostHealth, ExecutionHostKind, ExecutionHostMode, ExecutionHostRunner,
    ExecutionHostStatus, ExecutionPolicy,
};
use crate::model::prepared_prompt::{ModelMessageRoleV1, ModelMessageV1, PreparedPromptV1};
use base64::Engine as _;

#[test]
fn admitted_inputs_project_once_per_turn_after_recovery() {
    assert_admitted_inputs_project_once(false);
}

#[test]
fn forked_admitted_inputs_project_once_after_replaying_a_later_request() {
    assert_admitted_inputs_project_once(true);
}

fn assert_admitted_inputs_project_once(legacy_fork: bool) {
    let session_id = "admitted-history";
    let body = "  Repeat this request.\n";
    let first = "first";
    let current = "current";
    let mut records =
        crate::session::started_agent_run_records(session_id, first, "run-first", body, 1)
            .unwrap()
            .to_vec();
    let engine = AgentRuntime::new_for_test(
        AgentRuntimeTestStore::new(),
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            ..Default::default()
        },
    );
    let driver_id = prompt_projection::driver_user_message_id(session_id, first);
    let driver_id = if legacy_fork {
        crate::session::stable_session_event_id("message", &[session_id, &driver_id])
    } else {
        driver_id
    };
    let envelope = "<environment_context>working directory</environment_context>";
    let prior_execution_context =
        "<environment_context>\n  <cwd>D:/previous/A&amp;B</cwd>\n  <bash>bash (old)</bash>\n</environment_context>";
    let context_id = format!("msg:{session_id}:{first}:execution_context");
    let context_id = if legacy_fork {
        crate::session::stable_session_event_id("message", &[session_id, &context_id])
    } else {
        context_id
    };
    let mut prior_messages = [
        (format!("message:{first}:user"), body),
        (
            crate::session::stable_session_event_id("message", &[session_id, "environment"]),
            envelope,
        ),
        (context_id.clone(), prior_execution_context),
        (driver_id, body.trim()),
    ]
    .into_iter()
    .map(|(message_id, content)| ModelMessageV1 {
        message_id,
        role: ModelMessageRoleV1::User,
        content: content.to_owned(),
        tool_calls: Vec::new(),
        tool_call_id: None,
        reasoning_content: None,
    })
    .collect::<Vec<_>>();
    let opening =
        observed_admitted_input_request(&engine, session_id, first, prior_messages.clone());
    let mut request_records =
        canonical_model_request_started_records("run-first", &opening, 2).unwrap();
    if legacy_fork {
        for record in records.iter_mut().chain(&mut request_records) {
            record.event_id = crate::session::stable_session_event_id(
                "fork_event",
                &[session_id, &record.event_id],
            );
        }
    }
    records.extend(request_records);
    if legacy_fork {
        let follow_up = "follow-up";
        let follow_up_body = "A different request";
        records.extend(
            crate::session::started_agent_run_records(
                session_id,
                follow_up,
                "run-follow-up",
                follow_up_body,
                3,
            )
            .unwrap(),
        );
        prior_messages.push(ModelMessageV1 {
            message_id: format!("message:{follow_up}:user"),
            role: ModelMessageRoleV1::User,
            content: follow_up_body.into(),
            tool_calls: Vec::new(),
            tool_call_id: None,
            reasoning_content: None,
        });
        let later = observed_admitted_input_request(&engine, session_id, follow_up, prior_messages);
        records
            .extend(canonical_model_request_started_records("run-follow-up", &later, 4).unwrap());
    }
    records.extend(
        crate::session::started_agent_run_records(session_id, current, "run-current", body, 5)
            .unwrap(),
    );
    let snapshot =
        crate::session::restore_runtime_snapshot_from_session_records(session_id, &records)
            .unwrap();
    engine.session_manager.save_session(&snapshot).unwrap();
    let request = engine
        .build_generate_driver_request(session_id, current, body, 0)
        .unwrap();
    let copies = request
        .prepared_prompt
        .messages
        .iter()
        .filter(|message| message.content.trim() == body.trim())
        .map(|message| message.content.as_str())
        .collect::<Vec<_>>();
    assert_eq!(
        copies,
        [body.trim(), body],
        "each turn must reach the provider once"
    );
    assert!(request
        .prepared_prompt
        .messages
        .iter()
        .any(|message| message.content == envelope));
    let previous_context = request
        .prepared_prompt
        .messages
        .iter()
        .find(|message| message.message_id == context_id)
        .unwrap();
    assert_eq!(previous_context.content, "<cwd>D:/previous/A&amp;B</cwd>");
    let persisted = engine
        .session_manager
        .load_or_create_session(session_id)
        .unwrap();
    assert!(persisted.messages.iter().any(|message| {
        message.message_id == context_id && message.content == prior_execution_context
    }));
    assert!(persisted
        .messages
        .iter()
        .any(|message| message.message_id == "message:current:user"));
}

fn observed_admitted_input_request(
    engine: &AgentRuntime<AgentRuntimeTestStore>,
    session_id: &str,
    turn_id: &str,
    messages: Vec<ModelMessageV1>,
) -> ModelRequestStartedV1 {
    let prepared_prompt = PreparedPromptV1::new(
        None,
        messages.clone(),
        Vec::new(),
        ModelToolChoice::None,
        1_024,
    )
    .unwrap();
    let context_token_estimate = estimate_prepared_prompt_tokens(&prepared_prompt, None)
        .unwrap()
        .total_tokens();
    let request = ModelClientRequest {
        session_id: session_id.to_owned(),
        turn_id: turn_id.to_owned(),
        prepared_prompt,
        context_token_estimate,
        session_config: ModelSessionConfig::default(),
        loop_index: 0,
        provider_prompt_cache_key: None,
        provider_prompt_cache_retention: None,
        system_prompt_manifest_json: None,
        compression_stats_json: None,
    };
    ModelRequestStartedV1::from_request(
        ModelRequestPurposeV1::Main,
        &request,
        messages
            .into_iter()
            .map(|message| ModelObservationV1::ContextMessage { message })
            .collect(),
        engine
            .agent_composition_environment()
            .unwrap()
            .resolve_request(&request)
            .unwrap(),
    )
    .unwrap()
}

struct OrderedHostModel<F> {
    prepare: F,
    submitted: Mutex<Vec<(String, ModelClientRequest)>>,
}

impl<F> OrderedHostModel<F> {
    fn new(prepare: F) -> Self {
        Self {
            prepare,
            submitted: Mutex::new(Vec::new()),
        }
    }
}

impl<F> ModelClient for OrderedHostModel<F>
where
    F: Fn(Vec<ModelMessageV1>) -> Result<Vec<ModelMessageV1>, String> + Send + Sync,
{
    fn prepare_main_messages(
        &self,
        messages: &[ModelMessageV1],
    ) -> Result<Option<Vec<ModelMessageV1>>, String> {
        (self.prepare)(messages.to_vec()).map(Some)
    }

    fn generate<'a>(
        &'a self,
        _: &'a ModelClientRequest,
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        panic!("expected a witnessed request")
    }

    fn generate_stream_with_dispatch<'a>(
        &'a self,
        request: &'a ModelClientRequest,
        dispatch: &'a crate::model::ModelDispatchWitness,
        _: &'a mut (dyn FnMut(ModelClientStreamEvent) + Send),
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(async move {
            assert_eq!(dispatch.purpose(), ModelRequestPurposeV1::Main);
            self.submitted
                .lock()
                .unwrap()
                .push((dispatch.request_id().unwrap(), request.clone()));
            Ok(ModelClientResponse {
                request_timings: None,
                generate_result: GenerateResult {
                    content: "answer".into(),
                    tool_calls: Vec::new(),
                    reasoning_content: None,
                    continuation_reasoning_content: None,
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

fn host_message(id: &str, role: ModelMessageRoleV1, content: &str) -> ModelMessageV1 {
    ModelMessageV1 {
        message_id: id.into(),
        role,
        content: content.into(),
        tool_calls: Vec::new(),
        tool_call_id: None,
        reasoning_content: None,
    }
}

#[tokio::test]
async fn ordered_host_messages_are_budgeted_observed_and_excluded_from_history_and_fork() {
    let (session, run, initial, next) = ("ordered-messages", "first-run", "first", "next");
    let user = "  original question \n";
    let injected_first = host_message("host-head", ModelMessageRoleV1::Assistant, "request sample");
    let injected_last = host_message("host-tail", ModelMessageRoleV1::User, "[provided image]");
    let original = Mutex::new(None);
    let model = OrderedHostModel::new(|mut messages: Vec<ModelMessageV1>| {
        *original.lock().unwrap() = Some(messages.clone());
        messages.insert(0, injected_first.clone());
        messages.push(injected_last.clone());
        Ok(messages)
    });
    let runtime = AgentRuntime::new_for_test(
        AgentRuntimeTestStore::new(),
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            ..Default::default()
        },
    );
    let config = StaticModelSessionConfigStore {
        config: Some(ModelSessionConfig::default()),
    };
    let mut records = crate::session::started_agent_run_records(session, initial, run, user, 1)
        .unwrap()
        .to_vec();
    runtime
        .process_turn_loop_online_with_model_client_stream_controlled_and_tool_safe_point_async(
            AgentRunRequest {
                session_id: session.into(),
                initial_turn_id: initial.into(),
                initial_input: AgentRunInitialInput::UserMessage(user.into()),
                agent_run_identity: None,
                runtime_scope: PromptCompactionScopeV1::main(),
                resume_from_turn_id: None,
                auto_continue_after_resume_wait: None,
            },
            &model,
            &config,
            &mut |_| {},
            &|| Ok(None),
            &TurnControl::new(),
            &mut |point| {
                if let ToolSafePoint::ModelRequestStarted(started) = point {
                    assert!(model.submitted.lock().unwrap().is_empty());
                    records.extend(canonical_model_request_started_records(run, &started, 2)?);
                }
                Ok(())
            },
        )
        .await
        .unwrap();
    let submitted = model.submitted.lock().unwrap();
    let [(request_id, request)] = submitted.as_slice() else {
        panic!("expected exactly one dispatch");
    };
    let original = original.lock().unwrap().clone().unwrap();
    let messages = &request.prepared_prompt.messages;
    assert_eq!(messages.first(), Some(&injected_first));
    assert_eq!(messages.last(), Some(&injected_last));
    assert_eq!(&messages[1..messages.len() - 1], original.as_slice());
    let without_insertions = PreparedPromptV1 {
        messages: original,
        ..request.prepared_prompt.clone()
    };
    assert_eq!(
        request.context_token_estimate,
        estimate_prepared_prompt_tokens(&request.prepared_prompt, Some(&request.session_config))
            .unwrap()
            .total_tokens()
    );
    assert!(
        request.context_token_estimate
            > estimate_prepared_prompt_tokens(&without_insertions, Some(&request.session_config))
                .unwrap()
                .total_tokens()
    );
    let recorded = records.last_mut().unwrap();
    assert_eq!(recorded.payload["requestId"], *request_id);
    assert_eq!(
        recorded.payload["requestOnlyMessageIds"],
        json!([injected_first.message_id, injected_last.message_id])
    );
    let observations = recorded.payload["observations"].as_array_mut().unwrap();
    assert!(observations
        .iter()
        .any(|observation| { observation["message"]["messageId"] == injected_last.message_id }));
    // A historical observation can associate an image with an excluded message.
    let after_messages = observations
        .iter()
        .rposition(|item| item["kind"] == "message")
        .unwrap()
        + 1;
    observations.insert(
        after_messages,
        json!({
            "kind": "input_image",
            "image": {
                "messageId": injected_last.message_id,
                "source": {
                    "sourceKind": "inputRef",
                    "inputRef": "input:host-image",
                    "contentType": "image/png",
                    "placeholder": injected_last.content,
                }
            }
        }),
    );
    let restored =
        crate::session::restore_runtime_snapshot_from_session_records(session, &records).unwrap();
    assert!(restored
        .messages
        .iter()
        .any(|message| message.content.trim() == user.trim()));
    assert!(restored
        .messages
        .iter()
        .all(|message| message.message_id != injected_first.message_id
            && message.message_id != injected_last.message_id));

    records.push(
        crate::session::sealed_assistant_message_record(session, initial, run, "answer", "done", 3)
            .unwrap(),
    );
    records.push(
        crate::session::completed_agent_run_record(session, initial, run, "final_response", 4)
            .unwrap(),
    );
    records.extend(
        crate::session::started_agent_run_records(session, next, "next-run", user, 5).unwrap(),
    );
    let fork = crate::session::fork::SessionFork::before_latest_user_turn(
        session,
        &records,
        &HashSet::from([
            (run.into(), initial.into()),
            ("next-run".into(), next.into()),
        ]),
    )
    .unwrap()
    .rebase("forked-session")
    .unwrap();
    let fork_request = fork
        .records
        .iter()
        .find(|record| record.event_type == crate::session::SessionRecordType::ModelRequestStarted)
        .unwrap();
    assert_eq!(fork_request.payload["requestOnlyMessageIds"], json!([]));
    for excluded in [
        injected_first.content.as_str(),
        injected_last.content.as_str(),
        "input:host-image",
    ] {
        assert!(!fork_request.payload.to_string().contains(excluded));
    }
    let recovered_fork = crate::session::restore_runtime_snapshot_from_session_records(
        "forked-session",
        &fork.records,
    )
    .unwrap();
    assert!(recovered_fork
        .messages
        .iter()
        .any(|message| message.content.trim() == user.trim()));
}

#[tokio::test]
async fn ordered_host_messages_reject_mutation_reordering_duplicates_and_budget_overruns() {
    for (transform, expected) in [
        ("mutation", "must preserve the original messages"),
        ("ordering", "must preserve the original messages"),
        ("duplicate", "prepared_prompt_message_id_duplicate"),
        ("tool", "prepared_prompt_tool_result_without_call"),
        ("budget", "model_context_budget_exceeded"),
        ("host-error", "host preparation failed"),
    ] {
        let runtime = AgentRuntime::new_for_test(
            AgentRuntimeTestStore::new(),
            AgentRuntimeConfig {
                enable_prompt_compaction: false,
                model_context_tokens: 40_000,
                ..Default::default()
            },
        );
        let prior = crate::session::started_agent_run_records(
            "reject-host-messages",
            "prior",
            "prior-run",
            "previous question",
            1,
        )
        .unwrap();
        let prior = crate::session::restore_runtime_snapshot_from_session_records(
            "reject-host-messages",
            &prior,
        )
        .unwrap();
        runtime.session_manager.save_session(&prior).unwrap();
        let model = OrderedHostModel::new(|mut messages: Vec<ModelMessageV1>| {
            match transform {
                "mutation" => messages.last_mut().unwrap().content.push('!'),
                "ordering" => {
                    assert!(messages.len() >= 2);
                    messages.reverse();
                }
                "duplicate" => messages.push(messages.last().unwrap().clone()),
                "tool" => {
                    let mut message =
                        host_message("host-tool", ModelMessageRoleV1::Tool, "orphan tool");
                    message.tool_call_id = Some("missing-call".into());
                    messages.push(message);
                }
                "budget" => messages.push(host_message(
                    "host-budget",
                    ModelMessageRoleV1::User,
                    &"large ".repeat(50_000),
                )),
                "host-error" => return Err("host preparation failed".into()),
                _ => unreachable!(),
            }
            Ok(messages)
        });
        let config = StaticModelSessionConfigStore {
            config: Some(ModelSessionConfig::default()),
        };
        let error = runtime
            .process_turn_loop_online_with_model_client_stream_controlled_and_tool_safe_point_async(
                AgentRunRequest {
                    session_id: "reject-host-messages".into(),
                    initial_turn_id: "initial".into(),
                    initial_input: AgentRunInitialInput::UserMessage("continue".into()),
                    agent_run_identity: None,
                    runtime_scope: PromptCompactionScopeV1::main(),
                    resume_from_turn_id: None,
                    auto_continue_after_resume_wait: None,
                },
                &model,
                &config,
                &mut |_| {},
                &|| Ok(None),
                &TurnControl::new(),
                &mut |point| {
                    assert!(!matches!(point, ToolSafePoint::ModelRequestStarted(_)));
                    Ok(())
                },
            )
            .await
            .expect_err("invalid host messages must stop before dispatch");
        assert!(error.contains(expected), "{transform}: {error}");
        assert!(model.submitted.lock().unwrap().is_empty());
    }
}

#[tokio::test]
async fn admitted_user_batch_retains_its_steer_and_images_from_both_records() {
    struct InputImages;
    impl crate::model::prepared_prompt::ModelInputImageResolverPort for InputImages {
        fn resolve(&self, _: &str, _: &str) -> Result<Vec<u8>, String> {
            let mut bytes = std::io::Cursor::new(Vec::new());
            image::DynamicImage::new_rgb8(2, 3)
                .write_to(&mut bytes, image::ImageFormat::Png)
                .map_err(|error| error.to_string())?;
            Ok(bytes.into_inner())
        }
    }

    let session_id = "admitted-batch";
    let turn_id = "initial";
    let records = crate::session::started_agent_run_records_with_attachments(
        session_id,
        turn_id,
        "run-batch",
        "Initial request [image:original-image]",
        vec![json!({
            "inputRef": "original-image",
            "displayName": "original.png",
            "contentType": "image/png",
            "placeholder": "[image:original-image]",
        })],
        1,
    )
    .unwrap();
    let snapshot =
        crate::session::restore_runtime_snapshot_from_session_records(session_id, &records)
            .unwrap();
    let engine = AgentRuntime::new_for_test(
        AgentRuntimeTestStore::new(),
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            ..Default::default()
        },
    )
    .with_model_input_image_resolver(Arc::new(InputImages));
    engine.session_manager.save_session(&snapshot).unwrap();
    let request = engine
        .build_generate_driver_request_with_async_driver_and_runtime_scope(
            session_id,
            turn_id,
            &mut TurnInput::UserMessageBatch {
                message: "Initial request\n\nAccepted steer".into(),
                supplement_ids: vec!["steer-input".into()],
                attachments: vec![
                    crate::session::turn_input::attachments::UserInputAttachment {
                        input_ref: "steer-image".into(),
                        display_name: "steer.png".into(),
                        content_type: "image/png".into(),
                    },
                ],
            },
            0,
            PromptCompactionScopeV1::main(),
            None,
            None,
            &TestPromptCompactionAsyncDriver,
            None,
        )
        .await
        .unwrap();
    let prompt = request.prepared_prompt;
    let inputs = prompt
        .messages
        .iter()
        .filter(|message| message.content.starts_with("Initial request"))
        .collect::<Vec<_>>();
    assert_eq!(inputs.len(), 1);
    assert!(inputs[0]
        .content
        .starts_with("Initial request\n\nAccepted steer"));
    assert_eq!(prompt.input_images.len(), 2);
    for placeholder in ["[image:original-image]", "[image:steer-image]"] {
        assert_eq!(inputs[0].content.matches(placeholder).count(), 1);
        assert!(prompt
            .input_images
            .iter()
            .any(|image| image.message_id == inputs[0].message_id
                && image.placeholder == placeholder));
    }
}

#[tokio::test]
async fn query_loop_preserves_total_usage_anchor_when_later_responses_omit_usage() {
    struct UsageDriver(AtomicUsize);
    impl AsyncGenerateDriver for UsageDriver {
        fn trusted_session_model_config(
            &self,
            _: &str,
        ) -> Result<Option<ModelSessionConfig>, String> {
            Ok(Some(ModelSessionConfig::default()))
        }

        fn generate_next_async<'a>(
            &'a self,
            request: &'a GenerateDriverRequest,
        ) -> GenerateDriverFuture<'a, GenerateDriverOutcome> {
            Box::pin(async move {
                let mut outcome = TestPromptCompactionAsyncDriver
                    .generate_next_async(request)
                    .await?;
                if self.0.fetch_add(1, Ordering::SeqCst) == 0 {
                    outcome.generate_result.input_tokens = Some(10_000);
                    outcome.generate_result.total_tokens = Some(10_100);
                }
                Ok(outcome)
            })
        }
    }

    let store = AgentRuntimeTestStore::new();
    let engine = AgentRuntime::new_for_test(
        store.clone(),
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            ..Default::default()
        },
    );
    let driver = UsageDriver(AtomicUsize::new(0));
    let mut previous = None;
    for turn in 0..3 {
        engine
            .process_turn_loop_with_async_driver_and_sink_cancellable(
                AgentRunRequest {
                    session_id: "usage-less-responses".into(),
                    initial_turn_id: format!("usage-turn-{turn}"),
                    initial_input: AgentRunInitialInput::UserMessage(
                        "Continue the same task".into(),
                    ),
                    agent_run_identity: None,
                    runtime_scope: PromptCompactionScopeV1::main(),
                    resume_from_turn_id: None,
                    auto_continue_after_resume_wait: None,
                },
                &driver,
                None,
                None,
                None,
                None,
                None,
            )
            .await
            .unwrap();
        let session = engine
            .session_manager
            .load_or_create_session("usage-less-responses")
            .unwrap();
        let current = session
            .history
            .prompt_usage_anchor
            .expect("last reported input remains covered");
        current.validate().unwrap();
        assert_eq!(
            serde_json::to_value(&current).unwrap()["actualTotalTokens"],
            10_100
        );
        if let Some(previous) = &previous {
            assert_eq!(
                &current, previous,
                "missing usage must not erase or advance the prefix"
            );
        }
        previous = Some(current);
    }
}

#[tokio::test]
async fn compaction_replays_original_user_requests_from_archived_history() {
    let store = AgentRuntimeTestStore::new();
    let session_id = "archived-user-replay";
    let mut session = model_prompt_compaction_session(session_id);
    let original_id = session.messages[0].message_id.clone();
    let original_content = "Keep the original acceptance requirement.";
    session.messages[0].content = original_content.into();
    session.messages[0].metadata.insert(
        MESSAGE_SEMANTIC_KIND_META_KEY.into(),
        MESSAGE_SEMANTIC_USER_REQUEST.into(),
    );
    let manager = SessionManager::new(store.clone());
    manager.save_session(&session).unwrap();
    let mut config = AgentRuntimeConfig::default();
    force_prompt_compaction_for_tests(&mut config);
    config.model_context_tokens = 12_000;
    config.model_max_output_tokens = 4_096;
    config.prompt_compaction_summary_max_tokens = 2_000;
    config.prompt_compaction_user_replay_tokens = 0;
    AgentRuntime::new_for_test(store.clone(), config.clone())
        .build_generate_driver_request_with_compaction_mode(
            session_id,
            "without-replay",
            &mut TurnInput::UserMessage("Continue without replay".into()),
            0,
            PromptCompactionScopeV1::main(),
            None,
            None,
            &TestPromptCompactionAsyncDriver,
            None,
            crate::runtime::generate_request::GenerateCompactionMode::ContextOverflow,
        )
        .await
        .unwrap();
    let bounded = manager.load_or_create_session(session_id).unwrap();
    assert!(bounded
        .messages
        .iter()
        .all(|message| message.message_id != original_id));
    assert!(bounded
        .messages
        .iter()
        .all(|message| message.content != original_content));
    config.prompt_compaction_user_replay_tokens = 128;
    let request = AgentRuntime::new_for_test(store, config)
        .build_generate_driver_request_with_compaction_mode(
            session_id,
            "with-replay",
            &mut TurnInput::UserMessage("Continue with the original requirement".into()),
            1,
            PromptCompactionScopeV1::main(),
            None,
            None,
            &TestPromptCompactionAsyncDriver,
            None,
            crate::runtime::generate_request::GenerateCompactionMode::ContextOverflow,
        )
        .await
        .unwrap();
    assert!(request
        .prepared_prompt
        .messages
        .iter()
        .any(|message| message.content == original_content));
    let replayed = manager.load_or_create_session(session_id).unwrap();
    assert!(replayed.messages.iter().any(|message| {
        message.metadata.get("source_message_id") == Some(&original_id)
            && message.content == original_content
    }));
}

#[tokio::test]
async fn model_config_changes_at_intake_rebuild_and_dispatch_the_frozen_binding() {
    struct MutableConfigStore(Mutex<ModelSessionConfig>);
    impl ModelSessionConfigStore for MutableConfigStore {
        fn get_session_config(&self, _: &str) -> Result<Option<ModelSessionConfig>, String> {
            Ok(Some(self.0.lock().unwrap().clone()))
        }
    }
    let config_store = MutableConfigStore(Mutex::new(ModelSessionConfig::default()));
    let model_client = OnlinePromptCompactionModelClient::new(PromptCompactionModelBehavior::Valid);
    let driver = ModelClientGenerateDriver::new(&model_client, &config_store);
    let projections = Arc::new(AtomicUsize::new(0));
    let observed = projections.clone();
    let engine = AgentRuntime::new_for_test(
        AgentRuntimeTestStore::new(),
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            ..Default::default()
        },
    )
    .with_request_preparation_observer(Arc::new(move |timing| {
        if timing.completed && timing.stage == crate::runtime::RequestPreparationStage::Projection {
            observed.fetch_add(1, Ordering::SeqCst);
        }
    }));
    let mut intake = |_: &mut TurnInput| {
        config_store.0.lock().unwrap().model = "model-at-intake".into();
        Ok(None)
    };
    let request = engine
        .build_generate_driver_request_with_async_driver_and_runtime_scope(
            "frozen-model-config",
            "frozen-model-turn",
            &mut TurnInput::UserMessage("Inspect the source".into()),
            0,
            PromptCompactionScopeV1::main(),
            None,
            None,
            &driver,
            Some(&mut intake),
        )
        .await
        .unwrap();
    assert_eq!(projections.load(Ordering::SeqCst), 2);
    assert_eq!(
        request.session_config.as_ref().unwrap().model,
        "model-at-intake"
    );
    assert!(request.prompt_usage_basis.is_some());
    config_store.0.lock().unwrap().model = "model-after-preparation".into();
    driver.generate_next_async(&request).await.unwrap();
    driver
        .generate_next_with_sink_async(&request, &mut |_| {})
        .await
        .unwrap();
    let dispatched = model_client.requests();
    assert_eq!(dispatched.len(), 2);
    assert!(dispatched
        .iter()
        .all(|request| request.session_config.model == "model-at-intake"));
}

struct ContextOverflowTestDriver {
    calls: AtomicUsize,
    summaries: AtomicUsize,
    always_overflow: bool,
    code: &'static str,
    observed_inputs: Mutex<Vec<Vec<String>>>,
}

impl AsyncGenerateDriver for ContextOverflowTestDriver {
    fn generate_next_async<'a>(
        &'a self,
        request: &'a GenerateDriverRequest,
    ) -> GenerateDriverFuture<'a, GenerateDriverOutcome> {
        Box::pin(async move {
            self.observed_inputs.lock().unwrap().push(
                request
                    .prepared_prompt
                    .messages
                    .iter()
                    .map(|message| message.content.clone())
                    .collect(),
            );
            let attempt = self.calls.fetch_add(1, Ordering::SeqCst);
            if attempt == 0 || self.always_overflow {
                Err(GenerateDriverError {
                    model_error_kind: Some(if self.code == "context_length_exceeded" {
                        crate::model::ModelClientErrorKind::ContextOverflow
                    } else {
                        crate::model::ModelClientErrorKind::InvalidRequest
                    }),
                    model_request_id: None,
                    model_prompt: None,
                    message: "context_length_exceeded".into(),
                    provider_code: Some(self.code.into()),
                    provider_attempts: 1,
                    partial_content: String::new(),
                    usage: None,
                })
            } else {
                TestPromptCompactionAsyncDriver
                    .generate_next_async(request)
                    .await
            }
        })
    }

    fn generate_prompt_compaction_summary_async<'a>(
        &'a self,
        request: &'a ModelCompactionSummaryCandidateRequest,
    ) -> GenerateDriverPromptCompactionFuture<'a> {
        Box::pin(async move {
            self.summaries.fetch_add(1, Ordering::SeqCst);
            TestPromptCompactionAsyncDriver
                .generate_prompt_compaction_summary_async(request)
                .await
        })
    }
}

#[tokio::test]
async fn query_loop_context_overflow_changes_context_once_then_succeeds_or_fails_explicitly() {
    for (
        seed_history,
        initial_compaction,
        repeated,
        code,
        expected_calls,
        expected_summaries,
        success,
    ) in [
        (true, false, false, "context_length_exceeded", 2, 1, true),
        (true, false, true, "context_length_exceeded", 2, 1, false),
        (true, true, false, "context_length_exceeded", 1, 2, false),
        (true, false, false, "invalid_request_error", 1, 0, false),
        (false, false, false, "context_length_exceeded", 1, 0, false),
    ] {
        let store = AgentRuntimeTestStore::new();
        let session_id = "context-overflow-bounded";
        if seed_history {
            SessionManager::new(store.clone())
                .save_session(&model_prompt_compaction_session(session_id))
                .unwrap();
        }
        let mut config = AgentRuntimeConfig::default();
        if initial_compaction {
            force_prompt_compaction_for_tests(&mut config);
            config.model_context_tokens = 12_000;
            config.model_max_output_tokens = 4_096;
            config.prompt_compaction_summary_max_tokens = 2_000;
        }
        let engine = AgentRuntime::new_for_test(store, config);
        let driver = ContextOverflowTestDriver {
            calls: AtomicUsize::new(0),
            summaries: AtomicUsize::new(0),
            always_overflow: repeated,
            code,
            observed_inputs: Mutex::new(Vec::new()),
        };
        let result = engine
            .process_turn_loop_with_async_driver_and_sink_cancellable(
                AgentRunRequest {
                    session_id: session_id.into(),
                    initial_turn_id: "overflow-turn".into(),
                    initial_input: AgentRunInitialInput::UserMessage(
                        "Continue after overflow".into(),
                    ),
                    agent_run_identity: None,
                    runtime_scope: PromptCompactionScopeV1::main(),
                    resume_from_turn_id: None,
                    auto_continue_after_resume_wait: None,
                },
                &driver,
                None,
                None,
                None,
                None,
                None,
            )
            .await;
        assert_eq!(
            result.is_ok(),
            success,
            "initial={initial_compaction}, repeated={repeated}, code={code}: {result:?}"
        );
        assert_eq!(driver.calls.load(Ordering::SeqCst), expected_calls);
        assert_eq!(driver.summaries.load(Ordering::SeqCst), expected_summaries);
        if !seed_history || initial_compaction {
            assert!(result
                .as_ref()
                .unwrap_err()
                .contains("model_context_overflow_compaction_did_not_change_context"));
        }
        if repeated {
            assert!(result
                .as_ref()
                .unwrap_err()
                .contains("model_context_overflow_repeated"));
        }
        let requests = driver.observed_inputs.lock().unwrap();
        if expected_calls == 2 {
            assert_ne!(requests[0], requests[1]);
        }
        assert!(requests.iter().all(|messages| {
            messages
                .iter()
                .any(|message| message == "Continue after overflow")
        }));
    }
}

#[tokio::test]
async fn context_overflow_allowance_is_restored_for_the_same_run_from_the_failed_request_receipt() {
    use crate::session::{reduce_events, AgentRunSessionState, SessionRecordType};
    let session_id = "recovered-overflow-session";
    let run_id = "run-that-already-used-reactive-compaction";
    let mut state = AgentRunSessionState::new(session_id, run_id).unwrap();
    let mut records =
        crate::session::started_agent_run_records(session_id, "first", run_id, "continue", 1)
            .unwrap()
            .to_vec();
    for event in &records {
        state.record(event.clone()).unwrap();
    }
    let observed = ProviderTokenUsageV1 {
        input_tokens: Some(16_352),
        output_tokens: Some(32),
        total_tokens: Some(16_384),
        ..Default::default()
    };
    let first = state
        .context_overflow_usage_record("first", "model_request:before-compaction", &observed, 2)
        .unwrap()
        .unwrap();
    assert_eq!(first.event.event_type, SessionRecordType::ProviderUsage);
    assert!(state
        .context_overflow_usage_record("first", "model_request:before-compaction", &observed, 3)
        .unwrap()
        .is_none());
    let unknown = state
        .context_overflow_usage_record(
            "first",
            "model_request:repeat",
            &ProviderTokenUsageV1::default(),
            3,
        )
        .unwrap()
        .unwrap();
    assert!(unknown.event.payload["usage"].is_null());
    records.push(first.event);
    records.push(unknown.event);
    records.push(
        state
            .provider_usage_record(
                "first",
                &ProviderTokenUsageV1 {
                    input_tokens: Some(32),
                    output_tokens: Some(8),
                    total_tokens: Some(40),
                    ..Default::default()
                },
                4,
            )
            .unwrap()
            .unwrap()
            .event,
    );
    let projected = reduce_events(session_id, records.iter()).unwrap();
    let usage = projected.provider_usage().expect("combined metered usage");
    assert_eq!(usage.latest.output_tokens, Some(8));
    assert_eq!(usage.session.output_tokens, Some(40));
    assert_eq!(state.reported_output_tokens(), Some(40));

    let mut older_snapshot = model_prompt_compaction_session(session_id);
    state
        .restore_context_overflow_allowance(&mut older_snapshot)
        .unwrap();
    assert_eq!(
        older_snapshot
            .metadata
            .get(crate::runtime::keys::metadata::CONTEXT_OVERFLOW_RUN_ID)
            .map(String::as_str),
        Some(run_id)
    );

    let recovered =
        crate::session::recovery::recover_session_records(session_id, &records).unwrap();
    let store = AgentRuntimeTestStore::new();
    let mut history = model_prompt_compaction_session(session_id);
    history.metadata.extend(recovered.snapshot.metadata);
    SessionManager::new(store.clone())
        .save_session(&history)
        .unwrap();
    let engine = AgentRuntime::new_for_test(store, AgentRuntimeConfig::default());
    for (current_run, expected_calls, expected_summaries) in
        [(run_id, 1, 0), ("new-user-run", 2, 1)]
    {
        let driver = ContextOverflowTestDriver {
            calls: AtomicUsize::new(0),
            summaries: AtomicUsize::new(0),
            always_overflow: false,
            code: "context_length_exceeded",
            observed_inputs: Mutex::new(Vec::new()),
        };
        let mut events = Vec::new();
        let result = engine
            .process_turn_loop_with_async_driver_and_sink_cancellable(
                AgentRunRequest {
                    session_id: session_id.into(),
                    initial_turn_id: format!("turn:{current_run}"),
                    initial_input: AgentRunInitialInput::UserMessage("continue".into()),
                    agent_run_identity: Some(RuntimeAgentRunIdentityV1 {
                        agent_run_id: current_run.into(),
                        execution_id: format!("execution:{current_run}"),
                        authorization_digest: format!("sha256:{}", "a".repeat(64)),
                    }),
                    runtime_scope: PromptCompactionScopeV1::main(),
                    resume_from_turn_id: None,
                    auto_continue_after_resume_wait: None,
                },
                &driver,
                Some(&mut |event| events.push(event)),
                None,
                None,
                None,
                None,
            )
            .await;
        assert_eq!(
            driver.calls.load(Ordering::SeqCst),
            expected_calls,
            "{result:?}"
        );
        assert_eq!(driver.summaries.load(Ordering::SeqCst), expected_summaries);
        if current_run == run_id {
            assert!(result
                .unwrap_err()
                .contains("model_context_overflow_repeated"));
            assert!(events
                .iter()
                .any(|event| matches!(event, TurnUpdate::RuntimeError {
                reason, retryable: false, ..
            } if reason == "context_length_exceeded")));
        } else {
            assert!(result.is_ok(), "{result:?}");
            let requests = driver.observed_inputs.lock().unwrap();
            assert_ne!(requests[0], requests[1]);
        }
    }
}

struct ChangingToolCatalog {
    revision: AtomicUsize,
    refreshes: AtomicUsize,
    available: AtomicBool,
}

impl crate::tool::layer::DynamicToolProvider for ChangingToolCatalog {
    fn provider_id(&self) -> &str {
        "mcp:fixture:source"
    }
    fn has_dynamic_catalog(&self) -> bool {
        true
    }
    fn refresh_catalog<'a>(&'a self) -> crate::tool::layer::DynamicToolCatalogFuture<'a> {
        Box::pin(async move {
            self.refreshes.fetch_add(1, Ordering::SeqCst);
            if !self.available.load(Ordering::SeqCst) {
                return Ok(Some(Vec::new()));
            }
            Ok(Some(vec![crate::tool::DynamicToolContract {
                name: "source_search".into(),
                category: "external.mcp".into(),
                summary: format!(
                    "Search source revision {}.",
                    self.revision.load(Ordering::SeqCst)
                ),
                input_schema: json!({"type":"object"}),
                provider_id: self.provider_id().into(),
                scopes: vec!["source:read".into()],
                concurrency_safe: true,
                turn_behavior: crate::tool::ToolTurnBehavior::ContinueTurn,
            }]))
        })
    }
    fn execute<'a>(
        &'a self,
        request: crate::tool::layer::DynamicToolProviderRequest,
    ) -> std::pin::Pin<
        Box<
            dyn std::future::Future<
                    Output = Result<crate::tool::layer::DynamicToolProviderResponse, String>,
                > + Send
                + 'a,
        >,
    > {
        Box::pin(async move {
            Ok(crate::tool::layer::DynamicToolProviderResponse {
                content: request.contract.summary,
                details: json!({}),
                is_error: false,
                facts: vec![],
                transition_reason: None,
            })
        })
    }
}

#[tokio::test]
async fn dynamic_catalog_refreshes_requests_and_preserves_delegated_contracts() {
    let source = Arc::new(ChangingToolCatalog {
        revision: AtomicUsize::new(0),
        refreshes: AtomicUsize::new(0),
        available: AtomicBool::new(true),
    });
    let mut tools = ToolLayer::new().with_cwd(std::env::temp_dir()).unwrap();
    tools
        .register_dynamic_tool_provider(source.clone())
        .unwrap();
    let engine = AgentRuntime::new_for_test_with_tools(
        AgentRuntimeTestStore::new(),
        tools,
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            ..Default::default()
        },
    );
    let initial = engine
        .build_generate_driver_request_with_async_driver(
            "catalog-parent",
            "catalog-turn",
            "search",
            0,
            &TestPromptCompactionAsyncDriver,
        )
        .await
        .unwrap();
    let contract = engine.tools_port.tool_contract("source_search").unwrap();
    let old_environment = engine.agent_composition_environment().unwrap();
    let binding = crate::runtime::subagent::SubagentWorkPacketRuntimeBindingV1 {
        child_session_id: "catalog-child".into(),
        child_turn_id: "catalog-child-turn".into(),
        subagent_id: "catalog-agent".into(),
        parent_agent_run_id: "parent-run".into(),
        parent_turn_id: "catalog-turn".into(),
        cancel_on_parent_cancel: true,
        description: "Search delegated source".into(),
        allowed_tools: vec!["source_search".into()],
        delegated_tool_contracts: vec![
            crate::runtime::subagent_contracts::DelegatedToolContractV1 {
                name: contract.name.clone(),
                provider_id: contract.provider_id.clone().unwrap(),
                contract_digest: contract.contract_digest().unwrap(),
                concurrency_safe: contract.concurrency_safe,
            },
        ],
    };
    let child = AgentRuntime::new_for_test_with_tools(
        AgentRuntimeTestStore::new(),
        engine.tools_port.clone(),
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            allowed_tools: Some(binding.allowed_tools.clone()),
            ..Default::default()
        },
    );
    child
        .prepare_subagent_tool_contracts(&binding)
        .await
        .unwrap();
    let refreshes = source.refreshes.load(Ordering::SeqCst);
    source.revision.store(1, Ordering::SeqCst);
    let frozen_child = child
        .build_generate_driver_request_with_async_driver(
            "catalog-child",
            "catalog-child-turn",
            "search",
            0,
            &TestPromptCompactionAsyncDriver,
        )
        .await
        .unwrap();
    assert_eq!(
        source.refreshes.load(Ordering::SeqCst),
        refreshes,
        "validated delegate must not refresh its contract"
    );
    assert_eq!(
        frozen_child.prepared_prompt.tool_definitions[0].description,
        "Search source revision 0."
    );
    let current = engine
        .build_generate_driver_request_with_async_driver(
            "catalog-parent",
            "catalog-turn",
            "search",
            1,
            &TestPromptCompactionAsyncDriver,
        )
        .await
        .unwrap();
    assert_eq!(
        initial
            .tool_contracts
            .iter()
            .find(|tool| tool.name == "source_search")
            .unwrap()
            .summary,
        "Search source revision 0."
    );
    assert_eq!(
        current
            .tool_contracts
            .iter()
            .find(|tool| tool.name == "source_search")
            .unwrap()
            .summary,
        "Search source revision 1."
    );
    let session = engine
        .session_manager
        .load_or_create_session("catalog-parent")
        .unwrap();
    let batch = engine
        .execute_tool_calls_with_safe_point_async(
            "catalog-parent",
            "catalog-execution",
            &session,
            GenerateResult {
                content: String::new(),
                tool_calls: vec![crate::model::ToolCallEnvelope {
                    id: "frozen-call".into(),
                    name: "source_search".into(),
                    args_json: "{}".into(),
                }],
                reasoning_content: None,
                continuation_reasoning_content: None,
                input_tokens: None,
                total_tokens: None,
                prompt_cache_hit_tokens: None,
                prompt_cache_miss_tokens: None,
            },
            None,
            None,
            None,
            Some(&initial.execution_tools),
        )
        .await
        .unwrap();
    assert_eq!(
        batch.tool_results[0].content, "Search source revision 0.",
        "a later Session refresh cannot change the earlier request execution contract"
    );
    let stale_child = AgentRuntime::new_for_test_with_tools(
        AgentRuntimeTestStore::new(),
        engine.tools_port.clone(),
        AgentRuntimeConfig::default(),
    );
    assert!(stale_child
        .prepare_subagent_tool_contracts(&binding)
        .await
        .unwrap_err()
        .contains("delegated tool contract drift"));

    let model = CompleteTurnTestModelClient {
        request_count: AtomicUsize::new(0),
        include_sibling: false,
        sibling_first: false,
    };
    let config = StaticModelSessionConfigStore {
        config: Some(ModelSessionConfig::default()),
    };
    let mut committed = Vec::new();
    let mut sink = |point| {
        if let ToolSafePoint::ModelRequestStarted(started) = point {
            committed.push(started);
        }
        Ok(())
    };
    let dispatcher = ToolSafePointDispatcher {
        sink: Mutex::new(&mut sink),
    };
    let driver = ModelClientGenerateDriver::new_with_tool_safe_point(
        &model,
        &config,
        &dispatcher,
        &old_environment,
        Some("catalog-run"),
    );
    driver.generate_next_async(&current).await.unwrap();
    assert_eq!(
        committed[0]
            .agent_composition
            .tool_contracts
            .iter()
            .find(|tool| tool.name == "source_search")
            .unwrap()
            .summary,
        "Search source revision 1."
    );
}

#[tokio::test]
async fn excluded_dynamic_directory_keeps_unrelated_model_tools_available() {
    let source = Arc::new(ChangingToolCatalog {
        revision: AtomicUsize::new(0),
        refreshes: AtomicUsize::new(0),
        available: AtomicBool::new(false),
    });
    let mut tools = ToolLayer::new().with_cwd(std::env::temp_dir()).unwrap();
    tools
        .register_dynamic_tool_provider(source.clone())
        .unwrap();
    let engine = AgentRuntime::new_for_test_with_tools(
        AgentRuntimeTestStore::new(),
        tools,
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            ..Default::default()
        },
    );
    let request = engine
        .build_generate_driver_request_with_async_driver(
            "catalog-isolation",
            "isolation-turn",
            "write a document",
            0,
            &TestPromptCompactionAsyncDriver,
        )
        .await
        .unwrap();
    assert!(request
        .prepared_prompt
        .tool_definitions
        .iter()
        .any(|tool| tool.name == "write"));
    assert!(!request
        .prepared_prompt
        .tool_definitions
        .iter()
        .any(|tool| tool.name == "source_search"));
    source.available.store(true, Ordering::SeqCst);
    let request = engine
        .build_generate_driver_request_with_async_driver(
            "catalog-isolation",
            "isolation-turn",
            "write a document",
            1,
            &TestPromptCompactionAsyncDriver,
        )
        .await
        .unwrap();
    assert!(request
        .prepared_prompt
        .tool_definitions
        .iter()
        .any(|tool| tool.name == "source_search"));
}

struct InstructionReadHost {
    bash_environment: &'static str,
    auto_load: bool,
    trusted: bool,
    revision: AtomicUsize,
    reads: AtomicUsize,
    image_reads: AtomicUsize,
}

impl ExecutionHostRunner for InstructionReadHost {
    fn auto_load_agents_instructions(&self) -> bool {
        self.auto_load
    }

    fn bash_description(&self) -> &'static str {
        self.bash_environment
    }

    fn status(&self, _: &ExecutionPolicy) -> Result<ExecutionHostStatus, ExecutionError> {
        Ok(ExecutionHostStatus {
            kind: ExecutionHostKind::LocalProcess,
            policy_enforced: false,
            health: ExecutionHostHealth::Ready,
            detail: None,
        })
    }

    fn context_observation_revision(&self) -> Option<u64> {
        self.trusted
            .then(|| self.revision.load(Ordering::SeqCst) as u64)
    }

    fn run_file_system_operation(
        &self,
        request: ExecutionFileSystemRequest,
    ) -> Result<ExecutionFileSystemOutput, ExecutionFileSystemError> {
        if request.model_path == "AGENTS.md" {
            self.reads.fetch_add(1, Ordering::SeqCst);
        }
        if request.model_path == "page.png" {
            self.image_reads.fetch_add(1, Ordering::SeqCst);
        }
        run_policy_scoped_execution_file_system_operation(request)
    }

    fn run_host_command(
        &self,
        _: Option<&str>,
        _: ExecutionCommandRequest,
        _: Option<&ExecutionCancellationProbe>,
    ) -> Result<ExecutionHostCommandOutput, ExecutionError> {
        panic!("request preparation must not run user commands")
    }
}

fn instruction_read_tools(cwd: &Path, host: Arc<InstructionReadHost>) -> ToolLayer {
    let binding = ExecutionHostBinding::new(
        ExecutionHostMode::Local,
        host,
        cwd.to_path_buf(),
        ExecutionPolicy::workspace_write_no_network(cwd),
    )
    .unwrap();
    ToolLayer::try_new_with_skill_catalog_config_and_execution_host_binding(
        SkillCatalogLoadConfig::default(),
        Arc::new(binding),
    )
    .unwrap()
}

#[test]
fn execution_host_bash_environment_changes_the_model_tool_and_cache_key_only_when_exposed() {
    let cwd = temp_dir_path("model-cwd-and-bash");
    std::fs::create_dir_all(&cwd).unwrap();
    let host_prompt =
        HostPrompt::from_json(r#"{"systemInstructions":"Use the workspace."}"#).unwrap();
    let expected_context = prompt_projection::build_execution_context_message(
        "session",
        "turn",
        &cwd.canonicalize().unwrap(),
    );
    let bash_contract = crate::tool::list_tool_contracts()
        .into_iter()
        .find(|contract| contract.name == "bash")
        .unwrap();

    for host_prompt in [None, Some(host_prompt)] {
        for allow_bash in [false, true] {
            let mut prior_cache_key = None;
            for environment in ["bash (fixture A)", "bash (fixture B)"] {
                let host = Arc::new(InstructionReadHost {
                    auto_load: true,
                    bash_environment: environment,
                    trusted: true,
                    revision: AtomicUsize::new(1),
                    reads: AtomicUsize::new(0),
                    image_reads: AtomicUsize::new(0),
                });
                let runtime = AgentRuntime::new_for_test_with_tools(
                    AgentRuntimeTestStore::new(),
                    instruction_read_tools(&cwd, host),
                    AgentRuntimeConfig {
                        host_prompt: host_prompt.clone(),
                        allowed_tools: Some(if allow_bash {
                            vec!["bash".into()]
                        } else {
                            vec![]
                        }),
                        enable_prompt_compaction: false,
                        ..Default::default()
                    },
                );
                let request = runtime
                    .build_generate_driver_request("session", "turn", "Inspect the workspace.", 0)
                    .unwrap();
                let system = request.prepared_prompt.system_prompt.as_deref().unwrap();
                let mut contexts = request
                    .prepared_prompt
                    .messages
                    .iter()
                    .filter(|message| message.message_id.ends_with(":execution_context"));
                if host_prompt.is_some() {
                    assert!(system.ends_with(&expected_context.content));
                    assert!(contexts.next().is_none());
                } else {
                    assert_eq!(contexts.next(), Some(&expected_context));
                    assert!(!system.contains("<cwd>"));
                }
                assert!(!system.contains(environment));
                assert!(request
                    .prepared_prompt
                    .messages
                    .iter()
                    .all(|message| { !message.content.contains(environment) }));
                if allow_bash {
                    assert_eq!(request.tool_contracts, std::slice::from_ref(&bash_contract));
                    let definitions = &request.prepared_prompt.tool_definitions;
                    assert_eq!(definitions.len(), 1);
                    assert_eq!(
                        definitions[0].description,
                        format!("{} Bash environment: {environment}.", bash_contract.summary)
                    );
                    assert_eq!(definitions[0].input_schema, bash_contract.input_schema);
                    assert!(request.observations.iter().any(|observation| matches!(
                        observation,
                        ModelObservationV1::ToolCatalog { tool_definitions }
                            if tool_definitions == definitions
                    )));
                } else {
                    assert!(request.prepared_prompt.tool_definitions.is_empty());
                }
                let cache_key = request.provider_prompt_cache_key.unwrap();
                if let Some(prior) = prior_cache_key.replace(cache_key.clone()) {
                    assert_eq!(prior != cache_key, allow_bash);
                }

                let answer = runtime
                    .build_generate_driver_request_with_runtime_scope(
                        "session",
                        "answer",
                        &TurnInput::AnswerNow {
                            attachments: vec![],
                            message: "Give the answer.".into(),
                            intervention: AgentRunInterventionV1::answer_now("intervention", "run"),
                            supplement_ids: vec![],
                        },
                        0,
                        PromptCompactionScopeV1::main(),
                    )
                    .unwrap();
                assert!(answer.prepared_prompt.tool_definitions.is_empty());
                assert!(!answer.observations.iter().any(|observation| matches!(
                    observation,
                    ModelObservationV1::ToolCatalog { .. }
                )));
                assert!(answer
                    .prepared_prompt
                    .messages
                    .iter()
                    .all(|message| { !message.message_id.ends_with(":execution_context") }));
                let system = answer.prepared_prompt.system_prompt.as_deref().unwrap();
                assert_eq!(
                    system.ends_with(&expected_context.content),
                    host_prompt.is_some()
                );
                assert!(!system.contains(environment));
            }
        }
    }
    std::fs::remove_dir_all(cwd).unwrap();
}

#[tokio::test]
async fn agents_observation_is_read_once_per_request_and_reopened_for_the_next_request() {
    for trusted in [false, true] {
        let cwd = temp_dir_path("request_local_agents");
        std::fs::create_dir_all(&cwd).unwrap();
        let host = Arc::new(InstructionReadHost {
            auto_load: true,
            bash_environment: "bash",
            trusted,
            revision: AtomicUsize::new(7),
            reads: AtomicUsize::new(0),
            image_reads: AtomicUsize::new(0),
        });
        let engine = AgentRuntime::new_for_test_with_tools(
            AgentRuntimeTestStore::new(),
            instruction_read_tools(&cwd, host.clone()),
            AgentRuntimeConfig {
                enable_prompt_compaction: false,
                ..Default::default()
            },
        );
        let reads_per_request = 1;
        let mut previous_key = None;
        for (index, content) in [
            None,
            Some("First instructions"),
            Some("Updated instructions"),
        ]
        .into_iter()
        .enumerate()
        {
            if let Some(content) = content {
                std::fs::write(cwd.join("AGENTS.md"), content).unwrap();
            }
            let request = engine
                .build_generate_driver_request_with_async_driver(
                    "request-local-agents",
                    "turn-agents",
                    "inspect",
                    0,
                    &TestPromptCompactionAsyncDriver,
                )
                .await
                .unwrap();
            let observed = request
                .prepared_prompt
                .messages
                .iter()
                .find(|message| message.message_id.ends_with(":agents_context"));
            match content {
                Some(content) => assert!(observed.unwrap().content.contains(content)),
                None => assert!(observed.is_none()),
            }
            if let Some(previous) = previous_key {
                assert_ne!(previous, request.provider_prompt_cache_key);
            }
            previous_key = Some(request.provider_prompt_cache_key);
            assert_eq!(
                host.reads.load(Ordering::SeqCst),
                (index + 1) * reads_per_request
            );
        }
        std::fs::write(cwd.join("AGENTS.md"), [0xff]).unwrap();
        assert!(engine
            .build_generate_driver_request_with_async_driver(
                "request-local-agents",
                "turn-agents",
                "inspect",
                0,
                &TestPromptCompactionAsyncDriver,
            )
            .await
            .unwrap_err()
            .contains("valid UTF-8"));
        std::fs::remove_dir_all(cwd).unwrap();
    }
}

#[tokio::test]
async fn unchanged_intake_reuses_projection_and_changed_input_rebuilds_it() {
    for (trusted, auto_load) in [(false, true), (true, true), (false, false)] {
        let cwd = temp_dir_path("unchanged_intake_projection");
        std::fs::create_dir_all(&cwd).unwrap();
        std::fs::write(cwd.join("AGENTS.md"), "Read the current instructions").unwrap();
        let host = Arc::new(InstructionReadHost {
            auto_load,
            bash_environment: "bash",
            trusted,
            revision: AtomicUsize::new(1),
            reads: AtomicUsize::new(0),
            image_reads: AtomicUsize::new(0),
        });
        let projections = Arc::new(AtomicUsize::new(0));
        let observed = projections.clone();
        let engine = AgentRuntime::new_for_test_with_tools(
            AgentRuntimeTestStore::new(),
            instruction_read_tools(&cwd, host.clone()),
            AgentRuntimeConfig {
                enable_prompt_compaction: false,
                ..Default::default()
            },
        )
        .with_request_preparation_observer(Arc::new(move |timing| {
            if !auto_load {
                assert!(!matches!(
                    timing.stage,
                    crate::runtime::RequestPreparationStage::AgentsInstructionsRead
                        | crate::runtime::RequestPreparationStage::AgentsInstructionsReuse
                ));
            }
            if timing.completed
                && timing.stage == crate::runtime::RequestPreparationStage::Projection
            {
                observed.fetch_add(1, Ordering::SeqCst);
            }
        }));
        for changed in [false, true] {
            projections.store(0, Ordering::SeqCst);
            host.reads.store(0, Ordering::SeqCst);
            let mut intake = |input: &mut TurnInput| {
                if changed {
                    *input = TurnInput::UserMessage("Input accepted at the safe point".into());
                }
                Ok(None)
            };
            let request = engine
                .build_generate_driver_request_with_async_driver_and_runtime_scope(
                    "projection-intake",
                    if changed { "changed" } else { "unchanged" },
                    &mut TurnInput::UserMessage("Initial input".into()),
                    0,
                    PromptCompactionScopeV1::main(),
                    None,
                    None,
                    &TestPromptCompactionAsyncDriver,
                    Some(&mut intake),
                )
                .await
                .unwrap();
            assert_eq!(
                projections.load(Ordering::SeqCst),
                if changed { 2 } else { 1 }
            );
            let expected_reads = match (auto_load, trusted) {
                (false, _) => 0,
                (true, true) => 1,
                (true, false) => 2,
            };
            assert_eq!(host.reads.load(Ordering::SeqCst), expected_reads);
            assert_eq!(
                request
                    .prepared_prompt
                    .messages
                    .iter()
                    .any(|message| message.content.contains("Read the current instructions")),
                auto_load
            );
            assert!(request.prepared_prompt.messages.iter().any(|message| {
                message.content
                    == if changed {
                        "Input accepted at the safe point"
                    } else {
                        "Initial input"
                    }
            }));
        }
        std::fs::remove_dir_all(cwd).unwrap();
    }
}

#[tokio::test]
async fn agents_observation_is_refreshed_when_intake_changes_revision() {
    let cwd = temp_dir_path("agents_intake_revision");
    std::fs::create_dir_all(&cwd).unwrap();
    std::fs::write(cwd.join("AGENTS.md"), "Before intake").unwrap();
    let host = Arc::new(InstructionReadHost {
        auto_load: true,
        bash_environment: "bash",
        trusted: true,
        revision: AtomicUsize::new(1),
        reads: AtomicUsize::new(0),
        image_reads: AtomicUsize::new(0),
    });
    let engine = AgentRuntime::new_for_test_with_tools(
        AgentRuntimeTestStore::new(),
        instruction_read_tools(&cwd, host.clone()),
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            ..Default::default()
        },
    );
    let mut intake = |_: &mut TurnInput| {
        std::fs::write(cwd.join("AGENTS.md"), "After intake").unwrap();
        host.revision.fetch_add(1, Ordering::SeqCst);
        Ok(None)
    };
    let request = engine
        .build_generate_driver_request_with_async_driver_and_runtime_scope(
            "agents-intake",
            "turn-agents-intake",
            &mut TurnInput::UserMessage("inspect".into()),
            0,
            PromptCompactionScopeV1::main(),
            None,
            None,
            &TestPromptCompactionAsyncDriver,
            Some(&mut intake),
        )
        .await
        .unwrap();
    assert_eq!(host.reads.load(Ordering::SeqCst), 2);
    let observed = request
        .prepared_prompt
        .messages
        .iter()
        .find(|message| message.message_id.ends_with(":agents_context"))
        .unwrap();
    assert!(observed.content.contains("After intake"));
    assert!(!observed.content.contains("Before intake"));
    std::fs::remove_dir_all(cwd).unwrap();
}

#[tokio::test]
async fn agents_observation_is_refreshed_after_compaction() {
    let cwd = temp_dir_path("agents_compaction_revision");
    std::fs::create_dir_all(&cwd).unwrap();
    std::fs::write(cwd.join("AGENTS.md"), "Compaction instructions").unwrap();
    let host = Arc::new(InstructionReadHost {
        auto_load: true,
        bash_environment: "bash",
        trusted: true,
        revision: AtomicUsize::new(1),
        reads: AtomicUsize::new(0),
        image_reads: AtomicUsize::new(0),
    });
    let store = AgentRuntimeTestStore::new();
    SessionManager::new(store.clone())
        .save_session(&model_prompt_compaction_session("agents-compaction"))
        .unwrap();
    let mut config = AgentRuntimeConfig::default();
    force_prompt_compaction_for_tests(&mut config);
    config.model_context_tokens = 12_000;
    config.model_max_output_tokens = 4_096;
    config.prompt_compaction_summary_max_tokens = 2_000;
    let engine = AgentRuntime::new_for_test_with_tools(
        store,
        instruction_read_tools(&cwd, host.clone()),
        config,
    );
    let request = engine
        .build_generate_driver_request_with_async_driver(
            "agents-compaction",
            "turn-agents-compaction",
            "continue",
            0,
            &TestPromptCompactionAsyncDriver,
        )
        .await
        .unwrap();
    assert!(request
        .prepared_prompt
        .messages
        .iter()
        .any(|message| message.content.starts_with("# Goal")));
    assert_eq!(host.reads.load(Ordering::SeqCst), 2);
    std::fs::remove_dir_all(cwd).unwrap();
}

#[tokio::test]
async fn image_estimation_skips_host_reads_and_history_survives_runtime_recreation() {
    let root = temp_dir_path("retained_image_preparation");
    std::fs::create_dir_all(&root).unwrap();
    let (pixels, reference) = consumption_image_reference(&root);
    let host = Arc::new(InstructionReadHost {
        auto_load: true,
        bash_environment: "bash",
        trusted: true,
        revision: AtomicUsize::new(1),
        reads: AtomicUsize::new(0),
        image_reads: AtomicUsize::new(0),
    });
    let store = AgentRuntimeTestStore::new();
    let mut session = SessionStateSnapshot::new("retained-image".into(), 0);
    let handler = MessageHandler::new(MessageHandlerConfig {
        max_message_chars: 10_000,
    });
    let mut metadata = JsonMap::new();
    metadata.insert(
        MESSAGE_SEMANTIC_KIND_META_KEY.into(),
        MESSAGE_SEMANTIC_USER_REQUEST.into(),
    );
    metadata.insert(
        crate::runtime::keys::metadata::MODEL_INPUT_IMAGE_SOURCES.into(),
        serde_json::to_string(&vec![
            crate::model::prepared_prompt::ModelInputImageSourceRefV1::ExecutionFile {
                image: reference.clone(),
            },
        ])
        .unwrap(),
    );
    handler.push_user_message(&mut session, "Describe [Previously read image]", metadata);
    SessionManager::new(store.clone())
        .save_session(&session)
        .unwrap();
    let config = AgentRuntimeConfig {
        enable_prompt_compaction: false,
        ..Default::default()
    };
    let engine = AgentRuntime::new_for_test_with_tools(
        store.clone(),
        instruction_read_tools(&root, host.clone()),
        config.clone(),
    );
    let mut intake = |_: &mut TurnInput| {
        assert_eq!(
            host.image_reads.load(Ordering::SeqCst),
            0,
            "estimation must not enter the image Host path"
        );
        Ok(None)
    };
    let before = engine
        .build_generate_driver_request_with_async_driver_and_runtime_scope(
            "retained-image",
            "image-first",
            &mut TurnInput::UserMessage("Describe the image".into()),
            1,
            PromptCompactionScopeV1::main(),
            None,
            None,
            &TestPromptCompactionAsyncDriver,
            Some(&mut intake),
        )
        .await
        .unwrap();
    assert_eq!(
        host.image_reads.load(Ordering::SeqCst),
        1,
        "legacy references hydrate only in the formal request"
    );
    assert_eq!(before.prepared_prompt.input_images.len(), 1);
    assert_eq!(
        base64::engine::general_purpose::STANDARD
            .decode(&before.prepared_prompt.input_images[0].data_base64)
            .unwrap(),
        pixels
    );
    assert!(store
        .load_model_input_image("other-session", &reference.sha256)
        .unwrap()
        .is_none());
    drop(engine);
    std::fs::remove_file(root.join("page.png")).unwrap();
    let resumed = AgentRuntime::new_for_test_with_tools(
        store,
        instruction_read_tools(&root, host.clone()),
        config,
    );
    let after = resumed
        .build_generate_driver_request_with_async_driver(
            "retained-image",
            "image-resumed",
            "continue",
            2,
            &TestPromptCompactionAsyncDriver,
        )
        .await
        .unwrap();
    assert_eq!(
        before.prepared_prompt.input_images,
        after.prepared_prompt.input_images
    );
    assert_eq!(
        host.image_reads.load(Ordering::SeqCst),
        1,
        "recreated runtimes use immutable history, not the deleted source"
    );
    std::fs::remove_dir_all(root).unwrap();
}

#[tokio::test]
async fn image_tool_read_retains_pixels_before_the_source_changes() {
    let root = temp_dir_path("image_read_ingestion");
    std::fs::create_dir_all(&root).unwrap();
    let (pixels, reference) = consumption_image_reference(&root);
    let store = AgentRuntimeTestStore::new();
    let tools = ToolLayer::new().with_cwd(root.clone()).unwrap();
    let engine =
        AgentRuntime::new_for_test_with_tools(store.clone(), tools, AgentRuntimeConfig::default());
    let session = SessionStateSnapshot::new("read-ingestion".into(), 0);
    let batch = engine
        .execute_tool_calls_async(
            "read-ingestion",
            "read-turn",
            &session,
            read_generate_result("image-read", "page.png"),
            None,
        )
        .await
        .unwrap();
    let report = &batch.tool_results[0];
    assert_eq!(report.status, "ok", "{report:?}");
    std::fs::write(root.join("page.png"), "changed").unwrap();
    assert_eq!(
        store
            .load_model_input_image("read-ingestion", &reference.sha256)
            .unwrap()
            .unwrap(),
        pixels
    );
    std::fs::remove_dir_all(root).unwrap();
}
