//! The local host owns the retry budget. Each inner invocation is one generation.
use std::time::Duration;

use centaeris_core::model::{
    ModelClient, ModelClientError, ModelClientErrorKind, ModelClientFuture, ModelClientRequest,
    ModelClientResponse, ModelClientStreamEvent, ModelRequestTimings, ResolvedModelSessionConfig,
};
use centaeris_core::runtime::contracts::RuntimeProcessState;
use tokio::time::Instant;

type CancellationProbe<'a> = &'a (dyn Fn() -> Result<Option<String>, String> + Sync);

pub(crate) struct LocalModelClient<'a, C> {
    inner: C,
    timeout_ms: u64,
    max_retries: u32,
    retry_backoff_ms: u64,
    cancelled: Option<CancellationProbe<'a>>,
}

impl<'a, C: ModelClient> LocalModelClient<'a, C> {
    pub(crate) fn new(
        inner: C,
        settings: &ResolvedModelSessionConfig,
        cancelled: Option<CancellationProbe<'a>>,
    ) -> Self {
        Self {
            inner,
            timeout_ms: settings.effective_timeout_ms,
            max_retries: settings.effective_max_retries,
            retry_backoff_ms: settings.effective_retry_backoff_ms,
            cancelled,
        }
    }

    async fn call(
        &self,
        request: &ModelClientRequest,
        mut sink: Option<&mut (dyn FnMut(ModelClientStreamEvent) + Send)>,
    ) -> Result<ModelClientResponse, ModelClientError> {
        let started = Instant::now();
        let timeout = match request.session_config.timeout_ms {
            0 => self.timeout_ms,
            ms => ms,
        };
        let budget = Duration::from_millis(timeout);
        let mut timings = ModelRequestTimings::default();
        let mut attempts = 0u32;
        let mut retries = 0u32;
        let mut retry_request;
        loop {
            let current = if retries == 0 {
                request
            } else {
                // No timer or background task outlives the generation future.
                if let Some(probe) = self.cancelled {
                    if !matches!(probe(), Ok(None)) {
                        return Err(ModelClientError::new(
                            ModelClientErrorKind::Cancelled,
                            "model retry cancelled",
                            false,
                        )
                        .with_provider_attempts(attempts)
                        .with_request_timings(timings));
                    }
                }
                let remaining = budget.saturating_sub(started.elapsed()).as_millis() as u64;
                if remaining == 0 {
                    return Err(ModelClientError::new(
                        ModelClientErrorKind::Timeout,
                        "model retry deadline exceeded",
                        false,
                    )
                    .with_provider_attempts(attempts)
                    .with_request_timings(timings));
                }
                retry_request = request.clone();
                retry_request.session_config.timeout_ms = remaining;
                &retry_request
            };
            let mut result = match &mut sink {
                Some(sink) => self.inner.generate_stream(current, *sink).await,
                None => self.inner.generate(current).await,
            };
            let (count, observed) = match &mut result {
                Ok(response) => (response.provider_attempts, response.request_timings.take()),
                Err(error) => (
                    error.provider_attempts,
                    error.request_timings.take().map(|v| *v),
                ),
            };
            attempts = attempts.saturating_add(count);
            if let Some(mut observed) = observed {
                timings.prepare_ms += observed.prepare_ms;
                timings.attempts.append(&mut observed.attempts);
            }
            timings.total_ms = started.elapsed().as_millis() as u64;
            let error = match result {
                Ok(mut response) => {
                    response.provider_attempts = attempts;
                    response.request_timings = Some(timings);
                    return Ok(response);
                }
                Err(error) => error,
            };
            let backoff = self.retry_backoff_ms.saturating_mul(u64::from(retries) + 1);
            let delay = error
                .retry_after
                .map_or(Duration::from_millis(backoff), |advice| {
                    advice.deadline().map_or(Duration::MAX, |at| {
                        at.saturating_duration_since(Instant::now())
                    })
                });
            if !error.can_retry_generation()
                || retries >= self.max_retries
                || delay >= budget.saturating_sub(started.elapsed())
            {
                return Err(error
                    .with_provider_attempts(attempts)
                    .with_request_timings(timings));
            }
            retries += 1;
            if let Some(sink) = &mut sink {
                sink(ModelClientStreamEvent::Status {
                    message: None,
                    process_state: RuntimeProcessState::Retrying,
                });
            }
            let waiting = Instant::now();
            if !delay.is_zero() {
                tokio::time::sleep(delay).await;
            }
            timings.retry_wait_ms += waiting.elapsed().as_millis() as u64;
            timings.total_ms = started.elapsed().as_millis() as u64;
        }
    }
}

impl<C: ModelClient> ModelClient for LocalModelClient<'_, C> {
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

