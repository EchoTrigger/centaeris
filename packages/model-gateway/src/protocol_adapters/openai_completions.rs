use super::*;

pub(super) fn build_http_request(
    request: &Request<'_>,
    stream: bool,
) -> Result<JsonHttpRequest, Failure> {
    let base_url = &request.api_base;
    let url = format!("{}/chat/completions", base_url.trim_end_matches('/'));
    let mut headers = request.headers.clone();
    headers.insert("content-type".to_string(), "application/json".to_string());
    let (thinking, reasoning_effort) = match request.authorized_effort {
        Some(effort) => (None, Some(effort.to_owned())),
        None => build_openai_compatible_thinking(
            &request.provider_kind,
            request.model,
            request.thinking_mode,
        )?,
    };
    let (tools, tool_choice) =
        build_openai_compatible_tool_projection(&request.provider_kind, request.model, request)?;
    let max_output_tokens = Some(request.prompt.max_output_tokens);
    let (max_tokens, max_completion_tokens) = if request.provider_kind == ModelProviderKind::Kimi {
        (None, max_output_tokens)
    } else {
        (max_output_tokens, None)
    };
    let payload = OpenAiCompatibleChatCompletionsRequest {
        model: request.model.to_string(),
        messages: build_openai_compatible_messages(request)?,
        stream,
        stream_options: stream.then_some(OpenAiCompatibleStreamOptions {
            include_usage: true,
        }),
        max_tokens,
        max_completion_tokens,
        tools,
        tool_choice,
        thinking,
        reasoning_effort,
    };
    let body_json = serde_json::to_string(&payload).map_err(|err| {
        Failure::new(
            FailureKind::InvalidRequest,
            format!("serialize openai-compatible request failed: {err}"),
            false,
        )
    })?;
    Ok(JsonHttpRequest {
        method: "POST".to_string(),
        url,
        headers,
        timeout_ms: request.timeout_ms,
        sse_idle_timeout_ms: request.sse_idle_timeout_ms,
        body_json: body_json.into(),
    })
}

fn parse_http_response(
    response: JsonHttpResponse,
    provider_kind: &ModelProviderKind,
) -> Result<Response, Failure> {
    if response.status_code >= 400 {
        return Err(map_openai_compatible_http_error(
            response.status_code,
            response.body_json.as_str(),
        ));
    }
    let parsed: OpenAiCompatibleChatCompletionsResponse =
        serde_json::from_str(response.body_json.as_str()).map_err(|error| {
            Failure::invalid_response(format!("parse openai-compatible response failed: {error}"))
                .with_usage(OpenAiCompatibleUsage::from_error_body(
                    response.body_json.as_str(),
                ))
        })?;
    let usage = parsed.usage.unwrap_or_default().snapshot();
    let attach_usage = |error: Failure| error.with_usage(usage.clone());
    let [choice]: [_; 1] = parsed.choices.try_into().map_err(|_| {
        attach_usage(Failure::invalid_response(
            "openai-compatible response must contain one choice",
        ))
    })?;
    if parsed.error.is_some()
        || parsed
            .id
            .as_deref()
            .is_some_and(|id| !valid_response_id(id))
        || choice.index.is_some_and(|index| index != 0)
    {
        return Err(attach_usage(Failure::invalid_response(
            "openai-compatible response contains an error or an invalid identity",
        )));
    }
    let finish_reason = choice.finish_reason;
    let raw_tool_calls = choice.message.tool_calls.clone();
    if let Err(error) = reject_openai_compatible_finish_reason(finish_reason.as_deref()) {
        return Err(attach_usage(if error.kind.is_output_token_limit() {
            error
                .with_partial_content(
                    chat_content(choice.message.content.as_ref()).unwrap_or_default(),
                )
                .with_truncated_tool_calls(truncated_openai_compatible_tool_calls(raw_tool_calls))
        } else {
            error
        }));
    }
    let content = chat_content(choice.message.content.as_ref()).map_err(attach_usage)?;
    let tool_calls =
        extract_openai_compatible_tool_calls(raw_tool_calls.clone()).map_err(attach_usage)?;
    if (!tool_calls.is_empty() && finish_reason.is_none())
        || (tool_calls.is_empty()
            && matches!(
                finish_reason.as_deref(),
                Some("tool_calls" | "function_call")
            ))
    {
        return Err(attach_usage(Failure::invalid_response(
            "openai-compatible tool calls do not match the finish reason",
        )));
    }
    let gemini_continuation =
        if *provider_kind == ModelProviderKind::Gemini && !tool_calls.is_empty() {
            Some(
                gemini_tool_continuation(raw_tool_calls.as_deref().unwrap_or_default())
                    .map_err(attach_usage)?,
            )
        } else {
            None
        };
    let provider_request_id = parsed
        .id
        .or_else(|| response.headers.get("x-request-id").cloned());
    let reasoning_content = normalize_openai_compatible_reasoning(
        choice.message.reasoning,
        choice.message.reasoning_content,
    )
    .map_err(attach_usage)?;
    validate_provider_tool_call_arguments("openai-compatible", &tool_calls)
        .map_err(attach_usage)?;
    reject_openai_compatible_empty_final_response(
        content.as_str(),
        !tool_calls.is_empty(),
        finish_reason.as_deref(),
    )
    .map_err(attach_usage)?;
    Ok(Response {
        finish_reason,
        provider_item_ids: HashMap::new(),
        request_timings: None,
        generate_result: Generation {
            content,
            tool_calls,
            continuation_reasoning_content: gemini_continuation
                .or_else(|| reasoning_content.clone()),
            reasoning_content,
            usage,
        },
        provider_request_id,
        provider_latency_ms: None,
        provider_attempts: 1,
    })
}
pub(super) async fn generate<T: JsonHttpTransport>(
    transport: &T,
    request: &Request<'_>,
) -> Result<Response, Failure> {
    let request_started = tokio::time::Instant::now();
    let http_request = build_http_request(request, false)
        .map_err(|error| preparation_failure(error, request_started))?;
    execute_json_model_response_once(transport, &http_request, request_started, |response| {
        parse_http_response(response, &request.provider_kind)
    })
    .await
}

