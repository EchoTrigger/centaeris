use super::*;

mod anthropic_messages;
mod openai_completions;
mod openai_responses;
mod shared;
mod tool_calls;

pub use tool_calls::validate_provider_tool_call_arguments;

use shared::*;
use tool_calls::*;

#[derive(Debug, Clone, PartialEq, Eq)]
enum ProviderInputPart {
    Text(String),
    Image {
        content_type: String,
        data_base64: String,
    },
}

fn provider_input_parts(
    request: &Request<'_>,
    message: &Message<'_>,
) -> Result<Vec<ProviderInputPart>, Failure> {
    let mut images = request
        .prompt
        .input_images
        .iter()
        .filter(|image| image.message_id == message.message_id)
        .map(|image| {
            message
                .content
                .find(image.placeholder)
                .map(|position| (position, image))
                .ok_or_else(|| {
                    invalid_request(format!(
                        "image placeholder is missing: messageId={} placeholder={}",
                        message.message_id, image.placeholder
                    ))
                })
        })
        .collect::<Result<Vec<_>, _>>()?;
    images.sort_by_key(|(position, _)| *position);
    if images.is_empty() {
        return Ok(message
            .content
            .trim()
            .is_empty()
            .then(Vec::new)
            .unwrap_or_else(|| vec![ProviderInputPart::Text(message.content.trim().to_string())]));
    }
    let mut parts = Vec::new();
    let mut cursor = 0;
    for (position, image) in images {
        if position < cursor {
            return Err(invalid_request(
                "overlapping image placeholders".to_string(),
            ));
        }
        if position > cursor {
            parts.push(ProviderInputPart::Text(
                message.content[cursor..position].to_string(),
            ));
        }
        parts.push(ProviderInputPart::Image {
            content_type: image.content_type.to_string(),
            data_base64: image.data_base64.to_string(),
        });
        cursor = position + image.placeholder.len();
    }
    if cursor < message.content.len() {
        parts.push(ProviderInputPart::Text(
            message.content[cursor..].to_string(),
        ));
    }
    Ok(parts)
}

fn image_data_url(content_type: &str, data_base64: &str) -> String {
    format!("data:{content_type};base64,{data_base64}")
}

pub(super) fn accepts_chat_thinking(kind: &ModelProviderKind, model: &str, level: &str) -> bool {
    openai_completions::build_openai_compatible_thinking(kind, model, Some(level)).is_ok()
}

/// Encode a single request without sending it.
pub fn encode(request: &Request<'_>, stream: bool) -> Result<JsonHttpRequest, Failure> {
    match request.api {
        ModelApi::OpenAiCompletions => openai_completions::build_http_request(request, stream),
        ModelApi::OpenAiResponses => openai_responses::build_http_request(request, stream),
        ModelApi::AnthropicMessages => anthropic_messages::build_http_request(request, stream),
    }
}

/// Execute once through the supplied transport. Only a validated terminal
/// response can complete a generation or release its tool calls.
pub async fn generate<T: JsonHttpTransport>(
    request: &Request<'_>,
    transport: &T,
    sink: Option<&mut (dyn FnMut(StreamEvent) + Send)>,
) -> Result<Response, Failure> {
    match request.api {
        ModelApi::OpenAiCompletions => match sink {
            Some(sink) => openai_completions::generate_stream(transport, request, sink).await,
            None => openai_completions::generate(transport, request).await,
        },
        ModelApi::OpenAiResponses => match sink {
            Some(sink) => openai_responses::generate_stream(transport, request, sink).await,
            None => openai_responses::generate(transport, request).await,
        },
        ModelApi::AnthropicMessages => match sink {
            Some(sink) => anthropic_messages::generate_stream(transport, request, sink).await,
            None => anthropic_messages::generate(transport, request).await,
        },
    }
}
