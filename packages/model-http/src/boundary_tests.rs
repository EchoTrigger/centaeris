use super::*;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

const BODY_LIMIT_BYTES: usize = 16 * 1024 * 1024;

fn request(url: String) -> JsonHttpRequest {
    JsonHttpRequest {
        method: "POST".into(),
        url,
        headers: HashMap::from([("x-api-key".into(), "fake-secret".into())]),
        timeout_ms: 5000,
        sse_idle_timeout_ms: 5000,
        body_json: "private-test-body".into(),
    }
}
async fn response_server(status: u16, content_type: &str, body: String, extra: String) -> String {
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let address = listener.local_addr().unwrap();
    let content_type = content_type.to_string();
    tokio::spawn(async move {
        let (mut socket, _) = listener.accept().await.unwrap();
        if !read_model_request(&mut socket).await {
            return;
        }
        let headers = format!("HTTP/1.1 {status} test\r\nContent-Type: {content_type}\r\nConnection: close\r\n{extra}\r\n");
        if socket.write_all(headers.as_bytes()).await.is_ok() {
            let _ = socket.write_all(body.as_bytes()).await;
        }
    });
    format!("http://{address}/model")
}

async fn read_model_request(socket: &mut tokio::net::TcpStream) -> bool {
    let mut wire = Vec::new();
    while !wire.windows(4).any(|bytes| bytes == b"\r\n\r\n") {
        let mut chunk = [0; 1024];
        let count = socket.read(&mut chunk).await.unwrap();
        if count == 0 {
            return false;
        }
        wire.extend_from_slice(&chunk[..count]);
    }
    let header_end = wire
        .windows(4)
        .position(|bytes| bytes == b"\r\n\r\n")
        .unwrap()
        + 4;
    let content_length = String::from_utf8_lossy(&wire[..header_end])
        .lines()
        .filter_map(|line| line.split_once(':'))
        .find(|(name, _)| name.eq_ignore_ascii_case("content-length"))
        .map(|(_, value)| value.trim().parse::<usize>().unwrap())
        .unwrap_or(0);
    while wire.len() < header_end + content_length {
        let mut chunk = [0; 1024];
        let count = socket.read(&mut chunk).await.unwrap();
        if count == 0 {
            return false;
        }
        wire.extend_from_slice(&chunk[..count]);
    }
    true
}

#[tokio::test]
async fn a_received_post_is_not_resent_when_the_response_is_lost() {
    for stream in [false, true] {
        let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = listener.local_addr().unwrap();
        let server = tokio::spawn(async move {
            let (mut socket, _) = listener.accept().await.unwrap();
            assert!(read_model_request(&mut socket).await);
            drop(socket);
            assert!(
                tokio::time::timeout(Duration::from_millis(250), listener.accept())
                    .await
                    .is_err()
            );
        });
        let transport =
            ReqwestJsonHttpTransport::for_session("lost-response", "test", build_model_http_client)
                .unwrap();
        let req = request(format!("http://{address}/v1/chat/completions"));
        let result = if stream {
            transport
                .execute_sse(&req, &mut |_| ControlFlow::Continue(()))
                .await
        } else {
            transport.execute_json(&req).await
        };
        assert!(result.is_err());
        server.await.unwrap();
    }
}

