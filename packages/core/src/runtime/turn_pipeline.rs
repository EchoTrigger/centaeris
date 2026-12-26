use std::collections::HashSet;
mod reasoning;
use reasoning::ReasoningAttempt;

use crate::model::prompt::{ModelCompactionSummaryCandidateRequest, PromptCompactionError};
use crate::model::GenerateResult;
use crate::model::{
    ModelClient, ModelClientRequest, ModelClientStreamEvent, ModelDispatchWitness,
    ModelSessionConfig, ModelSessionConfigStore, DEFAULT_MODEL_OUTPUT_TOKENS,
};
use crate::runtime::contracts::{new_turn_id, RuntimeAgentRunIdentityV1, RuntimeProcessState};
use crate::runtime::event::{RuntimeEventProjection, RuntimeEventVisibility};
use crate::runtime::query_loop::AgentRunResourceUsageV1;
use crate::runtime::{AgentRunStop, QueryContinuation};
use crate::tool::ModelToolChoice;

use super::{
    AsyncGenerateDriver, GenerateDriverError, GenerateDriverOutcome, GenerateDriverRequest,
    ModelObservationV1, ModelRequestPurposeV1, ModelRequestStartedV1, ProcessTurnRequest,
    ToolSafePoint, TurnInput, TurnUpdate,
};

const PROMPT_COMPACTION_SUMMARY_MIN_TIMEOUT_MS: u64 = 300_000;

pub(super) struct ModelClientGenerateDriver<'a, M: ModelClient, S: ModelSessionConfigStore> {
    model_client: &'a M,
    session_config_store: &'a S,
    tool_safe_point: Option<&'a super::ToolSafePointDispatcher<'a>>,
    source_agent_run_id: Option<&'a str>,
    manual_compaction: bool,
    composition_environment:
        Option<&'a crate::extension::composition::AgentCompositionEnvironmentV1>,
}

impl<'a, M: ModelClient, S: ModelSessionConfigStore> ModelClientGenerateDriver<'a, M, S> {
    pub(super) fn new(model_client: &'a M, session_config_store: &'a S) -> Self {
        Self {
            model_client,
            session_config_store,
            tool_safe_point: None,
            source_agent_run_id: None,
            manual_compaction: false,
            composition_environment: None,
        }
    }

    pub(super) fn new_with_tool_safe_point(
        model_client: &'a M,
        session_config_store: &'a S,
        tool_safe_point: &'a super::ToolSafePointDispatcher<'a>,
        composition_environment: &'a crate::extension::composition::AgentCompositionEnvironmentV1,
        source_agent_run_id: Option<&'a str>,
    ) -> Self {
        Self {
            model_client,
            session_config_store,
            tool_safe_point: Some(tool_safe_point),
            source_agent_run_id,
            manual_compaction: false,
            composition_environment: Some(composition_environment),
        }
    }

    pub(super) fn new_manual_with_tool_safe_point(
        model_client: &'a M,
        session_config_store: &'a S,
        tool_safe_point: &'a super::ToolSafePointDispatcher<'a>,
        composition_environment: &'a crate::extension::composition::AgentCompositionEnvironmentV1,
    ) -> Self {
        let mut driver = Self::new_with_tool_safe_point(
            model_client,
            session_config_store,
            tool_safe_point,
            composition_environment,
            None,
        );
        driver.manual_compaction = true;
        driver
    }

