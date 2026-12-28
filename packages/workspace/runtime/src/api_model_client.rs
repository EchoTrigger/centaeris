use crate::native_model::NativeModelClient;
use crate::shared_material_context::{
    model_message_id as shared_material_message_id, SharedMaterialContext,
};
use centaeris_core::model::prepared_prompt::{ModelMessageV1, PreparedPromptV1};
use centaeris_core::model::TruncatedToolCall;
use centaeris_core::model::{GenerateResult, ToolCallEnvelope};
use centaeris_core::model::{
    ModelClient, ModelClientError, ModelClientErrorKind, ModelClientFuture, ModelClientRequest,
    ModelClientResponse, ModelClientStreamEvent, ModelDelivery, ModelDispatchWitness, RetryAfter,
};
use centaeris_core::runtime::contracts::{ProviderTokenUsageV1, RuntimeProcessState};
use centaeris_core::runtime::ModelRequestPurposeV1;
use centaeris_model_client::validate_provider_tool_call_arguments;
use serde::{Deserialize, Serialize};
use tokio::time::Instant;

/// SSE 帧解码器：累积字节缓冲，容忍 chunk 边界切开多字节 UTF-8 字符。
/// 末尾不完整序列等待后续 chunk；非法字节序列 loud-fail。
struct SseFrameDecoder {
    buffer: Vec<u8>,
}

impl SseFrameDecoder {
    fn new() -> Self {
        Self { buffer: Vec::new() }
    }

    /// 追加 chunk，返回本批解析出的完整帧（`data: ` 行已去前缀并按行拼接）。
    fn push(&mut self, chunk: &[u8]) -> Result<Vec<String>, String> {
        self.buffer.extend_from_slice(chunk);
        let mut frames = Vec::new();
        loop {
            let frame_end = {
                let text = match std::str::from_utf8(self.buffer.as_slice()) {
                    Ok(text) => text,
                    Err(error) if error.error_len().is_none() => break,
                    Err(error) => return Err(format!("stream is not UTF-8: {error}")),
                };
                match text.find("\n\n") {
                    Some(end) => end,
                    None => break,
                }
            };
            let frame = std::str::from_utf8(&self.buffer[..frame_end])
                .map_err(|error| format!("frame is not UTF-8: {error}"))?
                .to_string();
            self.buffer.drain(..frame_end + 2);
            let data = frame
                .lines()
                .filter_map(|line| line.strip_prefix("data: "))
                .collect::<Vec<_>>()
                .join("\n");
            if !data.is_empty() {
                frames.push(data);
            }
        }
        Ok(frames)
    }

    /// 流结束检查：残留非空（不完整帧或不完整 UTF-8）时返回 Err。
    fn finish(&self) -> Result<(), String> {
        if self.buffer.is_empty() {
            return Ok(());
        }
        match std::str::from_utf8(self.buffer.as_slice()) {
            Ok(text) if !text.trim().is_empty() => {
                Err("stream ended with an incomplete frame".to_string())
            }
            Ok(_) => Ok(()),
            Err(error) => Err(format!("stream ended with incomplete UTF-8: {error}")),
        }
    }
}

#[derive(Clone)]
pub struct ApiModelClient {
    api_internal_url: String,
    internal_api_token: String,
    agent_run_id: String,
    model_config_ref: String,
    authorization_ref: String,
    authorization_digest: String,
    thinking_mode: Option<String>,
    model_max_output_tokens: u32,
    client: reqwest::Client,
    stream_idle_timeout: std::time::Duration,
    timings: crate::observations::RunTimings,
    native: Option<NativeModelClient>,
    shared_material_context: Option<SharedMaterialDispatch>,
    root_session_id: Option<String>,
    subagent: Option<SubagentDispatch>,
}

#[derive(Clone, Serialize)]
pub(crate) struct SubagentDispatch {
    #[serde(rename = "subagentJobId")]
    pub(crate) job_id: String,
    #[serde(skip)]
    pub(crate) session_id: String,
    #[serde(rename = "subagentLeaseOwner")]
    pub(crate) lease_owner: String,
}

impl SubagentDispatch {
    pub(crate) fn new(job_id: &str, session_id: &str, lease_owner: &str) -> Self {
        Self {
            job_id: job_id.to_owned(),
            session_id: session_id.to_owned(),
            lease_owner: lease_owner.to_owned(),
        }
    }

    pub(crate) fn bind_request(&self, body: &mut serde_json::Value) {
        body["subagentJobId"] = self.job_id.as_str().into();
        body["subagentLeaseOwner"] = self.lease_owner.as_str().into();
    }
}

#[derive(Clone, Debug, Serialize)]
#[serde(rename_all = "camelCase")]
struct SharedMaterialDispatch {
    context_digest: String,
    lease_owner: String,
    #[serde(skip)]
    message: ModelMessageV1,
}

pub(crate) const SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED: &str =
    "shared_material_context_authority_denied";

#[derive(Clone, Copy)]
pub(crate) struct SharedMaterialCheck<'a> {
    client: &'a ApiModelClient,
    dispatch: &'a SharedMaterialDispatch,
}

impl SharedMaterialCheck<'_> {
    pub(crate) async fn authorize(self) -> bool {
        let client = self.client;
        let url = format!(
            "{}/internal/model-runs/shared-material-context/validate",
            client.api_internal_url.trim_end_matches('/')
        );
        client
            .client
            .post(url)
            .header("X-Internal-Token", &client.internal_api_token)
            .timeout(std::time::Duration::from_secs(10))
            .json(&serde_json::json!({
                "schema": "runtime.shared_material_context.validate.v1",
                "agentRunId": client.agent_run_id,
                "authorizationRef": client.authorization_ref,
                "authorizationDigest": client.authorization_digest,
                "leaseOwner": self.dispatch.lease_owner,
                "contextDigest": self.dispatch.context_digest,
            }))
            .send()
            .await
            .is_ok_and(|response| response.status() == reqwest::StatusCode::NO_CONTENT)
    }
}

pub(crate) fn shared_material_context_denied(provider_attempts: u32) -> ModelClientError {
    dispatch_denied(SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED, provider_attempts)
}

fn is_lease_denial(body: &str) -> bool {
    serde_json::from_str::<serde_json::Value>(body)
        .is_ok_and(|value| value == serde_json::json!({"error": "model_execution_lease_required"}))
}

fn is_dispatch_denial(reason: &str) -> bool {
    matches!(
        reason,
        SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED
            | "model_dispatch_authority_denied"
            | "native_model_authority_denied"
            | "native_model_authority_unavailable"
            | "native_model_dispatch_conflict"
            | "native_model_dispatch_duplicate"
            | "model_quota_exhausted"
            | "model_quota_unavailable"
    )
}

pub(crate) fn dispatch_denied(reason: &str, provider_attempts: u32) -> ModelClientError {
    let failure = HostedModelFailure {
        schema: "hosted.model.failure.v1".into(),
        reason_type: reason.into(),
        provider_message: None,
        http_status: None,
        provider_attempts,
        retry_exhausted: false,
    };
    let mut error =
        ModelClientError::new(ModelClientErrorKind::AuthFailed, failure.encoded(), false)
            .with_provider_attempts(provider_attempts);
    error.delivery = ModelDelivery::NotSent;
    error.provider_code = Some(failure.reason_type);
    error
}

pub struct ApiModelClientConfig {
    pub api_internal_url: String,
    pub internal_api_token: String,
    pub agent_run_id: String,
    pub model_config_ref: String,
    pub authorization_ref: String,
    pub authorization_digest: String,
    pub thinking_mode: Option<String>,
    pub model_max_output_tokens: u32,
}

impl ApiModelClient {
    pub fn new(config: ApiModelClientConfig) -> Self {
        Self::with_http_builder(config, reqwest::Client::builder())
    }

    fn with_http_builder(config: ApiModelClientConfig, http: reqwest::ClientBuilder) -> Self {
        let timings = crate::observations::RunTimings::new(
            &format!("agent_run.lifecycle:{}", config.agent_run_id),
            &config.agent_run_id,
        );
        Self {
            api_internal_url: config.api_internal_url,
            internal_api_token: config.internal_api_token,
            agent_run_id: config.agent_run_id,
            model_config_ref: config.model_config_ref,
            authorization_ref: config.authorization_ref,
            authorization_digest: config.authorization_digest,
            thinking_mode: config.thinking_mode,
            model_max_output_tokens: config.model_max_output_tokens,
            // Avoid racing the API's idle close after a tool step. Retrying a
            // lost POST can incur a second provider charge.
            client: http
                .retry(reqwest::retry::never())
                .redirect(reqwest::redirect::Policy::none())
                .pool_max_idle_per_host(0)
                .build()
                .expect("build internal model HTTP client"),
            stream_idle_timeout: std::time::Duration::from_millis(
                centaeris_core::model::DEFAULT_MODEL_SSE_IDLE_TIMEOUT_MS,
            ),
            timings,
            native: None,
            shared_material_context: None,
            root_session_id: None,
            subagent: None,
        }
    }

    pub(crate) fn with_native(mut self, native: Option<NativeModelClient>) -> Self {
        self.native = native;
        self
    }

    pub(crate) fn with_shared_material_context(
        mut self,
        context: Option<&SharedMaterialContext>,
        session_id: &str,
        lease_owner: &str,
    ) -> Self {
        self.root_session_id = Some(session_id.to_owned());
        self.shared_material_context = context.map(|context| SharedMaterialDispatch {
            context_digest: context.digest(),
            lease_owner: lease_owner.to_owned(),
            message: context.model_message(session_id, &self.agent_run_id),
        });
        self
    }

    pub(crate) fn for_subagent(mut self, child: SubagentDispatch) -> Self {
        self.shared_material_context = None;
        self.subagent = Some(child);
        self
    }

