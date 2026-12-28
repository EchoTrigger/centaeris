use super::*;
use std::sync::Arc;

pub struct OpenAiResponsesModelClient<T: JsonHttpTransport> {
    registry: Arc<ModelProviderRegistry>,
    pub(super) transport: T,
}

impl<T: JsonHttpTransport> OpenAiResponsesModelClient<T> {
    pub fn new(registry: ModelProviderRegistry, transport: T) -> Self {
        Self::with_shared_registry(Arc::new(registry), transport)
    }

    /// Reuses a provider registry with an attempt-scoped transport.
    pub fn with_shared_registry(registry: Arc<ModelProviderRegistry>, transport: T) -> Self {
        Self {
            registry,
            transport,
        }
    }

    fn build_http_request(
        &self,
        request: &ModelClientRequest,
        stream: bool,
    ) -> Result<JsonHttpRequest, ModelClientError> {
        let resolved = self
            .registry
            .resolve_session_config(&request.session_config)
            .map_err(|message| {
                ModelClientError::new(ModelClientErrorKind::InvalidRequest, message, false)
            })?;
        validate_provider_image_capability(&resolved.provider.info, request)?;
        if resolved.provider.info.wire_api != WireApi::OpenAiResponses {
            return Err(ModelClientError::new(
                ModelClientErrorKind::InvalidRequest,
                format!(
                    "openai-responses adapter does not support wire_api={:?}",
                    resolved.provider.info.wire_api
                ),
                false,
            ));
        }
        let base_url = resolved.effective_api_base.ok_or_else(|| {
            ModelClientError::new(
                ModelClientErrorKind::InvalidRequest,
                "provider api_base is required for openai-responses adapter",
                false,
            )
        })?;
        let url = format!("{}/responses", base_url.trim_end_matches('/'));
        request
            .prepared_prompt
            .validate()
            .map_err(invalid_openai_compatible_request)?;
        let mut headers = resolved.provider.headers.clone();
        headers.extend(
            resolved
                .provider
                .info
                .resolve_auth_headers()
                .map_err(|message| {
                    ModelClientError::new(ModelClientErrorKind::AuthFailed, message, false)
                })?,
        );
        headers.insert("content-type".to_string(), "application/json".to_string());
        let payload = OpenAiResponsesRequest {
            model: resolved.session_config.model.clone(),
            prompt_cache_key: build_openai_responses_prompt_cache_key(
                request,
                resolved.session_config.model.as_str(),
            ),
            prompt_cache_retention: (resolved.provider.info.provider_kind
                == ModelProviderKind::OpenAi)
                .then(|| request.provider_prompt_cache_retention.clone())
                .flatten(),
            instructions: request
                .prepared_prompt
                .system_prompt
                .as_deref()
                .map(str::trim)
                .filter(|value| !value.is_empty())
                .map(ToString::to_string),
            input: build_openai_responses_input(request)?,
            stream,
            max_output_tokens: prepared_prompt_max_output_tokens(
                request,
                &resolved.session_config,
            )?,
            reasoning: match self
                .registry
                .authorized_thinking_mode(&resolved.session_config)
            {
                Some(effort) => Some(responses_reasoning(effort)),
                None => build_openai_responses_reasoning(
                    resolved.session_config.thinking_mode.as_deref(),
                )?,
            },
            tools: build_openai_responses_tools(request),
            tool_choice: build_openai_responses_tool_choice(request),
        };
        let body_json = serde_json::to_string(&payload).map_err(|err| {
            ModelClientError::new(
                ModelClientErrorKind::InvalidRequest,
                format!("serialize openai-responses request failed: {err}"),
                false,
            )
        })?;
        Ok(JsonHttpRequest {
            method: "POST".to_string(),
            url,
            headers,
            timeout_ms: resolved.effective_timeout_ms,
            sse_idle_timeout_ms: DEFAULT_MODEL_SSE_IDLE_TIMEOUT_MS,
            body_json: body_json.into(),
        })
    }

    fn parse_http_response(
        &self,
        response: JsonHttpResponse,
    ) -> Result<ModelClientResponse, ModelClientError> {
        if response.status_code >= 400 {
            return Err(map_openai_responses_http_error(
                response.status_code,
                response.body_json.as_str(),
            ));
        }
        let parsed: OpenAiResponsesResponse = serde_json::from_str(response.body_json.as_str())
            .map_err(|err| {
                ModelClientError::invalid_response(format!(
                    "parse openai-responses response failed: {err}"
                ))
                .with_usage(OpenAiResponsesUsage::from_error_body(
                    response.body_json.as_str(),
                ))
            })?;
        let incomplete_reason = parsed
            .incomplete_details
            .as_ref()
            .and_then(|details| details.reason.as_deref());
        let finish_reason = if matches!(
            incomplete_reason,
            Some("max_output_tokens" | "context_length_exceeded")
        ) {
            incomplete_reason
        } else {
            parsed.status.as_deref()
        };
        let usage = parsed
            .usage
            .as_ref()
            .map(WireUsage::snapshot)
            .unwrap_or_default();
        let attach_usage = |error: ModelClientError| error.with_usage(usage.clone());
        if let Err(error) = reject_openai_responses_finish_reason(finish_reason) {
            return Err(attach_usage(
                if finish_reason == Some("max_output_tokens") {
                    error
                        .with_partial_content(extract_openai_responses_partial_text(
                            parsed.output_text,
                            parsed.output.as_deref(),
                        ))
                        .with_truncated_tool_calls(
                            parsed
                                .output
                                .as_deref()
                                .map(truncated_openai_responses_tool_calls)
                                .unwrap_or_default(),
                        )
                } else {
                    error
                },
            ));
        }
        parsed.validate_completion().map_err(attach_usage)?;
        let provider_request_id = parsed.id;
        let tool_calls =
            extract_openai_responses_tool_calls(parsed.output.as_deref()).map_err(attach_usage)?;
        validate_provider_tool_call_arguments("openai-responses", &tool_calls)
            .map_err(attach_usage)?;
        let reasoning =
            extract_openai_responses_reasoning(parsed.output.as_deref()).map_err(attach_usage)?;
        let content =
            extract_openai_responses_text(parsed.output_text.clone(), parsed.output.as_deref());
        if content.trim().is_empty() && tool_calls.is_empty() {
            return Err(attach_usage(ModelClientError::empty_final_response()));
        }
        Ok(ModelClientResponse {
            request_timings: None,
            generate_result: GenerateResult {
                content,
                tool_calls,
                continuation_reasoning_content: None,
                reasoning_content: reasoning,
                usage,
            },
            provider_request_id,
            provider_latency_ms: None,
            provider_attempts: 1,
        })
    }
}