    fn commit_main_request_started(
        &self,
        request: &ModelClientRequest,
        prepared: &GenerateDriverRequest,
    ) -> Result<Option<String>, String> {
        let Some(sink) = self.tool_safe_point else {
            return Ok(None);
        };
        let mut environment = self
            .composition_environment
            .ok_or_else(|| "model request durability requires agent composition".to_string())?
            .clone();
        environment.tool_contracts = prepared
            .tool_contracts
            .iter()
            .filter(|contract| {
                request
                    .prepared_prompt
                    .tool_definitions
                    .iter()
                    .any(|definition| definition.name == contract.name)
            })
            .cloned()
            .collect();
        let composition = environment.resolve_request(request)?;
        let purpose = ModelRequestPurposeV1::Main;
        let observations = prepared.observations.clone();
        let mut started = match &prepared.prompt_usage_basis {
            Some(basis) => ModelRequestStartedV1::from_measured_request(
                purpose,
                request,
                observations,
                composition,
                basis.token_estimate(),
            )?,
            None => {
                ModelRequestStartedV1::from_request(purpose, request, observations, composition)?
            }
        };
        started
            .request_only_message_ids
            .clone_from(&prepared.request_only_message_ids);
        if let Some(commit) = &prepared.prompt_compaction {
            super::prompt_compaction_commit::validate_observed_commit(&started, commit)?;
            if Some(commit.source.agent_run_id.as_str()) == self.source_agent_run_id {
                started.prompt_compaction = Some(Box::new(commit.clone()));
            } else if !commit.acknowledged {
                return Err("unacknowledged compaction receipt belongs to another AgentRun".into());
            }
        }
        let request_id = started.request_id().to_string();
        sink.commit(ToolSafePoint::ModelRequestStarted(started))?;
        Ok(Some(request_id))
    }

    fn commit_reasoning(
        &self,
        req: &GenerateDriverRequest,
        request_id: Option<String>,
        result: &GenerateResult,
    ) -> Result<(), String> {
        if let (Some(sink), Some(request_id), Some(text)) = (
            self.tool_safe_point,
            request_id,
            result
                .reasoning_content
                .as_deref()
                .filter(|text| !text.trim().is_empty()),
        ) {
            sink.commit(ToolSafePoint::ReasoningCompleted {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                request_id,
                text: text.to_string(),
                status: "done".to_string(),
            })?;
        }
        Ok(())
    }
}