    fn shared_material_dispatch(
        &self,
        request: &ModelClientRequest,
        witness: Option<&ModelDispatchWitness>,
    ) -> Result<Option<SharedMaterialCheck<'_>>, ModelClientError> {
        if self
            .subagent
            .as_ref()
            .is_some_and(|child| child.session_id != request.session_id)
        {
            return Err(dispatch_denied("model_dispatch_authority_denied", 0));
        }
        let Some(session_id) = &self.root_session_id else {
            return Ok(None);
        };
        let selected_id = shared_material_message_id(session_id, &self.agent_run_id);
        let actual = request
            .prepared_prompt
            .messages
            .iter()
            .find(|message| message.message_id == selected_id);
        if self.subagent.is_some() {
            if actual.is_none() {
                return Ok(None);
            }
            return Err(shared_material_context_denied(0));
        }
        let witness = witness
            .filter(|_| session_id == &request.session_id)
            .ok_or_else(|| shared_material_context_denied(0))?;
        match (witness.purpose(), &self.shared_material_context, actual) {
            (ModelRequestPurposeV1::Compaction, _, None)
            | (ModelRequestPurposeV1::Main, None, None) => Ok(None),
            (ModelRequestPurposeV1::Main, Some(dispatch), Some(message))
                if message == &dispatch.message =>
            {
                Ok(self.shared_material_authority())
            }
            _ => Err(shared_material_context_denied(0)),
        }
    }

    fn root_request_id(&self, witness: Option<&ModelDispatchWitness>) -> Option<String> {
        if self.root_session_id.is_some() && self.subagent.is_none() {
            witness?.request_id()
        } else {
            None
        }
    }

    fn require_current_receipt(
        &self,
        witness: Option<&ModelDispatchWitness>,
        previous_attempts: u32,
    ) -> Result<(), ModelClientError> {
        if self.root_session_id.is_some()
            && self.subagent.is_none()
            && self.root_request_id(witness).is_none()
        {
            return Err(shared_material_context_denied(previous_attempts));
        }
        Ok(())
    }

    pub(crate) fn shared_material_authority(&self) -> Option<SharedMaterialCheck<'_>> {
        self.shared_material_context
            .as_ref()
            .map(|dispatch| SharedMaterialCheck {
                client: self,
                dispatch,
            })
    }

    fn retry_limit(&self, request: &ModelClientRequest) -> u32 {
        if self.native.is_some() {
            centaeris_core::model::DEFAULT_MODEL_MAX_RETRIES
        } else {
            request.session_config.max_retries
        }
    }

    pub fn with_timings(mut self, timings: crate::observations::RunTimings) -> Self {
        self.timings = timings;
        self
    }

    fn prepared_prompt_max_output_tokens(
        &self,
        request: &ModelClientRequest,
    ) -> Result<u32, ModelClientError> {
        request.prepared_prompt.validate().map_err(|error| {
            ModelClientError::new(
                ModelClientErrorKind::InvalidRequest,
                format!("prepared prompt invalid: {error}"),
                false,
            )
        })?;
        if request.prepared_prompt.max_output_tokens > self.model_max_output_tokens {
            return Err(ModelClientError::new(
                ModelClientErrorKind::InvalidRequest,
                format!(
                    "prepared prompt output limit exceeded: prepared={} model={}",
                    request.prepared_prompt.max_output_tokens, self.model_max_output_tokens
                ),
                false,
            ));
        }
        Ok(request.prepared_prompt.max_output_tokens)
    }

    fn model_run_request<'a>(
        &'a self,
        request: &'a ModelClientRequest,
        dispatch: Option<SharedMaterialCheck<'a>>,
        witness: Option<&ModelDispatchWitness>,
    ) -> Result<ModelRunRequest<'a>, ModelClientError> {
        Ok(ModelRunRequest {
            schema: "api.model.run.v1",
            agent_run_id: self.agent_run_id.as_str(),
            model_config_ref: self.model_config_ref.as_str(),
            authorization_ref: self.authorization_ref.as_str(),
            authorization_digest: self.authorization_digest.as_str(),
            thinking_mode: self.thinking_mode.as_deref(),
            max_output_tokens: self.prepared_prompt_max_output_tokens(request)?,
            prepared_prompt: &request.prepared_prompt,
            shared_material_context: dispatch.map(|binding| binding.dispatch),
            request_id: self.root_request_id(witness),
            subagent_job_id: self.subagent.as_ref().map(|child| child.job_id.as_str()),
            subagent_lease_owner: self
                .subagent
                .as_ref()
                .map(|child| child.lease_owner.as_str()),
        })
    }

    async fn call_api(
        &self,
        request: &ModelClientRequest,
        attempt: u32,
        dispatch: Option<SharedMaterialCheck<'_>>,
        witness: Option<&ModelDispatchWitness>,
        deadline: Instant,
    ) -> Result<ModelClientResponse, ModelClientError> {
        let model_run_request = self.model_run_request(request, dispatch, witness)?;
        let mut observation = self.timings.model_http(&request.turn_id, attempt, false);
        let result = self
            .call_api_response(model_run_request, deadline, &mut observation)
            .await;
        match &result {
            Ok(response) => observation.complete(
                response
                    .generate_result
                    .tool_calls
                    .iter()
                    .map(|call| call.id.as_str()),
            ),
            Err(_) => observation.finish(false),
        }
        result
    }

    async fn call_api_response(
        &self,
        model_run_request: ModelRunRequest<'_>,
        deadline: Instant,
        observation: &mut crate::observations::ModelHttp,
    ) -> Result<ModelClientResponse, ModelClientError> {
        let url = format!(
            "{}/internal/model-runs",
            self.api_internal_url.trim_end_matches('/')
        );
        let response = self
            .client
            .post(url)
            .header("Content-Type", "application/json")
            .header("X-Internal-Token", self.internal_api_token.as_str())
            .json(&model_run_request)
            .timeout(remaining_model_budget(deadline)?)
            .send()
            .await
            .map_err(|error| model_proxy_transport_error("api model run request failed", error))?;
        observation.headers_received();
        let status = response.status();
        let body = response.text().await.map_err(|error| {
            model_proxy_transport_error("read api model run response failed", error)
        })?;
        if !status.is_success() {
            if status == reqwest::StatusCode::CONFLICT && is_lease_denial(&body) {
                return Err(dispatch_denied("model_dispatch_authority_denied", 0));
            }
            if status == reqwest::StatusCode::BAD_GATEWAY {
                if let Ok(failure) = serde_json::from_str::<ModelHttpFailure>(&body) {
                    if failure.error == "model_run_failed" {
                        let error = hosted_model_error(ModelStreamFailure {
                            schema: "api.model.stream.v1".to_string(),
                            event_type: "error".to_string(),
                            reason_type: failure.reason_type,
                            provider_message: failure.provider_message,
                            http_status: failure.http_status,
                            retry_after: failure.retry_after,
                            usage: failure.usage,
                            length_stop: failure.length_stop,
                            truncated_tool_calls: failure.truncated_tool_calls,
                        })?;
                        if let Some(content) = failure.partial_content {
                            if !error.kind.is_output_token_limit() {
                                return Err(ModelClientError::invalid_response(
                                    "api model failure returned partial content without an output limit",
                                ));
                            }
                            return Err(error.with_partial_content(content));
                        }
                        return Err(error);
                    }
                }
            }
            return Err(ModelClientError::new(
                ModelClientErrorKind::Provider,
                format!("api model run returned {}", status.as_u16()),
                false,
            ));
        }
        let payload = serde_json::from_str::<ModelRunResponse>(body.as_str()).map_err(|error| {
            ModelClientError::new(
                ModelClientErrorKind::Provider,
                format!("parse api model run response failed: {error}"),
                false,
            )
        })?;
        let response = model_response(payload)?;
        observation.first_event();
        Ok(response)
    }

    async fn call_api_with_retries(
        &self,
        request: &ModelClientRequest,
        mut sink: Option<&mut (dyn FnMut(ModelClientStreamEvent) + Send)>,
        dispatch: Option<SharedMaterialCheck<'_>>,
        witness: Option<&ModelDispatchWitness>,
    ) -> Result<ModelClientResponse, ModelClientError> {
        let max_retries = self.retry_limit(request);
        let deadline = Instant::now()
            .checked_add(model_response_timeout(request.session_config.timeout_ms))
            .ok_or_else(|| {
                ModelClientError::new(
                    ModelClientErrorKind::InvalidRequest,
                    "model timeout out of range",
                    false,
                )
            })?;
        for retry in 0..=max_retries {
            self.require_current_receipt(witness, retry)?;
            let attempt = retry.saturating_add(1);
            let native = self
                .native
                .as_ref()
                .map(|client| {
                    client
                        .dispatch(request, witness, self.subagent.as_ref(), attempt)
                        .map(|fact| (client, fact))
                })
                .transpose()?;
            let mut observed_usage = None;
            let mut has_output = false;
            let result = if let Some(sink) = sink.as_deref_mut() {
                let mut attempt_sink = |event| {
                    match &event {
                        ModelClientStreamEvent::Usage { usage } => {
                            observed_usage = Some(usage.clone())
                        }
                        ModelClientStreamEvent::Reasoning { text } => {
                            has_output |= !text.is_empty()
                        }
                        ModelClientStreamEvent::Token { content }
                        | ModelClientStreamEvent::ReplaceContent { content } => {
                            has_output |= !content.is_empty()
                        }
                        ModelClientStreamEvent::ToolCallPreparing { .. }
                        | ModelClientStreamEvent::ToolCallReady { .. }
                        | ModelClientStreamEvent::Done { .. } => has_output = true,
                        _ => {}
                    }
                    sink(event);
                };
                match native {
                    Some((client, fact)) => {
                        client
                            .generate_stream(
                                request,
                                &mut attempt_sink,
                                fact,
                                dispatch,
                                self.subagent.as_ref(),
                                deadline,
                            )
                            .await
                    }
                    None => {
                        self.call_api_stream(
                            request,
                            &mut attempt_sink,
                            attempt,
                            dispatch,
                            witness,
                            deadline,
                        )
                        .await
                    }
                }
            } else {
                match native {
                    Some((client, fact)) => {
                        client
                            .generate(request, fact, dispatch, self.subagent.as_ref(), deadline)
                            .await
                    }
                    None => {
                        self.call_api(request, attempt, dispatch, witness, deadline)
                            .await
                    }
                }
            };
            let mut error = match result {
                Ok(mut response) => {
                    response.provider_attempts = attempt;
                    return Ok(response);
                }
                Err(error) => error,
            };
            if let Some(reason) = error
                .provider_code
                .as_deref()
                .filter(|reason| is_dispatch_denial(reason))
            {
                return Err(dispatch_denied(reason, retry));
            }
            if error.usage.is_none() {
                error.usage = observed_usage
                    .filter(ProviderTokenUsageV1::has_values)
                    .map(Box::new);
            }
            if has_output {
                error.delivery = ModelDelivery::Unknown;
            }
            error.provider_attempts = attempt;
            if retry < max_retries && error.can_retry_generation() {
                let retry_at = retry_deadline(
                    attempt,
                    request.session_config.retry_backoff_ms,
                    error.retry_after,
                );
                if let Some(when) =
                    retry_at.filter(|when| *when < deadline && Instant::now() < deadline)
                {
                    if let Some(sink) = sink.as_deref_mut() {
                        sink(ModelClientStreamEvent::Status {
                            message: None,
                            process_state: RuntimeProcessState::Retrying,
                        });
                    }
                    tokio::time::sleep_until(when).await;
                    if Instant::now() < deadline {
                        continue;
                    }
                }
            }
            finish_hosted_failure(&mut error, retry == max_retries);
            error.retryable = false;
            return Err(error);
        }
        unreachable!("model retry loop always returns")
    }

    async fn call_api_stream(
        &self,
        request: &ModelClientRequest,
        sink: &mut (dyn FnMut(ModelClientStreamEvent) + Send),
        attempt: u32,
        dispatch: Option<SharedMaterialCheck<'_>>,
        witness: Option<&ModelDispatchWitness>,
        deadline: Instant,
    ) -> Result<ModelClientResponse, ModelClientError> {
        let model_run_request = self.model_run_request(request, dispatch, witness)?;
        let mut observation = self.timings.model_http(&request.turn_id, attempt, true);
        let result = self
            .call_api_stream_response(model_run_request, deadline, sink, &mut observation)
            .await;
        if result.is_err() {
            observation.finish(false);
        }
        result
    }

    async fn call_api_stream_response(
        &self,
        model_run_request: ModelRunRequest<'_>,
        deadline: Instant,
        sink: &mut (dyn FnMut(ModelClientStreamEvent) + Send),
        observation: &mut crate::observations::ModelHttp,
    ) -> Result<ModelClientResponse, ModelClientError> {
        let url = format!(
            "{}/internal/model-runs",
            self.api_internal_url.trim_end_matches('/')
        );
        let pending = self
            .client
            .post(url)
            .header("Content-Type", "application/json")
            .header("Accept", "text/event-stream")
            .header("X-Internal-Token", self.internal_api_token.as_str())
            .json(&model_run_request);
        remaining_model_budget(deadline)?;
        let mut response = tokio::time::timeout_at(deadline, pending.send())
            .await
            .map_err(|_| {
                model_proxy_outcome_unknown(
                    ModelClientErrorKind::Timeout,
                    "api model stream response headers timed out",
                )
            })?
            .map_err(|error| {
                model_proxy_transport_error("api model stream request failed", error)
            })?;
        observation.headers_received();
        if !response.status().is_success() {
            let status = response.status();
            if status == reqwest::StatusCode::CONFLICT {
                if let Ok(Ok(body)) =
                    tokio::time::timeout(self.stream_idle_timeout, response.text()).await
                {
                    if is_lease_denial(&body) {
                        return Err(dispatch_denied("model_dispatch_authority_denied", 0));
                    }
                }
            }
            return Err(ModelClientError::new(
                ModelClientErrorKind::Provider,
                format!("api model stream returned {}", status.as_u16()),
                false,
            ));
        }
        let mut decoder = SseFrameDecoder::new();
        let mut streamed_text = String::new();
        let mut result = None;
        let mut terminal_received = false;
        loop {
            let received =
                match tokio::time::timeout(self.stream_idle_timeout, response.chunk()).await {
                    Ok(received) => received,
                    Err(_) if terminal_received => break,
                    Err(_) => {
                        return Err(ModelClientError::new(
                            ModelClientErrorKind::Timeout,
                            "api model stream idle timeout",
                            false,
                        ))
                    }
                };
            let chunk = match received {
                Ok(Some(chunk)) => chunk,
                Ok(None) => break,
                Err(_) if terminal_received => break,
                Err(error) => {
                    return Err(model_proxy_transport_error(
                        "read api model stream failed",
                        error,
                    ))
                }
            };
            let frames = decoder.push(chunk.as_ref()).map_err(|message| {
                ModelClientError::invalid_response(format!("api model stream {message}"))
            })?;
            for data in frames {
                let event =
                    serde_json::from_str::<serde_json::Value>(data.as_str()).map_err(|error| {
                        ModelClientError::invalid_response(format!(
                            "decode api model stream event failed: {error}"
                        ))
                    })?;
                if terminal_received {
                    return Err(ModelClientError::invalid_response(
                        "api model stream emitted an event after result",
                    ));
                }
                if event.get("schema").and_then(serde_json::Value::as_str)
                    != Some("api.model.stream.v1")
                {
                    return Err(ModelClientError::invalid_response(
                        "api model stream schema mismatch",
                    ));
                }
                match event.get("type").and_then(serde_json::Value::as_str) {
                    Some("error") => {
                        let failure = serde_json::from_value::<ModelStreamFailure>(event).map_err(
                            |error| {
                                ModelClientError::new(
                                    ModelClientErrorKind::InvalidResponse,
                                    format!("invalid api model failure: {error}"),
                                    false,
                                )
                            },
                        )?;
                        let mut error = hosted_model_error(failure)?;
                        if error.kind.is_output_token_limit() {
                            error.partial_content = streamed_text.into_boxed_str();
                        }
                        if let Some(usage) =
                            error.usage.as_deref().filter(|usage| usage.has_values())
                        {
                            sink(ModelClientStreamEvent::Usage {
                                usage: usage.clone(),
                            });
                        }
                        observation.first_event();
                        return Err(error);
                    }
                    Some("reasoning") => {
                        if event.as_object().is_none_or(|fields| fields.len() != 3) {
                            return Err(ModelClientError::invalid_response(
                                "api reasoning fields mismatch",
                            ));
                        }
                        let text = event
                            .get("text")
                            .and_then(serde_json::Value::as_str)
                            .ok_or_else(|| {
                                ModelClientError::invalid_response("api reasoning text is invalid")
                            })?;
                        observation.first_event();
                        sink(ModelClientStreamEvent::Reasoning {
                            text: text.to_string(),
                        });
                    }
                    Some("delta") => {
                        let delta = event
                            .get("delta")
                            .and_then(serde_json::Value::as_str)
                            .ok_or_else(|| {
                                ModelClientError::invalid_response(
                                    "api model stream delta is missing",
                                )
                            })?;
                        observation.first_event();
                        observation.text_delta(delta);
                        streamed_text.push_str(delta);
                        sink(ModelClientStreamEvent::Token {
                            content: delta.to_string(),
                        });
                    }
                    Some("result") => {
                        let mut event = event;
                        let fields = event.as_object_mut().expect("validated result object");
                        fields.remove("schema");
                        fields.remove("type");
                        let payload =
                            serde_json::from_value::<ModelRunResponse>(event).map_err(|error| {
                                ModelClientError::invalid_response(format!(
                                    "decode api model stream result failed: {error}"
                                ))
                            })?;
                        if payload.usage.has_values() {
                            sink(ModelClientStreamEvent::Usage {
                                usage: payload.usage.clone(),
                            });
                        }
                        result = Some(payload);
                        observation.first_event();
                        terminal_received = true;
                    }
                    _ => {
                        return Err(ModelClientError::invalid_response(
                            "api model stream event type is unsupported",
                        ));
                    }
                }
            }
        }
        decoder.finish().map_err(|message| {
            model_proxy_outcome_unknown(
                ModelClientErrorKind::ProviderResponseInterrupted,
                format!("api model stream {message}"),
            )
        })?;
        let payload = result.ok_or_else(|| {
            model_proxy_outcome_unknown(
                ModelClientErrorKind::ProviderResponseInterrupted,
                "api model stream ended without result",
            )
        })?;
        if payload.text != streamed_text {
            return Err(ModelClientError::invalid_response(
                "api model stream text/result mismatch",
            ));
        }
        let response = model_response(payload)?;
        observation.complete(
            response
                .generate_result
                .tool_calls
                .iter()
                .map(|call| call.id.as_str()),
        );
        for call in &response.generate_result.tool_calls {
            sink(ModelClientStreamEvent::ToolCallReady {
                call_id: call.id.clone(),
                provider_item_id: None,
                name: call.name.clone(),
                args_json: call.args_json.clone(),
                args_preview: String::new(),
            });
        }
        Ok(response)
    }

    async fn generate_stream_online(
        &self,
        request: &ModelClientRequest,
        sink: &mut (dyn FnMut(ModelClientStreamEvent) + Send),
        witness: Option<&ModelDispatchWitness>,
    ) -> Result<ModelClientResponse, ModelClientError> {
        let dispatch = self.shared_material_dispatch(request, witness)?;
        let response = self
            .call_api_with_retries(request, Some(sink), dispatch, witness)
            .await?;
        if self.native.is_none() {
            sink(ModelClientStreamEvent::Done {
                finish_reason: Some("stop".to_string()),
            });
        }
        Ok(response)
    }
}