#[tokio::test]
async fn responses_adapter_completes_without_http_body_eof() {
    use centaeris_core::model::prepared_prompt::{
        ModelMessageRoleV1, ModelMessageV1, PreparedPromptV1,
    };
    use centaeris_core::model::{
        AuthSpec, ModelClient, ModelClientRequest, ModelClientStreamEvent, ModelProviderRegistry,
        ModelSessionConfig, OpenAiResponsesModelClient,
    };
    use centaeris_core::tool::ModelToolChoice;

    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let endpoint = format!("http://{}/model", listener.local_addr().unwrap());
    let (release, released) = tokio::sync::oneshot::channel::<()>();
    let server = tokio::spawn(async move {
        let (mut socket, _) = listener.accept().await.unwrap();
        assert!(read_model_request(&mut socket).await);
        let body = concat!(
            "data: {\"type\":\"response.output_text.delta\",\"delta\":\"ok\"}\n\n",
            "data: {\"type\":\"response.completed\",\"response\":{\"id\":\"direct-fixture\",",
            "\"status\":\"completed\",\"output_text\":\"ok\",\"usage\":{\"input_tokens\":8,",
            "\"output_tokens\":2,\"total_tokens\":10}}}\n\n",
        );
        let wire = format!(
            "HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nTransfer-Encoding: chunked\r\n\r\n{:x}\r\n{body}\r\n",
            body.len()
        );
        socket.write_all(wire.as_bytes()).await.unwrap();
        // Hold the socket open without the terminating HTTP chunk until the client returns.
        tokio::select! {
            biased;
            second = listener.accept() => panic!("unexpected second dispatch: {second:?}"),
            _ = released => {}
        }
    });
    let mut providers = ModelProviderRegistry::new();
    let mut fixture = providers.get("openai.default").unwrap().clone();
    fixture.provider_key = "fixture.responses".into();
    fixture.auth = AuthSpec::None;
    fixture.env_http_headers.clear();
    fixture.default_max_retries = Some(0);
    let provider_id = fixture.provider_key.clone();
    let provider_kind = fixture.provider_kind.clone();
    providers.insert_user_defined(fixture);

    let session_id = "direct-session";
    let transport = ReqwestJsonHttpTransport::for_session(session_id, &provider_id, || {
        reqwest::Client::builder()
            .no_proxy()
            .build()
            .map_err(|error| error.to_string())
    })
    .expect("construct direct model transport");
    let request = ModelClientRequest {
        session_id: session_id.into(),
        turn_id: "direct-turn".into(),
        loop_index: 0,
        provider_prompt_cache_key: None,
        provider_prompt_cache_retention: None,
        system_prompt_manifest_json: None,
        compression_stats_json: None,
        context_token_estimate: 8,
        prepared_prompt: PreparedPromptV1::new(
            None,
            vec![ModelMessageV1 {
                message_id: "message".into(),
                role: ModelMessageRoleV1::User,
                content: "Reply with ok.".into(),
                tool_calls: Vec::new(),
                tool_call_id: None,
                reasoning_content: None,
            }],
            Vec::new(),
            ModelToolChoice::None,
            64,
        )
        .expect("prepare fixture prompt"),
        session_config: ModelSessionConfig {
            provider_kind,
            provider_id,
            model: "fixture-model".into(),
            api_base: Some(endpoint),
            ..ModelSessionConfig::default()
        },
    };
    let client = OpenAiResponsesModelClient::new(providers, transport);
    let mut events = Vec::new();
    let result = tokio::time::timeout(
        Duration::from_secs(2),
        client.generate_stream(&request, &mut |event| events.push(event)),
    )
    .await;
    drop(release);
    tokio::time::timeout(Duration::from_secs(2), server)
        .await
        .expect("loopback response server did not finish")
        .unwrap();
    let response = result
        .expect("completed SSE frame must return while the HTTP body is open")
        .expect("stream from the local provider fixture");

    assert_eq!(
        response.provider_request_id.as_deref(),
        Some("direct-fixture")
    );
    assert_eq!(response.provider_attempts, 1);
    assert_eq!(response.generate_result.content, "ok");
    assert_eq!(response.generate_result.usage.input_tokens, Some(8));
    assert_eq!(response.generate_result.usage.total_tokens, Some(10));
    let timings = response.request_timings.unwrap();
    assert_eq!(timings.attempts.len(), 1);
    assert_eq!(timings.attempts[0].status_code, Some(200));
    let transport_timings = timings.attempts[0].transport.unwrap();
    let first_event_ms = transport_timings.first_event_ms.unwrap();
    assert!(transport_timings.headers_wait_ms <= first_event_ms);
    assert!(first_event_ms <= transport_timings.total_ms);
    let text: Vec<_> = events
        .iter()
        .filter_map(|event| match event {
            ModelClientStreamEvent::Token { content } => Some(content.as_str()),
            _ => None,
        })
        .collect();
    assert_eq!(text, ["ok"]);
    assert_eq!(
        events
            .iter()
            .filter(|event| matches!(event, ModelClientStreamEvent::Done { .. }))
            .count(),
        1,
    );
}