impl<'a, M: ModelClient, S: ModelSessionConfigStore> AsyncGenerateDriver
    for ModelClientGenerateDriver<'a, M, S>
{
    fn prepare_main_messages(
        &self,
        messages: &[crate::model::prepared_prompt::ModelMessageV1],
    ) -> Result<Option<Vec<crate::model::prepared_prompt::ModelMessageV1>>, String> {
        self.model_client.prepare_main_messages(messages)
    }

    fn durable_agent_run_id(&self) -> Option<&str> {
        self.source_agent_run_id
    }

    fn trusted_session_model_config(
        &self,
        session_id: &str,
    ) -> Result<Option<ModelSessionConfig>, String> {
        self.session_config_store.get_session_config(session_id)
    }

    fn generate_prompt_compaction_summary_async<'b>(
        &'b self,
        request: &'b ModelCompactionSummaryCandidateRequest,
    ) -> super::GenerateDriverPromptCompactionFuture<'b> {
        Box::pin(async move {
            Some(
                generate_prompt_compaction_summary_with_model_client_async(
                    self.model_client,
                    self.session_config_store,
                    self.tool_safe_point,
                    self.composition_environment,
                    self.source_agent_run_id,
                    self.manual_compaction,
                    request,
                )
                .await,
            )
        })
    }

    fn generate_next_async<'b>(
        &'b self,
        req: &'b GenerateDriverRequest,
    ) -> super::GenerateDriverFuture<'b, GenerateDriverOutcome> {
        Box::pin(async move {
            let session_config = match &req.session_config {
                Some(config) => config.clone(),
                None => self
                    .session_config_store
                    .get_session_config(req.session_id.as_str())?
                    .unwrap_or_else(ModelSessionConfig::default),
            };
            let request = ModelClientRequest {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                loop_index: req.loop_index,
                provider_prompt_cache_key: req.provider_prompt_cache_key.clone(),
                provider_prompt_cache_retention: req.provider_prompt_cache_retention.clone(),
                system_prompt_manifest_json: req.system_prompt_manifest_json.clone(),
                compression_stats_json: req.compression_stats_json.clone(),
                context_token_estimate: req.context_token_estimate,
                prepared_prompt: req.prepared_prompt.clone(),
                session_config,
            };
            let request_id = self.commit_main_request_started(&request, req)?;
            let dispatch =
                ModelDispatchWitness::new(ModelRequestPurposeV1::Main, request_id.clone());
            let response = self
                .model_client
                .generate_with_dispatch(&request, &dispatch)
                .await
                .map_err(|mut error| {
                    error.classify_context_pressure(
                        req.model_context_tokens,
                        req.prepared_prompt.max_output_tokens,
                    );
                    GenerateDriverError::from_model_client(error)
                        .with_model_request_id(request_id.clone())
                })?;
            self.commit_reasoning(req, request_id, &response.generate_result)?;
            Ok(GenerateDriverOutcome {
                generate_result: response.generate_result,
                provider_attempts: response.provider_attempts,
            })
        })
    }

    fn generate_next_with_sink_async<'b>(
        &'b self,
        req: &'b GenerateDriverRequest,
        sink: &'b mut (dyn FnMut(TurnUpdate) + Send),
    ) -> super::GenerateDriverFuture<'b, GenerateDriverOutcome> {
        Box::pin(async move {
            let session_config = match &req.session_config {
                Some(config) => config.clone(),
                None => self
                    .session_config_store
                    .get_session_config(req.session_id.as_str())?
                    .unwrap_or_else(ModelSessionConfig::default),
            };
            let request = ModelClientRequest {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                loop_index: req.loop_index,
                provider_prompt_cache_key: req.provider_prompt_cache_key.clone(),
                provider_prompt_cache_retention: req.provider_prompt_cache_retention.clone(),
                system_prompt_manifest_json: req.system_prompt_manifest_json.clone(),
                compression_stats_json: req.compression_stats_json.clone(),
                context_token_estimate: req.context_token_estimate,
                prepared_prompt: req.prepared_prompt.clone(),
                session_config,
            };
            let request_id = self.commit_main_request_started(&request, req)?;
            let dispatch =
                ModelDispatchWitness::new(ModelRequestPurposeV1::Main, request_id.clone());
            sink(TurnUpdate::ModelRequestStart {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                purpose: ModelRequestPurposeV1::Main,
                context_token_estimate: req.context_token_estimate,
                message: None,
                process_state: RuntimeProcessState::Thinking,
                elapsed_ms: 0,
                initial_content: String::new(),
            });
            sink(TurnUpdate::Status {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                message: None,
                process_state: RuntimeProcessState::Thinking,
            });
            let mut visible_stream_content = String::new();
            let mut reasoning = ReasoningAttempt::new(self.tool_safe_point, req, request_id);
            let mut safe_point_error = None;
            let mut output_fence = self.tool_safe_point;
            let mut response = self
                .model_client
                .generate_stream_with_dispatch(&request, &dispatch, &mut |event| {
                    if safe_point_error.is_some() {
                        return;
                    }
                    let has_output = match &event {
                        ModelClientStreamEvent::Reasoning { text } => !text.is_empty(),
                        ModelClientStreamEvent::Token { content } => !content.is_empty(),
                        ModelClientStreamEvent::ToolCallPreparing { .. }
                        | ModelClientStreamEvent::ToolCallReady { .. }
                        | ModelClientStreamEvent::Done { .. } => true,
                        ModelClientStreamEvent::ReplaceContent { content } => !content.is_empty(),
                        _ => false,
                    };
                    if has_output {
                        if let Some(fence) = output_fence.take() {
                            // Visible output proves a dispatch even if cancellation wins before usage.
                            req.observed_usage
                                .lock()
                                .expect("stream usage lock")
                                .get_or_insert_with(Default::default);
                            if let Err(error) = fence.commit(ToolSafePoint::ModelOutputReady) {
                                dispatch.set_request_id(None);
                                safe_point_error = Some(error);
                                return;
                            }
                        }
                    }
                    if let ModelClientStreamEvent::Reasoning { text } = &event {
                        if text.is_empty() {
                            dispatch.set_request_id(None);
                            let restarted = reasoning
                                .seal("interrupted")
                                .and_then(|()| self.commit_main_request_started(&request, req));
                            match restarted {
                                Ok(id) => {
                                    dispatch.set_request_id(id.clone());
                                    reasoning =
                                        ReasoningAttempt::new(self.tool_safe_point, req, id);
                                }
                                Err(error) => {
                                    safe_point_error = Some(error);
                                    return;
                                }
                            }
                        } else {
                            reasoning.text.clone_from(text);
                            if let Some(request_id) = &reasoning.request_id {
                                sink(TurnUpdate::Reasoning {
                                    session_id: req.session_id.clone(),
                                    turn_id: req.turn_id.clone(),
                                    request_id: request_id.clone(),
                                    text: text.clone(),
                                });
                            }
                        }
                    }
                    match &event {
                        ModelClientStreamEvent::Token { content } if !content.is_empty() => {
                            visible_stream_content.push_str(content);
                        }
                        ModelClientStreamEvent::ReplaceContent { content } => {
                            visible_stream_content.clone_from(content);
                        }
                        _ => {}
                    }
                    forward_model_client_stream_event(req, sink, event);
                })
                .await;
            if let Some(error) = safe_point_error {
                return Err(error.into());
            }
            if let Err(error) = &mut response {
                error.classify_context_pressure(
                    req.model_context_tokens,
                    req.prepared_prompt.max_output_tokens,
                );
                if error.kind.is_output_token_limit() {
                    if let Some(fence) = output_fence.take() {
                        fence.commit(ToolSafePoint::ModelOutputReady)?;
                    }
                }
                let status = if error.kind == crate::model::ModelClientErrorKind::EmptyFinalResponse
                {
                    "done"
                } else {
                    "interrupted"
                };
                reasoning.seal(status)?;
            }
            let response = response.map_err(|mut error| {
                let output_token_limit = error.kind.is_output_token_limit();
                if output_token_limit {
                    if error.partial_content.is_empty() {
                        error.partial_content =
                            std::mem::take(&mut visible_stream_content).into_boxed_str();
                    } else if *error.partial_content != visible_stream_content {
                        sink(TurnUpdate::ReplaceContent {
                            session_id: req.session_id.clone(),
                            turn_id: req.turn_id.clone(),
                            content: error.partial_content.to_string(),
                        });
                    }
                    sink(TurnUpdate::ModelDone {
                        session_id: req.session_id.clone(),
                        turn_id: req.turn_id.clone(),
                        finish_reason: Some("incomplete_output_token_limit".to_string()),
                        process_state: RuntimeProcessState::Waiting,
                    });
                } else if !visible_stream_content.is_empty() {
                    sink(TurnUpdate::ReplaceContent {
                        session_id: req.session_id.clone(),
                        turn_id: req.turn_id.clone(),
                        content: String::new(),
                    });
                }
                let reason = error
                    .terminal_response_reason()
                    .unwrap_or_else(|| error.kind.as_str())
                    .to_string();
                let retryable = error.retryable;
                let error = GenerateDriverError::from_model_client(error)
                    .with_model_request_id(reasoning.request_id.clone());
                if !error.is_context_overflow() {
                    sink(TurnUpdate::RuntimeError {
                        session_id: req.session_id.clone(),
                        turn_id: req.turn_id.clone(),
                        message: error.message.clone(),
                        process_state: RuntimeProcessState::from_provider_error_reason(
                            reason.as_str(),
                        ),
                        reason,
                        retryable,
                    });
                }
                error
            })?;
            if let Some(fence) = output_fence {
                fence.commit(ToolSafePoint::ModelOutputReady)?;
            }
            if let Some(text) = response
                .generate_result
                .reasoning_content
                .as_ref()
                .filter(|text| !text.trim().is_empty())
            {
                reasoning.text.clone_from(text);
            }
            reasoning.seal("done")?;
            Ok(GenerateDriverOutcome {
                generate_result: response.generate_result,
                provider_attempts: response.provider_attempts,
            })
        })
    }
}