impl<T: JsonHttpTransport> ModelClient for OpenAiResponsesModelClient<T> {
    fn generate<'a>(
        &'a self,
        request: &'a ModelClientRequest,
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(async move {
            let request_started = tokio::time::Instant::now();
            let http_request = self
                .build_http_request(request, false)
                .map_err(|error| preparation_failure(error, request_started))?;
            execute_json_model_response_once(
                &self.transport,
                &http_request,
                request_started,
                |response| self.parse_http_response(response),
            )
            .await
        })
    }

    fn generate_stream<'a>(
        &'a self,
        request: &'a ModelClientRequest,
        sink: &'a mut (dyn FnMut(ModelClientStreamEvent) + Send),
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(async move {
            let request_started = tokio::time::Instant::now();
            let http_request = self
                .build_http_request(request, true)
                .map_err(|error| preparation_failure(error, request_started))?;
            let mut stream_state = OpenAiResponsesStreamState::default();
            let mut emitted_reasoning = String::new();
            let attempted = execute_sse_once(
                &self.transport,
                &http_request,
                request_started,
                &mut |chunk| {
                    let mut progress = SseAttemptProgress::default();
                    let updates = match stream_state.consume_chunk(chunk.as_str(), 1, sink) {
                        Ok(updates) => updates,
                        Err(error) => {
                            return SseAttemptProgress {
                                terminal: true,
                                stop_after_frame: true,
                                terminal_error: Some(error),
                                ..Default::default()
                            };
                        }
                    };
                    let reasoning = stream_state.reasoning_snapshot();
                    if reasoning != emitted_reasoning {
                        emitted_reasoning.clone_from(&reasoning);
                        sink(ModelClientStreamEvent::Reasoning { text: reasoning });
                    }
                    for update in updates {
                        match update {
                            OpenAiResponsesStreamUpdate::Token { content } => {
                                sink(ModelClientStreamEvent::Token { content });
                            }
                            OpenAiResponsesStreamUpdate::Status {
                                message,
                                process_state,
                            }
                            | OpenAiResponsesStreamUpdate::ProcessStatus {
                                message,
                                process_state,
                            } => sink(ModelClientStreamEvent::Status {
                                message,
                                process_state,
                            }),
                            OpenAiResponsesStreamUpdate::ToolCallPreparing { name } => {
                                sink(ModelClientStreamEvent::ToolCallPreparing { name });
                            }
                            OpenAiResponsesStreamUpdate::Done { finish_reason } => {
                                progress.terminal = true;
                                progress.terminal_error =
                                    stream_state.terminal_error(finish_reason.as_deref());
                                progress.stop_after_frame = true;
                            }
                        }
                    }
                    progress
                },
            )
            .await
            .map_err(|error| error.with_usage(stream_state.usage.snapshot()))?;
            let response = attempted.response;
            if response.status_code >= 400 {
                return Err(map_openai_responses_http_error(
                    response.status_code,
                    response.body_json.as_str(),
                )
                .with_usage(stream_state.usage.snapshot())
                .with_http_response(response.status_code, &response.headers)
                .with_provider_attempts(attempted.attempts)
                .with_request_timings(attempted.request_timings));
            }
            let item_ids = std::mem::take(&mut stream_state.item_ids);
            let parsed = stream_state.completed_response.ok_or_else(|| {
                ModelClientError::invalid_response(
                    "openai-responses stream is missing a terminal result",
                )
                .with_provider_attempts(attempted.attempts)
                .with_usage(stream_state.usage.snapshot())
                .with_request_timings(attempted.request_timings.clone())
            })?;
            let finish_reason = parsed.status.clone();
            let mut parsed_response = self
                .parse_http_response(JsonHttpResponse {
                    timings: response.timings,
                    status_code: response.status_code,
                    headers: response.headers,
                    body_json: serde_json::to_string(&parsed).map_err(|err| {
                        ModelClientError::new(
                            ModelClientErrorKind::Provider,
                            format!("serialize openai-responses completion failed: {err}"),
                            false,
                        )
                    })?,
                })
                .map_err(|mut error| {
                    let mut timings = attempted.request_timings.clone();
                    timings.total_ms = request_started.elapsed().as_millis() as u64;
                    error.request_timings = Some(Box::new(timings));
                    error.with_provider_attempts(attempted.attempts)
                })?;
            parsed_response.provider_attempts = attempted.attempts;
            let mut timings = attempted.request_timings;
            timings.total_ms = request_started.elapsed().as_millis() as u64;
            parsed_response.request_timings = Some(timings);
            emit_stream_completion(sink, &parsed_response, item_ids, finish_reason);
            Ok(parsed_response)
        })
    }
}

