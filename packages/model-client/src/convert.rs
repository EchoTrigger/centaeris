//! Exhaustive, in-memory translation at the Core / provider boundary.
use centaeris_core::model::{
    self as core,
    prepared_prompt::{ModelMessageRoleV1, PreparedPromptV1},
    ModelClientErrorKind, ModelClientStreamEvent,
};
use centaeris_core::runtime::contracts::{ProviderTokenUsageV1, RuntimeProcessState};
use centaeris_core::tool::ModelToolChoice;
use centaeris_model_gateway as gateway;

pub(super) fn prompt(value: &PreparedPromptV1) -> gateway::Prompt<'_> {
    gateway::Prompt {
        system_prompt: value.system_prompt.as_deref(),
        max_output_tokens: value.max_output_tokens,
        tool_choice: match &value.tool_choice {
            ModelToolChoice::None => gateway::ToolChoice::None,
            ModelToolChoice::Auto => gateway::ToolChoice::Auto,
            ModelToolChoice::Required => gateway::ToolChoice::Required,
            ModelToolChoice::Specific { name } => gateway::ToolChoice::Specific { name },
        },
        tool_definitions: value
            .tool_definitions
            .iter()
            .map(|tool| gateway::Tool {
                name: &tool.name,
                description: &tool.description,
                input_schema: &tool.input_schema,
            })
            .collect(),
        input_images: value
            .input_images
            .iter()
            .map(|image| gateway::Image {
                message_id: &image.message_id,
                content_type: &image.content_type,
                placeholder: &image.placeholder,
                data_base64: &image.data_base64,
            })
            .collect(),
        messages: value
            .messages
            .iter()
            .map(|message| gateway::Message {
                message_id: &message.message_id,
                content: &message.content,
                role: match message.role {
                    ModelMessageRoleV1::User => gateway::Role::User,
                    ModelMessageRoleV1::Assistant => gateway::Role::Assistant,
                    ModelMessageRoleV1::System => gateway::Role::System,
                    ModelMessageRoleV1::Tool => gateway::Role::Tool,
                },
                tool_call_id: message.tool_call_id.as_deref(),
                reasoning_content: message.reasoning_content.as_deref(),
                tool_calls: message
                    .tool_calls
                    .iter()
                    .map(|call| gateway::InputToolCall {
                        id: &call.id,
                        name: &call.name,
                        args_json: &call.args_json,
                    })
                    .collect(),
            })
            .collect(),
    }
}

fn usage(value: gateway::TokenUsage) -> ProviderTokenUsageV1 {
    ProviderTokenUsageV1 {
        input_tokens: value.input_tokens,
        output_tokens: value.output_tokens,
        total_tokens: value.total_tokens,
        prompt_cache_hit_tokens: value.prompt_cache_hit_tokens,
        prompt_cache_miss_tokens: value.prompt_cache_miss_tokens,
        cache_creation_input_tokens: value.cache_creation_input_tokens,
        reasoning_tokens: value.reasoning_tokens,
    }
}

fn kind(value: gateway::FailureKind) -> ModelClientErrorKind {
    use gateway::FailureKind as Kind;
    match value {
        Kind::Timeout => ModelClientErrorKind::Timeout,
        Kind::AuthFailed => ModelClientErrorKind::AuthFailed,
        Kind::ProviderBusyOrRateLimited => ModelClientErrorKind::ProviderBusyOrRateLimited,
        Kind::ProviderUnavailable => ModelClientErrorKind::ProviderUnavailable,
        Kind::ProviderResponseInterrupted => ModelClientErrorKind::ProviderResponseInterrupted,
        Kind::OutputTokenLimit => ModelClientErrorKind::OutputTokenLimit,
        Kind::LengthStop => ModelClientErrorKind::LengthStop,
        Kind::ContextOverflow => ModelClientErrorKind::ContextOverflow,
        Kind::IncompleteResponse => ModelClientErrorKind::IncompleteResponse,
        Kind::EmptyFinalResponse => ModelClientErrorKind::EmptyFinalResponse,
        Kind::InvalidResponse => ModelClientErrorKind::InvalidResponse,
        Kind::ModelUnavailable => ModelClientErrorKind::ModelUnavailable,
        Kind::InvalidRequest => ModelClientErrorKind::InvalidRequest,
        Kind::Network => ModelClientErrorKind::Network,
        Kind::Provider => ModelClientErrorKind::Provider,
        Kind::Cancelled => ModelClientErrorKind::Cancelled,
        Kind::Unknown => ModelClientErrorKind::Unknown,
    }
}