fn forward_model_client_stream_event(
    req: &GenerateDriverRequest,
    sink: &mut dyn FnMut(TurnUpdate),
    event: ModelClientStreamEvent,
) {
    match event {
        ModelClientStreamEvent::Usage { usage } => {
            *req.observed_usage.lock().expect("stream usage lock") = Some(usage);
        }
        ModelClientStreamEvent::Reasoning { .. } => {}
        ModelClientStreamEvent::RequestStart {
            message,
            process_state,
            elapsed_ms,
        } => {
            let _ = elapsed_ms;
            sink(TurnUpdate::Status {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                message,
                process_state,
            });
        }
        ModelClientStreamEvent::Token { content } => {
            sink(TurnUpdate::Token {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                content,
            });
        }
        ModelClientStreamEvent::ReplaceContent { content } => {
            sink(TurnUpdate::ReplaceContent {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                content,
            });
        }
        ModelClientStreamEvent::Status {
            message,
            process_state,
        } => {
            sink(TurnUpdate::Status {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                message,
                process_state,
            });
        }
        ModelClientStreamEvent::ToolCallPreparing { name } => {
            let process_state = RuntimeProcessState::from_tool_name(name.as_str());
            sink(TurnUpdate::ToolCallPreparing {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                name,
                process_state,
            });
        }
        ModelClientStreamEvent::ToolCallReady {
            call_id,
            provider_item_id,
            name,
            args_json,
            args_preview,
        } => {
            let process_state = RuntimeProcessState::from_tool_name(name.as_str());
            sink(TurnUpdate::ToolCallReady {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                call_id,
                provider_item_id,
                name,
                process_state,
                args_json,
                args_preview,
            });
        }
        ModelClientStreamEvent::Done { finish_reason } => {
            sink(TurnUpdate::ModelDone {
                session_id: req.session_id.clone(),
                turn_id: req.turn_id.clone(),
                finish_reason,
                process_state: RuntimeProcessState::Synthesizing,
            });
        }
    }
}

