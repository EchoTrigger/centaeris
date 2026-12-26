use super::*;
use std::sync::atomic::{AtomicUsize, Ordering};

fn request() -> JsonHttpRequest {
    JsonHttpRequest {
        method: "POST".into(),
        url: "https://synthetic.invalid".into(),
        headers: HashMap::new(),
        timeout_ms: 1000,
        sse_idle_timeout_ms: 1000,
        body_json: "{}".into(),
    }
}
struct Failure {
    error: TransportError,
    calls: AtomicUsize,
}
impl JsonHttpTransport for Failure {
    fn execute_json<'a>(&'a self, _: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            self.calls.fetch_add(1, Ordering::SeqCst);
            Err(self.error.clone())
        })
    }
}
#[tokio::test]
async fn failed_generation_attempts_never_resend_json_or_sse() {
    for error in [
        TransportError::Build("invalid header".into()),
        TransportError::InvalidResponse("wrong media type".into()),
        TransportError::ResponseTooLarge { max_bytes: 16 },
        TransportError::Timeout("timeout".into()),
        TransportError::Connection("refused".into()),
        TransportError::Network("lost response".into()),
        TransportError::StreamInterrupted("closed".into()),
    ] {
        for streaming in [false, true] {
            let transport = Failure {
                error: error.clone(),
                calls: AtomicUsize::new(0),
            };
            let started = tokio::time::Instant::now();
            let failure = if streaming {
                execute_sse_once(&transport, &request(), started, &mut |_| unreachable!())
                    .await
                    .unwrap_err()
            } else {
                execute_json_model_response_once(
                    &transport,
                    &request(),
                    started,
                    |_| unreachable!(),
                )
                .await
                .unwrap_err()
            };
            assert_eq!(failure.provider_attempts, 1);
            assert_eq!(
                failure.can_retry_generation(),
                matches!(error, TransportError::Connection(_))
            );
            assert_eq!(transport.calls.load(Ordering::SeqCst), 1);
        }
    }
}

#[test]
fn encoded_body_clones_share_large_request_storage_and_preserve_bytes() {
    for size in [1024 * 1024, 4 * 1024 * 1024, 8 * 1024 * 1024] {
        let body = EncodedJsonBody::from("x".repeat(size));
        for _ in 0..5 {
            let cloned = body.clone();
            assert_eq!(body.as_str().as_ptr(), cloned.as_str().as_ptr());
            assert_eq!(body.as_ref(), cloned.as_ref());
        }
    }
}
#[tokio::test(start_paused = true)]
async fn retry_after_uses_the_original_deadline() {
    let advice = RetryAfter::parse("5").unwrap();
    tokio::time::advance(std::time::Duration::from_secs(3)).await;
    let started = tokio::time::Instant::now();
    tokio::time::sleep_until(advice.deadline().unwrap()).await;
    assert!(RetryAfter::parse("18446744073709551616")
        .unwrap()
        .deadline()
        .is_none());
    assert_eq!(started.elapsed(), std::time::Duration::from_secs(2));
}
#[tokio::test(start_paused = true)]
async fn retry_advice_is_returned_to_the_host_without_sleeping_or_replaying() {
    struct Busy(AtomicUsize);
    impl JsonHttpTransport for Busy {
        fn execute_json<'a>(&'a self, _: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
            self.0.fetch_add(1, Ordering::SeqCst);
            Box::pin(async {
                Ok(JsonHttpResponse {
                    status_code: 429,
                    headers: HashMap::from([("Retry-After".to_owned(), "10".to_owned())]),
                    body_json: String::new(),
                    timings: None,
                })
            })
        }
    }
    let transport = Busy(AtomicUsize::new(0));
    let started = tokio::time::Instant::now();
    let failure = execute_json_model_response_once(&transport, &request(), started, |_| {
        Err(ModelClientError::new(
            ModelClientErrorKind::ProviderBusyOrRateLimited,
            "busy",
            true,
        ))
    })
    .await
    .unwrap_err();
    assert!(failure.can_retry_generation());
    assert_eq!(failure.delivery, ModelDelivery::Rejected);
    assert_eq!(
        failure.retry_after.unwrap().deadline().unwrap(),
        started + std::time::Duration::from_secs(10)
    );
    assert_eq!(started.elapsed(), std::time::Duration::ZERO);
    assert_eq!(transport.0.load(Ordering::SeqCst), 1);
    let mut metered = failure;
    metered.usage = Some(Box::default());
    assert!(!metered.can_retry_generation());
    let unknown = ModelClientError::new(
        ModelClientErrorKind::ProviderUnavailable,
        "unavailable",
        true,
    );
    assert!(!unknown.can_retry_generation());
}