pub(super) fn build_openai_responses_prompt_cache_key(
    request: &ModelClientRequest,
    model: &str,
) -> Option<String> {
    let seed = request.provider_prompt_cache_key.as_deref()?.trim();
    if seed.is_empty() {
        return None;
    }
    Some(format!(
        "centaeris-pcache-v1:{}",
        stable_model_client_hash(
            serde_json::json!({
                "schema": "openai_responses_prompt_cache_key_v1",
                "seed": seed,
                "model": model,
            })
            .to_string()
            .as_str()
        )
    ))
}

pub(super) fn stable_model_client_hash(value: &str) -> String {
    let mut hash = 1469598103934665603u64;
    for byte in value.as_bytes() {
        hash ^= u64::from(*byte);
        hash = hash.wrapping_mul(1099511628211);
    }
    format!("{hash:016x}")
}

impl WireUsage for OpenAiResponsesUsage {
    fn merge(&mut self, update: Self) {
        self.input_tokens = update.input_tokens.or(self.input_tokens);
        self.output_tokens = update.output_tokens.or(self.output_tokens);
        self.total_tokens = update.total_tokens.or(self.total_tokens);
        OpenAiTokenDetails::merge(&mut self.input_tokens_details, update.input_tokens_details);
        OpenAiTokenDetails::merge(
            &mut self.prompt_tokens_details,
            update.prompt_tokens_details,
        );
        OpenAiTokenDetails::merge(
            &mut self.output_tokens_details,
            update.output_tokens_details,
        );
    }