async fn generate_prompt_compaction_summary_with_model_client_async<
    M: ModelClient,
    S: ModelSessionConfigStore,
>(
    model_client: &M,
    session_config_store: &S,
    tool_safe_point: Option<&super::ToolSafePointDispatcher<'_>>,
    composition_environment: Option<&crate::extension::composition::AgentCompositionEnvironmentV1>,
    source_agent_run_id: Option<&str>,
    manual_compaction: bool,
    request: &ModelCompactionSummaryCandidateRequest,
) -> super::GenerateDriverPromptCompactionOutcome {
    let mut session_config =
        match session_config_store.get_session_config(request.session_id.as_str()) {
            Ok(config) => config.unwrap_or_else(ModelSessionConfig::default),
            Err(err) => {
                return super::GenerateDriverPromptCompactionOutcome {
                    source_request: None,
                    result: Err(PromptCompactionError::provider(format!(
                        "load model compaction session config failed: {err}"
                    ))),
                    resource_usage: AgentRunResourceUsageV1::default(),
                };
            }
        };
    let configured_max_output_tokens = session_config
        .max_output_tokens
        .unwrap_or(DEFAULT_MODEL_OUTPUT_TOKENS);
    if request.max_output_tokens == 0 || request.max_output_tokens > configured_max_output_tokens {
        return super::GenerateDriverPromptCompactionOutcome {
            source_request: None,
            result: Err(PromptCompactionError::provider(format!(
                "model compaction output limit invalid: request={} model={configured_max_output_tokens}",
                request.max_output_tokens
            ))),
            resource_usage: AgentRunResourceUsageV1::default(),
        };
    }
    let summary_max_output_tokens = request.max_output_tokens;
    let prepared_prompt = match crate::model::prepared_prompt::PreparedPromptV1::new(
        None,
        vec![crate::model::prepared_prompt::ModelMessageV1 {
            message_id: format!("msg:{}:prompt_compaction", request.turn_id),
            role: crate::model::prepared_prompt::ModelMessageRoleV1::User,
            content: request.prompt.clone(),
            tool_calls: vec![],
            tool_call_id: None,
            reasoning_content: None,
        }],
        vec![],
        ModelToolChoice::None,
        summary_max_output_tokens,
    ) {
        Ok(prepared_prompt) => prepared_prompt,
        Err(err) => {
            return super::GenerateDriverPromptCompactionOutcome {
                source_request: None,
                result: Err(PromptCompactionError::provider(err)),
                resource_usage: AgentRunResourceUsageV1::default(),
            };
        }
    };
    let context_token_estimate =
        match super::generate_request::estimate_prepared_prompt_input_tokens(&prepared_prompt) {
            Ok(tokens) if tokens <= request.input_limit_tokens => tokens,
            Ok(tokens) => {
                return super::GenerateDriverPromptCompactionOutcome {
                    source_request: None,
                    result: Err(PromptCompactionError::provider(format!(
                        "model compaction input budget exceeded: estimatedTokens={tokens} inputLimitTokens={}",
                        request.input_limit_tokens
                    ))),
                    resource_usage: AgentRunResourceUsageV1::default(),
                };
            }
            Err(error) => {
                return super::GenerateDriverPromptCompactionOutcome {
                    source_request: None,
                    result: Err(PromptCompactionError::provider(error)),
                    resource_usage: AgentRunResourceUsageV1::default(),
                };
            }
        };
    session_config.max_output_tokens = Some(summary_max_output_tokens);
    session_config.timeout_ms = session_config
        .timeout_ms
        .max(PROMPT_COMPACTION_SUMMARY_MIN_TIMEOUT_MS);
    let compaction_prompt = prepared_prompt.messages[0].clone();
    let client_request = ModelClientRequest {
        session_id: request.session_id.clone(),
        turn_id: new_turn_id(),
        loop_index: 0,
        provider_prompt_cache_key: None,
        provider_prompt_cache_retention: None,
        system_prompt_manifest_json: None,
        compression_stats_json: None,
        context_token_estimate,
        prepared_prompt,
        session_config,
    };
    let mut source_request = None;
    let mut durable_request_id = None;
    if let Some(sink) = tool_safe_point {
        if source_agent_run_id.is_none_or(str::is_empty) && !manual_compaction {
            return super::GenerateDriverPromptCompactionOutcome {
                source_request: None,
                result: Err(PromptCompactionError::durability(
                    "compaction source AgentRun identity missing",
                )),
                resource_usage: AgentRunResourceUsageV1::default(),
            };
        }
        let composition = match composition_environment
            .ok_or_else(|| "model compaction durability requires agent composition".to_string())
            .and_then(|environment| environment.resolve_request(&client_request))
        {
            Ok(composition) => composition,
            Err(error) => {
                return super::GenerateDriverPromptCompactionOutcome {
                    source_request: None,
                    result: Err(PromptCompactionError::durability(error)),
                    resource_usage: AgentRunResourceUsageV1::default(),
                };
            }
        };
        let started = ModelRequestStartedV1::from_request(
            ModelRequestPurposeV1::Compaction,
            &client_request,
            vec![ModelObservationV1::CompactionPrompt {
                message: compaction_prompt,
            }],
            composition,
        );
        if let Err(error) = started.and_then(|started| {
            let request_id = started.request_id().to_string();
            sink.commit(ToolSafePoint::ModelRequestStarted(started))?;
            if let Some(agent_run_id) = source_agent_run_id {
                source_request = Some(super::prompt_compaction_commit::CompactionSourceRequest {
                    agent_run_id: agent_run_id.into(),
                    request_id: request_id.clone(),
                    request_turn_id: client_request.turn_id.clone(),
                    prompt_sha256: super::canonical_json::sha256(
                        "centaeris.compaction_prompt.v1",
                        &client_request.prepared_prompt.messages[0].content,
                    )?,
                });
            }
            durable_request_id = Some(request_id);
            Ok(())
        }) {
            return super::GenerateDriverPromptCompactionOutcome {
                source_request: None,
                result: Err(PromptCompactionError::durability(error)),
                resource_usage: AgentRunResourceUsageV1::default(),
            };
        }
    }
    let dispatch = ModelDispatchWitness::new(ModelRequestPurposeV1::Compaction, durable_request_id);
    let response = model_client
        .generate_with_dispatch(&client_request, &dispatch)
        .await;
    match response {
        Ok(response) => {
            let mut resource_usage = AgentRunResourceUsageV1::default();
            resource_usage.record_completed_provider_round(
                &response.generate_result,
                context_token_estimate,
                response.provider_attempts,
            );
            super::GenerateDriverPromptCompactionOutcome {
                source_request,
                result: Ok(response.generate_result.content),
                resource_usage,
            }
        }
        Err(err) => {
            let mut resource_usage = AgentRunResourceUsageV1::default();
            resource_usage.record_provider_attempts(context_token_estimate, err.provider_attempts);
            super::GenerateDriverPromptCompactionOutcome {
                source_request: None,
                result: Err(PromptCompactionError::provider(format!(
                    "model compaction request failed(kind={},retryable={}): {}",
                    err.kind.as_str(),
                    err.retryable,
                    err.message
                ))),
                resource_usage,
            }
        }
    }
}