#[tokio::test(start_paused = true)]
async fn attempt_timings_measure_preparation_and_one_transport_result() {
    struct Scripted {
        calls: AtomicUsize,
        always_fail: bool,
    }
    impl JsonHttpTransport for Scripted {
        fn execute_json<'a>(&'a self, _: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
            Box::pin(async move {
                self.calls.fetch_add(1, Ordering::SeqCst);
                tokio::time::sleep(std::time::Duration::from_millis(20)).await;
                if self.always_fail {
                    Err(TransportError::Network("synthetic disconnect".into()))
                } else {
                    Ok(JsonHttpResponse {
                        timings: Some(HttpTimings {
                            headers_wait_ms: 3,
                            response_body_ms: 17,
                            total_ms: 20,
                            first_event_ms: None,
                        }),
                        status_code: 200,
                        headers: HashMap::new(),
                        body_json: "{}".into(),
                    })
                }
            })
        }
        fn execute_sse<'a>(
            &'a self,
            request: &'a JsonHttpRequest,
            on_data: &'a mut (dyn FnMut(String) -> ControlFlow<()> + Send),
        ) -> JsonHttpFuture<'a> {
            Box::pin(async move {
                let result = self.execute_json(request).await;
                if result.is_ok() {
                    let _ = on_data("terminal".into());
                }
                result
            })
        }
    }
    for streaming in [false, true] {
        for always_fail in [false, true] {
            let started = tokio::time::Instant::now();
            tokio::time::advance(std::time::Duration::from_millis(7)).await;
            let transport = Scripted {
                calls: AtomicUsize::new(0),
                always_fail,
            };
            let request = request();
            let timings = if streaming {
                match execute_sse_once(&transport, &request, started, &mut |_| SseAttemptProgress {
                    terminal: true,
                    ..Default::default()
                })
                .await
                {
                    Ok(response) => response.request_timings,
                    Err(error) => *error.request_timings.unwrap(),
                }
            } else {
                match execute_json_model_response_once(&transport, &request, started, |_| {
                    Ok(ModelClientResponse {
                        request_timings: None,
                        generate_result: GenerateResult {
                            content: "ok".into(),
                            tool_calls: vec![],
                            reasoning_content: None,
                            continuation_reasoning_content: None,
                            usage: Default::default(),
                        },
                        provider_request_id: None,
                        provider_latency_ms: None,
                        provider_attempts: 0,
                    })
                })
                .await
                {
                    Ok(response) => response.request_timings.unwrap(),
                    Err(error) => *error.request_timings.unwrap(),
                }
            };
            assert_eq!(timings.prepare_ms, 7);
            assert_eq!(transport.calls.load(Ordering::SeqCst), 1);
            assert_eq!(timings.retry_wait_ms, 0);
            assert_eq!(timings.total_ms, 27);
            assert_eq!(timings.attempts.len(), 1);
            let attempt = &timings.attempts[0];
            assert_eq!(attempt.elapsed_ms, 20);
            assert_eq!(
                attempt.error_kind,
                always_fail.then_some(ModelClientErrorKind::Network)
            );
            assert_eq!(attempt.transport.is_none(), always_fail);
            assert_eq!(attempt.status_code, (!always_fail).then_some(200));
        }
    }
}

#[tokio::test(start_paused = true)]
async fn trailing_usage_has_a_fixed_deadline_even_with_keepalives() {
    struct OpenStream(bool);
    impl JsonHttpTransport for OpenStream {
        fn execute_json<'a>(&'a self, _: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
            unreachable!()
        }

        fn execute_sse<'a>(
            &'a self,
            _: &'a JsonHttpRequest,
            receive: &'a mut (dyn FnMut(String) -> ControlFlow<()> + Send),
        ) -> JsonHttpFuture<'a> {
            Box::pin(async move {
                assert!(receive("finish".into()).is_continue());
                if self.0 {
                    loop {
                        tokio::time::sleep(std::time::Duration::from_millis(100)).await;
                        if receive("heartbeat".into()).is_break() {
                            return Ok(completed_stream());
                        }
                    }
                }
                std::future::pending().await
            })
        }
    }
    for keepalives in [true, false] {
        let started = tokio::time::Instant::now();
        let mut completions = 0;
        let response = tokio::time::timeout(
            std::time::Duration::from_secs(2),
            execute_sse_once(&OpenStream(keepalives), &request(), started, &mut |chunk| {
                let finished = chunk == "finish";
                if finished {
                    completions += 1;
                }
                SseAttemptProgress {
                    terminal: finished,
                    await_terminal_usage: finished,
                    ..Default::default()
                }
            }),
        )
        .await
        .unwrap()
        .unwrap();
        assert_eq!(completions, 1);
        assert_eq!(response.attempts, 1);
        assert_eq!(started.elapsed(), FINAL_USAGE_GRACE);
    }
}
