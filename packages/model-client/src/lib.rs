//! Bind Core's prepared prompt and provider registry to one gateway attempt.
//! Session state, dispatch witnesses and retry policy stay with the caller.
use std::sync::Arc;
use tokio::time::Instant;

use centaeris_core::model::{
    self as core, ModelClient, ModelClientError, ModelClientErrorKind, ModelClientFuture,
    ModelClientRequest, ModelClientResponse, ModelClientStreamEvent, ModelProviderRegistry,
    WireApi,
};
use centaeris_model_gateway as gateway;

mod convert;

#[cfg(test)]
mod tests;

pub struct GatewayModelClient<T> {
    wire_api: WireApi,
    registry: Arc<ModelProviderRegistry>,
    transport: T,
}

impl<T: gateway::JsonHttpTransport> GatewayModelClient<T> {
    pub fn new(
        wire_api: WireApi,
        registry: impl Into<Arc<ModelProviderRegistry>>,
        transport: T,
    ) -> Self {
        Self {
            wire_api,
            registry: registry.into(),
            transport,
        }
    }

    #[cfg(test)]
    fn build_http_request(
        &self,
        request: &ModelClientRequest,
        stream: bool,
    ) -> Result<gateway::JsonHttpRequest, ModelClientError> {
        let request = self.prepare(request)?;
        gateway::encode(&request, stream).map_err(|err| convert::failure(err, 0))
    }

    fn prepare<'a>(
        &'a self,
        request: &'a ModelClientRequest,
    ) -> Result<gateway::Request<'a>, ModelClientError> {
        let invalid = |message: String| {
            ModelClientError::new(ModelClientErrorKind::InvalidRequest, message, false)
        };
        let config = &request.session_config;
        let resolved = self
            .registry
            .resolve_session_config(config)
            .map_err(invalid)?;
        let info = &resolved.provider.info;
        if self.wire_api != info.wire_api {
            return Err(invalid(format!(
                "model adapter {:?} does not support wire_api={:?}",
                self.wire_api, info.wire_api
            )));
        }
        let api = match self.wire_api {
            WireApi::OpenAiChatCompletions => gateway::ModelApi::OpenAiCompletions,
            WireApi::OpenAiResponses => gateway::ModelApi::OpenAiResponses,
            WireApi::AnthropicMessages => gateway::ModelApi::AnthropicMessages,
            _ => {
                return Err(invalid(format!(
                    "unsupported model wire_api={:?}",
                    self.wire_api
                )))
            }
        };
        let prompt = &request.prepared_prompt;
        if !prompt.input_images.is_empty() && !info.capability_profile.supports_vision {
            return Err(invalid(format!(
                "model provider does not support image input: {}",
                info.provider_key
            )));
        }
        let api_base = resolved
            .effective_api_base
            .ok_or_else(|| invalid("provider api_base is required for model adapter".into()))?;
        prompt.validate().map_err(invalid)?;
        if let Some(limit) = config.max_output_tokens {
            if prompt.max_output_tokens > limit {
                return Err(invalid(format!(
                    "prepared_prompt_max_output_tokens_exceeded: prepared={} model={limit}",
                    prompt.max_output_tokens
                )));
            }
        }
        let mut headers = resolved.provider.headers;
        headers.extend(info.resolve_auth_headers().map_err(|message| {
            ModelClientError::new(ModelClientErrorKind::AuthFailed, message, false)
        })?);
        Ok(gateway::Request {
            api,
            provider_id: &config.provider_id,
            provider_kind: info.provider_kind.clone(),
            model: &config.model,
            api_base,
            headers,
            timeout_ms: resolved.effective_timeout_ms,
            sse_idle_timeout_ms: core::DEFAULT_MODEL_SSE_IDLE_TIMEOUT_MS,
            thinking_mode: config.thinking_mode.as_deref(),
            authorized_effort: self.registry.authorized_thinking_mode(config),
            provider_prompt_cache_key: request.provider_prompt_cache_key.as_deref(),
            provider_prompt_cache_retention: request.provider_prompt_cache_retention.as_deref(),
            prompt: convert::prompt(prompt),
        })
    }

    async fn call(
        &self,
        request: &ModelClientRequest,
        sink: Option<&mut (dyn FnMut(ModelClientStreamEvent) + Send)>,
    ) -> Result<ModelClientResponse, ModelClientError> {
        let started = Instant::now();
        let elapsed = || u64::try_from(started.elapsed().as_millis()).unwrap_or(u64::MAX);
        let request = self.prepare(request).map_err(|mut error| {
            let prepare_ms = elapsed();
            error.delivery = core::ModelDelivery::NotSent;
            error.with_request_timings(core::ModelRequestTimings {
                prepare_ms,
                total_ms: prepare_ms,
                ..Default::default()
            })
        })?;
        let prepare_ms = elapsed();
        let result = match sink {
            Some(sink) => {
                let mut response = gateway::generate(
                    &request,
                    &self.transport,
                    Some(&mut |event| sink(convert::event(event))),
                )
                .await;
                if let Ok(value) = &mut response {
                    convert::emit_stream_completion(sink, value);
                }
                response
            }
            None => gateway::generate(&request, &self.transport, None).await,
        };
        result
            .map(|response| convert::response(response, prepare_ms))
            .map_err(|error| convert::failure(error, prepare_ms))
    }
}

impl<T: gateway::JsonHttpTransport> ModelClient for GatewayModelClient<T> {
    fn generate<'a>(
        &'a self,
        request: &'a ModelClientRequest,
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(self.call(request, None))
    }

    fn generate_stream<'a>(
        &'a self,
        request: &'a ModelClientRequest,
        sink: &'a mut (dyn FnMut(ModelClientStreamEvent) + Send),
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(self.call(request, Some(sink)))
    }
}

/// Check provider-produced calls before a host accepts an externally produced batch.
pub fn validate_provider_tool_call_arguments(
    wire_api: &str,
    calls: &[core::ToolCallEnvelope],
) -> Result<(), ModelClientError> {
    let calls = calls.iter().map(|call| gateway::InputToolCall {
        id: &call.id,
        name: &call.name,
        args_json: &call.args_json,
    });
    gateway::validate_provider_tool_call_arguments(wire_api, calls)
        .map_err(|err| convert::failure(err, 0))
}