#[derive(Debug, Clone)]
pub(super) struct PreparedTurnGeneration {
    session_id: String,
    turn_id: String,
    input: TurnInput,
    agent_run_identity: Option<RuntimeAgentRunIdentityV1>,
    generate_req: GenerateDriverRequest,
}

impl PreparedTurnGeneration {
    pub(super) fn new(
        session_id: String,
        turn_id: String,
        input: TurnInput,
        agent_run_identity: Option<RuntimeAgentRunIdentityV1>,
        generate_req: GenerateDriverRequest,
    ) -> Self {
        Self {
            session_id,
            turn_id,
            input,
            agent_run_identity,
            generate_req,
        }
    }
}

pub(super) async fn drive_generate_once_async<D: AsyncGenerateDriver>(
    driver: &D,
    req: &GenerateDriverRequest,
) -> Result<(GenerateResult, u32), GenerateDriverError> {
    Ok(generate_outcome_to_result(
        driver.generate_next_async(req).await?,
    ))
}

pub(super) async fn drive_generate_once_with_sink_async<D: AsyncGenerateDriver>(
    driver: &D,
    req: &GenerateDriverRequest,
    sink: &mut (dyn FnMut(TurnUpdate) + Send),
) -> Result<(GenerateResult, u32), GenerateDriverError> {
    Ok(generate_outcome_to_result(
        driver.generate_next_with_sink_async(req, sink).await?,
    ))
}