#[tokio::test]
async fn redirects_never_reach_another_server_with_model_credentials() {
    for status in [302, 307, 308] {
        for streaming in [false, true] {
            let target = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = target.local_addr().unwrap();
            let url = response_server(
                status,
                "text/plain",
                "redirect".into(),
                format!("Location: http://{address}/capture\r\n"),
            )
            .await;
            let transport = ReqwestJsonHttpTransport::for_session(
                "test-session",
                "opencode-go.default",
                build_model_http_client,
            )
            .unwrap();
            let req = request(url);
            // Observe the forbidden connection directly, rather than inferring it
            // from a short response deadline (which can include admission wait).
            let exchange = async {
                if streaming {
                    transport
                        .execute_sse(&req, &mut |_| ControlFlow::Continue(()))
                        .await
                } else {
                    transport.execute_json(&req).await
                }
            };
            let result = tokio::time::timeout(Duration::from_secs(5), async {
                tokio::select! {
                    biased;
                    connection = target.accept() => {
                        panic!("redirect connected to target: status={status}, streaming={streaming}, connection={connection:?}");
                    }
                    response = exchange => response,
                }
            })
            .await
            .unwrap_or_else(|_| panic!("model response hung: status={status}, streaming={streaming}"))
            .unwrap_or_else(|error| panic!("model response failed: status={status}, streaming={streaming}, error={error}"));
            assert_eq!(result.status_code, status);
            assert_eq!(result.body_json, "redirect");
            assert!(
                tokio::time::timeout(Duration::from_millis(20), target.accept())
                    .await
                    .is_err(),
                "redirect target received a connection"
            );
        }
    }
}

#[tokio::test]
async fn sse_non_success_status_preserves_error_body() {
    for status in [302, 307, 308, 400, 429, 500] {
        let url =
            response_server(status, "text/plain", "upstream error".into(), String::new()).await;
        let response = execute_sse_async(reqwest::Client::new(), request(url), &mut |_| {
            panic!("error response is not an event")
        })
        .await
        .unwrap();
        assert_eq!(response.status_code, status);
        assert_eq!(response.body_json, "upstream error");
    }
}

#[tokio::test]
async fn sse_success_requires_event_stream_media_type() {
    for content_type in ["text/html", "application/json", "text/event-streamish"] {
        let url = response_server(200, content_type, "data: bad\n\n".into(), String::new()).await;
        assert!(
            execute_sse_async(reqwest::Client::new(), request(url), &mut |_| {
                ControlFlow::Continue(())
            })
            .await
            .unwrap_err()
            .to_string()
            .contains("Content-Type")
        );
    }
    let url = response_server(
        200,
        "text/event-stream; charset=utf-8",
        "data: good\n\n".into(),
        String::new(),
    )
    .await;
    let mut events = Vec::new();
    execute_sse_async(reqwest::Client::new(), request(url), &mut |event| {
        events.push(event);
        ControlFlow::Continue(())
    })
    .await
    .unwrap();
    assert_eq!(events, ["good"]);
}

#[tokio::test]
async fn model_json_and_sse_error_bodies_are_bounded() {
    for streaming in [false, true] {
        for bytes in [BODY_LIMIT_BYTES, BODY_LIMIT_BYTES + 1] {
            let url = response_server(
                if streaming { 500 } else { 200 },
                "application/json",
                "x".repeat(bytes),
                String::new(),
            )
            .await;
            let result = if streaming {
                execute_sse_async(reqwest::Client::new(), request(url), &mut |_| {
                    ControlFlow::Continue(())
                })
                .await
            } else {
                execute_json_async(reqwest::Client::new(), request(url)).await
            };
            if bytes == BODY_LIMIT_BYTES {
                assert_eq!(result.unwrap().body_json.len(), bytes);
            } else {
                let error = match result {
                    Err(error) => error,
                    Ok(_) => panic!("oversized body must be rejected"),
                };
                assert!(error.to_string().contains("body exceeds"));
            }
        }
    }
}

#[tokio::test]
async fn declared_oversized_body_is_rejected_without_waiting_for_body_bytes() {
    let url = response_server(
        200,
        "application/json",
        String::new(),
        format!("Content-Length: {}\r\n", BODY_LIMIT_BYTES + 1),
    )
    .await;
    let error = execute_json_async(reqwest::Client::new(), request(url))
        .await
        .unwrap_err();
    assert!(error.to_string().contains("body exceeds"));
}

#[test]
fn sse_limits_unterminated_lines() {
    let mut decoder = SseDecoder::default();
    assert!(decoder
        .push(&vec![b'x'; 16 * 1024 * 1024 + 1], &mut |_| {
            ControlFlow::Continue(())
        })
        .unwrap_err()
        .to_string()
        .contains("body exceeds"));
}