impl centaeris_core::model::ModelSessionConfigStore for ApiModelClient {
    fn get_session_config(
        &self,
        _session_id: &str,
    ) -> Result<Option<centaeris_core::model::ModelSessionConfig>, String> {
        Ok(self.native.as_ref().map(|client| client.config().clone()))
    }
}

impl ModelClient for ApiModelClient {
    fn prepare_main_messages(
        &self,
        messages: &[ModelMessageV1],
    ) -> Result<Option<Vec<ModelMessageV1>>, String> {
        let Some(dispatch) = &self.shared_material_context else {
            return Ok(None);
        };
        let insertion = messages
            .iter()
            .take_while(|message| {
                message.role == centaeris_core::model::prepared_prompt::ModelMessageRoleV1::System
            })
            .count();
        let mut messages = messages.to_vec();
        messages.insert(insertion, dispatch.message.clone());
        Ok(Some(messages))
    }

    fn generate<'a>(
        &'a self,
        request: &'a ModelClientRequest,
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(async move {
            let dispatch = self.shared_material_dispatch(request, None)?;
            self.call_api_with_retries(request, None, dispatch, None)
                .await
        })
    }

    fn generate_with_dispatch<'a>(
        &'a self,
        request: &'a ModelClientRequest,
        dispatch: &'a ModelDispatchWitness,
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(async move {
            let material = self.shared_material_dispatch(request, Some(dispatch))?;
            self.call_api_with_retries(request, None, material, Some(dispatch))
                .await
        })
    }

    fn generate_stream<'a>(
        &'a self,
        request: &'a ModelClientRequest,
        sink: &'a mut (dyn FnMut(ModelClientStreamEvent) + Send),
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(self.generate_stream_online(request, sink, None))
    }

    fn generate_stream_with_dispatch<'a>(
        &'a self,
        request: &'a ModelClientRequest,
        dispatch: &'a ModelDispatchWitness,
        sink: &'a mut (dyn FnMut(ModelClientStreamEvent) + Send),
    ) -> ModelClientFuture<'a, ModelClientResponse> {
        Box::pin(self.generate_stream_online(request, sink, Some(dispatch)))
    }
}

fn model_response_timeout(configured_ms: u64) -> std::time::Duration {
    std::time::Duration::from_millis(if configured_ms == 0 {
        centaeris_core::model::DEFAULT_MODEL_RESPONSE_HEADERS_TIMEOUT_MS
    } else {
        configured_ms
    })
}

fn remaining_model_budget(deadline: Instant) -> Result<std::time::Duration, ModelClientError> {
    let remaining = deadline.saturating_duration_since(Instant::now());
    if remaining.is_zero() {
        let mut error = ModelClientError::new(
            ModelClientErrorKind::Timeout,
            "model dispatch deadline elapsed",
            false,
        );
        error.delivery = ModelDelivery::NotSent;
        return Err(error);
    }
    Ok(remaining)
}

fn retry_deadline(
    attempt: u32,
    retry_backoff_ms: u64,
    advice: Option<RetryAfter>,
) -> Option<Instant> {
    match advice {
        Some(advice) => advice.deadline(),
        None => Instant::now().checked_add(std::time::Duration::from_millis(
            retry_backoff_ms.checked_mul(u64::from(attempt))?,
        )),
    }
}

fn model_proxy_outcome_unknown(
    kind: ModelClientErrorKind,
    message: impl Into<String>,
) -> ModelClientError {
    let mut error = ModelClientError::new(kind, message, false);
    error.provider_code = Some("model_proxy_outcome_unknown".into());
    error
}