pub(super) async fn drive_prepared_turn_async<D: AsyncGenerateDriver>(
    driver: &D,
    prepared: PreparedTurnGeneration,
) -> Result<ProcessTurnRequest, GenerateDriverError> {
    let generated = drive_generate_once_async(driver, &prepared.generate_req).await;
    prepared.into_turn_result(generated)
}

pub(super) async fn drive_prepared_turn_with_sink_async<D: AsyncGenerateDriver>(
    driver: &D,
    prepared: PreparedTurnGeneration,
    sink: &mut (dyn FnMut(TurnUpdate) + Send),
) -> Result<ProcessTurnRequest, GenerateDriverError> {
    let generated = drive_generate_once_with_sink_async(driver, &prepared.generate_req, sink).await;
    prepared.into_turn_result(generated)
}

fn generate_outcome_to_result(outcome: GenerateDriverOutcome) -> (GenerateResult, u32) {
    (outcome.generate_result, outcome.provider_attempts)
}

impl PreparedTurnGeneration {
    fn into_turn_result(
        self,
        result: Result<(GenerateResult, u32), GenerateDriverError>,
    ) -> Result<ProcessTurnRequest, GenerateDriverError> {
        match result {
            Ok((result, attempts)) => Ok(self.into_turn_request(result, attempts)),
            Err(mut error) => {
                if error.is_context_overflow() {
                    error.model_prompt = Some(Box::new(self.generate_req.prepared_prompt));
                }
                Err(error)
            }
        }
    }