#[test]
fn sse_limits_multiline_event_without_blank_delimiter() {
    let mut decoder = SseDecoder::default();
    let line = format!("data: {}\n", "x".repeat(64 * 1024));
    let mut result = Ok(ControlFlow::Continue(()));
    for _ in 0..257 {
        result = decoder.push(line.as_bytes(), &mut |_| ControlFlow::Continue(()));
        if result.is_err() {
            break;
        }
    }
    assert!(result.unwrap_err().to_string().contains("body exceeds"));
}

#[test]
fn sse_ignores_one_leading_bom_at_every_byte_split() {
    let wire = "\u{feff}data: hello\n\n".as_bytes();
    for split in 0..=wire.len() {
        let mut decoder = SseDecoder::default();
        let mut events = Vec::new();
        let mut on_data = |event| {
            events.push(event);
            ControlFlow::Continue(())
        };
        assert!(decoder
            .push(&wire[..split], &mut on_data)
            .unwrap()
            .is_continue());
        assert!(decoder
            .push(&wire[split..], &mut on_data)
            .unwrap()
            .is_continue());
        decoder.finish().unwrap();
        assert_eq!(events, ["hello"], "split={split}");
    }
}

fn push_line_with_split_delimiters(
    decoder: &mut SseDecoder,
    line: &[u8],
    delimiter: &str,
    on_data: &mut (dyn FnMut(String) -> ControlFlow<()> + Send),
) -> Result<(), TransportError> {
    for chunk in line.chunks(4093) {
        assert!(decoder.push(chunk, on_data)?.is_continue());
    }
    for byte in delimiter.as_bytes() {
        assert!(decoder
            .push(std::slice::from_ref(byte), on_data)?
            .is_continue());
    }
    Ok(())
}

#[test]
fn sse_accepts_exact_line_budget_and_rejects_overflow_with_split_delimiters() {
    for delimiter in ["\n", "\r\n", "\r"] {
        for line_bytes in [BODY_LIMIT_BYTES, BODY_LIMIT_BYTES + 1] {
            let line = format!("data: {}", "x".repeat(line_bytes - "data: ".len()));
            let mut decoder = SseDecoder::default();
            let mut delivered = 0;
            let mut on_data = |event: String| {
                assert_eq!(event.len(), line_bytes - "data: ".len());
                delivered += 1;
                ControlFlow::Continue(())
            };
            let result = push_line_with_split_delimiters(
                &mut decoder,
                line.as_bytes(),
                delimiter,
                &mut on_data,
            )
            .and_then(|()| {
                push_line_with_split_delimiters(&mut decoder, b"", delimiter, &mut on_data)
            })
            .and_then(|()| decoder.finish());
            if line_bytes == BODY_LIMIT_BYTES {
                result.unwrap();
                assert_eq!(delivered, 1, "delimiter={delimiter:?}");
            } else {
                assert!(result.unwrap_err().to_string().contains("body exceeds"));
                assert_eq!(delivered, 0, "oversized line must never be delivered");
            }
        }
    }
}

#[test]
fn sse_accepts_exact_multiline_event_budget_and_rejects_overflow_before_delivery() {
    let first_data_bytes = BODY_LIMIT_BYTES / 2;
    let first_line = format!("data: {}", "x".repeat(first_data_bytes));
    for delimiter in ["\n", "\r\n", "\r"] {
        for event_bytes in [BODY_LIMIT_BYTES, BODY_LIMIT_BYTES + 1] {
            // One decoded joining newline is included in the event budget.
            let second_line = format!("data: {}", "y".repeat(event_bytes - first_data_bytes - 1));
            let mut decoder = SseDecoder::default();
            let mut delivered = 0;
            let mut on_data = |event: String| {
                assert_eq!(event.len(), event_bytes);
                assert_eq!(event.as_bytes()[first_data_bytes], b'\n');
                delivered += 1;
                ControlFlow::Continue(())
            };
            let result = push_line_with_split_delimiters(
                &mut decoder,
                first_line.as_bytes(),
                delimiter,
                &mut on_data,
            )
            .and_then(|()| {
                push_line_with_split_delimiters(
                    &mut decoder,
                    second_line.as_bytes(),
                    delimiter,
                    &mut on_data,
                )
            })
            .and_then(|()| {
                push_line_with_split_delimiters(&mut decoder, b"", delimiter, &mut on_data)
            })
            .and_then(|()| decoder.finish());
            if event_bytes == BODY_LIMIT_BYTES {
                result.unwrap();
                assert_eq!(delivered, 1, "delimiter={delimiter:?}");
            } else {
                assert!(result.unwrap_err().to_string().contains("body exceeds"));
                assert_eq!(delivered, 0, "oversized event must never be delivered");
            }
        }
    }
}