fn timings(value: gateway::AttemptTimings, prepare_ms: u64) -> core::ModelRequestTimings {
    core::ModelRequestTimings {
        prepare_ms: prepare_ms.saturating_add(value.prepare_ms),
        total_ms: prepare_ms.saturating_add(value.total_ms),
        retry_wait_ms: 0,
        attempts: value
            .http
            .into_iter()
            .map(|attempt| core::HttpAttemptTimings {
                elapsed_ms: attempt.elapsed_ms,
                status_code: attempt.status_code,
                error_kind: attempt.error_kind.map(kind),
                transport: attempt.transport.map(|time| core::HttpTimings {
                    headers_wait_ms: time.headers_wait_ms,
                    first_event_ms: time.first_event_ms,
                    response_body_ms: time.response_body_ms,
                    total_ms: time.total_ms,
                }),
            })
            .collect(),
    }
}

pub(super) fn failure(value: gateway::Failure, prepare_ms: u64) -> core::ModelClientError {
    core::ModelClientError {
        delivery: match value.delivery {
            gateway::Delivery::NotSent => core::ModelDelivery::NotSent,
            gateway::Delivery::Rejected => core::ModelDelivery::Rejected,
            gateway::Delivery::Unknown => core::ModelDelivery::Unknown,
        },
        request_timings: value
            .request_timings
            .map(|t| Box::new(timings(*t, prepare_ms))),
        retry_after: value
            .retry_after
            .as_deref()
            .and_then(core::RetryAfter::parse),
        kind: kind(value.kind),
        message: value.message,
        retryable: value.retryable,
        provider_code: value.provider_code,
        provider_attempts: value.provider_attempts,
        truncated_tool_calls: value
            .truncated_tool_calls
            .into_vec()
            .into_iter()
            .map(|call| core::TruncatedToolCall {
                call_id: call.call_id,
                tool_name: call.tool_name,
                args_bytes: call.args_bytes,
                args_sha256: call.args_sha256,
            })
            .collect(),
        partial_content: value.partial_content,
        usage: value.usage.map(|v| Box::new(usage(*v))),
    }
}

pub(super) fn response(value: gateway::Response, prepare_ms: u64) -> core::ModelClientResponse {
    let result = value.generate_result;
    core::ModelClientResponse {
        generate_result: core::GenerateResult {
            content: result.content,
            tool_calls: result
                .tool_calls
                .into_iter()
                .map(|call| core::ToolCallEnvelope {
                    id: call.id,
                    name: call.name,
                    args_json: call.args_json,
                })
                .collect(),
            reasoning_content: result.reasoning_content,
            continuation_reasoning_content: result.continuation_reasoning_content,
            usage: usage(result.usage),
        },
        request_timings: value.request_timings.map(|t| timings(t, prepare_ms)),
        provider_request_id: value.provider_request_id,
        provider_attempts: value.provider_attempts,
        provider_latency_ms: value.provider_latency_ms,
    }
}

pub(super) fn event(value: gateway::StreamEvent) -> ModelClientStreamEvent {
    use gateway::StreamEvent as Event;
    match value {
        Event::Usage { usage: value } => ModelClientStreamEvent::Usage {
            usage: usage(value),
        },
        Event::Reasoning { text } => ModelClientStreamEvent::Reasoning { text },
        Event::Token { content } => ModelClientStreamEvent::Token { content },
        Event::ReplaceContent { content } => ModelClientStreamEvent::ReplaceContent { content },
        Event::Status {
            message,
            process_state,
        } => ModelClientStreamEvent::Status {
            message,
            process_state: match process_state {
                gateway::Progress::ProviderWaiting => RuntimeProcessState::ProviderWaiting,
                gateway::Progress::Thinking => RuntimeProcessState::Thinking,
            },
        },
        Event::ToolCallPreparing { name } => ModelClientStreamEvent::ToolCallPreparing { name },
    }
}

pub(super) fn emit_stream_completion(
    sink: &mut (dyn FnMut(ModelClientStreamEvent) + Send),
    response: &mut gateway::Response,
) {
    for call in &response.generate_result.tool_calls {
        sink(ModelClientStreamEvent::ToolCallReady {
            call_id: call.id.clone(),
            provider_item_id: response.provider_item_ids.remove(&call.id),
            name: call.name.clone(),
            args_preview: preview_tool_arguments_json(&call.args_json),
            args_json: call.args_json.clone(),
        });
    }
    sink(ModelClientStreamEvent::Done {
        finish_reason: response.finish_reason.take(),
    });
}

fn preview_tool_arguments(raw: &str) -> String {
    let normalized = raw.split_whitespace().collect::<Vec<_>>().join(" ");
    if normalized.chars().count() <= 240 {
        return normalized;
    }
    let mut preview = normalized.chars().take(237).collect::<String>();
    preview.push_str("...");
    preview
}

fn preview_tool_arguments_json(raw: &str) -> String {
    serde_json::from_str::<serde_json::Value>(raw)
        .ok()
        .and_then(|value| serde_json::to_string(&value).ok())
        .map(|item| preview_tool_arguments(item.as_str()))
        .unwrap_or_else(|| preview_tool_arguments(raw))
}