    fn into_turn_request(
        self,
        generate_result: GenerateResult,
        provider_attempts: u32,
    ) -> ProcessTurnRequest {
        ProcessTurnRequest {
            session_id: self.session_id,
            turn_id: self.turn_id,
            input: self.input,
            agent_run_identity: self.agent_run_identity,
            generate_result,
            agent_run_resource_usage: AgentRunResourceUsageV1 {
                provider_attempts,
                ..AgentRunResourceUsageV1::default()
            },
        }
    }
}

pub(super) fn emit_runtime_events_to_stream(
    runtime_events: &[RuntimeEventProjection],
    sink: &mut dyn FnMut(TurnUpdate),
) {
    emit_runtime_events_to_stream_excluding(runtime_events, sink, None);
}

pub(super) fn emit_runtime_events_to_stream_excluding(
    runtime_events: &[RuntimeEventProjection],
    sink: &mut dyn FnMut(TurnUpdate),
    streamed_session_event_ids: Option<&HashSet<String>>,
) {
    for event in runtime_events {
        if event.visibility != RuntimeEventVisibility::User {
            continue;
        }
        if streamed_session_event_ids.is_some_and(|ids| ids.contains(event.event_id.as_str())) {
            continue;
        }
        sink(TurnUpdate::RuntimeEvent {
            event: event.clone(),
        });
    }
}

pub(super) fn push_runtime_event_with_optional_stream<TSink>(
    runtime_events: &mut Vec<RuntimeEventProjection>,
    stream_sink: &mut Option<&mut TSink>,
    event: RuntimeEventProjection,
) where
    TSink: FnMut(TurnUpdate) + ?Sized,
{
    if let Some(sink) = stream_sink.as_deref_mut() {
        emit_runtime_event_to_stream(&event, sink);
    }
    runtime_events.push(event);
}

pub(super) fn track_streamed_runtime_event_id(
    event: &TurnUpdate,
    streamed_session_event_ids: &mut HashSet<String>,
) {
    if let TurnUpdate::RuntimeEvent { event } = event {
        streamed_session_event_ids.insert(event.event_id.clone());
    }
}

pub(super) fn continuation_run_stop(continuation: QueryContinuation) -> Option<AgentRunStop> {
    match continuation {
        QueryContinuation::AwaitQuestion => Some(AgentRunStop::QuestionWait),
        QueryContinuation::AwaitRuntimeJob => Some(AgentRunStop::RuntimeJobWait),
        QueryContinuation::CompleteTerminalTool => Some(AgentRunStop::TerminalTool),
        QueryContinuation::Finalize => Some(AgentRunStop::Finalized),
        QueryContinuation::Continue => None,
    }
}

fn emit_runtime_event_to_stream<TSink>(event: &RuntimeEventProjection, sink: &mut TSink)
where
    TSink: FnMut(TurnUpdate) + ?Sized,
{
    if event.visibility != RuntimeEventVisibility::User {
        return;
    }
    sink(TurnUpdate::RuntimeEvent {
        event: event.clone(),
    });
}