#[test]
fn sse_allows_cumulative_stream_larger_than_individual_event_budget() {
    let event_bytes = 5 * 1024 * 1024;
    let line = format!("data: {}", "x".repeat(event_bytes));
    let mut decoder = SseDecoder::default();
    let mut delivered_bytes = 0;
    let mut delivered_events = 0;
    for _ in 0..4 {
        let mut on_data = |event: String| {
            assert_eq!(event.len(), event_bytes);
            delivered_bytes += event.len();
            delivered_events += 1;
            ControlFlow::Continue(())
        };
        push_line_with_split_delimiters(&mut decoder, line.as_bytes(), "\r\n", &mut on_data)
            .unwrap();
        push_line_with_split_delimiters(&mut decoder, b"", "\r\n", &mut on_data).unwrap();
    }
    decoder.finish().unwrap();
    assert_eq!(delivered_events, 4);
    assert_eq!(delivered_bytes, 20 * 1024 * 1024);
    assert!(delivered_bytes > BODY_LIMIT_BYTES);
}
#[tokio::test(start_paused = true)]
async fn callback_stop_skips_remaining_bytes_in_the_same_sse_chunk() {
    let chunks = futures::stream::once(async { Ok(b"data: complete\n\ndata: \xff\n\n") })
        .chain(futures::stream::pending());
    let mut events = Vec::new();
    read_sse_chunks(chunks, 150, &mut |event| {
        events.push(event);
        ControlFlow::Break(())
    })
    .await
    .expect("a callback stop skips malformed data after the accepted event");
    assert_eq!(events, ["complete"]);
}

#[tokio::test(start_paused = true)]
async fn callback_stop_does_not_wait_for_an_optional_lf_after_cr() {
    let chunks =
        futures::stream::iter([Ok("data: complete\r"), Ok("\r")]).chain(futures::stream::pending());
    let mut events = Vec::new();
    read_sse_chunks(chunks, 150, &mut |event| {
        events.push(event);
        ControlFlow::Break(())
    })
    .await
    .expect("bare CR completes the frame before the next body read");
    assert_eq!(events, ["complete"]);
}

#[tokio::test(start_paused = true)]
async fn done_without_eof_keeps_existing_idle_timeout_contract() {
    let chunks =
        futures::stream::once(async { Ok("data: [DONE]\n\n") }).chain(futures::stream::pending());
    let error = read_sse_chunks(chunks, 150, &mut |_| panic!("DONE is not data"))
        .await
        .unwrap_err();
    assert!(error.to_string().contains("idle timeout"));
}

#[tokio::test]
async fn transport_timings_distinguish_headers_sse_events_and_body_completion() {
    let url = response_server(
        200,
        "text/event-stream",
        ": waiting\ndata: hello\n\n".into(),
        String::new(),
    )
    .await;
    let mut events = Vec::new();
    let response = execute_sse_async(
        reqwest::Client::builder().no_proxy().build().unwrap(),
        request(url),
        &mut |event| {
            events.push(event);
            ControlFlow::Continue(())
        },
    )
    .await
    .unwrap();
    let timings = response
        .timings
        .expect("real HTTP response has observations");
    assert!(timings.headers_wait_ms <= timings.first_event_ms.unwrap());
    assert!(timings.first_event_ms.unwrap() <= timings.total_ms);
    assert_eq!(
        timings.response_body_ms,
        timings.total_ms - timings.headers_wait_ms
    );
    assert_eq!(events.len(), 2, "comment is an event, not model text");
    let url = response_server(200, "application/json", "{}".into(), String::new()).await;
    let response = execute_json_async(
        reqwest::Client::builder().no_proxy().build().unwrap(),
        request(url),
    )
    .await
    .unwrap();
    assert!(response.timings.unwrap().first_event_ms.is_none());
}