pub(super) async fn generate_stream<T: JsonHttpTransport>(
    transport: &T,
    request: &Request<'_>,
    sink: &mut (dyn FnMut(StreamEvent) + Send),
) -> Result<Response, Failure> {
    let request_started = tokio::time::Instant::now();
    let http_request = build_http_request(request, true)
        .map_err(|error| preparation_failure(error, request_started))?;
    let mut stream_state = OpenAiCompatibleStreamState::default();
    let mut emitted_reasoning = String::new();
    let attempted = execute_sse_once(transport, &http_request, request_started, &mut |chunk| {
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
        if stream_state.finish_reason.is_some() {
            // Chat Completions can send the usage receipt after the finish reason.
            progress.terminal = true;
            progress.await_terminal_usage = !stream_state.complete_usage_in_frame;
            progress.stop_after_frame = !progress.await_terminal_usage;
            progress.terminal_error = stream_state.terminal_error();
        }
        let reasoning = stream_state.reasoning_content.clone().unwrap_or_default();
        if reasoning != emitted_reasoning {
            emitted_reasoning.clone_from(&reasoning);
            sink(StreamEvent::Reasoning { text: reasoning });
        }
        for update in updates {
            match update {
                OpenAiCompatibleStreamUpdate::Status {
                    message,
                    process_state,
                } => sink(StreamEvent::Status {
                    message,
                    process_state,
                }),
                OpenAiCompatibleStreamUpdate::Token { content } => {
                    sink(StreamEvent::Token { content });
                }
                OpenAiCompatibleStreamUpdate::ToolCallPreparing { name } => {
                    sink(StreamEvent::ToolCallPreparing { name });
                }
            }
        }
        progress
    })
    .await
    .map_err(|error| error.with_usage(stream_state.usage.snapshot()))?;
    let response = attempted.response;
    if response.status_code >= 400 {
        return Err(map_openai_compatible_http_error(
            response.status_code,
            response.body_json.as_str(),
        )
        .with_usage(stream_state.usage.snapshot())
        .with_http_response(response.status_code, &response.headers)
        .with_provider_attempts(attempted.attempts)
        .with_request_timings(attempted.request_timings));
    }
    let item_ids = std::mem::take(&mut stream_state.item_ids);
    let parsed = stream_state.into_response();
    let mut parsed_response = parse_http_response(
        JsonHttpResponse {
            timings: response.timings,
            status_code: response.status_code,
            headers: response.headers,
            body_json: serde_json::to_string(&parsed).map_err(|err| {
                Failure::new(
                    FailureKind::Provider,
                    format!("serialize openai-compatible stream completion failed: {err}"),
                    false,
                )
            })?,
        },
        &request.provider_kind,
    )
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
    parsed_response.provider_item_ids = item_ids;
    Ok(parsed_response)
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub(super) struct OpenAiCompatibleChatMessage {
    pub(super) role: String,
    pub(super) content: Value,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) tool_calls: Option<Vec<OpenAiCompatibleRequestToolCall>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) reasoning_content: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) tool_call_id: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub(super) struct OpenAiCompatibleRequestToolCall {
    pub(super) id: String,
    #[serde(rename = "type")]
    pub(super) tool_type: String,
    pub(super) function: OpenAiCompatibleToolFunction,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) extra_content: Option<Value>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub(super) struct OpenAiCompatibleChatCompletionsRequest {
    model: String,
    messages: Vec<OpenAiCompatibleChatMessage>,
    stream: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    stream_options: Option<OpenAiCompatibleStreamOptions>,
    #[serde(skip_serializing_if = "Option::is_none")]
    max_tokens: Option<u32>,
    #[serde(skip_serializing_if = "Option::is_none")]
    max_completion_tokens: Option<u32>,
    #[serde(skip_serializing_if = "Vec::is_empty", default)]
    tools: Vec<OpenAiChatToolDefinition>,
    #[serde(skip_serializing_if = "Option::is_none")]
    tool_choice: Option<OpenAiChatToolChoice>,
    #[serde(skip_serializing_if = "Option::is_none")]
    thinking: Option<OpenAiCompatibleThinkingRequest>,
    #[serde(skip_serializing_if = "Option::is_none")]
    reasoning_effort: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub(super) struct OpenAiCompatibleStreamOptions {
    include_usage: bool,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub(super) struct OpenAiCompatibleThinkingRequest {
    #[serde(rename = "type")]
    thinking_type: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    keep: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub(super) struct OpenAiCompatibleChatCompletionsResponse {
    error: Option<Value>,
    id: Option<String>,
    choices: Vec<OpenAiCompatibleChoice>,
    usage: Option<OpenAiCompatibleUsage>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub(super) struct OpenAiCompatibleChoice {
    index: Option<u64>,
    message: OpenAiCompatibleAssistantMessage,
    #[serde(default)]
    finish_reason: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub(super) struct OpenAiCompatibleAssistantMessage {
    content: Option<Value>,
    tool_calls: Option<Vec<OpenAiCompatibleToolCall>>,
    reasoning: Option<String>,
    reasoning_content: Option<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub(super) struct OpenAiCompatibleToolCall {
    id: Option<String>,
    function: OpenAiCompatibleToolFunction,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    extra_content: Option<Value>,
}

const GEMINI_TOOL_CONTINUATION_SCHEMA: &str = "gemini_chat_tool_signatures.v1";
const GEMINI_IMPORTED_TOOL_SIGNATURE: &str = "skip_thought_signature_validator";

#[derive(Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase")]
struct GeminiToolContinuation {
    schema: String,
    tool_signatures: HashMap<String, String>,
}

fn gemini_tool_continuation(calls: &[OpenAiCompatibleToolCall]) -> Result<String, Failure> {
    let tool_signatures = calls
        .iter()
        .filter_map(|call| {
            let signature = call
                .extra_content
                .as_ref()?
                .pointer("/google/thought_signature")?
                .as_str()?;
            (!signature.is_empty())
                .then(|| call.id.clone().map(|id| (id, signature.to_string())))
                .flatten()
        })
        .collect::<HashMap<_, _>>();
    let first_id = calls.first().and_then(|call| call.id.as_deref());
    if first_id.is_none_or(|id| !tool_signatures.contains_key(id)) {
        return Err(Failure::new(
            FailureKind::Provider,
            "Gemini tool call is missing its required thought signature",
            false,
        ));
    }
    serde_json::to_string(&GeminiToolContinuation {
        schema: GEMINI_TOOL_CONTINUATION_SCHEMA.to_string(),
        tool_signatures,
    })
    .map_err(|error| {
        Failure::new(
            FailureKind::Provider,
            format!("serialize Gemini tool continuation failed: {error}"),
            false,
        )
    })
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub(super) struct OpenAiCompatibleToolFunction {
    pub(super) name: String,
    pub(super) arguments: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub(super) struct OpenAiChatToolDefinition {
    #[serde(rename = "type")]
    tool_type: String,
    function: OpenAiChatToolFunctionDefinition,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
pub(super) struct OpenAiChatToolFunctionDefinition {
    name: String,
    description: String,
    parameters: Value,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(untagged)]
pub(super) enum OpenAiChatToolChoice {
    Mode(String),
    Function {
        #[serde(rename = "type")]
        tool_type: String,
        function: OpenAiChatToolChoiceFunction,
    },
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
pub(super) struct OpenAiChatToolChoiceFunction {
    name: String,
}

#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub(super) struct OpenAiCompatibleUsage {
    prompt_tokens: Option<i64>,
    completion_tokens: Option<i64>,
    total_tokens: Option<i64>,
    prompt_tokens_details: Option<OpenAiTokenDetails>,
    completion_tokens_details: Option<OpenAiTokenDetails>,
    prompt_cache_hit_tokens: Option<i64>,
    prompt_cache_miss_tokens: Option<i64>,
}

#[derive(Debug, Clone, Deserialize)]
pub(super) struct OpenAiCompatibleErrorEnvelope {
    error: Option<OpenAiCompatibleErrorObject>,
}

impl WireUsage for OpenAiCompatibleUsage {
    fn merge(&mut self, update: Self) {
        self.prompt_tokens = update.prompt_tokens.or(self.prompt_tokens);
        self.completion_tokens = update.completion_tokens.or(self.completion_tokens);
        self.total_tokens = update.total_tokens.or(self.total_tokens);
        self.prompt_cache_hit_tokens = update
            .prompt_cache_hit_tokens
            .or(self.prompt_cache_hit_tokens);
        self.prompt_cache_miss_tokens = update
            .prompt_cache_miss_tokens
            .or(self.prompt_cache_miss_tokens);
        OpenAiTokenDetails::merge(
            &mut self.prompt_tokens_details,
            update.prompt_tokens_details,
        );
        OpenAiTokenDetails::merge(
            &mut self.completion_tokens_details,
            update.completion_tokens_details,
        );
    }

    fn snapshot(&self) -> TokenUsage {
        let input = self.prompt_tokens.or_else(|| {
            checked_token_sum(self.prompt_cache_hit_tokens, self.prompt_cache_miss_tokens)
        });
        openai_usage(
            input,
            self.completion_tokens,
            self.total_tokens,
            self.prompt_cache_hit_tokens
                .or_else(|| self.prompt_tokens_details.as_ref()?.cached_tokens),
            self.prompt_cache_miss_tokens,
            self.prompt_tokens_details
                .as_ref()
                .and_then(|details| details.cache_write_tokens),
            self.completion_tokens_details
                .as_ref()
                .and_then(|details| details.reasoning_tokens),
        )
    }
}

#[derive(Debug, Clone, Deserialize)]
pub(super) struct OpenAiCompatibleErrorObject {
    message: Option<String>,
    code: Option<String>,
    #[serde(rename = "type")]
    error_type: Option<String>,
}

#[derive(Debug, Default)]
pub(super) struct OpenAiCompatibleStreamState {
    item_ids: HashMap<String, String>,
    provider_request_id: Option<String>,
    content: String,
    reasoning_content: Option<String>,
    reasoning_field: Option<&'static str>,
    thinking_status_emitted: bool,
    usage: OpenAiCompatibleUsage,
    complete_usage_in_frame: bool,
    tool_calls_by_index: HashMap<usize, OpenAiCompatibleStreamToolCallState>,
    completed_tool_calls: Vec<ToolCall>,
    completed_tool_extra_content: HashMap<String, Value>,
    finish_reason: Option<String>,
    finish_error: Option<Failure>,
}

#[derive(Debug, Default)]
pub(super) struct OpenAiCompatibleStreamToolCallState {
    id: Option<String>,
    name: Option<String>,
    arguments: String,
    preparing_emitted: bool,
    extra_content: Option<Value>,
}

impl OpenAiCompatibleStreamState {
    fn truncated_tool_calls(&self) -> Vec<TruncatedToolCall> {
        let mut calls = self.tool_calls_by_index.iter().collect::<Vec<_>>();
        calls.sort_unstable_by_key(|(index, _)| **index);
        calls
            .into_iter()
            .map(|(_, call)| {
                truncated_tool_call(
                    call.id.as_deref(),
                    call.name.as_deref(),
                    call.arguments.as_str(),
                )
            })
            .collect()
    }
}

pub(super) enum OpenAiCompatibleStreamUpdate {
    Status {
        message: Option<String>,
        process_state: Progress,
    },
    Token {
        content: String,
    },
    ToolCallPreparing {
        name: String,
    },
}

pub(super) fn build_openai_compatible_messages(
    request: &Request<'_>,
) -> Result<Vec<OpenAiCompatibleChatMessage>, Failure> {
    let mut system_parts = request
        .prompt
        .system_prompt
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(|value| vec![value.to_string()])
        .unwrap_or_default();
    let mut messages = vec![];
    let mut pending_tool_call_ids = Vec::<String>::new();
    for item in &request.prompt.messages {
        if !pending_tool_call_ids.is_empty() && !matches!(item.role, Role::Tool) {
            return Err(invalid_request(format!(
                "assistant tool call {} must be followed by tool result before message {}",
                pending_tool_call_ids[0], item.message_id
            )));
        }
        match item.role {
            Role::System => {
                if !messages.is_empty() {
                    return Err(invalid_request(format!(
                        "openai-compatible system message {} appears after conversation content",
                        item.message_id
                    )));
                }
                let trimmed = item.content.trim();
                if !trimmed.is_empty() {
                    system_parts.push(trimmed.to_string());
                }
            }
            Role::User => {
                let parts = provider_input_parts(request, item)?;
                if !parts.is_empty() {
                    messages.push(OpenAiCompatibleChatMessage {
                        role: "user".to_string(),
                        content: if parts.len() == 1 {
                            match &parts[0] {
                                ProviderInputPart::Text(text) => Value::String(text.clone()),
                                ProviderInputPart::Image { .. } => openai_chat_parts(&parts),
                            }
                        } else {
                            openai_chat_parts(&parts)
                        },
                        tool_calls: None,
                        reasoning_content: None,
                        tool_call_id: None,
                    });
                }
            }
            Role::Assistant => {
                let message = build_openai_compatible_assistant_message(
                    item,
                    request.provider_kind == ModelProviderKind::Gemini,
                );
                if let Some(tool_calls) = message.tool_calls.as_ref() {
                    pending_tool_call_ids.extend(tool_calls.iter().map(|call| call.id.clone()));
                }
                if message
                    .content
                    .as_str()
                    .is_some_and(|content| !content.trim().is_empty())
                    || message.tool_calls.is_some()
                    || message.reasoning_content.is_some()
                {
                    messages.push(message);
                }
            }
            Role::Tool => {
                let tool_call_id = item.tool_call_id.ok_or_else(|| {
                    invalid_request(format!(
                        "tool message {} is missing toolCallId",
                        item.message_id
                    ))
                })?;
                let expected_call_id = pending_tool_call_ids.first().ok_or_else(|| {
                    invalid_request(format!(
                        "tool message {} has no preceding assistant tool call",
                        item.message_id
                    ))
                })?;
                if expected_call_id != tool_call_id {
                    return Err(invalid_request(format!(
                        "tool message {} has toolCallId={} but expected {}",
                        item.message_id, tool_call_id, expected_call_id
                    )));
                }
                pending_tool_call_ids.remove(0);
                messages.push(OpenAiCompatibleChatMessage {
                    role: "tool".to_string(),
                    content: Value::String(item.content.to_string()),
                    tool_calls: None,
                    reasoning_content: None,
                    tool_call_id: Some(tool_call_id.to_string()),
                });
            }
        }
    }
    if let Some(call_id) = pending_tool_call_ids.first() {
        return Err(invalid_request(format!(
            "assistant tool call {call_id} has no following tool result"
        )));
    }
    if !system_parts.is_empty() {
        messages.insert(
            0,
            openai_compatible_text_message("system", system_parts.join("\n\n").as_str()),
        );
    }
    Ok(messages)
}

pub(super) fn openai_compatible_text_message(
    role: &str,
    content: &str,
) -> OpenAiCompatibleChatMessage {
    OpenAiCompatibleChatMessage {
        role: role.to_string(),
        content: Value::String(content.to_string()),
        tool_calls: None,
        reasoning_content: None,
        tool_call_id: None,
    }
}

pub(super) fn build_openai_compatible_assistant_message(
    message: &Message<'_>,
    gemini: bool,
) -> OpenAiCompatibleChatMessage {
    let signatures = if gemini {
        message
            .reasoning_content
            .and_then(|raw| serde_json::from_str::<GeminiToolContinuation>(raw).ok())
            .filter(|value| value.schema == GEMINI_TOOL_CONTINUATION_SCHEMA)
            .map(|value| value.tool_signatures)
            .unwrap_or_default()
    } else {
        HashMap::new()
    };
    OpenAiCompatibleChatMessage {
        role: "assistant".to_string(),
        content: Value::String(message.content.to_string()),
        tool_calls: Some(
            message
                .tool_calls
                .iter()
                .enumerate()
                .map(|(index, call)| OpenAiCompatibleRequestToolCall {
                    extra_content: gemini
                        .then(|| {
                            let signature = signatures.get(call.id).cloned().or_else(|| {
                                (index == 0).then(|| GEMINI_IMPORTED_TOOL_SIGNATURE.to_string())
                            });
                            signature.map(|value| json!({"google": {"thought_signature": value}}))
                        })
                        .flatten(),
                    id: call.id.to_string(),
                    tool_type: "function".to_string(),
                    function: OpenAiCompatibleToolFunction {
                        name: call.name.to_string(),
                        arguments: call.args_json.to_string(),
                    },
                })
                .collect(),
        )
        .filter(|items: &Vec<OpenAiCompatibleRequestToolCall>| !items.is_empty()),
        reasoning_content: (!gemini)
            .then_some(message.reasoning_content)
            .flatten()
            .map(str::to_owned),
        tool_call_id: None,
    }
}

fn openai_chat_parts(parts: &[ProviderInputPart]) -> Value {
    Value::Array(
        parts
            .iter()
            .map(|part| match part {
                ProviderInputPart::Text(text) => json!({"type": "text", "text": text}),
                ProviderInputPart::Image {
                    content_type,
                    data_base64,
                } => json!({
                    "type": "image_url",
                    "image_url": {"url": image_data_url(content_type, data_base64)},
                }),
            })
            .collect(),
    )
}

pub(super) fn build_openai_compatible_thinking(
    provider_kind: &ModelProviderKind,
    model: &str,
    thinking_mode: Option<&str>,
) -> Result<(Option<OpenAiCompatibleThinkingRequest>, Option<String>), Failure> {
    let mode = thinking_mode
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .map(str::to_ascii_lowercase);
    match provider_kind {
        ModelProviderKind::DeepSeek => match mode.as_deref() {
            None => Ok((None, None)),
            Some(effort @ ("low" | "high" | "max")) => Ok((
                Some(OpenAiCompatibleThinkingRequest {
                    thinking_type: "enabled".to_string(),
                    keep: None,
                }),
                Some(effort.to_string()),
            )),
            Some(mode) => Err(Failure::new(
                FailureKind::InvalidRequest,
                format!(
                    "unsupported DeepSeek thinkingMode={mode}; expected low, high, or max"
                ),
                false,
            )),
        },
        ModelProviderKind::Kimi
            if matches!(
                model,
                "kimi-k3"
                    | "kimi-k3.1-pro"
                    | "kimi-k3.1-pro-highspeed"
                    | "k3"
                    | "k3-256k"
                    | "k3.1-pro"
                    | "k3.1-pro-highspeed"
                    | "kimi-for-coding"
            ) => match mode.as_deref() {
            None => Ok((None, None)),
            Some(effort @ ("low" | "high" | "max")) => {
                Ok((None, Some(effort.to_string())))
            }
            Some(mode) => Err(Failure::new(
                FailureKind::InvalidRequest,
                format!("unsupported Kimi thinkingMode={mode} for {model}; expected low, high, or max"),
                false,
            )),
        },
        ModelProviderKind::Kimi if model == "kimi-for-coding-highspeed" => match mode.as_deref() {
            None => Ok((
                Some(OpenAiCompatibleThinkingRequest {
                    thinking_type: "enabled".to_string(),
                    keep: None,
                }),
                None,
            )),
            Some(mode) => Err(Failure::new(
                FailureKind::InvalidRequest,
                format!(
                    "unsupported Kimi K2.7 Code Highspeed thinkingMode={mode}; effort control is not supported"
                ),
                false,
            )),
        },
        ModelProviderKind::Zai => match mode.as_deref() {
            Some("none") => Ok((
                Some(OpenAiCompatibleThinkingRequest {
                    thinking_type: "disabled".to_string(),
                    keep: None,
                }),
                None,
            )),
            Some(effort @ ("low" | "high" | "max")) => Ok((
                Some(OpenAiCompatibleThinkingRequest {
                    thinking_type: "enabled".to_string(),
                    keep: None,
                }),
                Some(effort.to_string()),
            )),
            Some(mode) => Err(Failure::new(
                FailureKind::InvalidRequest,
                format!("unsupported Z.AI thinkingMode={mode}; expected none, low, high, or max"),
                false,
            )),
            None => Ok((None, None)),
        },
        _ => match mode.as_deref() {
            None => Ok((None, None)),
            Some("none") => Ok((None, Some("none".to_string()))),
            Some(effort @ ("low" | "medium" | "high" | "xhigh" | "max")) => {
                Ok((None, Some(effort.to_string())))
            }
            Some(mode) => Err(Failure::new(
                FailureKind::InvalidRequest,
                format!(
                    "unsupported OpenAI reasoning effort={mode}; expected low, medium, high, xhigh, or max"
                ),
                false,
            )),
        },
    }
}

pub(super) fn build_openai_compatible_tool_projection(
    provider_kind: &ModelProviderKind,
    model: &str,
    request: &Request<'_>,
) -> Result<(Vec<OpenAiChatToolDefinition>, Option<OpenAiChatToolChoice>), Failure> {
    let tools = build_openai_chat_tools(request);
    if provider_kind == &ModelProviderKind::Kimi
        && model == "kimi-for-coding"
        && matches!(
            request.prompt.tool_choice,
            ToolChoice::Required | ToolChoice::Specific { .. }
        )
    {
        return Err(Failure::new(
            FailureKind::InvalidRequest,
            format!("{model} does not support forced tool_choice; use auto or none"),
            false,
        ));
    }
    let deepseek_thinking_enabled = provider_kind == &ModelProviderKind::DeepSeek;
    if !deepseek_thinking_enabled {
        return Ok((tools, build_openai_chat_tool_choice(request)));
    }

    match &request.prompt.tool_choice {
        ToolChoice::None => Ok((Vec::new(), None)),
        ToolChoice::Auto => Ok((tools, None)),
        ToolChoice::Required | ToolChoice::Specific { .. } => Err(Failure::new(
            FailureKind::InvalidRequest,
            "DeepSeek reasoning does not support forced tool_choice; use auto or none",
            false,
        )),
    }
}

pub(super) fn reject_openai_compatible_finish_reason(
    finish_reason: Option<&str>,
) -> Result<(), Failure> {
    match finish_reason {
        Some("insufficient_system_resource") => Err(Failure {
            delivery: Delivery::Unknown,
            request_timings: None,
            retry_after: None,
            kind: FailureKind::ProviderUnavailable,
            message: "provider stopped generation because system resources were insufficient"
                .to_string(),
            retryable: false,
            provider_code: Some("insufficient_system_resource".to_string()),
            provider_attempts: 0,
            usage: None,
            truncated_tool_calls: Box::default(),
            partial_content: Box::default(),
        }),
        Some("length" | "max_tokens") => Err(Failure {
            delivery: Delivery::Unknown,
            request_timings: None,
            retry_after: None,
            kind: if finish_reason == Some("length") {
                FailureKind::LengthStop
            } else {
                FailureKind::OutputTokenLimit
            },
            message: "provider stopped generation at the output-token limit before producing a complete response"
                .to_string(),
            retryable: false,
            provider_code: Some("incomplete_output_token_limit".to_string()),
            provider_attempts: 0,
            usage: None,
            truncated_tool_calls: Box::default(),
            partial_content: Box::default(),
        }),
        Some("content_filter") => {
            let mut error = Failure::new(
                FailureKind::IncompleteResponse,
                "the model output was filtered",
                false,
            );
            error.provider_code = Some("incomplete_response".into());
            Err(error)
        }
        Some("stop" | "tool_calls" | "function_call") | None => Ok(()),
        Some(_) => Err(Failure::invalid_response("openai-compatible response contained an unknown finish reason")),
    }
}

fn chat_content(content: Option<&Value>) -> Result<String, Failure> {
    let invalid =
        || Failure::invalid_response("openai-compatible response content has an invalid type");
    match content {
        None | Some(Value::Null) => Ok(String::new()),
        Some(Value::String(text)) => Ok(text.clone()),
        Some(Value::Array(parts)) => parts
            .iter()
            .map(|part| match part {
                Value::String(text) => Ok(text.as_str()),
                Value::Object(map)
                    if map.get("type").is_none_or(|kind| {
                        matches!(kind.as_str(), Some("text" | "output_text"))
                    }) =>
                {
                    map.get("text").and_then(Value::as_str).ok_or_else(invalid)
                }
                _ => Err(invalid()),
            })
            .collect::<Result<Vec<_>, _>>()
            .map(|parts| parts.join("\n")),
        _ => Err(invalid()),
    }
}

fn reject_openai_compatible_empty_final_response(
    content: &str,
    has_tool_calls: bool,
    finish_reason: Option<&str>,
) -> Result<(), Failure> {
    if has_tool_calls || !content.trim().is_empty() {
        return Ok(());
    }
    match finish_reason {
        Some("stop") => Err(Failure::empty_final_response()),
        _ => Err(Failure::invalid_response(
            "openai-compatible response did not contain a completed message or a tool call",
        )),
    }
}

pub(super) fn build_openai_chat_tools(request: &Request<'_>) -> Vec<OpenAiChatToolDefinition> {
    request
        .prompt
        .tool_definitions
        .iter()
        .map(|tool| OpenAiChatToolDefinition {
            tool_type: "function".to_string(),
            function: OpenAiChatToolFunctionDefinition {
                name: tool.name.to_string(),
                description: tool.description.to_string(),
                parameters: tool.input_schema.clone(),
            },
        })
        .collect()
}

pub(super) fn build_openai_chat_tool_choice(request: &Request<'_>) -> Option<OpenAiChatToolChoice> {
    if request.prompt.tool_definitions.is_empty() {
        return None;
    }
    match &request.prompt.tool_choice {
        ToolChoice::None => Some(OpenAiChatToolChoice::Mode("none".to_string())),
        ToolChoice::Auto => Some(OpenAiChatToolChoice::Mode("auto".to_string())),
        ToolChoice::Required => Some(OpenAiChatToolChoice::Mode("required".to_string())),
        ToolChoice::Specific { name } => Some(OpenAiChatToolChoice::Function {
            tool_type: "function".to_string(),
            function: OpenAiChatToolChoiceFunction {
                name: name.to_string(),
            },
        }),
    }
}

impl OpenAiCompatibleStreamState {
    fn consume_chunk(
        &mut self,
        chunk: &str,
        attempt: u32,
        sink: &mut (dyn FnMut(StreamEvent) + Send),
    ) -> Result<Vec<OpenAiCompatibleStreamUpdate>, Failure> {
        let finished = self.finish_reason.is_some();
        let parsed = match parse_sse_json_frame("openai-completions", chunk, attempt) {
            Ok(frame) => frame,
            Err(_) if finished => return Ok(vec![]),
            Err(error) => return Err(error),
        };
        if parsed.get("type").and_then(Value::as_str)
            == Some(MODEL_PROVIDER_WAITING_STREAM_EVENT_TYPE)
        {
            return Ok(vec![OpenAiCompatibleStreamUpdate::Status {
                message: None,
                process_state: Progress::ProviderWaiting,
            }]);
        }
        self.complete_usage_in_frame = false;
        let choices = parsed.get("choices").and_then(Value::as_array);
        if choices.is_some() || parsed.get("error").is_some() {
            if !matches_stream_id(&mut self.provider_request_id, parsed.get("id")) {
                return Err(Failure::invalid_response(
                    "openai-compatible response ID changed",
                ));
            }
            if finished && choices.is_some_and(|choices| !choices.is_empty()) {
                return Err(Failure::invalid_response(
                    "openai-compatible stream continued after its finish reason",
                ));
            }
            let receipt = finished
                || choices.is_some_and(|items| {
                    items
                        .iter()
                        .any(|item| item.get("finish_reason").is_some_and(Value::is_string))
                });
            let frame = if receipt {
                UsageFrame::Snapshot
            } else {
                UsageFrame::Cumulative
            };
            self.complete_usage_in_frame = self.usage.observe(parsed.get("usage"), frame, sink);
        }
        if parsed.pointer("/error/code").and_then(Value::as_str) == Some("context_length_exceeded")
        {
            return Err(Failure::context_overflow(
                "provider rejected the model context",
            ));
        }
        if parsed.get("error").is_some_and(|error| !error.is_null()) {
            return Err(Failure::invalid_response(
                "provider returned a failed Chat Completions stream",
            ));
        }
        let mut updates = vec![];
        let choices = match parsed.get("choices") {
            Some(Value::Array(choices)) => choices,
            Some(_) => {
                return Err(Failure::invalid_response(
                    "openai-compatible stream choices has an invalid type",
                ))
            }
            None => return Ok(updates),
        };
        if choices.len() > 1 {
            return Err(Failure::invalid_response(
                "openai-compatible stream contained multiple choices",
            ));
        }
        for choice in choices {
            if !choice.is_object()
                || choice
                    .get("index")
                    .is_some_and(|index| index.as_u64() != Some(0))
            {
                return Err(Failure::invalid_response(
                    "openai-compatible stream choice has an invalid type",
                ));
            }
            let delta = match choice.get("delta") {
                None | Some(Value::Null) => &Value::Null,
                Some(delta @ Value::Object(_)) => delta,
                Some(_) => {
                    return Err(Failure::invalid_response(
                        "openai-compatible stream delta has an invalid type",
                    ))
                }
            };
            let content = chat_content(delta.get("content"))?;
            if !content.is_empty() {
                self.content.push_str(&content);
                updates.push(OpenAiCompatibleStreamUpdate::Token { content });
            }
            let parse_reasoning = |field: &'static str| match delta.get(field) {
                None | Some(Value::Null) => Ok(None),
                Some(Value::String(value)) => Ok(Some(value.clone())),
                Some(_) => Err(Failure::invalid_response(format!(
                    "openai-compatible response field {field} must be a string or null"
                ))),
            };
            let reasoning = parse_reasoning("reasoning")?;
            let alternate_reasoning = parse_reasoning("reasoning_content")?;
            let reasoning_field = match (reasoning.is_some(), alternate_reasoning.is_some()) {
                (true, false) => Some("reasoning"),
                (false, true) => Some("reasoning_content"),
                _ => None,
            };
            if let Some(reasoning_content) =
                normalize_openai_compatible_reasoning(reasoning, alternate_reasoning)?
            {
                if self
                    .reasoning_field
                    .is_some_and(|field| Some(field) != reasoning_field)
                {
                    return Err(Failure::invalid_response(
                        "openai-compatible stream changed reasoning field names",
                    ));
                }
                self.reasoning_field = reasoning_field;
                let accumulated = self.reasoning_content.get_or_insert_with(String::new);
                accumulated.push_str(reasoning_content.as_str());
                if !self.thinking_status_emitted {
                    self.thinking_status_emitted = true;
                    updates.push(OpenAiCompatibleStreamUpdate::Status {
                        message: None,
                        process_state: Progress::Thinking,
                    });
                }
            }
            if let Some(tool_calls) = delta.get("tool_calls").filter(|value| !value.is_null()) {
                let tool_calls = tool_calls
                    .as_array()
                    .ok_or_else(|| invalid_provider_tool_call_identity("openai-compatible"))?;
                let mut indexes = std::collections::HashSet::new();
                for tool_call in tool_calls {
                    let index = tool_call
                        .get("index")
                        .and_then(Value::as_u64)
                        .and_then(|index| usize::try_from(index).ok())
                        .filter(|index| indexes.insert(*index))
                        .ok_or_else(|| invalid_provider_tool_call_identity("openai-compatible"))?;
                    let entry = self.tool_calls_by_index.entry(index).or_default();
                    if let Some(extra_content) = tool_call.get("extra_content") {
                        entry.extra_content = Some(extra_content.clone());
                    }
                    if !matches_stream_id(
                        &mut entry.id,
                        tool_call
                            .get("id")
                            .filter(|id| !id.is_null() && id.as_str() != Some("")),
                    ) {
                        return Err(invalid_provider_tool_call_identity("openai-compatible"));
                    }
                    if let Some(function) = tool_call.get("function") {
                        if !function.is_object()
                            || function
                                .get("arguments")
                                .is_some_and(|args| !args.is_null() && !args.is_string())
                        {
                            return Err(invalid_provider_tool_call_identity("openai-compatible"));
                        }
                        if let Some(name) = function.get("name").and_then(Value::as_str) {
                            if !name.is_empty() {
                                if entry
                                    .name
                                    .as_deref()
                                    .is_some_and(|previous| previous != name)
                                {
                                    return Err(invalid_provider_tool_call_identity(
                                        "openai-compatible",
                                    ));
                                }
                                entry.name = Some(name.to_string());
                                if !entry.preparing_emitted && is_bounded_canonical_tool_name(name)
                                {
                                    entry.preparing_emitted = true;
                                    updates.push(OpenAiCompatibleStreamUpdate::ToolCallPreparing {
                                        name: name.to_string(),
                                    });
                                }
                            }
                        }
                        if let Some(arguments) = function.get("arguments").and_then(Value::as_str) {
                            entry.arguments.push_str(arguments);
                        }
                    }
                }
            }
            if let Some(value) = choice.get("finish_reason").filter(|value| !value.is_null()) {
                let finish_reason = value.as_str().ok_or_else(|| {
                    Failure::invalid_response("openai-compatible finish reason is not a string")
                })?;
                self.finish_reason = Some(finish_reason.to_string());
                if matches!(finish_reason, "tool_calls" | "function_call" | "stop")
                    && !self.tool_calls_by_index.is_empty()
                {
                    self.finish_error = self.finish_tool_calls().err();
                }
            }
        }
        Ok(updates)
    }

    fn finish_tool_calls(&mut self) -> Result<(), Failure> {
        for index in 0..self.tool_calls_by_index.len() {
            let state = self
                .tool_calls_by_index
                .remove(&index)
                .ok_or_else(|| invalid_provider_tool_call_identity("openai-compatible"))?;
            let (id, name) = required_provider_tool_call_identity(
                "openai-compatible",
                state.id.as_deref(),
                state.name.as_deref(),
            )?;
            if let Some(extra_content) = state.extra_content {
                self.completed_tool_extra_content
                    .insert(id.clone(), extra_content);
            }
            self.item_ids.insert(id.clone(), index.to_string());
            self.completed_tool_calls.push(ToolCall {
                id,
                name,
                args_json: state.arguments.trim().to_string(),
            });
        }
        Ok(())
    }

    fn validate_terminal_tool_calls(&self) -> Result<(), Failure> {
        if !self.tool_calls_by_index.is_empty() {
            return Err(invalid_provider_tool_call_identity("openai-compatible"));
        }
        validate_provider_tool_call_arguments(
            "openai-compatible",
            self.completed_tool_calls.as_slice(),
        )
    }

    fn terminal_error(&self) -> Option<Failure> {
        let finish_reason = self.finish_reason.as_deref();
        if let Err(error) = reject_openai_compatible_finish_reason(finish_reason) {
            return Some(if matches!(finish_reason, Some("length" | "max_tokens")) {
                error
                    .with_partial_content(self.content.clone())
                    .with_truncated_tool_calls(self.truncated_tool_calls())
            } else {
                error
            });
        }
        self.finish_error
            .clone()
            .or_else(|| self.validate_terminal_tool_calls().err())
            .or_else(|| {
                reject_openai_compatible_empty_final_response(
                    self.content.as_str(),
                    !self.completed_tool_calls.is_empty(),
                    finish_reason,
                )
                .err()
            })
    }

    fn into_response(self) -> OpenAiCompatibleChatCompletionsResponse {
        let completed_tool_extra_content = self.completed_tool_extra_content;
        let tool_calls = if self.completed_tool_calls.is_empty() {
            None
        } else {
            Some(
                self.completed_tool_calls
                    .into_iter()
                    .map(|item| OpenAiCompatibleToolCall {
                        extra_content: completed_tool_extra_content.get(&item.id).cloned(),
                        id: Some(item.id),
                        function: OpenAiCompatibleToolFunction {
                            name: item.name,
                            arguments: item.args_json,
                        },
                    })
                    .collect(),
            )
        };
        OpenAiCompatibleChatCompletionsResponse {
            id: self.provider_request_id,
            error: None,
            choices: vec![OpenAiCompatibleChoice {
                index: Some(0),
                message: OpenAiCompatibleAssistantMessage {
                    content: if self.content.is_empty() {
                        None
                    } else {
                        Some(Value::String(self.content))
                    },
                    tool_calls,
                    reasoning: None,
                    reasoning_content: self.reasoning_content,
                },
                finish_reason: self.finish_reason,
            }],
            usage: Some(self.usage),
        }
    }
}

fn normalize_openai_compatible_reasoning(
    reasoning: Option<String>,
    reasoning_content: Option<String>,
) -> Result<Option<String>, Failure> {
    match (reasoning, reasoning_content) {
        (Some(_), Some(_)) => Err(Failure::invalid_response(
            "openai-compatible response contains both reasoning and reasoning_content",
        )),
        (Some(value), None) | (None, Some(value)) => Ok(Some(value)),
        (None, None) => Ok(None),
    }
}

pub(super) fn extract_openai_compatible_tool_calls(
    tool_calls: Option<Vec<OpenAiCompatibleToolCall>>,
) -> Result<Vec<ToolCall>, Failure> {
    tool_calls
        .unwrap_or_default()
        .into_iter()
        .map(|item| {
            let (id, name) = required_provider_tool_call_identity(
                "openai-compatible",
                item.id.as_deref(),
                Some(item.function.name.as_str()),
            )?;
            Ok(ToolCall {
                id,
                name,
                args_json: item.function.arguments.trim().to_string(),
            })
        })
        .collect()
}

fn truncated_openai_compatible_tool_calls(
    tool_calls: Option<Vec<OpenAiCompatibleToolCall>>,
) -> Vec<TruncatedToolCall> {
    tool_calls
        .unwrap_or_default()
        .into_iter()
        .map(|item| {
            truncated_tool_call(
                item.id.as_deref(),
                Some(item.function.name.as_str()),
                item.function.arguments.as_str(),
            )
        })
        .collect()
}

pub(super) fn map_openai_compatible_http_error(status_code: u16, body_json: &str) -> Failure {
    let parsed = serde_json::from_str::<OpenAiCompatibleErrorEnvelope>(body_json).ok();
    let provider_code = parsed
        .as_ref()
        .and_then(|item| item.error.as_ref())
        .and_then(|error| error.code.clone().or_else(|| error.error_type.clone()));
    let message = parsed
        .as_ref()
        .and_then(|item| item.error.as_ref())
        .and_then(|error| error.message.clone())
        .unwrap_or_else(|| format!("openai-compatible request failed with status {status_code}"));
    if provider_code.as_deref() == Some("context_length_exceeded") {
        return Failure::context_overflow(message)
            .with_usage(OpenAiCompatibleUsage::from_error_body(body_json));
    }
    let kind = if provider_code.as_deref() == Some("insufficient_system_resource") {
        FailureKind::ProviderUnavailable
    } else {
        match status_code {
            400 => FailureKind::InvalidRequest,
            401 | 403 => FailureKind::AuthFailed,
            404 => {
                if provider_code.as_deref() == Some("model_not_found")
                    || message.to_ascii_lowercase().contains("model")
                {
                    FailureKind::ModelUnavailable
                } else {
                    FailureKind::InvalidRequest
                }
            }
            408 => FailureKind::Timeout,
            429 => FailureKind::ProviderBusyOrRateLimited,
            500..=599 => FailureKind::ProviderUnavailable,
            _ => FailureKind::Unknown,
        }
    };
    let retryable = is_unmetered_rate_limit(status_code, body_json);
    Failure {
        delivery: Delivery::Unknown,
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
    .with_usage(OpenAiCompatibleUsage::from_error_body(body_json))
}