fn model_proxy_transport_error(label: &str, error: reqwest::Error) -> ModelClientError {
    if error.is_builder() {
        return ModelClientError::new(ModelClientErrorKind::InvalidRequest, label, false);
    }
    if error.is_connect() && !error.is_timeout() {
        let mut error = ModelClientError::new(ModelClientErrorKind::Network, label, true);
        error.delivery = ModelDelivery::NotSent;
        return error;
    }
    let kind = if error.is_timeout() {
        ModelClientErrorKind::Timeout
    } else {
        ModelClientErrorKind::ProviderResponseInterrupted
    };
    model_proxy_outcome_unknown(kind, label)
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ModelStreamFailure {
    provider_message: Option<String>,
    #[serde(default)]
    retry_after: Option<String>,
    schema: String,
    #[serde(rename = "type")]
    event_type: String,
    reason_type: String,
    #[serde(deserialize_with = "required_optional_http_status")]
    http_status: Option<u16>,
    usage: Option<ProviderTokenUsageV1>,
    #[serde(default)]
    length_stop: bool,
    #[serde(default, deserialize_with = "present_truncated_tool_calls")]
    truncated_tool_calls: Option<Vec<ModelTruncatedToolCall>>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ModelHttpFailure {
    provider_message: Option<String>,
    #[serde(default)]
    retry_after: Option<String>,
    error: String,
    reason_type: String,
    #[serde(deserialize_with = "required_optional_http_status")]
    http_status: Option<u16>,
    usage: Option<ProviderTokenUsageV1>,
    #[serde(default)]
    length_stop: bool,
    #[serde(default, deserialize_with = "present_truncated_tool_calls")]
    truncated_tool_calls: Option<Vec<ModelTruncatedToolCall>>,
    partial_content: Option<String>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ModelTruncatedToolCall {
    #[serde(deserialize_with = "required_optional_string")]
    call_id: Option<String>,
    #[serde(deserialize_with = "required_optional_string")]
    tool_name: Option<String>,
    args_bytes: usize,
    args_sha256: String,
}

fn required_optional_string<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<String>, D::Error> {
    Option::<String>::deserialize(deserializer)
}

fn present_truncated_tool_calls<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<Vec<ModelTruncatedToolCall>>, D::Error> {
    Vec::<ModelTruncatedToolCall>::deserialize(deserializer).map(Some)
}

fn canonical_failure_reason(reason: &str) -> bool {
    !reason.is_empty()
        && reason.len() <= 128
        && reason
            .bytes()
            .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_')
}

// Host-owned diagnostic data crosses the existing Core string-error boundary.
// Only this versioned, sanitized envelope may become a public failure message.
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct HostedModelFailure {
    schema: String,
    pub reason_type: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub(super) provider_message: Option<String>,
    #[serde(deserialize_with = "required_optional_http_status")]
    http_status: Option<u16>,
    provider_attempts: u32,
    retry_exhausted: bool,
}

fn required_optional_http_status<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Option<u16>, D::Error> {
    Option::<u16>::deserialize(deserializer)
}

impl HostedModelFailure {
    fn encoded(&self) -> String {
        format!(
            "hosted_model_error: {}",
            serde_json::to_string(self).expect("failure contains only scalar fields")
        )
    }

    pub fn public_message(&self) -> String {
        if let Some(message) = &self.provider_message {
            return match self.http_status {
                Some(status) => format!("HTTP {status} · {message}"),
                None => format!("Provider · {message}"),
            };
        }
        if self.reason_type == "incomplete_output_token_limit" {
            return "The model reached its output limit.".into();
        }
        let mut message = if self.retry_exhausted {
            format!(
                "exceeded retry limit after {} attempts",
                self.provider_attempts
            )
        } else if self.http_status.is_some() {
            "model request failed".to_string()
        } else {
            return self.reason_type.clone();
        };
        if let Some(status) = self.http_status {
            let title = reqwest::StatusCode::from_u16(status)
                .ok()
                .and_then(|status| status.canonical_reason())
                .unwrap_or("HTTP Error");
            message.push_str(&format!(
                ", {}status: {status} {title}",
                if self.retry_exhausted { "last " } else { "" }
            ));
        }
        message.push_str(&format!(" · {}", self.reason_type));
        message
    }
}

pub(super) fn hosted_model_failure(error: &str) -> Option<HostedModelFailure> {
    let json = error.strip_prefix("hosted_model_error: ").or_else(|| {
        error
            .strip_prefix("model_client_error(")?
            .split_once("): hosted_model_error: ")
            .map(|(_, json)| json)
    })?;
    let mut failure: HostedModelFailure = serde_json::from_str(json).ok()?;
    failure.provider_message = failure
        .provider_message
        .filter(|text| safe_provider_message(text));
    (failure.schema == "hosted.model.failure.v1"
        && canonical_failure_reason(&failure.reason_type)
        && (failure.provider_attempts > 0
            || (is_dispatch_denial(&failure.reason_type)
                && failure.http_status.is_none()
                && !failure.retry_exhausted))
        && failure
            .http_status
            .is_none_or(|status| (400..=599).contains(&status)))
    .then_some(failure)
}

// Only structured, bounded display text may enter retained session history.
fn safe_provider_message(message: &str) -> bool {
    if message.trim().is_empty()
        || message.chars().count() > 1024
        || message.chars().any(|c| {
            (c.is_control() && c != '\n' && c != '\t')
                || matches!(c, '\u{202a}'..='\u{202e}' | '\u{2066}'..='\u{2069}')
        })
    {
        return false;
    }
    let lower = message.to_ascii_lowercase();
    let compact: String = lower
        .chars()
        .filter(|c| !c.is_whitespace() && !matches!(c, '"' | '\'' | '_' | '-'))
        .collect();
    !["bearer ", "-----begin ", "ghp_", "github_pat_"]
        .iter()
        .any(|marker| lower.contains(marker))
        && ![
            "authorization",
            "cookie",
            "password",
            "apikey",
            "accesstoken",
            "secret",
            "prompt",
            "messages",
        ]
        .iter()
        .any(|key| compact.contains(&format!("{key}:")) || compact.contains(&format!("{key}=")))
        && !lower.split_whitespace().any(|word| {
            let value = word.trim_start_matches(|c: char| !c.is_alphanumeric());
            (word.contains("://") && word.contains(['?', '@']))
                || (value.starts_with("sk-") && value.len() >= 9)
                || (value.starts_with("eyj") && value.matches('.').count() >= 2)
        })
}

pub(super) fn set_native_failure(
    error: &mut ModelClientError,
    reason: &str,
    status: Option<u16>,
    provider_message: Option<String>,
) {
    error.message = HostedModelFailure {
        schema: "hosted.model.failure.v1".into(),
        reason_type: reason.to_owned(),
        provider_message: provider_message.filter(|text| safe_provider_message(text)),
        http_status: status,
        provider_attempts: 1,
        retry_exhausted: false,
    }
    .encoded();
    error.provider_code = Some(reason.to_owned());
}

fn finish_hosted_failure(error: &mut ModelClientError, reached_limit: bool) {
    let failure = hosted_model_failure(&error.message).or_else(|| {
        // An interrupted stream already has a dedicated Run interruption.
        // A header timeout needs a public timeout even when dispatch is unknown.
        let unknown_timeout = error.kind == ModelClientErrorKind::Timeout
            && error.provider_code.as_deref() == Some("model_proxy_outcome_unknown");
        if error.provider_code.is_some() && !unknown_timeout {
            return None;
        }
        let reason = match error.kind {
            ModelClientErrorKind::Timeout => "provider_timeout",
            ModelClientErrorKind::Network => "provider_unreachable",
            ModelClientErrorKind::ProviderResponseInterrupted => "provider_stream_interrupted",
            _ => return None,
        };
        Some(HostedModelFailure {
            schema: "hosted.model.failure.v1".to_string(),
            reason_type: reason.to_string(),
            provider_message: None,
            http_status: None,
            provider_attempts: error.provider_attempts,
            retry_exhausted: false,
        })
    });
    if let Some(mut failure) = failure {
        failure.provider_attempts = error.provider_attempts;
        failure.retry_exhausted = reached_limit && error.can_retry_generation();
        error
            .provider_code
            .get_or_insert_with(|| failure.reason_type.clone());
        error.message = failure.encoded();
    }
}

fn hosted_model_error(failure: ModelStreamFailure) -> Result<ModelClientError, ModelClientError> {
    if failure.schema != "api.model.stream.v1"
        || failure.event_type != "error"
        || !canonical_failure_reason(&failure.reason_type)
        || failure
            .http_status
            .is_some_and(|status| !(400..=599).contains(&status))
        || failure.length_stop && failure.reason_type != "incomplete_output_token_limit"
        || (failure.reason_type == "incomplete_output_token_limit")
            != failure.truncated_tool_calls.is_some()
        || failure.truncated_tool_calls.as_ref().is_some_and(|calls| {
            calls.iter().any(|call| {
                call.call_id
                    .as_ref()
                    .is_some_and(|id| id.is_empty() || id.trim() != id)
                    || call.tool_name.as_ref().is_some_and(|name| {
                        name.is_empty()
                            || name.len() > 128
                            || name.starts_with('_')
                            || name.ends_with('_')
                            || name.contains("__")
                            || !name.bytes().all(|byte| {
                                byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_'
                            })
                    })
                    || call
                        .args_sha256
                        .strip_prefix("sha256:")
                        .is_none_or(|digest| {
                            digest.len() != 64
                                || !digest.bytes().all(|byte| {
                                    byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte)
                                })
                        })
            })
        })
    {
        return Err(ModelClientError::new(
            ModelClientErrorKind::Provider,
            "invalid api model failure",
            false,
        ));
    }
    if is_dispatch_denial(&failure.reason_type) {
        return Ok(dispatch_denied(&failure.reason_type, 0));
    }
    let kind = match failure.reason_type.as_str() {
        "context_length_exceeded" => ModelClientErrorKind::ContextOverflow,
        "incomplete_output_token_limit" if failure.length_stop => ModelClientErrorKind::LengthStop,
        "incomplete_output_token_limit" => ModelClientErrorKind::OutputTokenLimit,
        "incomplete_response" => ModelClientErrorKind::IncompleteResponse,
        "empty_final_response" => ModelClientErrorKind::EmptyFinalResponse,
        "provider_response_invalid" => ModelClientErrorKind::InvalidResponse,
        "provider_stream_interrupted" => ModelClientErrorKind::ProviderResponseInterrupted,
        "provider_timeout" => ModelClientErrorKind::Timeout,
        "provider_request_rejected" if failure.http_status == Some(408) => {
            ModelClientErrorKind::Timeout
        }
        "provider_unreachable" => ModelClientErrorKind::Network,
        "provider_rate_limited" => ModelClientErrorKind::ProviderBusyOrRateLimited,
        "insufficient_system_resource" | "provider_server_error" => {
            ModelClientErrorKind::ProviderUnavailable
        }
        "provider_unavailable" if failure.http_status.is_some_and(|status| status >= 500) => {
            ModelClientErrorKind::ProviderUnavailable
        }
        "provider_unavailable" => ModelClientErrorKind::ModelUnavailable,
        "provider_authentication_failed"
        | "provider_secret_unavailable"
        | "provider_secret_decryption_failed" => ModelClientErrorKind::AuthFailed,
        reason
            if reason.starts_with("prepared_prompt_")
                || reason == "provider_request_rejected"
                || reason == "model_thinking_mode_unsupported" =>
        {
            ModelClientErrorKind::InvalidRequest
        }
        "model_run_cancelled" => ModelClientErrorKind::Cancelled,
        _ => ModelClientErrorKind::Provider,
    };
    let rejected = failure.http_status == Some(429)
        && matches!(
            failure.reason_type.as_str(),
            "provider_rate_limited" | "provider_request_rejected"
        );
    let retryable = rejected && kind == ModelClientErrorKind::ProviderBusyOrRateLimited;
    let reason_type = if failure.reason_type == "provider_server_error" {
        "provider_unavailable".to_string()
    } else {
        failure.reason_type
    };
    let mut error = ModelClientError::new(
        kind,
        HostedModelFailure {
            schema: "hosted.model.failure.v1".to_string(),
            reason_type: reason_type.clone(),
            provider_message: failure
                .provider_message
                .filter(|text| safe_provider_message(text)),
            http_status: failure.http_status,
            provider_attempts: 1,
            retry_exhausted: false,
        }
        .encoded(),
        retryable,
    );
    if rejected {
        error.delivery = ModelDelivery::Rejected;
    }
    error.retry_after = failure.retry_after.as_deref().and_then(RetryAfter::parse);
    error.provider_code = Some(reason_type);
    error.usage = failure.usage.map(Box::new);
    error.retryable = error.can_retry_generation();
    error.truncated_tool_calls = failure
        .truncated_tool_calls
        .unwrap_or_default()
        .into_iter()
        .map(|call| TruncatedToolCall {
            call_id: call.call_id,
            tool_name: call.tool_name,
            args_bytes: call.args_bytes,
            args_sha256: call.args_sha256,
        })
        .collect();
    Ok(error)
}

fn model_response(payload: ModelRunResponse) -> Result<ModelClientResponse, ModelClientError> {
    let tool_calls = payload
        .tool_calls
        .into_iter()
        .map(|call| ToolCallEnvelope {
            id: call.id,
            name: call.name,
            args_json: call.args_json,
        })
        .collect::<Vec<_>>();
    let usage = payload.usage;
    validate_provider_tool_call_arguments("api.model.run.v1", &tool_calls).map_err(
        |mut error| {
            if usage.has_values() {
                error.usage = Some(Box::new(usage.clone()));
            }
            error
        },
    )?;
    if payload.text.trim().is_empty() && tool_calls.is_empty() {
        let mut error = ModelClientError::empty_final_response();
        if usage.has_values() {
            error.usage = Some(Box::new(usage));
        }
        return Err(error);
    }
    Ok(ModelClientResponse {
        request_timings: None,
        generate_result: GenerateResult {
            content: payload.text,
            tool_calls,
            continuation_reasoning_content: payload.continuation_reasoning_content,
            reasoning_content: payload.reasoning_content,
            usage,
        },
        provider_request_id: None,
        provider_latency_ms: None,
        provider_attempts: 1,
    })
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct ModelRunRequest<'a> {
    schema: &'static str,
    agent_run_id: &'a str,
    model_config_ref: &'a str,
    authorization_ref: &'a str,
    authorization_digest: &'a str,
    #[serde(skip_serializing_if = "Option::is_none")]
    thinking_mode: Option<&'a str>,
    max_output_tokens: u32,
    prepared_prompt: &'a PreparedPromptV1,
    #[serde(skip_serializing_if = "Option::is_none")]
    shared_material_context: Option<&'a SharedMaterialDispatch>,
    #[serde(skip_serializing_if = "Option::is_none")]
    request_id: Option<String>,
    #[serde(skip_serializing_if = "Option::is_none")]
    subagent_job_id: Option<&'a str>,
    #[serde(skip_serializing_if = "Option::is_none")]
    subagent_lease_owner: Option<&'a str>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ModelRunResponse {
    text: String,
    reasoning_content: Option<String>,
    continuation_reasoning_content: Option<String>,
    #[serde(default)]
    tool_calls: Vec<ModelRunToolCall>,
    #[serde(default, deserialize_with = "deserialize_model_run_usage")]
    usage: ProviderTokenUsageV1,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
struct ModelRunToolCall {
    id: String,
    name: String,
    args_json: String,
}

fn deserialize_model_run_usage<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<ProviderTokenUsageV1, D::Error> {
    #[derive(Deserialize)]
    #[serde(deny_unknown_fields)]
    struct ModelRunUsage {
        prompt_tokens: Option<u64>,
        completion_tokens: Option<u64>,
        total_tokens: Option<u64>,
        prompt_cache_hit_tokens: Option<u64>,
        prompt_cache_miss_tokens: Option<u64>,
    }
    let Some(usage) = Option::<ModelRunUsage>::deserialize(deserializer)? else {
        return Ok(ProviderTokenUsageV1::default());
    };
    Ok(ProviderTokenUsageV1 {
        input_tokens: usage.prompt_tokens,
        output_tokens: usage.completion_tokens,
        total_tokens: usage.total_tokens,
        prompt_cache_hit_tokens: usage.prompt_cache_hit_tokens,
        prompt_cache_miss_tokens: usage.prompt_cache_miss_tokens,
        ..Default::default()
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use centaeris_core::model::prepared_prompt::{ModelMessageRoleV1, ModelMessageV1};
    use centaeris_core::model::ModelSessionConfig;
    use centaeris_core::tool::ModelToolChoice;
    use tokio::io::{AsyncReadExt, AsyncWriteExt};

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn model_observations_follow_valid_events_nonempty_text_and_full_response() {
        use std::sync::{Arc, Mutex};
        use std::time::{Duration, Instant};
        let base = Instant::now();
        let elapsed = Arc::new(Mutex::new(Duration::ZERO));
        let clock = elapsed.clone();
        let (timings, records) = crate::observations::RunTimings::for_test(
            "agent_run.lifecycle:observed-run",
            "observed-run",
            Arc::new(move || base + *clock.lock().unwrap()),
        );
        timings.request_started("turn-1", "model_request:observed");
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let (next_text, text_ready) = tokio::sync::oneshot::channel();
        let (next_result, result_ready) = tokio::sync::oneshot::channel();
        let (finish_body, finish_ready) = tokio::sync::oneshot::channel();
        let server_clock = elapsed.clone();
        let server = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            read_http_request(&mut stream).await;
            stream.write_all(b"HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\nConnection: close\r\n\r\n").await.unwrap();
            async fn frame(stream: &mut tokio::net::TcpStream, value: serde_json::Value) {
                let body = format!("data: {value}\n\n");
                stream
                    .write_all(format!("{:X}\r\n{body}\r\n", body.len()).as_bytes())
                    .await
                    .unwrap();
            }
            *server_clock.lock().unwrap() = Duration::from_millis(25);
            frame(&mut stream, serde_json::json!({"schema":"api.model.stream.v1","type":"reasoning","text":"private reasoning"})).await;
            text_ready.await.unwrap();
            frame(
                &mut stream,
                serde_json::json!({"schema":"api.model.stream.v1","type":"delta","delta":""}),
            )
            .await;
            frame(&mut stream, serde_json::json!({"schema":"api.model.stream.v1","type":"delta","delta":"private response"})).await;
            result_ready.await.unwrap();
            frame(&mut stream, serde_json::json!({"schema":"api.model.stream.v1","type":"result","text":"private response","reasoningContent":null,"toolCalls":[],"usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":12}})).await;
            finish_ready.await.unwrap();
            stream.write_all(b"0\r\n\r\n").await.unwrap();
            stream.shutdown().await.unwrap();
        });
        let (event_tx, mut event_rx) = tokio::sync::mpsc::unbounded_channel();
        let client = model_client(format!("http://{address}"), None, 1_024).with_timings(timings);
        let generation = tokio::spawn(async move {
            client.generate_stream(&model_request(), &mut |event| {
                if matches!(&event, ModelClientStreamEvent::Reasoning { .. }) {
                    event_tx.send("reasoning").unwrap();
                }
                if matches!(&event, ModelClientStreamEvent::Token { content } if !content.is_empty()) {
                    event_tx.send("text").unwrap();
                }
                if let ModelClientStreamEvent::Usage { usage } = event {
                    assert_eq!(usage.input_tokens, Some(8));
                    assert_eq!(usage.output_tokens, Some(2));
                    assert_eq!(usage.total_tokens, Some(12));
                    event_tx.send("usage").unwrap();
                }
            }).await
        });
        assert_eq!(event_rx.recv().await.unwrap(), "reasoning");
        assert_eq!(records.lock().unwrap().len(), 2);
        assert_eq!(records.lock().unwrap()[1]["phase"], "modelFirstEvent");
        *elapsed.lock().unwrap() = Duration::from_millis(60);
        next_text.send(()).unwrap();
        assert_eq!(event_rx.recv().await.unwrap(), "text");
        assert_eq!(records.lock().unwrap().len(), 3);
        assert_eq!(records.lock().unwrap()[2]["phase"], "modelFirstText");
        *elapsed.lock().unwrap() = Duration::from_millis(200);
        next_result.send(()).unwrap();
        assert_eq!(
            tokio::time::timeout(Duration::from_secs(5), event_rx.recv())
                .await
                .unwrap(),
            Some("usage")
        );
        assert!(!generation.is_finished());
        assert_eq!(records.lock().unwrap().len(), 3);
        *elapsed.lock().unwrap() = Duration::from_millis(260);
        finish_body.send(()).unwrap();
        let response = generation.await.unwrap().unwrap();
        server.await.unwrap();
        assert_eq!(response.generate_result.content, "private response");
        assert_eq!(response.generate_result.usage.output_tokens, Some(2));
        let records = records.lock().unwrap();
        assert_eq!(records.len(), 4);
        assert_eq!(records[0]["phase"], "modelResponseHeaders");
        assert_eq!(records[1]["elapsedMs"], 25.0);
        assert_eq!(records[2]["elapsedMs"], 60.0);
        assert_eq!(records[3]["elapsedMs"], 260.0);
        assert_eq!(records[3]["phase"], "modelHttp");
        assert_eq!(records[3]["outcome"], "ok");
        for record in records.iter() {
            assert_eq!(record["requestId"], "model_request:observed");
            assert_eq!(record["jobId"], "agent_run.lifecycle:observed-run");
            assert!(!record.to_string().contains("private"));
        }
    }

    #[tokio::test]
    async fn api_output_limit_reaches_core_recovery_without_transport_retry_or_ready_tool() {
        for streaming in [false, true] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let server = tokio::spawn(async move {
                let (mut stream, _) = listener.accept().await.unwrap();
                read_http_request(&mut stream).await;
                let mut failure = serde_json::json!({
                    "reasonType": "incomplete_output_token_limit", "httpStatus": null,
                    "usage": {"inputTokens": 30, "outputTokens": 512, "totalTokens": 542,
                        "promptCacheHitTokens": null, "promptCacheMissTokens": null},
                    "truncatedToolCalls": [{"callId":"original-call", "toolName":"bash",
                        "argsBytes": 23, "argsSha256": format!("sha256:{}", "a".repeat(64))}],
                });
                let (status, content_type, body) = if streaming {
                    failure["schema"] = "api.model.stream.v1".into();
                    failure["type"] = "error".into();
                    ("200 OK", "text/event-stream", format!(
                        "data: {{\"schema\":\"api.model.stream.v1\",\"type\":\"delta\",\"delta\":\"\\n部分  \\n\"}}\n\ndata: {failure}\n\n"
                    ))
                } else {
                    failure["error"] = "model_run_failed".into();
                    failure["partialContent"] = "\n部分  \n".into();
                    ("502 Bad Gateway", "application/json", failure.to_string())
                };
                stream.write_all(format!("HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
                assert!(tokio::time::timeout(std::time::Duration::from_millis(100), listener.accept()).await.is_err(),
                    "output truncation must continue through Core, never retry the original request");
            });
            let client = model_client(format!("http://{address}"), None, 1_024);
            let mut request = model_request();
            request.session_config.max_retries = 2;
            request.session_config.retry_backoff_ms = 0;
            let mut events = vec![];
            let error = if streaming {
                client
                    .generate_stream(&request, &mut |event| events.push(event))
                    .await
                    .unwrap_err()
            } else {
                client.generate(&request).await.unwrap_err()
            };
            assert_eq!(error.provider_attempts, 1);
            assert_eq!(
                error.provider_code.as_deref(),
                Some("incomplete_output_token_limit")
            );
            assert!(!error.retryable);
            assert_eq!(
                error.truncated_tool_calls[0].call_id.as_deref(),
                Some("original-call")
            );
            assert!(events
                .iter()
                .all(|event| !matches!(event, ModelClientStreamEvent::ToolCallReady { .. })));
            let core_error = centaeris_core::runtime::GenerateDriverError::from_model_client(error);
            assert!(core_error.is_output_token_limit());
            assert_eq!(core_error.partial_content, "\n部分  \n");
            assert_eq!(core_error.usage.unwrap().output_tokens, Some(512));
            server.await.unwrap();
        }
    }

    #[tokio::test]
    async fn streamed_result_mismatch_preserves_the_reported_usage() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            read_http_request(&mut stream).await;
            let result = serde_json::json!({"schema":"api.model.stream.v1","type":"result","text":"missing delta","toolCalls":[],"usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":12}});
            let body = format!("data: {result}\n\n");
            stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
        });
        let client = model_client(format!("http://{address}"), None, 1_024);
        let error = client
            .generate_stream(&model_request(), &mut |_| {})
            .await
            .unwrap_err();
        assert_eq!(error.kind, ModelClientErrorKind::InvalidResponse);
        assert_eq!(error.provider_attempts, 1);
        let usage = error.usage.unwrap();
        assert_eq!(
            (usage.input_tokens, usage.output_tokens, usage.total_tokens),
            (Some(8), Some(2), Some(12))
        );
        server.await.unwrap();
    }

    #[tokio::test]
    async fn api_terminal_empty_and_malformed_responses_preserve_usage_without_resampling() {
        for streaming in [false, true] {
            for (reason, kind, total) in [
                (
                    "empty_final_response",
                    ModelClientErrorKind::EmptyFinalResponse,
                    22,
                ),
                (
                    "provider_response_invalid",
                    ModelClientErrorKind::InvalidResponse,
                    12,
                ),
                (
                    "context_length_exceeded",
                    ModelClientErrorKind::ContextOverflow,
                    22,
                ),
            ] {
                let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
                let address = listener.local_addr().unwrap();
                let server = tokio::spawn(async move {
                    let (mut stream, _) = listener.accept().await.unwrap();
                    read_http_request(&mut stream).await;
                    let mut failure = serde_json::json!({
                        "reasonType": reason, "httpStatus":null,
                        "usage":{"inputTokens":15,"outputTokens":7,"totalTokens":total,
                            "promptCacheHitTokens":null,"promptCacheMissTokens":null}
                    });
                    let (status, content_type, body) = if streaming {
                        failure["schema"] = "api.model.stream.v1".into();
                        failure["type"] = "error".into();
                        (
                            "200 OK",
                            "text/event-stream",
                            format!("data: {failure}\n\n"),
                        )
                    } else {
                        failure["error"] = "model_run_failed".into();
                        ("502 Bad Gateway", "application/json", failure.to_string())
                    };
                    stream.write_all(format!("HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
                    assert!(tokio::time::timeout(
                        std::time::Duration::from_millis(100),
                        listener.accept()
                    )
                    .await
                    .is_err());
                });
                let client = model_client(format!("http://{address}"), None, 1_024);
                let mut request = model_request();
                request.session_config.max_retries = 1;
                request.session_config.retry_backoff_ms = 0;
                let error = if streaming {
                    client
                        .generate_stream(&request, &mut |_| {})
                        .await
                        .unwrap_err()
                } else {
                    client.generate(&request).await.unwrap_err()
                };
                assert_eq!(error.kind, kind);
                assert_eq!(error.provider_code.as_deref(), Some(reason));
                assert_eq!(error.provider_attempts, 1);
                assert!(!error.retryable);
                let usage = error.usage.unwrap();
                assert_eq!(usage.input_tokens, Some(15));
                assert_eq!(usage.output_tokens, Some(7));
                assert_eq!(usage.total_tokens, Some(total));
                server.await.unwrap();
            }
        }
    }

    #[tokio::test]
    async fn api_output_limit_stops_the_real_core_loop_without_executing_rejected_call() {
        use centaeris_core::execution::*;
        use centaeris_core::runtime::ToolConcurrencyCoordinator;
        use centaeris_core::runtime::{
            AgentRunInitialInput, AgentRunRequest, AgentRuntime, AgentRuntimeConfig, ToolSafePoint,
            TurnUpdate,
        };
        use centaeris_core::tool::layer::ToolLayer;
        use centaeris_runtime_sqlite::SqliteRuntimeStore;
        struct RecoveryHost;
        impl ExecutionHostRunner for RecoveryHost {
            fn status(&self, _: &ExecutionPolicy) -> Result<ExecutionHostStatus, ExecutionError> {
                Ok(ExecutionHostStatus::transient_ready(false))
            }
            fn run_file_system_operation(
                &self,
                _: ExecutionFileSystemRequest,
            ) -> Result<ExecutionFileSystemOutput, ExecutionFileSystemError> {
                Err(ExecutionFileSystemError::new(
                    ExecutionFileSystemErrorKind::NotFound,
                    "no instruction file in recovery fixture",
                ))
            }
            fn run_host_command(
                &self,
                _: Option<&str>,
                _: ExecutionCommandRequest,
                _: Option<&ExecutionCancellationProbe>,
            ) -> Result<ExecutionHostCommandOutput, ExecutionError> {
                panic!("a truncated tool call must never execute")
            }
        }
        for incomplete_identity in [false, true] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let server = tokio::spawn(async move {
                let (mut stream, _) = listener.accept().await.unwrap();
                let request = read_http_request(&mut stream).await;
                let failure = serde_json::json!({
                    "schema":"api.model.stream.v1", "type":"error",
                    "reasonType":"incomplete_output_token_limit", "httpStatus":null,
                    "usage":{"inputTokens":120, "outputTokens":1024, "totalTokens":1144,
                        "promptCacheHitTokens":null, "promptCacheMissTokens":null},
                    "truncatedToolCalls":[{"callId":if incomplete_identity {None} else {Some("original-call")},
                        "toolName":"bash", "argsBytes":23, "argsSha256":format!("sha256:{}", "a".repeat(64))}]
                });
                let delta = serde_json::json!({
                    "schema":"api.model.stream.v1", "type":"delta", "delta":"partial answer"
                });
                let body = format!("data: {delta}\n\ndata: {failure}\n\n");
                stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",body.len()).as_bytes()).await.unwrap();
                request
            });
            let root = tempfile::tempdir().unwrap();
            let store = SqliteRuntimeStore::new(root.path().join("runtime.sqlite")).unwrap();
            let jobs = std::sync::Arc::new(store.job_store(129).unwrap());
            let binding = std::sync::Arc::new(
                ExecutionHostBinding::new(
                    ExecutionHostMode::Remote,
                    std::sync::Arc::new(RecoveryHost),
                    root.path().to_path_buf(),
                    ExecutionPolicy::workspace_write_no_network(root.path()),
                )
                .unwrap(),
            );
            let tools = ToolLayer::try_new_with_skill_catalog_config_and_execution_host_binding(
                centaeris_core::extension::skills::SkillCatalogLoadConfig::default(),
                binding,
            )
            .unwrap();
            let engine = AgentRuntime::new(
                jobs,
                store,
                tools,
                AgentRuntimeConfig {
                    enable_prompt_compaction: false,
                    model_max_output_tokens: 1_024,
                    ..Default::default()
                },
                ToolConcurrencyCoordinator::new(1),
            );
            let client = model_client(format!("http://{address}"), None, 1_024);
            let mut events = vec![];
            let mut usage = vec![];
            let result = engine
                .process_turn_loop_online_with_model_client_stream_cancellable_and_tool_safe_point_async(
                    AgentRunRequest {
                        session_id: "hosted-output-recovery".into(),
                        initial_turn_id: "original-turn".into(),
                        initial_input: AgentRunInitialInput::UserMessage("finish the task".into()),
                        agent_run_identity: None,
                        runtime_scope: centaeris_core::model::prompt::PromptCompactionScopeV1::main(
                        ),
                        resume_from_turn_id: None,
                        auto_continue_after_resume_wait: None,
                    },
                    &client,
                    &centaeris_core::model::EmptyModelSessionConfigStore::new(),
                    &mut |event| events.push(event),
                    &|| Ok(None),
                    &mut |point| {
                        if let ToolSafePoint::ProviderUsage { usage: item, .. } = point {
                            usage.push(item);
                        }
                        Ok(())
                    },
                )
                .await
                .expect_err("output limit is terminal");
            assert!(result.contains("providerCode=incomplete_output_token_limit"));
            assert!(events.iter().any(|event| matches!(event,
                TurnUpdate::Token { content, .. } if content == "partial answer")));
            assert!(!events.iter().any(|event| matches!(
                event,
                TurnUpdate::ToolCallReady { .. } | TurnUpdate::ReplaceContent { .. }
            )));
            assert_eq!(
                events
                    .iter()
                    .filter(|event| matches!(event, TurnUpdate::ModelRequestStart { .. }))
                    .count(),
                1
            );
            assert_eq!(usage.len(), 1);
            assert_eq!(usage[0].output_tokens, Some(1024));
            let request = server.await.unwrap();
            assert_eq!(request["turnId"], serde_json::Value::Null,
                "the hosted API only receives the canonical prepared prompt and existing Run binding");
        }
    }

    #[test]
    fn api_output_limit_rejects_malformed_recovery_metadata_and_wrong_failure_kind() {
        let valid = serde_json::json!({"schema":"api.model.stream.v1", "type":"error",
            "reasonType":"incomplete_output_token_limit", "httpStatus":null,
            "truncatedToolCalls":[{"callId":"call", "toolName":"bash", "argsBytes":5,
                "argsSha256":format!("sha256:{}", "a".repeat(64))}]});
        for change in [
            "digest",
            "name",
            "wrongReason",
            "missingMetadata",
            "secretBody",
            "nullMetadata",
            "missingStatus",
            "missingCallId",
            "missingToolName",
        ] {
            let mut value = valid.clone();
            match change {
                "digest" => value["truncatedToolCalls"][0]["argsSha256"] = "not-a-digest".into(),
                "name" => value["truncatedToolCalls"][0]["toolName"] = "badTool".into(),
                "wrongReason" => value["reasonType"] = "empty_final_response".into(),
                "missingMetadata" => {
                    value.as_object_mut().unwrap().remove("truncatedToolCalls");
                }
                "secretBody" => {
                    value["truncatedToolCalls"][0]["argsJson"] = "private arguments".into()
                }
                "nullMetadata" => value["truncatedToolCalls"] = serde_json::Value::Null,
                "missingStatus" => {
                    value.as_object_mut().unwrap().remove("httpStatus");
                }
                "missingCallId" => {
                    value["truncatedToolCalls"][0]
                        .as_object_mut()
                        .unwrap()
                        .remove("callId");
                }
                "missingToolName" => {
                    value["truncatedToolCalls"][0]
                        .as_object_mut()
                        .unwrap()
                        .remove("toolName");
                }
                _ => unreachable!(),
            }
            assert!(
                match serde_json::from_value::<ModelStreamFailure>(value) {
                    Ok(failure) => hosted_model_error(failure).is_err(),
                    Err(_) => true,
                },
                "{change}"
            );
        }
    }

    async fn read_http_request(stream: &mut tokio::net::TcpStream) -> serde_json::Value {
        let mut request = Vec::new();
        let mut buffer = [0_u8; 4_096];
        loop {
            let read = stream.read(&mut buffer).await.expect("read request");
            if read == 0 {
                return serde_json::Value::Null;
            }
            request.extend_from_slice(&buffer[..read]);
            let Some(header_end) = request.windows(4).position(|window| window == b"\r\n\r\n")
            else {
                continue;
            };
            let headers = String::from_utf8_lossy(&request[..header_end]);
            let content_length = headers
                .lines()
                .find_map(|line| {
                    line.to_ascii_lowercase()
                        .strip_prefix("content-length:")
                        .map(str::trim)
                        .map(str::to_string)
                })
                .and_then(|value| value.parse::<usize>().ok())
                .unwrap_or_default();
            if request.len() >= header_end + 4 + content_length {
                return serde_json::from_slice(
                    &request[header_end + 4..header_end + 4 + content_length],
                )
                .unwrap();
            }
        }
    }

    #[test]
    fn sse_decoder_tolerates_chunk_boundaries_cutting_multibyte_utf8() {
        let mut decoder = SseFrameDecoder::new();
        // "中" = E4 B8 AD；构造 chunk 边界恰好切开它：
        // chunk1 以 E4 B8 结尾（残缺），chunk2 以 AD 开头补全。
        let frame =
            "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"delta\",\"delta\":\"中\"}\n\n";
        let bytes = frame.as_bytes();
        let cut = bytes
            .iter()
            .position(|byte| *byte == 0xAD)
            .expect("cut point");
        let chunk1 = &bytes[..cut];
        let chunk2 = &bytes[cut..];
        assert!(
            std::str::from_utf8(chunk1).is_err(),
            "chunk1 must cut the multibyte character"
        );
        assert_eq!(
            decoder.push(chunk1).expect("partial chunk"),
            Vec::<String>::new(),
            "incomplete UTF-8 must wait for the next chunk"
        );
        let frames = decoder.push(chunk2).expect("completing chunk");
        assert_eq!(frames.len(), 1);
        let event: serde_json::Value =
            serde_json::from_str(frames[0].as_str()).expect("decoded frame");
        assert_eq!(event["delta"], "中");
        decoder.finish().expect("clean finish");
    }

    #[test]
    fn sse_decoder_rejects_invalid_utf8_and_incomplete_tail() {
        let mut decoder = SseFrameDecoder::new();
        let error = decoder
            .push(&[0x41, 0xFF, 0x42])
            .expect_err("invalid byte must fail");
        assert!(error.contains("not UTF-8"));

        let mut decoder = SseFrameDecoder::new();
        assert_eq!(
            decoder
                .push(b"data: {\"type\":\"delta\"}")
                .expect("no frame yet"),
            Vec::<String>::new(),
            "frame without \\n\\n terminator waits"
        );
        let error = decoder.finish().expect_err("unterminated tail must fail");
        assert!(error.contains("incomplete frame"));
    }

    #[test]
    fn sse_decoder_splits_multiple_frames_in_one_chunk_and_drops_empty() {
        let mut decoder = SseFrameDecoder::new();
        let chunk = b"data: {\"a\":1}\n\ndata: {\"b\":2}\n\n";
        let frames = decoder.push(chunk).expect("frames");
        assert_eq!(
            frames,
            vec![r#"{"a":1}"#.to_string(), r#"{"b":2}"#.to_string()]
        );
        decoder.finish().expect("clean finish");
    }

    fn model_request() -> ModelClientRequest {
        ModelClientRequest {
            session_id: "chat-1".to_string(),
            turn_id: "turn-1".to_string(),
            loop_index: 0,
            provider_prompt_cache_key: None,
            provider_prompt_cache_retention: None,
            system_prompt_manifest_json: None,
            compression_stats_json: None,
            context_token_estimate: 16,
            prepared_prompt: PreparedPromptV1::new(
                Some("system".to_string()),
                vec![ModelMessageV1 {
                    message_id: "user-1".to_string(),
                    role: ModelMessageRoleV1::User,
                    content: "hello".to_string(),
                    tool_calls: vec![],
                    tool_call_id: None,
                    reasoning_content: None,
                }],
                vec![],
                ModelToolChoice::None,
                1_024,
            )
            .expect("prepared prompt"),
            session_config: ModelSessionConfig::default(),
        }
    }

    fn model_client(
        api_internal_url: String,
        thinking_mode: Option<String>,
        model_max_output_tokens: u32,
    ) -> ApiModelClient {
        ApiModelClient::with_http_builder(
            ApiModelClientConfig {
                api_internal_url,
                internal_api_token: "token".to_string(),
                agent_run_id: "agent-run-1".to_string(),
                model_config_ref: "model-1".to_string(),
                authorization_ref: "authorization-1".to_string(),
                authorization_digest: "sha256:authorization".to_string(),
                thinking_mode,
                model_max_output_tokens,
            },
            reqwest::Client::builder().no_proxy(),
        )
    }

    #[tokio::test(start_paused = true)]
    async fn hosted_retry_after_is_carried_as_one_deadline() {
        let failure: ModelStreamFailure = serde_json::from_value(serde_json::json!({
            "schema": "api.model.stream.v1", "type": "error", "reasonType": "provider_rate_limited",
            "httpStatus": 429, "retryAfter": "5"
        }))
        .unwrap();
        let error = hosted_model_error(failure).unwrap();
        assert!(error.retryable);
        let advice = error.retry_after.expect("upstream advice retained");
        tokio::time::advance(std::time::Duration::from_secs(3)).await;
        let started = tokio::time::Instant::now();
        tokio::time::sleep_until(retry_deadline(1, 600, Some(advice)).unwrap()).await;
        assert_eq!(started.elapsed(), std::time::Duration::from_secs(2));
    }

    #[tokio::test]
    async fn an_expired_deadline_prevents_sending_a_prepared_post() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let client = model_client(
            format!("http://{}", listener.local_addr().unwrap()),
            None,
            1024,
        );
        let request = model_request();
        let expired = Instant::now();
        for streaming in [false, true] {
            let error = if streaming {
                client
                    .call_api_stream(&request, &mut |_| {}, 1, None, None, expired)
                    .await
            } else {
                client.call_api(&request, 1, None, None, expired).await
            }
            .unwrap_err();
            assert_eq!(error.kind, ModelClientErrorKind::Timeout);
            assert_eq!(error.delivery, ModelDelivery::NotSent);
            assert!(!error.can_retry_generation());
        }
        assert!(
            tokio::time::timeout(std::time::Duration::from_millis(50), listener.accept())
                .await
                .is_err()
        );
    }

    #[tokio::test]
    async fn hosted_header_timeout_closes_the_only_pending_request() {
        for streaming in [false, true] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let server = tokio::spawn(async move {
                let (mut socket, _) = listener.accept().await.unwrap();
                assert!(!read_http_request(&mut socket).await.is_null());
                assert_eq!(socket.read(&mut [0; 1]).await.unwrap(), 0);
                assert!(tokio::time::timeout(
                    std::time::Duration::from_millis(100),
                    listener.accept()
                )
                .await
                .is_err());
            });
            let client = model_client(format!("http://{address}"), None, 1024);
            let mut request = model_request();
            request.session_config.timeout_ms = 250;
            request.session_config.max_retries = 1;
            request.session_config.retry_backoff_ms = 0;
            let error = if streaming {
                client.generate_stream(&request, &mut |_| {}).await
            } else {
                client.generate(&request).await
            }
            .unwrap_err();
            assert_eq!(error.kind, ModelClientErrorKind::Timeout);
            assert_eq!(error.delivery, ModelDelivery::Unknown);
            assert_eq!(error.provider_attempts, 1);
            let failure = hosted_model_failure(&error.message).unwrap();
            assert_eq!(failure.reason_type, "provider_timeout");
            assert!(!failure.retry_exhausted);
            assert!(!error.retryable);
            assert_eq!(
                error.provider_code.as_deref(),
                Some("model_proxy_outcome_unknown")
            );
            tokio::time::timeout(std::time::Duration::from_secs(2), server)
                .await
                .unwrap()
                .unwrap();
        }
    }

    #[tokio::test]
    async fn terminal_result_survives_an_idle_transport_tail() {
        use tokio::io::AsyncWriteExt;
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let (finish, finished) = tokio::sync::oneshot::channel();
        let server = tokio::spawn(async move {
            let (mut connection, _) = listener.accept().await.unwrap();
            read_http_request(&mut connection).await;
            let body = "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"delta\",\"delta\":\"ok\"}\n\ndata: {\"schema\":\"api.model.stream.v1\",\"type\":\"result\",\"text\":\"ok\",\"toolCalls\":[],\"usage\":null}\n\n";
            connection.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n{:X}\r\n{body}\r\n", body.len()).as_bytes()).await.unwrap();
            finished.await.unwrap();
        });
        let mut client = model_client(format!("http://{address}"), None, 1024);
        client.stream_idle_timeout = std::time::Duration::from_millis(50);
        let response = tokio::time::timeout(
            std::time::Duration::from_secs(2),
            client.generate_stream(&model_request(), &mut |_| {}),
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(response.generate_result.content, "ok");
        assert_eq!(response.provider_attempts, 1);
        finish.send(()).unwrap();
        server.await.unwrap();
    }

    #[test]
    fn model_run_wire_body_contains_only_the_prepared_prompt_contract() {
        let client = model_client("http://localhost".to_string(), None, 1_024);
        let request = model_request();
        let value = serde_json::to_value(
            client
                .model_run_request(&request, None, None)
                .expect("model run request"),
        )
        .expect("serialize model run request");
        let object = value.as_object().expect("wire object");

        assert_eq!(object.len(), 7);
        assert_eq!(value["schema"], "api.model.run.v1");
        assert!(object.get("thinkingMode").is_none());
        assert_eq!(value["preparedPrompt"]["schema"], "prepared_prompt.v1");
        assert!(object.get("userMessage").is_none());
        assert!(object.get("contextMessages").is_none());
        assert!(object.get("systemPrompt").is_none());
        assert!(object.get("toolDefinitions").is_none());
        assert!(object.get("toolChoice").is_none());
    }

    #[test]
    fn model_run_wire_body_binds_only_the_child_job_and_current_lease() {
        let client = model_client("http://localhost".to_string(), None, 1_024)
            .with_shared_material_context(None, "parent-session", "parent-lease")
            .for_subagent(SubagentDispatch::new(
                "child-job",
                "chat-1",
                "child-execution-lease",
            ));
        let mut request = model_request();
        assert!(client
            .shared_material_dispatch(&request, None)
            .unwrap()
            .is_none());
        let wire =
            serde_json::to_value(client.model_run_request(&request, None, None).unwrap()).unwrap();
        assert_eq!(wire["subagentJobId"], "child-job");
        assert_eq!(wire["subagentLeaseOwner"], "child-execution-lease");
        assert!(wire.get("requestId").is_none());
        assert!(wire.get("sharedMaterialContext").is_none());
        request.session_id = "other-child".to_string();
        assert!(client.shared_material_dispatch(&request, None).is_err());
    }

    #[test]
    fn model_run_wire_body_accepts_output_limit_below_model_capability() {
        let client = model_client(
            "http://localhost".to_string(),
            Some("high".to_string()),
            2_048,
        );
        let model_request = model_request();
        let request = client
            .model_run_request(&model_request, None, None)
            .expect("request-local output limit below model capability is valid");
        assert_eq!(request.max_output_tokens, 1_024);
        assert_eq!(request.thinking_mode, Some("high"));
    }

    #[test]
    fn model_run_wire_body_rejects_output_limit_above_model_capability() {
        let client = model_client("http://localhost".to_string(), None, 512);
        let Err(error) = client.model_run_request(&model_request(), None, None) else {
            panic!("output limit above model capability must fail");
        };
        assert_eq!(error.kind, ModelClientErrorKind::InvalidRequest);
        assert!(error.message.contains("output limit exceeded"));
    }

    #[test]
    fn model_response_rejects_malformed_tool_arguments_before_commit() {
        let error = model_response(ModelRunResponse {
            text: String::new(),
            continuation_reasoning_content: None,
            reasoning_content: None,
            tool_calls: vec![ModelRunToolCall {
                id: "call-1".to_string(),
                name: "bash".to_string(),
                args_json: r#"{"command":"unterminated""#.to_string(),
            }],
            usage: ProviderTokenUsageV1::default(),
        })
        .expect_err("malformed tool arguments must fail loudly");

        assert_eq!(error.kind, ModelClientErrorKind::InvalidResponse);
        assert_eq!(
            error.provider_code.as_deref(),
            Some("malformed_tool_call_arguments")
        );
        assert!(!error.retryable);
    }

    #[test]
    fn model_response_preserves_only_reported_usage_on_success_and_empty_answer() {
        for output in [None, Some(0), Some(2)] {
            let mut usage = serde_json::json!({"prompt_tokens":8,"total_tokens":12});
            if let Some(output) = output {
                usage["completion_tokens"] = serde_json::json!(output);
            }
            let expected = ProviderTokenUsageV1 {
                input_tokens: Some(8),
                output_tokens: output,
                total_tokens: Some(12),
                ..Default::default()
            };
            let payload = |text: &str| {
                serde_json::from_value(serde_json::json!({"text":text,"usage":usage})).unwrap()
            };
            let answer = model_response(payload("answer")).unwrap();
            assert_eq!(answer.generate_result.usage, expected);
            let failure = model_response(payload("")).unwrap_err();
            assert_eq!(failure.kind, ModelClientErrorKind::EmptyFinalResponse);
            assert_eq!(failure.usage.as_deref(), Some(&expected));
        }
        for invalid in [
            serde_json::json!({"completion_tokens": -1}),
            serde_json::json!({"completionTokens": 2}),
        ] {
            assert!(serde_json::from_value::<ModelRunResponse>(
                serde_json::json!({"text":"answer","usage":invalid})
            )
            .is_err());
        }
    }

    #[test]
    fn model_response_preserves_reasoning_content() {
        let payload = serde_json::from_value::<ModelRunResponse>(serde_json::json!({
            "text": "final answer",
            "reasoningContent": "inspect request",
            "toolCalls": [],
            "usage": null
        }))
        .expect("model run response wire payload");
        let response = model_response(payload).expect("model response");

        assert_eq!(
            response.generate_result.reasoning_content.as_deref(),
            Some("inspect request")
        );
        assert!(response
            .generate_result
            .continuation_reasoning_content
            .is_none());
        let payload = serde_json::from_value::<ModelRunResponse>(serde_json::json!({
            "text": "answer", "reasoningContent": "display", "continuationReasoningContent": "provider continuation", "toolCalls": [], "usage": null
        })).unwrap();
        let result = model_response(payload).unwrap().generate_result;
        assert_eq!(result.reasoning_content.as_deref(), Some("display"));
        assert_eq!(
            result.continuation_reasoning_content.as_deref(),
            Some("provider continuation")
        );
    }

    #[test]
    fn model_response_rejects_reasoning_field_aliases_and_wrong_types() {
        for field in [
            "reasoning_content",
            "continuation_reasoning_content",
            "unknown",
        ] {
            let mut payload = serde_json::json!({"text":"done", "toolCalls":[], "usage":null});
            payload[field] = serde_json::json!("not canonical");
            assert!(
                serde_json::from_value::<ModelRunResponse>(payload).is_err(),
                "accepted {field}"
            );
        }
        for field in ["reasoningContent", "continuationReasoningContent"] {
            let mut payload = serde_json::json!({"text":"done", "toolCalls":[], "usage":null});
            payload[field] = serde_json::json!(42);
            assert!(
                serde_json::from_value::<ModelRunResponse>(payload).is_err(),
                "accepted wrong type for {field}"
            );
        }
    }

    #[tokio::test]
    async fn api_model_stream_configuration_failure_stops_after_one_attempt() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (mut connection, _) = listener.accept().await.unwrap();
            read_http_request(&mut connection).await;
            let body = "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"error\",\"reasonType\":\"provider_request_rejected\",\"httpStatus\":null}\n\n";
            connection.write_all(format!(
                "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{}",
                body.len(), body
            ).as_bytes()).await.unwrap();
            connection.shutdown().await.unwrap();
        });
        let client = model_client(format!("http://{address}"), None, 1_024);
        let mut request = model_request();
        request.session_config.max_retries = 5;
        request.session_config.retry_backoff_ms = 0;
        let mut events = Vec::new();
        let error = client
            .generate_stream(&request, &mut |event| events.push(event))
            .await
            .unwrap_err();
        tokio::time::timeout(std::time::Duration::from_secs(5), server)
            .await
            .unwrap()
            .unwrap();
        assert_eq!(error.kind, ModelClientErrorKind::InvalidRequest);
        assert_eq!(
            error.provider_code.as_deref(),
            Some("provider_request_rejected")
        );
        assert_eq!(error.provider_attempts, 1);
        assert!(!error.retryable);
        assert!(events.is_empty());
        let detail: serde_json::Value =
            serde_json::from_str(error.message.strip_prefix("hosted_model_error: ").unwrap())
                .expect("structured terminal model failure");
        assert_eq!(detail["providerAttempts"], 1);
        assert_eq!(detail["retryExhausted"], false);
    }

    #[test]
    fn hosted_model_errors_preserve_failure_facts_and_reject_malformed_frames() {
        for (reason, status, kind, retryable) in [
            (
                "model_quota_domain_disabled",
                None,
                ModelClientErrorKind::Provider,
                false,
            ),
            (
                "prepared_prompt_invalid",
                None,
                ModelClientErrorKind::InvalidRequest,
                false,
            ),
            (
                "provider_authentication_failed",
                Some(401),
                ModelClientErrorKind::AuthFailed,
                false,
            ),
            (
                "provider_request_rejected",
                Some(408),
                ModelClientErrorKind::Timeout,
                false,
            ),
            (
                "provider_server_error",
                None,
                ModelClientErrorKind::ProviderUnavailable,
                false,
            ),
            (
                "provider_unavailable",
                None,
                ModelClientErrorKind::ModelUnavailable,
                false,
            ),
            (
                "provider_unavailable",
                Some(503),
                ModelClientErrorKind::ProviderUnavailable,
                false,
            ),
            (
                "incomplete_response",
                None,
                ModelClientErrorKind::IncompleteResponse,
                false,
            ),
            (
                "provider_stream_interrupted",
                None,
                ModelClientErrorKind::ProviderResponseInterrupted,
                false,
            ),
            (
                "provider_response_invalid",
                None,
                ModelClientErrorKind::InvalidResponse,
                false,
            ),
            (
                "provider_rate_limited",
                Some(429),
                ModelClientErrorKind::ProviderBusyOrRateLimited,
                true,
            ),
            (
                "provider_rate_limited",
                None,
                ModelClientErrorKind::ProviderBusyOrRateLimited,
                false,
            ),
        ] {
            let failure = serde_json::from_value(serde_json::json!({
                "schema": "api.model.stream.v1", "type": "error", "reasonType": reason, "httpStatus": status,
            })).unwrap();
            let error = hosted_model_error(failure).unwrap();
            assert_eq!(error.kind, kind);
            assert_eq!(error.retryable, retryable);
            let public_reason = if reason == "provider_server_error" {
                "provider_unavailable"
            } else {
                reason
            };
            let failure = hosted_model_failure(&error.message).unwrap();
            assert_eq!(failure.reason_type, public_reason);
            assert_eq!(failure.http_status, status);
        }
        for (field, value) in [
            ("reason_type", serde_json::json!("wrong")),
            ("retryable", serde_json::json!(true)),
        ] {
            let mut failure = serde_json::json!({"schema":"api.model.stream.v1","type":"error","reasonType":"model_adapter_failed","httpStatus":null});
            failure[field] = value;
            assert!(serde_json::from_value::<ModelStreamFailure>(failure).is_err());
        }
        assert!(hosted_model_failure("hosted_model_error: secret response with spaces").is_none());
    }

    #[test]
    fn ambiguous_failure_retains_identity_without_claiming_retry_exhaustion() {
        let mut error = ModelClientError::new(
            ModelClientErrorKind::ProviderResponseInterrupted,
            "private provider body",
            true,
        )
        .with_provider_attempts(2);
        finish_hosted_failure(&mut error, true);
        let detail = hosted_model_failure(&error.message)
            .expect("transport failure must retain attempts and its terminal classification");
        assert_eq!(detail.reason_type, "provider_stream_interrupted");
        assert_eq!(detail.provider_attempts, 2);
        assert!(!detail.retry_exhausted);
        assert_eq!(detail.http_status, None);
        assert!(!error.message.contains("private provider body"));
    }

    #[test]
    fn terminal_failure_details_cross_core_conversion_and_reject_corruption() {
        let mut error = hosted_model_error(serde_json::from_value(serde_json::json!({
            "schema":"api.model.stream.v1", "type":"error", "reasonType":"provider_rate_limited", "httpStatus":429,
        })).unwrap()).unwrap();
        error.provider_attempts = 3;
        finish_hosted_failure(&mut error, true);
        error.retryable = false;
        let wrapped: String =
            centaeris_core::runtime::GenerateDriverError::from_model_client(error).into();
        let failure = hosted_model_failure(&wrapped).expect("Core must preserve the host envelope");
        assert_eq!(failure.http_status, Some(429));
        assert_eq!(failure.provider_attempts, 3);
        assert!(failure.retry_exhausted);
        for (key, value) in [
            ("schema", serde_json::json!("unknown")),
            ("httpStatus", serde_json::json!(200)),
            ("providerAttempts", serde_json::json!(0)),
            ("retryExhausted", serde_json::json!("true")),
            ("unknown", serde_json::json!(true)),
        ] {
            let mut malformed = serde_json::to_value(&failure).unwrap();
            malformed[key] = value;
            assert!(hosted_model_failure(&format!("hosted_model_error: {malformed}")).is_none());
        }
        let mut missing = serde_json::to_value(&failure).unwrap();
        missing.as_object_mut().unwrap().remove("httpStatus");
        assert!(hosted_model_failure(&format!("hosted_model_error: {missing}")).is_none());
        assert!(hosted_model_failure(&format!("{} trailing data", failure.encoded())).is_none());
        assert!(
            hosted_model_failure(&format!("private provider body: {}", failure.encoded()))
                .is_none()
        );
    }

    #[tokio::test]
    async fn final_provider_message_crosses_json_and_sse_without_changing_retry_policy() {
        for streaming in [false, true] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let server = tokio::spawn(async move {
                for (reason, message) in [
                    ("provider_rate_limited", "Temporary limit"),
                    ("provider_request_rejected", "额度用尽。\nReset tomorrow."),
                ] {
                    let (mut stream, _) = listener.accept().await.unwrap();
                    read_http_request(&mut stream).await;
                    let mut failure = serde_json::json!({
                        "reasonType":reason, "httpStatus":429, "providerMessage":message
                    });
                    let (status, body) = if streaming {
                        failure["schema"] = "api.model.stream.v1".into();
                        failure["type"] = "error".into();
                        ("200 OK", format!("data: {failure}\n\n"))
                    } else {
                        failure["error"] = "model_run_failed".into();
                        ("502 Bad Gateway", failure.to_string())
                    };
                    stream.write_all(format!("HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
                }
            });
            let client = model_client(format!("http://{address}"), None, 1024);
            let mut request = model_request();
            request.session_config.max_retries = 1;
            request.session_config.retry_backoff_ms = 0;
            let error = if streaming {
                client.generate_stream(&request, &mut |_| {}).await
            } else {
                client.generate(&request).await
            }
            .unwrap_err();
            assert_eq!(error.provider_attempts, 2);
            assert_eq!(
                error.provider_code.as_deref(),
                Some("provider_request_rejected")
            );
            let wrapped: String =
                centaeris_core::runtime::GenerateDriverError::from_model_client(error).into();
            let failure = hosted_model_failure(&wrapped).unwrap();
            assert_eq!(
                failure.public_message(),
                "HTTP 429 · 额度用尽。\nReset tomorrow."
            );
            server.await.unwrap();
        }
    }

    #[tokio::test]
    async fn api_model_rate_limit_records_actual_attempts_and_exhaustion() {
        for (reason, status, expected_attempts) in [
            ("provider_rate_limited", 429, 2),
            ("provider_authentication_failed", 401, 1),
        ] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let server = tokio::spawn(async move {
                for _ in 0..expected_attempts {
                    let (mut stream, _) =
                        tokio::time::timeout(std::time::Duration::from_secs(5), listener.accept())
                            .await
                            .unwrap()
                            .unwrap();
                    read_http_request(&mut stream).await;
                    let frame = serde_json::json!({"schema":"api.model.stream.v1","type":"error","reasonType":reason,"httpStatus":status});
                    let body = format!("data: {frame}\n\n");
                    stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
                }
            });
            let client = model_client(format!("http://{address}"), None, 1_024);
            let mut request = model_request();
            request.session_config.max_retries = 1;
            request.session_config.retry_backoff_ms = 0;
            let mut events = Vec::new();
            let error = client
                .generate_stream(&request, &mut |event| events.push(event))
                .await
                .unwrap_err();
            let failure = hosted_model_failure(&error.message).unwrap();
            assert_eq!(failure.http_status, Some(status));
            assert_eq!(failure.provider_attempts, expected_attempts);
            assert_eq!(failure.retry_exhausted, status == 429);
            assert!(!error.retryable);
            assert_eq!(
                events
                    .iter()
                    .filter(|event| matches!(
                        event,
                        ModelClientStreamEvent::Status {
                            process_state: RuntimeProcessState::Retrying,
                            ..
                        }
                    ))
                    .count(),
                (expected_attempts - 1) as usize
            );
            server.await.unwrap();
        }
    }

    #[tokio::test]
    async fn denied_child_dispatch_never_counts_a_provider_attempt_or_retries() {
        for (streaming, stale) in [(false, false), (true, false), (true, true), (false, true)] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let server = tokio::spawn(async move {
                let (mut stream, _) = listener.accept().await.unwrap();
                let request = read_http_request(&mut stream).await;
                assert_eq!(request["subagentJobId"], "child-job");
                assert_eq!(request["subagentLeaseOwner"], "child-execution-lease");
                let (status, content_type, body) = if stale {
                    (
                        "409 Conflict",
                        "application/json",
                        r#"{"error":"model_execution_lease_required"}"#,
                    )
                } else if streaming {
                    ("200 OK", "text/event-stream", "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"error\",\"reasonType\":\"model_dispatch_authority_denied\",\"httpStatus\":null}\n\n")
                } else {
                    (
                        "502 Bad Gateway",
                        "application/json",
                        r#"{"error":"model_run_failed","reasonType":"model_dispatch_authority_denied","httpStatus":null}"#,
                    )
                };
                let response = format!(
                    "HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len(),
                );
                stream.write_all(response.as_bytes()).await.unwrap();
            });
            let mut request = model_request();
            request.session_config.max_retries = 1;
            let client = model_client(format!("http://{address}"), None, 1_024).for_subagent(
                SubagentDispatch::new("child-job", &request.session_id, "child-execution-lease"),
            );
            let result = if streaming {
                client.generate_stream(&request, &mut |_| {}).await
            } else {
                client.generate(&request).await
            };
            let error = result.unwrap_err();
            assert_eq!(error.kind, ModelClientErrorKind::AuthFailed);
            assert_eq!(error.provider_attempts, 0);
            assert!(!error.retryable);
            let failure = hosted_model_failure(&error.message).unwrap();
            assert_eq!(failure.provider_attempts, 0);
            assert_eq!(failure.reason_type, "model_dispatch_authority_denied");
            server.await.unwrap();
        }
    }

    #[tokio::test]
    async fn relay_shared_material_dispatch_carries_the_binding_and_counts_only_provider_attempts()
    {
        for (streaming, provider_attempts) in [(false, 0), (true, 0), (false, 1), (true, 1)] {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let server = tokio::spawn(async move {
                for attempt in 0..=provider_attempts {
                    let (mut stream, _) =
                        tokio::time::timeout(std::time::Duration::from_secs(5), listener.accept())
                            .await
                            .unwrap()
                            .unwrap();
                    let request = read_http_request(&mut stream).await;
                    assert_eq!(request["schema"], "api.model.run.v1");
                    assert_eq!(
                        request["sharedMaterialContext"]["contextDigest"],
                        "sha256:projection"
                    );
                    assert_eq!(request["authorizationRef"], "authorization-1");
                    assert_eq!(
                        request["sharedMaterialContext"]["leaseOwner"],
                        "worker:current:owner"
                    );
                    let (reason, http_status) = if attempt == provider_attempts {
                        (SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED, None)
                    } else {
                        ("provider_rate_limited", Some(429))
                    };
                    let (status, content_type, body) = if streaming {
                        let event = serde_json::json!({
                            "schema": "api.model.stream.v1", "type": "error",
                            "reasonType": reason, "httpStatus": http_status,
                        });
                        ("200 OK", "text/event-stream", format!("data: {event}\n\n"))
                    } else {
                        let failure = serde_json::json!({
                            "error": "model_run_failed", "reasonType": reason, "httpStatus": http_status,
                        });
                        ("502 Bad Gateway", "application/json", failure.to_string())
                    };
                    let response = format!(
                        "HTTP/1.1 {status}\r\nContent-Type: {content_type}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                        body.len(),
                    );
                    stream.write_all(response.as_bytes()).await.unwrap();
                }
            });
            let mut client = model_client(format!("http://{address}"), None, 1_024);
            let mut request = model_request();
            let mut message = request.prepared_prompt.messages[0].clone();
            message.message_id = "material-1".into();
            message.content = "private selected source name".into();
            request.prepared_prompt.messages.insert(0, message.clone());
            client.shared_material_context = Some(SharedMaterialDispatch {
                context_digest: "sha256:projection".into(),
                lease_owner: "worker:current:owner".into(),
                message,
            });
            let dispatch = client.shared_material_authority();
            request.session_config.max_retries = 1;
            request.session_config.retry_backoff_ms = 0;
            let result = if streaming {
                client
                    .call_api_with_retries(&request, Some(&mut |_| {}), dispatch, None)
                    .await
            } else {
                client
                    .call_api_with_retries(&request, None, dispatch, None)
                    .await
            };
            let error = result.unwrap_err();
            assert_eq!(error.kind, ModelClientErrorKind::AuthFailed);
            assert_eq!(error.provider_attempts, provider_attempts);
            assert!(!error.retryable);
            let failure = hosted_model_failure(&error.message).unwrap();
            assert_eq!(failure.provider_attempts, provider_attempts);
            assert_eq!(
                failure.reason_type,
                SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED
            );
            server.await.unwrap();
        }
    }

    #[tokio::test]
    async fn post_tool_retries_resend_only_the_same_model_step() {
        use centaeris_core::model::prepared_prompt::ModelToolCallV1;
        let mut request = model_request();
        request.loop_index = 1;
        request.session_config.retry_backoff_ms = 0;
        request.prepared_prompt.messages.extend([
            ModelMessageV1 {
                message_id: "assistant-1".into(),
                role: ModelMessageRoleV1::Assistant,
                content: String::new(),
                tool_calls: vec![ModelToolCallV1 {
                    id: "call-1".into(),
                    name: "search_materials".into(),
                    args_json: r#"{"query":"sample"}"#.into(),
                }],
                tool_call_id: None,
                reasoning_content: None,
            },
            ModelMessageV1 {
                message_id: "result-1".into(),
                role: ModelMessageRoleV1::Tool,
                content: "previous result".into(),
                tool_calls: vec![],
                tool_call_id: Some("call-1".into()),
                reasoning_content: None,
            },
        ]);
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let client = model_client(
            format!("http://{}", listener.local_addr().unwrap()),
            None,
            1024,
        );
        let expected = serde_json::to_value(&request.prepared_prompt).unwrap();
        let server = tokio::spawn(async move {
            for body in [
                "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"error\",\"reasonType\":\"provider_rate_limited\",\"httpStatus\":429}\n\n",
                "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"delta\",\"delta\":\"ok\"}\n\ndata: {\"schema\":\"api.model.stream.v1\",\"type\":\"result\",\"text\":\"ok\",\"toolCalls\":[],\"usage\":null}\n\n",
            ] {
                let (mut stream, _) = listener.accept().await.unwrap();
                let received = read_http_request(&mut stream).await;
                assert_eq!(received["preparedPrompt"], expected);
                stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
            }
        });
        let result = client.generate_stream(&request, &mut |_| {}).await.unwrap();
        assert_eq!(result.generate_result.content, "ok");
        assert_eq!(result.provider_attempts, 2);
        server.await.unwrap();
    }

    #[tokio::test]
    async fn next_model_step_avoids_a_connection_closing_at_the_keep_alive_boundary() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let client = model_client(
            format!("http://{}", listener.local_addr().unwrap()),
            None,
            1024,
        );
        let server = tokio::spawn(async move {
            let (mut connection, _) = listener.accept().await.unwrap();
            let body = "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"delta\",\"delta\":\"ok\"}\n\ndata: {\"schema\":\"api.model.stream.v1\",\"type\":\"result\",\"text\":\"ok\",\"toolCalls\":[],\"usage\":null}\n\n";
            let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\n\r\n{body}", body.len());
            assert!(!read_http_request(&mut connection).await.is_null());
            connection.write_all(reply.as_bytes()).await.unwrap();
            // Model the server retiring the idle socket just as the next POST starts.
            let mut byte = [0; 1];
            tokio::select! {
                incoming = listener.accept() => connection = incoming.unwrap().0,
                read = connection.read(&mut byte) => {
                    if read.unwrap() != 0 {
                        return;
                    }
                    connection = listener.accept().await.unwrap().0;
                }
            }
            assert!(!read_http_request(&mut connection).await.is_null());
            connection.write_all(reply.as_bytes()).await.unwrap();
        });
        let mut request = model_request();
        for step in 0..2 {
            request.loop_index = step;
            let response = client.generate_stream(&request, &mut |_| {}).await.unwrap();
            assert_eq!(response.generate_result.content, "ok");
            assert_eq!(response.provider_attempts, 1);
        }
        server.await.unwrap();
    }

    async fn single_dispatch_error(
        streaming: bool,
        reply: String,
        keep_open: bool,
    ) -> (ModelClientError, Vec<ModelClientStreamEvent>) {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let (stop, mut stopped) = tokio::sync::oneshot::channel();
        let server = tokio::spawn(async move {
            let mut calls = 0;
            let mut open = Vec::new();
            loop {
                let (mut stream, _) = tokio::select! {
                    incoming = listener.accept() => incoming.unwrap(),
                    _ = &mut stopped => break,
                };
                assert!(!read_http_request(&mut stream).await.is_null());
                calls += 1;
                stream.write_all(reply.as_bytes()).await.unwrap();
                if keep_open {
                    open.push(stream);
                } else {
                    stream.shutdown().await.unwrap();
                }
            }
            calls
        });
        let mut client = model_client(format!("http://{address}"), None, 1024);
        client.stream_idle_timeout = std::time::Duration::from_millis(50);
        let mut request = model_request();
        request.session_config.timeout_ms = 1_000;
        request.session_config.max_retries = 5;
        request.session_config.retry_backoff_ms = 0;
        let mut events = Vec::new();
        let result = tokio::time::timeout(std::time::Duration::from_secs(3), async {
            if streaming {
                client
                    .generate_stream(&request, &mut |event| events.push(event))
                    .await
            } else {
                client.generate(&request).await
            }
        })
        .await
        .expect("must stop within the original timeout budget");
        stop.send(()).unwrap();
        assert_eq!(
            server.await.unwrap(),
            1,
            "the relay accepted another model POST"
        );
        let error = result.unwrap_err();
        assert_eq!(error.provider_attempts, 1);
        assert!(!error.retryable);
        assert!(!events.iter().any(|event| matches!(
            event,
            ModelClientStreamEvent::Status {
                process_state: RuntimeProcessState::Retrying,
                ..
            } | ModelClientStreamEvent::ReplaceContent { .. }
                | ModelClientStreamEvent::ToolCallReady { .. }
                | ModelClientStreamEvent::Done { .. }
        )));
        (error, events)
    }

    #[tokio::test]
    async fn a_refused_connection_can_retry_before_the_first_delivered_post() {
        let socket = tokio::net::TcpSocket::new_v4().unwrap();
        socket.bind("127.0.0.1:0".parse().unwrap()).unwrap();
        let client = model_client(
            format!("http://{}", socket.local_addr().unwrap()),
            None,
            1024,
        );
        let mut request = model_request();
        request.session_config.max_retries = 1;
        request.session_config.retry_backoff_ms = 10;
        let mut socket = Some(socket);
        let mut server = None;
        let response = tokio::time::timeout(std::time::Duration::from_secs(10), client.generate_stream(
            &request, &mut |event| {
                if matches!(event, ModelClientStreamEvent::Status { process_state: RuntimeProcessState::Retrying, .. }) {
                    let listener = socket.take().unwrap().listen(1).unwrap();
                    server = Some(tokio::spawn(async move {
                        let (mut stream, _) = listener.accept().await.unwrap();
                        assert!(!read_http_request(&mut stream).await.is_null());
                        let body = "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"delta\",\"delta\":\"ok\"}\n\ndata: {\"schema\":\"api.model.stream.v1\",\"type\":\"result\",\"text\":\"ok\"}\n\n";
                        stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
                    }));
                }
            }
        )).await.unwrap().unwrap();
        assert_eq!(response.generate_result.content, "ok");
        assert_eq!(response.provider_attempts, 2);
        server.unwrap().await.unwrap();
    }

    #[tokio::test]
    async fn the_model_client_does_not_follow_post_redirects() {
        for streaming in [false, true] {
            let reply = "HTTP/1.1 307 Temporary Redirect\r\nLocation: /different-model\r\nContent-Length: 0\r\nConnection: close\r\n\r\n";
            let (error, _) = single_dispatch_error(streaming, reply.to_owned(), false).await;
            assert_eq!(error.kind, ModelClientErrorKind::Provider);
            assert_eq!(error.delivery, ModelDelivery::Unknown);
        }
    }

    #[tokio::test]
    async fn response_loss_after_dispatch_is_unknown_and_never_resent() {
        for streaming in [false, true] {
            let reply = if streaming {
                let partial = "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"delta\",\"delta\":\"partial\"}\n\n";
                format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n{:X}\r\n{partial}\r\n", partial.len())
            } else {
                String::new()
            };
            let (error, events) = single_dispatch_error(streaming, reply, false).await;
            assert_eq!(error.delivery, ModelDelivery::Unknown);
            assert_eq!(
                error.provider_code.as_deref(),
                Some("model_proxy_outcome_unknown")
            );
            assert_eq!(
                events.iter().any(|event| matches!(event,
                    ModelClientStreamEvent::Token { content } if content == "partial"
                )),
                streaming
            );
        }
    }

    #[tokio::test]
    async fn neither_generic_failure_nor_consumed_or_over_budget_rejection_can_retry() {
        for streaming in [false, true] {
            for mut failure in [
                serde_json::json!({"reasonType":"provider_timeout","httpStatus":null}),
                serde_json::json!({"reasonType":"provider_unreachable","httpStatus":null}),
                serde_json::json!({"reasonType":"provider_stream_interrupted","httpStatus":null}),
                serde_json::json!({"reasonType":"provider_unavailable","httpStatus":503}),
                serde_json::json!({"reasonType":"provider_server_error","httpStatus":500}),
                serde_json::json!({"reasonType":"provider_rate_limited","httpStatus":null}),
                serde_json::json!({"reasonType":"provider_request_rejected","httpStatus":429,"retryAfter":"0"}),
                serde_json::json!({"reasonType":"provider_rate_limited","httpStatus":429,"usage":{"outputTokens":0}}),
                serde_json::json!({"reasonType":"provider_rate_limited","httpStatus":429,"usage":{"inputTokens":8,"outputTokens":2,"totalTokens":12}}),
                serde_json::json!({"reasonType":"provider_rate_limited","httpStatus":429,"retryAfter":"60"}),
                serde_json::json!({"reasonType":"provider_rate_limited","httpStatus":429,"retryAfter":"18446744073709551616"}),
            ] {
                let (status, body) = if streaming {
                    failure["schema"] = "api.model.stream.v1".into();
                    failure["type"] = "error".into();
                    ("200 OK", format!("data: {failure}\n\n"))
                } else {
                    failure["error"] = "model_run_failed".into();
                    ("502 Bad Gateway", failure.to_string())
                };
                let reply = format!(
                    "HTTP/1.1 {status}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
                    body.len()
                );
                let (error, _) = single_dispatch_error(streaming, reply, false).await;
                let expected_status = failure["httpStatus"].as_u64();
                let detail = hosted_model_failure(&error.message).unwrap();
                assert_eq!(detail.provider_attempts, 1);
                assert!(!detail.retry_exhausted);
                assert_eq!(detail.http_status.map(u64::from), expected_status);
                assert_eq!(
                    error.delivery,
                    if expected_status == Some(429) {
                        ModelDelivery::Rejected
                    } else {
                        ModelDelivery::Unknown
                    }
                );
                assert_eq!(
                    error.usage.as_deref().and_then(|usage| usage.output_tokens),
                    failure["usage"]["outputTokens"].as_u64()
                );
                assert_eq!(
                    error.retry_after.is_some(),
                    failure.get("retryAfter").is_some()
                );
            }
        }
    }

    #[tokio::test]
    async fn idle_streams_preserve_previews_without_another_dispatch() {
        let reasoning = "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"reasoning\",\"text\":\"private reasoning\"}\n\n";
        let content = "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"delta\",\"delta\":\"partial\"}\n\n";
        for body in [
            String::new(),
            content.to_string(),
            reasoning.to_string(),
            format!("{reasoning}{content}data: {{\"schema\":\"api.model.stream.v1\",\"type\":\"result\",\"text\":\"partial\",\"toolCalls\":[{{\"id\":\"half\",\"name\":\"exec\",\"argsJson\":\""),
        ] {
            let mut reply = "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n".to_owned();
            if !body.is_empty() {
                reply.push_str(&format!("{:X}\r\n{body}\r\n", body.len()));
            }
            let (error, events) = single_dispatch_error(true, reply, true).await;
            assert_eq!(error.kind, ModelClientErrorKind::Timeout);
            assert_eq!(error.delivery, ModelDelivery::Unknown);
            assert_eq!(error.provider_code.as_deref(), Some("provider_timeout"));
            let failure = hosted_model_failure(&error.message).unwrap();
            assert_eq!(failure.reason_type, "provider_timeout");
            assert!(!failure.retry_exhausted);
            assert_eq!(failure.http_status, None);
            assert_eq!(events.iter().any(|event| matches!(event, ModelClientStreamEvent::Token { content } if content == "partial")), body.contains(content));
            assert_eq!(events.iter().any(|event| matches!(event, ModelClientStreamEvent::Reasoning { text } if text == "private reasoning")), body.contains(reasoning));
            assert!(!error.message.contains("private reasoning"));
        }
    }

    #[tokio::test]
    async fn dropping_model_stream_during_retry_backoff_prevents_redispatch() {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let (stop, mut stopped) = tokio::sync::oneshot::channel();
        let server = tokio::spawn(async move {
            let (mut stream, _) = listener.accept().await.unwrap();
            read_http_request(&mut stream).await;
            let body = "data: {\"schema\":\"api.model.stream.v1\",\"type\":\"error\",\"reasonType\":\"provider_rate_limited\",\"httpStatus\":429}\n\n";
            stream.write_all(format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len()).as_bytes()).await.unwrap();
            tokio::select! {
                incoming = listener.accept() => panic!("cancelled retry must not dispatch: {incoming:?}"),
                _ = &mut stopped => {}
            }
        });
        let client = model_client(format!("http://{address}"), None, 1024);
        let mut request = model_request();
        request.session_config.max_retries = 5;
        request.session_config.retry_backoff_ms = 100;
        let (retrying, mut retried) = tokio::sync::oneshot::channel();
        let mut retrying = Some(retrying);
        {
            let mut sink = |event| {
                if matches!(
                    event,
                    ModelClientStreamEvent::Status {
                        process_state: RuntimeProcessState::Retrying,
                        ..
                    }
                ) {
                    retrying.take().unwrap().send(()).unwrap();
                }
            };
            let pending = client.generate_stream(&request, &mut sink);
            tokio::pin!(pending);
            tokio::select! {
                _ = &mut retried => {},
                result = &mut pending => panic!("model call finished before cancellation: {result:?}"),
                _ = tokio::time::sleep(std::time::Duration::from_secs(5)) => panic!("retry backoff was never reached"),
            }
        }
        tokio::time::sleep(std::time::Duration::from_millis(150)).await;
        stop.send(()).unwrap();
        server.await.unwrap();
    }

    #[tokio::test]
    async fn a_stream_with_output_cannot_be_retried_as_a_rejection() {
        for (reason, status) in [
            ("provider_stream_interrupted", None),
            ("provider_rate_limited", Some(429)),
        ] {
            let failure = serde_json::json!({
                "schema":"api.model.stream.v1", "type":"error", "reasonType":reason,"httpStatus":status
            });
            let body = format!("data: {{\"schema\":\"api.model.stream.v1\",\"type\":\"reasoning\",\"text\":\"preparing final answer\"}}\n\ndata: {failure}\n\n");
            let reply = format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
            let (error, events) = single_dispatch_error(true, reply, false).await;
            assert_eq!(error.delivery, ModelDelivery::Unknown);
            assert_eq!(error.provider_code.as_deref(), Some(reason));
            assert!(
                matches!(events.as_slice(), [ModelClientStreamEvent::Reasoning { text }] if text == "preparing final answer")
            );
        }
    }
}