#[cfg(test)]
mod tests {
    use super::*;
    use centaeris_core::model::prepared_prompt::{
        ModelMessageRoleV1, ModelMessageV1, PreparedPromptV1,
    };
    use centaeris_core::model::{
        GenerateResult, ModelDelivery, ModelProviderRegistry, ModelSessionConfig, RetryAfter,
    };
    use centaeris_core::tool::ModelToolChoice;
    use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};

    fn request() -> ModelClientRequest {
        ModelClientRequest {
            session_id: "local".into(),
            turn_id: "one".into(),
            loop_index: 0,
            provider_prompt_cache_key: None,
            provider_prompt_cache_retention: None,
            system_prompt_manifest_json: None,
            compression_stats_json: None,
            context_token_estimate: 1,
            prepared_prompt: PreparedPromptV1::new(
                None,
                vec![ModelMessageV1 {
                    message_id: "u".into(),
                    role: ModelMessageRoleV1::User,
                    content: "Hi".into(),
                    tool_calls: vec![],
                    tool_call_id: None,
                    reasoning_content: None,
                }],
                vec![],
                ModelToolChoice::None,
                1024,
            )
            .unwrap(),
            session_config: ModelSessionConfig {
                max_retries: 1,
                timeout_ms: 10_000,
                ..Default::default()
            },
        }
    }

    struct RejectOnce {
        calls: AtomicUsize,
        evidence: ModelDelivery,
    }
    impl ModelClient for RejectOnce {
        fn generate<'a>(
            &'a self,
            req: &'a ModelClientRequest,
        ) -> ModelClientFuture<'a, ModelClientResponse> {
            Box::pin(async move {
                if self.calls.fetch_add(1, Ordering::SeqCst) == 0 {
                    let mut error = ModelClientError::new(
                        ModelClientErrorKind::ProviderBusyOrRateLimited,
                        "busy",
                        true,
                    );
                    error.delivery = self.evidence;
                    error.retry_after = RetryAfter::parse("2");
                    return Err(error.with_provider_attempts(1));
                }
                assert_eq!(req.session_config.timeout_ms, 8_000);
                Ok(ModelClientResponse {
                    request_timings: None,
                    provider_attempts: 1,
                    provider_request_id: None,
                    provider_latency_ms: None,
                    generate_result: GenerateResult {
                        content: "ok".into(),
                        tool_calls: vec![],
                        reasoning_content: None,
                        continuation_reasoning_content: None,
                        usage: Default::default(),
                    },
                })
            })
        }
    }

    #[tokio::test(start_paused = true)]
    async fn only_proven_safe_retries_share_the_deadline_and_attempt_budget() {
        for evidence in [
            ModelDelivery::Rejected,
            ModelDelivery::NotSent,
            ModelDelivery::Unknown,
        ] {
            for streaming in [true, false] {
                let request = request();
                let settings = ModelProviderRegistry::new()
                    .resolve_session_config(&request.session_config)
                    .unwrap();
                let client = LocalModelClient::new(
                    RejectOnce {
                        calls: AtomicUsize::new(0),
                        evidence,
                    },
                    &settings,
                    None,
                );
                let result = if streaming {
                    client.generate_stream(&request, &mut |_| {}).await
                } else {
                    client.generate(&request).await
                };
                if evidence == ModelDelivery::Unknown {
                    assert_eq!(result.unwrap_err().provider_attempts, 1);
                    assert_eq!(client.inner.calls.load(Ordering::SeqCst), 1);
                } else {
                    let response = result.unwrap();
                    assert_eq!(response.provider_attempts, 2);
                    assert_eq!(response.request_timings.unwrap().retry_wait_ms, 2_000);
                    assert_eq!(client.inner.calls.load(Ordering::SeqCst), 2);
                }
            }
        }
    }

    #[tokio::test(start_paused = true)]
    async fn cancellation_or_advice_outside_the_budget_stops_a_safe_retry() {
        for timeout in [1_000, 10_000] {
            let mut request = request();
            request.session_config.timeout_ms = timeout;
            let settings = ModelProviderRegistry::new()
                .resolve_session_config(&request.session_config)
                .unwrap();
            let cancelled = AtomicBool::new(false);
            let probe = || {
                Ok(cancelled
                    .load(Ordering::SeqCst)
                    .then(|| "cancel".to_owned()))
            };
            let client = LocalModelClient::new(
                RejectOnce {
                    calls: AtomicUsize::new(0),
                    evidence: ModelDelivery::Rejected,
                },
                &settings,
                Some(&probe),
            );
            let error = client
                .generate_stream(&request, &mut |event| {
                    if matches!(
                        event,
                        ModelClientStreamEvent::Status {
                            process_state: RuntimeProcessState::Retrying,
                            ..
                        }
                    ) {
                        cancelled.store(true, Ordering::SeqCst);
                    }
                })
                .await
                .unwrap_err();
            let expected = if timeout == 1_000 {
                ModelClientErrorKind::ProviderBusyOrRateLimited
            } else {
                ModelClientErrorKind::Cancelled
            };
            assert_eq!(error.kind, expected);
            assert_eq!(error.provider_attempts, 1);
            assert_eq!(client.inner.calls.load(Ordering::SeqCst), 1);
        }
    }
}