    fn snapshot(&self) -> ProviderTokenUsageV1 {
        openai_usage(
            self.input_tokens,
            self.output_tokens,
            self.total_tokens,
            self.input_tokens_details
                .as_ref()
                .and_then(|details| details.cached_tokens)
                .or_else(|| self.prompt_tokens_details.as_ref()?.cached_tokens),
            None,
            self.output_tokens_details
                .as_ref()
                .and_then(|details| details.reasoning_tokens),
        )
    }
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(super) enum OpenAiResponsesInputItem {
    Message {
        role: String,
        content: Vec<OpenAiResponsesInputContentItem>,
    },
    FunctionCall {
        call_id: String,
        name: String,
        arguments: String,
    },
    FunctionCallOutput {
        call_id: String,
        output: String,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(tag = "type", rename_all = "snake_case")]
pub(super) enum OpenAiResponsesInputContentItem {
    InputText { text: String },
    InputImage { image_url: String },
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub(super) struct OpenAiResponsesRequest {
    model: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    prompt_cache_key: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    prompt_cache_retention: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    instructions: Option<String>,
    input: Vec<OpenAiResponsesInputItem>,
    #[serde(default)]
    stream: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    max_output_tokens: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    reasoning: Option<OpenAiResponsesReasoning>,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    tools: Vec<OpenAiResponsesToolDefinition>,
    #[serde(skip_serializing_if = "Option::is_none")]
    tool_choice: Option<OpenAiResponsesToolChoice>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub(super) struct OpenAiResponsesReasoning {
    effort: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    summary: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub(super) struct OpenAiResponsesResponse {
    error: Option<Value>,
    id: Option<String>,
    status: Option<String>,
    incomplete_details: Option<OpenAiResponsesIncompleteDetails>,
    output_text: Option<String>,
    output: Option<Vec<Value>>,
    usage: Option<OpenAiResponsesUsage>,
}

impl OpenAiResponsesResponse {
    fn validate_completion(&self) -> Result<(), ModelClientError> {
        let invalid = || {
            ModelClientError::invalid_response(
                "openai-responses response contained an invalid terminal result",
            )
        };
        if self.status.as_deref() != Some("completed")
            || !self.id.as_deref().is_some_and(valid_response_id)
            || self.error.is_some()
            || self.incomplete_details.is_some()
            || (self.output.is_none() && self.output_text.is_none())
        {
            return Err(invalid());
        }
        let mut item_ids = std::collections::HashSet::new();
        for item in self.output.as_deref().unwrap_or_default() {
            let kind = item
                .get("type")
                .and_then(Value::as_str)
                .filter(|kind| !kind.trim().is_empty())
                .ok_or_else(invalid)?;
            if let Some(id) = item.get("id") {
                let id = id
                    .as_str()
                    .filter(|id| valid_response_id(id))
                    .ok_or_else(invalid)?;
                if !item_ids.insert(id) {
                    return Err(invalid());
                }
            }
            if item
                .get("status")
                .is_some_and(|status| status != "completed")
                || item.get("error").is_some_and(|error| !error.is_null())
            {
                return Err(invalid());
            }
            if kind == "message" {
                let parts = item
                    .get("content")
                    .and_then(Value::as_array)
                    .ok_or_else(invalid)?;
                for part in parts {
                    match part.get("type").and_then(Value::as_str) {
                        Some("output_text" | "text")
                            if part.get("text").is_some_and(Value::is_string) => {}
                        Some("refusal") if part.get("refusal").is_some_and(Value::is_string) => {}
                        _ => return Err(invalid()),
                    }
                }
            }
        }
        Ok(())
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub(super) struct OpenAiResponsesIncompleteDetails {
    reason: Option<String>,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub(super) struct OpenAiResponsesUsage {
    input_tokens: Option<i64>,
    output_tokens: Option<i64>,
    total_tokens: Option<i64>,
    input_tokens_details: Option<OpenAiTokenDetails>,
    output_tokens_details: Option<OpenAiTokenDetails>,
    prompt_tokens_details: Option<OpenAiTokenDetails>,
}

#[derive(Debug, Clone, Deserialize)]
pub(super) struct OpenAiResponsesErrorEnvelope {
    error: Option<OpenAiResponsesErrorObject>,
}

#[derive(Debug, Clone, Deserialize)]
pub(super) struct OpenAiResponsesErrorObject {
    message: Option<String>,
    code: Option<String>,
    #[serde(rename = "type")]
    error_type: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub(super) struct OpenAiResponsesToolDefinition {
    #[serde(rename = "type")]
    tool_type: String,
    name: String,
    description: String,
    parameters: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(untagged)]
pub(super) enum OpenAiResponsesToolChoice {
    Mode(String),
    Function {
        #[serde(rename = "type")]
        tool_type: String,
        name: String,
    },
}

#[derive(Debug, Default)]
pub(super) struct OpenAiResponsesStreamState {
    item_ids: HashMap<String, String>,
    reasoning_parts: std::collections::BTreeMap<(u64, u64), String>,
    completed_response: Option<OpenAiResponsesResponse>,
    accumulated_output_text: String,
    created: bool,
    usage: OpenAiResponsesUsage,
    provider_request_id: Option<String>,
    function_calls_by_item: HashMap<String, OpenAiResponsesStreamFunctionCallState>,
}

#[derive(Debug, Default)]
pub(super) struct OpenAiResponsesStreamFunctionCallState {
    call_id: Option<String>,
    name: Option<String>,
    arguments: String,
    done: bool,
}

pub(super) enum OpenAiResponsesStreamUpdate {
    Token {
        content: String,
    },
    Status {
        message: Option<String>,
        process_state: RuntimeProcessState,
    },
    ProcessStatus {
        message: Option<String>,
        process_state: RuntimeProcessState,
    },
    ToolCallPreparing {
        name: String,
    },
    Done {
        finish_reason: Option<String>,
    },
}

pub(super) fn build_openai_responses_input(
    request: &ModelClientRequest,
) -> Result<Vec<OpenAiResponsesInputItem>, ModelClientError> {
    request
        .prepared_prompt
        .validate()
        .map_err(invalid_openai_compatible_request)?;
    let mut input = vec![];
    for item in &request.prepared_prompt.messages {
        if item
            .reasoning_content
            .as_deref()
            .is_some_and(|value| !value.trim().is_empty())
        {
            return Err(invalid_openai_compatible_request(format!(
                "openai_responses_reasoning_history_unsupported: messageId={}",
                item.message_id
            )));
        }
        let role = match item.role {
            ModelMessageRoleV1::System => "system",
            ModelMessageRoleV1::User => "user",
            ModelMessageRoleV1::Assistant => "assistant",
            ModelMessageRoleV1::Tool => {
                let call_id = item.tool_call_id.as_deref().ok_or_else(|| {
                    invalid_openai_compatible_request(format!(
                        "openai_responses_tool_result_missing_call_id: messageId={}",
                        item.message_id
                    ))
                })?;
                input.push(OpenAiResponsesInputItem::FunctionCallOutput {
                    call_id: call_id.to_string(),
                    output: item.content.clone(),
                });
                continue;
            }
        };
        let content = provider_input_parts(request, item)?
            .into_iter()
            .map(|part| match part {
                ProviderInputPart::Text(text) => {
                    OpenAiResponsesInputContentItem::InputText { text }
                }
                ProviderInputPart::Image {
                    content_type,
                    data_base64,
                } => OpenAiResponsesInputContentItem::InputImage {
                    image_url: image_data_url(content_type.as_str(), data_base64.as_str()),
                },
            })
            .collect::<Vec<_>>();
        if !content.is_empty() {
            input.push(OpenAiResponsesInputItem::Message {
                role: role.to_string(),
                content,
            });
        }
        for tool_call in &item.tool_calls {
            input.push(OpenAiResponsesInputItem::FunctionCall {
                call_id: tool_call.id.clone(),
                name: tool_call.name.clone(),
                arguments: tool_call.args_json.clone(),
            });
        }
    }
    Ok(input)
}

pub(super) fn build_openai_responses_reasoning(
    thinking_mode: Option<&str>,
) -> Result<Option<OpenAiResponsesReasoning>, ModelClientError> {
    let effort = thinking_mode
        .map(str::trim)
        .filter(|value| !value.is_empty() && *value != "default");
    let Some(effort) = effort else {
        return Ok(None);
    };
    if !matches!(effort, "none" | "low" | "medium" | "high" | "xhigh" | "max") {
        return Err(ModelClientError::new(
            ModelClientErrorKind::InvalidRequest,
            format!(
                "unsupported OpenAI Responses effort={effort}; expected none, low, medium, high, xhigh, or max"
            ),
            false,
        ));
    }
    Ok(Some(responses_reasoning(effort)))
}

fn responses_reasoning(effort: &str) -> OpenAiResponsesReasoning {
    OpenAiResponsesReasoning {
        effort: effort.to_string(),
        summary: (effort != "none").then(|| "auto".to_string()),
    }
}

pub(super) fn build_openai_responses_tools(
    request: &ModelClientRequest,
) -> Vec<OpenAiResponsesToolDefinition> {
    request
        .prepared_prompt
        .tool_definitions
        .iter()
        .map(|tool| OpenAiResponsesToolDefinition {
            tool_type: "function".to_string(),
            name: tool.name.clone(),
            description: tool.description.clone(),
            parameters: tool.input_schema.clone(),
        })
        .collect()
}

pub(super) fn build_openai_responses_tool_choice(
    request: &ModelClientRequest,
) -> Option<OpenAiResponsesToolChoice> {
    if request.prepared_prompt.tool_definitions.is_empty() {
        return None;
    }
    match &request.prepared_prompt.tool_choice {
        ModelToolChoice::None => Some(OpenAiResponsesToolChoice::Mode("none".to_string())),
        ModelToolChoice::Auto => Some(OpenAiResponsesToolChoice::Mode("auto".to_string())),
        ModelToolChoice::Required => Some(OpenAiResponsesToolChoice::Mode("required".to_string())),
        ModelToolChoice::Specific { name } => Some(OpenAiResponsesToolChoice::Function {
            tool_type: "function".to_string(),
            name: name.clone(),
        }),
    }
}

impl OpenAiResponsesStreamState {
    fn reasoning_snapshot(&self) -> String {
        self.reasoning_parts
            .values()
            .filter(|text| !text.is_empty())
            .map(String::as_str)
            .collect::<Vec<_>>()
            .join("\n")
    }
    fn truncated_tool_calls(&self) -> Vec<TruncatedToolCall> {
        let terminal_calls = self
            .completed_response
            .as_ref()
            .and_then(|response| response.output.as_deref())
            .map(truncated_openai_responses_tool_calls)
            .unwrap_or_default();
        if !terminal_calls.is_empty() {
            return terminal_calls;
        }
        self.function_calls_by_item
            .values()
            .map(|call| {
                truncated_tool_call(
                    call.call_id.as_deref(),
                    call.name.as_deref(),
                    call.arguments.as_str(),
                )
            })
            .collect()
    }

    fn consume_chunk(
        &mut self,
        chunk: &str,
        attempt: u32,
        sink: &mut (dyn FnMut(ModelClientStreamEvent) + Send),
    ) -> Result<Vec<OpenAiResponsesStreamUpdate>, ModelClientError> {
        let parsed = parse_sse_json_frame("openai-responses", chunk, attempt)?;
        let event_type = parsed
            .get("type")
            .and_then(Value::as_str)
            .unwrap_or_default();
        if self.completed_response.is_some() || (event_type == "response.created" && self.created) {
            return Err(ModelClientError::invalid_response(
                "openai-responses stream contained a duplicate response",
            ));
        }
        let source = match event_type {
            "response.created"
            | "response.in_progress"
            | "response.completed"
            | "response.incomplete"
            | "response.failed" => parsed.get("response"),
            "error" => Some(parsed.get("response").unwrap_or(&parsed)),
            _ => None,
        };
        let response_id = parsed.get("response_id");
        let nested_id = source.and_then(|source| source.get("id"));
        if !matches_stream_id(&mut self.provider_request_id, response_id)
            || !matches_stream_id(&mut self.provider_request_id, nested_id)
        {
            if event_type == "response.in_progress" {
                return Ok(vec![]);
            }
            return Err(ModelClientError::invalid_response(
                "openai-responses response ID changed",
            ));
        }
        if let Some(source) = source {
            if matches!(event_type, "response.failed" | "error")
                || nested_id.is_some()
                || response_id.is_some()
                || self.provider_request_id.is_none()
            {
                let frame = if matches!(event_type, "response.completed" | "response.incomplete") {
                    UsageFrame::Snapshot
                } else {
                    UsageFrame::Cumulative
                };
                self.usage.observe(source.get("usage"), frame, sink);
            }
        }
        Ok(match event_type {
            "response.reasoning_summary_text.delta" | "response.reasoning_summary_text.done" => {
                let index = parsed
                    .get("output_index")
                    .and_then(Value::as_u64)
                    .zip(parsed.get("summary_index").and_then(Value::as_u64))
                    .ok_or_else(|| {
                        ModelClientError::new(
                            ModelClientErrorKind::Provider,
                            "reasoning summary indices are invalid",
                            false,
                        )
                    })?;
                let delta = event_type.ends_with(".delta");
                let text = parsed
                    .get(if delta { "delta" } else { "text" })
                    .and_then(Value::as_str)
                    .ok_or_else(|| {
                        ModelClientError::new(
                            ModelClientErrorKind::Provider,
                            "reasoning summary text is invalid",
                            false,
                        )
                    })?;
                if delta {
                    self.reasoning_parts
                        .entry(index)
                        .or_default()
                        .push_str(text);
                } else {
                    self.reasoning_parts.insert(index, text.to_string());
                }
                vec![]
            }
            MODEL_PROVIDER_WAITING_STREAM_EVENT_TYPE => {
                vec![OpenAiResponsesStreamUpdate::ProcessStatus {
                    message: None,
                    process_state: RuntimeProcessState::ProviderWaiting,
                }]
            }
            "response.created" => {
                self.created = true;
                vec![OpenAiResponsesStreamUpdate::Status {
                    message: None,
                    process_state: RuntimeProcessState::Thinking,
                }]
            }
            "response.output_text.delta" => {
                let delta = parsed.get("delta").and_then(Value::as_str).ok_or_else(|| {
                    ModelClientError::invalid_response(
                        "openai-responses output delta is not a string",
                    )
                })?;
                if delta.is_empty() {
                    vec![]
                } else {
                    self.accumulated_output_text.push_str(delta);
                    vec![OpenAiResponsesStreamUpdate::Token {
                        content: delta.to_string(),
                    }]
                }
            }
            "response.output_item.added" | "response.output_item.done" => {
                let item = parsed.get("item").ok_or_else(|| {
                    ModelClientError::invalid_response(
                        "openai-responses output event is missing its item",
                    )
                })?;
                if item.get("type").and_then(Value::as_str) != Some("function_call") {
                    return Ok(vec![]);
                }
                let item_id = item
                    .get("id")
                    .and_then(Value::as_str)
                    .filter(|id| valid_response_id(id))
                    .ok_or_else(|| invalid_provider_tool_call_identity("openai-responses"))?;
                let done = event_type == "response.output_item.done";
                let existing = self.function_calls_by_item.contains_key(item_id);
                let entry = self
                    .function_calls_by_item
                    .entry(item_id.to_owned())
                    .or_default();
                if entry.done
                    || (existing && !done)
                    || !matches_stream_id(&mut entry.call_id, item.get("call_id"))
                    || !matches_stream_id(&mut entry.name, item.get("name"))
                {
                    return Err(invalid_provider_tool_call_identity("openai-responses"));
                }
                if let Some(arguments) = item.get("arguments") {
                    entry.arguments = normalize_tool_arguments_value(arguments);
                }
                entry.done = done;
                if !existing {
                    if let Some(name) = entry
                        .name
                        .as_deref()
                        .filter(|name| is_bounded_canonical_tool_name(name))
                    {
                        return Ok(vec![OpenAiResponsesStreamUpdate::ToolCallPreparing {
                            name: name.to_string(),
                        }]);
                    }
                }
                vec![]
            }
            "response.function_call_arguments.delta" | "response.function_call_arguments.done" => {
                let item_id = parsed
                    .get("item_id")
                    .and_then(Value::as_str)
                    .filter(|id| valid_response_id(id))
                    .ok_or_else(|| invalid_provider_tool_call_identity("openai-responses"))?;
                let entry = self
                    .function_calls_by_item
                    .entry(item_id.to_owned())
                    .or_default();
                let done = event_type.ends_with(".done");
                let raw = parsed
                    .get(if done { "arguments" } else { "delta" })
                    .and_then(Value::as_str)
                    .filter(|_| !entry.done)
                    .ok_or_else(|| invalid_provider_tool_call_identity("openai-responses"))?;
                if done {
                    entry.arguments = raw.to_string();
                } else {
                    entry.arguments.push_str(raw);
                }
                vec![]
            }
            "response.completed" => {
                let completed = parsed
                    .get("response")
                    .and_then(|value| OpenAiResponsesResponse::deserialize(value).ok())
                    .ok_or_else(|| {
                        ModelClientError::invalid_response(
                            "openai-responses stream contained an invalid terminal response",
                        )
                    })?;
                completed.validate_completion()?;
                self.validate_terminal_tool_calls(completed.output.as_deref())?;
                let mut updates = Vec::new();
                if let Some(text) = extract_openai_responses_reasoning(completed.output.as_deref())?
                {
                    self.reasoning_parts.clear();
                    self.reasoning_parts.insert((0, 0), text);
                }
                let content = extract_openai_responses_text(
                    completed.output_text.clone(),
                    completed.output.as_deref(),
                );
                if self.accumulated_output_text.is_empty() {
                    if !content.is_empty() {
                        updates.push(OpenAiResponsesStreamUpdate::Token { content });
                    }
                } else if content != self.accumulated_output_text {
                    sink(ModelClientStreamEvent::ReplaceContent { content });
                }
                // A complete snapshot supersedes provisional counts, including omitted usage.
                if self.usage.snapshot().has_values()
                    && completed
                        .usage
                        .as_ref()
                        .is_none_or(|u| !u.snapshot().has_values())
                {
                    self.usage = Default::default();
                    sink(ModelClientStreamEvent::Usage {
                        usage: Default::default(),
                    });
                }
                self.completed_response = Some(completed);
                updates.push(OpenAiResponsesStreamUpdate::Done {
                    finish_reason: Some("completed".to_string()),
                });
                updates
            }
            "response.failed" | "error" => {
                let response = parsed.get("response").unwrap_or(&parsed);
                let code = response
                    .pointer("/error/code")
                    .or_else(|| response.get("code"))
                    .and_then(Value::as_str);
                let error = match code {
                    Some("context_length_exceeded") => {
                        ModelClientError::context_overflow("provider rejected the model context")
                    }
                    Some("server_error") => ModelClientError::new(
                        ModelClientErrorKind::ProviderUnavailable,
                        "provider reported a server error in the Responses stream",
                        false,
                    ),
                    Some("rate_limit_exceeded") => ModelClientError::new(
                        ModelClientErrorKind::ProviderBusyOrRateLimited,
                        "provider reported a rate limit in the Responses stream",
                        false,
                    ),
                    _ => ModelClientError::invalid_response(
                        "provider returned a failed Responses stream",
                    ),
                };
                return Err(error);
            }
            "response.incomplete" => {
                let response = parsed.get("response").cloned();
                let finish_reason = response
                    .as_ref()
                    .and_then(|response| response.get("incomplete_details"))
                    .and_then(|details| details.get("reason"))
                    .and_then(Value::as_str)
                    .filter(|reason| {
                        matches!(*reason, "max_output_tokens" | "context_length_exceeded")
                    })
                    .unwrap_or("incomplete")
                    .to_string();
                let mut updates = Vec::new();
                if let Some(response) = response {
                    if let Ok(mut incomplete) =
                        serde_json::from_value::<OpenAiResponsesResponse>(response)
                    {
                        if finish_reason == "max_output_tokens" {
                            let content = extract_openai_responses_partial_text(
                                incomplete.output_text.take(),
                                incomplete.output.as_deref(),
                            );
                            if let Some(suffix) =
                                content.strip_prefix(&self.accumulated_output_text)
                            {
                                if !suffix.is_empty() {
                                    updates.push(OpenAiResponsesStreamUpdate::Token {
                                        content: suffix.to_owned(),
                                    });
                                    self.accumulated_output_text = content;
                                }
                            }
                        }
                        self.completed_response = Some(incomplete);
                    }
                }
                updates.push(OpenAiResponsesStreamUpdate::Done {
                    finish_reason: Some(finish_reason),
                });
                updates
            }
            _ => vec![],
        })
    }

    fn terminal_error(&mut self, finish_reason: Option<&str>) -> Option<ModelClientError> {
        reject_openai_responses_finish_reason(finish_reason)
            .err()
            .map(|error| {
                if error.kind == ModelClientErrorKind::OutputTokenLimit {
                    error
                        .with_partial_content(std::mem::take(&mut self.accumulated_output_text))
                        .with_truncated_tool_calls(self.truncated_tool_calls())
                } else {
                    error
                }
            })
    }

    fn validate_terminal_tool_calls(
        &mut self,
        output: Option<&[Value]>,
    ) -> Result<(), ModelClientError> {
        let calls = extract_openai_responses_tool_calls(output)?;
        validate_provider_tool_call_arguments("openai-responses", &calls)?;
        let items = output
            .unwrap_or_default()
            .iter()
            .filter(|item| item.get("type").and_then(Value::as_str) == Some("function_call"));
        for (call, item) in calls.iter().zip(items) {
            if let Some(id) = item.get("id").and_then(Value::as_str) {
                self.item_ids.insert(call.id.clone(), id.to_string());
            }
        }
        for (item_id, pending) in &self.function_calls_by_item {
            let call = calls
                .iter()
                .find(|call| pending.call_id.as_deref() == Some(&call.id))
                .ok_or_else(|| invalid_provider_tool_call_identity("openai-responses"))?;
            if !pending.done
                || pending.name.as_deref() != Some(call.name.as_str())
                || self.item_ids.get(&call.id).is_some_and(|id| id != item_id)
                || serde_json::from_str::<Value>(&pending.arguments).ok()
                    != serde_json::from_str::<Value>(&call.args_json).ok()
            {
                return Err(invalid_provider_tool_call_identity("openai-responses"));
            }
            self.item_ids.insert(call.id.clone(), item_id.clone());
        }
        Ok(())
    }
}

fn reject_openai_responses_finish_reason(
    finish_reason: Option<&str>,
) -> Result<(), ModelClientError> {
    match finish_reason {
        Some("context_length_exceeded") => Err(ModelClientError::context_overflow("provider rejected the model context")),
        Some("max_output_tokens") => Err(ModelClientError {
            delivery: ModelDelivery::Unknown,
            request_timings: None,
            retry_after: None,
            kind: ModelClientErrorKind::OutputTokenLimit,
            message: "provider stopped generation at the output-token limit before producing a complete response".to_string(),
            retryable: false,
            provider_code: Some("incomplete_output_token_limit".to_string()),
            provider_attempts: 0,
            usage: None,
            truncated_tool_calls: Box::default(),
            partial_content: Box::default(),
        }),
        Some("incomplete") => Err(ModelClientError {
            delivery: ModelDelivery::Unknown,
            request_timings: None,
            retry_after: None,
            kind: ModelClientErrorKind::IncompleteResponse,
            message: "openai-responses provider returned an incomplete response".to_string(),
            retryable: false,
            provider_code: Some("incomplete_response".to_string()),
            provider_attempts: 0,
            usage: None,
            truncated_tool_calls: Box::default(),
            partial_content: Box::default(),
        }),
        Some("completed") => Ok(()),
        _ => Err(ModelClientError::invalid_response("openai-responses response contained an invalid terminal status")),
    }
}

fn extract_openai_responses_partial_text(
    output_text: Option<String>,
    output: Option<&[Value]>,
) -> String {
    if let Some(text) = output_text.filter(|text| !text.is_empty()) {
        return text;
    }
    output
        .unwrap_or_default()
        .iter()
        .filter(|item| item.get("type").and_then(Value::as_str) == Some("message"))
        .filter_map(|item| item.get("content").and_then(Value::as_array))
        .flatten()
        .filter(|part| part.get("type").and_then(Value::as_str) == Some("output_text"))
        .filter_map(|part| part.get("text").and_then(Value::as_str))
        .collect()
}

pub(super) fn extract_openai_responses_text(
    output_text: Option<String>,
    output: Option<&[Value]>,
) -> String {
    if let Some(text) = output_text.filter(|value| !value.is_empty()) {
        return text;
    }
    let mut segments = vec![];
    for item in output.unwrap_or(&[]) {
        let Some(map) = item.as_object() else {
            continue;
        };
        let item_type = map.get("type").and_then(Value::as_str).unwrap_or_default();
        if item_type == "message" {
            if let Some(content_items) = map.get("content").and_then(Value::as_array) {
                for content_item in content_items {
                    if let Some(text) = extract_openai_responses_content_text(content_item) {
                        segments.push(text);
                    }
                }
            }
            continue;
        }
        if item_type == "output_text" {
            if let Some(text) = extract_openai_responses_content_text(item) {
                segments.push(text);
            }
        }
    }
    segments.join("\n")
}

pub(super) fn extract_openai_responses_reasoning(
    output: Option<&[Value]>,
) -> Result<Option<String>, ModelClientError> {
    let mut segments = vec![];
    for item in output.unwrap_or(&[]) {
        let Some(map) = item.as_object() else {
            continue;
        };
        if map.get("type").and_then(Value::as_str) != Some("reasoning") {
            continue;
        }
        if let Some(summary_items) = map.get("summary").and_then(Value::as_array) {
            for summary_item in summary_items {
                if summary_item.get("type").and_then(Value::as_str) != Some("summary_text") {
                    continue;
                }
                let text = summary_item
                    .get("text")
                    .and_then(Value::as_str)
                    .ok_or_else(|| {
                        ModelClientError::new(
                            ModelClientErrorKind::Provider,
                            "openai responses reasoning summary text is invalid",
                            false,
                        )
                    })?;
                if !text.is_empty() {
                    segments.push(text.to_string());
                }
            }
        }
    }
    if segments.is_empty() {
        Ok(None)
    } else {
        Ok(Some(segments.join("\n")))
    }
}

pub(super) fn extract_openai_responses_tool_calls(
    output: Option<&[Value]>,
) -> Result<Vec<ToolCallEnvelope>, ModelClientError> {
    let mut tool_calls = vec![];
    for item in output.unwrap_or(&[]) {
        let Some(map) = item.as_object() else {
            continue;
        };
        if map.get("type").and_then(Value::as_str) != Some("function_call") {
            continue;
        }
        let (id, name) = required_provider_tool_call_identity(
            "openai-responses",
            map.get("call_id").and_then(Value::as_str),
            map.get("name").and_then(Value::as_str),
        )?;
        let args_json = map
            .get("arguments")
            .and_then(Value::as_str)
            .ok_or_else(|| {
                ModelClientError::invalid_response(
                    "openai-responses function arguments are missing or invalid",
                )
            })?
            .trim()
            .to_string();
        tool_calls.push(ToolCallEnvelope {
            id,
            name,
            args_json,
        });
    }
    Ok(tool_calls)
}

fn truncated_openai_responses_tool_calls(output: &[Value]) -> Vec<TruncatedToolCall> {
    output
        .iter()
        .filter(|item| item.get("type").and_then(Value::as_str) == Some("function_call"))
        .map(|item| {
            let args = item
                .get("arguments")
                .map(normalize_tool_arguments_value)
                .unwrap_or_default();
            truncated_tool_call(
                item.get("call_id").and_then(Value::as_str),
                item.get("name").and_then(Value::as_str),
                args.as_str(),
            )
        })
        .collect()
}

pub(super) fn extract_openai_responses_content_text(item: &Value) -> Option<String> {
    match item {
        Value::String(text) => {
            let trimmed = text.trim();
            if trimmed.is_empty() {
                None
            } else {
                Some(trimmed.to_string())
            }
        }
        Value::Object(map) => {
            let item_type = map.get("type").and_then(Value::as_str).unwrap_or_default();
            if matches!(item_type, "output_text" | "input_text" | "text") {
                return map
                    .get("text")
                    .and_then(Value::as_str)
                    .filter(|value| !value.is_empty())
                    .map(ToString::to_string);
            }
            if item_type == "refusal" {
                return map
                    .get("refusal")
                    .and_then(Value::as_str)
                    .filter(|value| !value.is_empty())
                    .map(ToString::to_string);
            }
            None
        }
        _ => None,
    }
}

pub(super) fn map_openai_responses_http_error(
    status_code: u16,
    body_json: &str,
) -> ModelClientError {
    let parsed = serde_json::from_str::<OpenAiResponsesErrorEnvelope>(body_json).ok();
    let provider_code = parsed
        .as_ref()
        .and_then(|item| item.error.as_ref())
        .and_then(|error| error.code.clone().or_else(|| error.error_type.clone()));
    let message = parsed
        .as_ref()
        .and_then(|item| item.error.as_ref())
        .and_then(|error| error.message.clone())
        .unwrap_or_else(|| format!("openai-responses request failed with status {status_code}"));
    if provider_code.as_deref() == Some("context_length_exceeded") {
        return ModelClientError::context_overflow(message)
            .with_usage(OpenAiResponsesUsage::from_error_body(body_json));
    }
    let kind = match status_code {
        400 => ModelClientErrorKind::InvalidRequest,
        401 | 403 => ModelClientErrorKind::AuthFailed,
        404 => {
            if provider_code.as_deref() == Some("model_not_found")
                || message.to_ascii_lowercase().contains("model")
            {
                ModelClientErrorKind::ModelUnavailable
            } else {
                ModelClientErrorKind::InvalidRequest
            }
        }
        408 => ModelClientErrorKind::Timeout,
        429 => ModelClientErrorKind::ProviderBusyOrRateLimited,
        500..=599 => ModelClientErrorKind::ProviderUnavailable,
        _ => ModelClientErrorKind::Unknown,
    };
    let retryable = is_unmetered_rate_limit(status_code, body_json);
    ModelClientError {
        delivery: ModelDelivery::Unknown,
        request_timings: None,
        retry_after: None,
        kind,
        message,
        retryable,
        provider_code,
        provider_attempts: 0,
        usage: None,
        truncated_tool_calls: Box::default(),
        partial_content: Box::default(),
    }
    .with_usage(OpenAiResponsesUsage::from_error_body(body_json))
}
