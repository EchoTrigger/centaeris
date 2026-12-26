use super::*;
use crate::model::ModelClientResponse;

async fn attempt(
    api: &WireApi,
    status: u16,
    body: &Value,
    frames: Option<&[Value]>,
) -> (
    Result<ModelClientResponse, ModelClientError>,
    Vec<ModelClientStreamEvent>,
) {
    let transport = MockJsonHttpTransport::with_sse_response_chunks(
        vec![Ok(JsonHttpResponse {
            timings: None,
            status_code: status,
            headers: HashMap::new(),
            body_json: body.to_string(),
        })],
        vec![frames
            .unwrap_or_default()
            .iter()
            .map(Value::to_string)
            .collect()],
    );
    let (client, request) = client_for_protocol(api, &transport);
    let mut events = Vec::new();
    let result = if frames.is_some() {
        client
            .generate_stream(&request, &mut |event| events.push(event))
            .await
    } else {
        client.generate(&request).await
    };
    assert_eq!(transport.take_requests().len(), 1);
    if let Err(error) = &result {
        assert_eq!(error.provider_attempts, 1);
        assert!(!events.iter().any(|event| matches!(
            event,
            ModelClientStreamEvent::ToolCallReady { .. } | ModelClientStreamEvent::Done { .. }
        )));
    }
    (result, events)
}

#[tokio::test]
async fn both_modes_deliver_one_ordered_batch_or_reject_the_entire_batch() {
    for second in ["ok", "missing", "truncated", "duplicate", "non_object"] {
        let args = match second {
            "missing" => "",
            "truncated" => r#"{"path":"unfinished"#,
            "non_object" => "[]",
            _ => r#"{"path":"b"}"#,
        };
        let second_id = if second == "duplicate" { "a" } else { "b" };
        let calls = [("a", r#"{"path":"a"}"#), (second_id, args)];
        let chat =
            calls.map(|(id, args)| json!({"id":id,"function":{"name":"read","arguments":args}}));
        let responses = calls.map(|(id,args)|json!({"type":"function_call","call_id":id,"name":"read","arguments":args}));
        let messages = calls.map(|(id, args)| {
            let mut block = json!({"type":"tool_use","id":id,"name":"read"});
            if !args.is_empty() {
                block["input"] = serde_json::from_str(args).unwrap_or_else(|_| json!(args));
            }
            block
        });
        let snapshot =
            json!({"id":"r","status":"completed","output":responses,"usage":{"output_tokens":2}});
        let chat_body = json!({"choices":[{"finish_reason":"tool_calls","message":{"tool_calls":chat}}],"usage":{"completion_tokens":2}});
        let mut deltas = chat;
        deltas[0]["index"] = json!(0);
        deltas[1]["index"] = json!(1);
        let chat_frames = vec![
            json!({"choices":[{"delta":{"tool_calls":deltas}}]}),
            json!({"choices":[{"finish_reason":"tool_calls","delta":{}}]}),
            json!({"choices":[],"usage":{"completion_tokens":2}}),
        ];
        let responses_frames = vec![json!({"type":"response.completed","response":snapshot})];
        let message_body =
            json!({"content":messages,"stop_reason":"tool_use","usage":{"output_tokens":2}});
        let mut message_frames = vec![
            json!({"type":"message_start","message":{"id":"m","usage":{"output_tokens":2}}}),
            json!({"type":"content_block_start","index":0,"content_block":messages[0]}),
            json!({"type":"content_block_stop","index":0}),
            json!({"type":"content_block_start","index":1,"content_block":{"type":"tool_use","id":second_id,"name":"read","input":{}}}),
            json!({"type":"content_block_delta","index":1,"delta":{"type":"input_json_delta","partial_json":args}}),
        ];
        if second != "missing" {
            message_frames.push(json!({"type":"content_block_stop","index":1}));
        }
        message_frames.extend([
            json!({"type":"message_delta","delta":{"stop_reason":"tool_use"}}),
            json!({"type":"message_stop"}),
        ]);
        for (api, body, frames) in [
            (WireApi::OpenAiChatCompletions, chat_body, chat_frames),
            (WireApi::OpenAiResponses, snapshot, responses_frames),
            (WireApi::AnthropicMessages, message_body, message_frames),
        ] {
            for frames in [None, Some(frames.as_slice())] {
                let (result, events) = attempt(&api, 200, &body, frames).await;
                if second != "ok" {
                    let error = result.expect_err(second);
                    assert_eq!(
                        error.kind,
                        ModelClientErrorKind::InvalidResponse,
                        "{api:?} {second}"
                    );
                    assert!(!error.can_retry_generation());
                    assert_eq!(
                        error.usage.unwrap().output_tokens,
                        Some(2),
                        "{api:?} {second}"
                    );
                    continue;
                }
                let result = result.unwrap().generate_result;
                assert_eq!(
                    result
                        .tool_calls
                        .iter()
                        .map(|call| call.id.as_str())
                        .collect::<Vec<_>>(),
                    ["a", "b"]
                );
                if frames.is_some() {
                    let delivered: Vec<_> = events
                        .iter()
                        .filter_map(|event| match event {
                            ModelClientStreamEvent::ToolCallReady {
                                call_id, args_json, ..
                            } => Some((call_id.as_str(), args_json.as_str())),
                            _ => None,
                        })
                        .collect();
                    assert_eq!(delivered, calls);
                    assert_eq!(
                        events
                            .iter()
                            .filter(|event| matches!(event, ModelClientStreamEvent::Done { .. }))
                            .count(),
                        1
                    );
                    assert!(matches!(
                        events.last(),
                        Some(ModelClientStreamEvent::Done { .. })
                    ));
                }
            }
        }
    }
}

#[tokio::test]
async fn invalid_or_missing_finish_evidence_cannot_commit_tools() {
    for (api, body) in [
        (
            WireApi::OpenAiChatCompletions,
            json!({"choices":[{"message":{"tool_calls":[{"id":"a","function":{"name":"read","arguments":"{}"}}]}}]}),
        ),
        (
            WireApi::OpenAiChatCompletions,
            json!({"choices":[{"finish_reason":"tool_calls","message":{"content":"text"}}]}),
        ),
        (
            WireApi::OpenAiChatCompletions,
            json!({"choices":[{"finish_reason":"stop","message":{"content":"text"}},{"finish_reason":"stop","message":{"content":"extra"}}]}),
        ),
        (
            WireApi::OpenAiResponses,
            json!({"id":"r","output_text":"missing status"}),
        ),
        (
            WireApi::OpenAiResponses,
            json!({"status":"completed","output_text":"missing id"}),
        ),
        (
            WireApi::OpenAiResponses,
            json!({"id":"r","status":"completed","output_text":"text","error":{"code":"server_error"}}),
        ),
        (
            WireApi::OpenAiResponses,
            json!({"id":"r","status":"completed","output":[{"type":"function_call","status":"incomplete","call_id":"a","name":"read","arguments":"{}"}]}),
        ),
        (
            WireApi::AnthropicMessages,
            json!({"stop_reason":"end_turn","content":[{"type":"tool_use","id":"a","name":"read","input":{}}]}),
        ),
    ] {
        let error = attempt(&api, 200, &body, None).await.0.unwrap_err();
        assert_eq!(error.kind, ModelClientErrorKind::InvalidResponse, "{body}");
    }
}

#[tokio::test]
async fn duplicate_or_mismatched_stream_events_cannot_commit_output_or_foreign_usage() {
    let finish = json!({"id":"a","choices":[{"delta":{"content":"ok"},"finish_reason":"stop"}]});
    let start = json!({"type":"message_start","message":{"id":"a","usage":{"output_tokens":2}}});
    let created =
        json!({"type":"response.created","response":{"id":"a","usage":{"output_tokens":2}}});
    for (api, frames) in [
        (WireApi::OpenAiChatCompletions, vec![finish.clone(), finish]),
        (
            WireApi::OpenAiChatCompletions,
            vec![
                json!({"id":"a","choices":[{"delta":{"content":"draft"}}],"usage":{"completion_tokens":2}}),
                json!({"id":"b","choices":[{"delta":{},"finish_reason":"stop"}],"usage":{"completion_tokens":999}}),
            ],
        ),
        (
            WireApi::OpenAiResponses,
            vec![created.clone(), created.clone()],
        ),
        (
            WireApi::OpenAiResponses,
            vec![
                created.clone(),
                json!({"type":"response.completed","response":{"id":"b","status":"completed","output_text":"ignored","usage":{"output_tokens":999}}}),
            ],
        ),
        (
            WireApi::OpenAiResponses,
            vec![
                created,
                json!({"type":"response.output_text.delta","response_id":"b","delta":"foreign"}),
            ],
        ),
        (
            WireApi::AnthropicMessages,
            vec![start.clone(), start.clone()],
        ),
        (
            WireApi::AnthropicMessages,
            vec![
                start,
                json!({"type":"message_delta","message_id":"b","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":999}}),
            ],
        ),
    ] {
        let error = attempt(&api, 200, &Value::Null, Some(&frames))
            .await
            .0
            .unwrap_err();
        assert_eq!(error.kind, ModelClientErrorKind::InvalidResponse);
        if frames[0].get("choices").is_none() || frames[0].get("usage").is_some() {
            assert_eq!(error.usage.unwrap().output_tokens, Some(2));
        }
    }
}

#[tokio::test]
async fn only_unmetered_http_429_allows_the_host_to_retry() {
    for api in [
        WireApi::OpenAiChatCompletions,
        WireApi::OpenAiResponses,
        WireApi::AnthropicMessages,
    ] {
        for status in [429, 500] {
            for reported in [false, true] {
                let mut body = json!({"error":{"message":"busy"}});
                if reported {
                    body["usage"] = json!({"completion_tokens":2,"output_tokens":2});
                }
                for frames in [None, Some([].as_slice())] {
                    let error = attempt(&api, status, &body, frames).await.0.unwrap_err();
                    assert_eq!(error.can_retry_generation(), status == 429 && !reported);
                    assert_eq!(error.retryable, error.can_retry_generation());
                    assert_eq!(
                        error.usage.and_then(|usage| usage.output_tokens),
                        reported.then_some(2)
                    );
                }
            }
        }
    }
}

#[tokio::test]
async fn chat_text_only_json_accepts_a_missing_finish_reason_and_uses_the_request_header() {
    let transport = MockJsonHttpTransport::with_response(Ok(JsonHttpResponse {
        timings: None,
        status_code: 200,
        headers: HashMap::from([("x-request-id".to_string(), "req_123".to_string())]),
        body_json: json!({"choices":[{"message":{"content":"answer"}}]}).to_string(),
    }));
    let (client, request) = client_for_protocol(&WireApi::OpenAiChatCompletions, transport);
    let response = client.generate(&request).await.unwrap();
    assert_eq!(response.provider_request_id.as_deref(), Some("req_123"));
    assert_eq!(response.generate_result.content, "answer");
}

#[tokio::test]
async fn response_preview_cannot_supply_or_override_a_terminal_answer() {
    for text in ["", "final"] {
        let frames = [
            json!({"type":"response.output_text.delta","delta":"draft"}),
            json!({"type":"response.completed","response":{"id":"r","status":"completed","output_text":text,
                "output":[{"type":"reasoning","text":"private","encrypted_content":"private"}]}}),
        ];
        let (result, events) =
            attempt(&WireApi::OpenAiResponses, 200, &Value::Null, Some(&frames)).await;
        if text.is_empty() {
            assert_eq!(
                result.unwrap_err().kind,
                ModelClientErrorKind::EmptyFinalResponse
            );
        } else {
            assert_eq!(result.unwrap().generate_result.content, "final");
            assert!(events.iter().any(|event|matches!(event,ModelClientStreamEvent::ReplaceContent {content} if content=="final")));
        }
        assert!(!events.iter().any(|event| matches!(event,
            ModelClientStreamEvent::Reasoning {text} if text.contains("private")
        )));
    }
}

#[tokio::test]
async fn responses_do_not_commit_items_dropped_or_changed_by_the_terminal_snapshot() {
    let item =
        json!({"id":"i1","type":"function_call","call_id":"a","name":"read","arguments":"{}"});
    for other in [
        json!({"type":"response.output_item.added","item":{"id":"i2","type":"function_call","call_id":"b","name":"read","arguments":"{"}}),
        json!({"type":"response.output_item.done","item":{"id":"i2","type":"function_call","call_id":"b","name":"read","arguments":"{}"}}),
        json!({"type":"response.output_item.done","item":item}),
    ] {
        let frames = [
            json!({"type":"response.output_item.done","item":item}),
            other,
            json!({"type":"response.completed","response":{"id":"r","status":"completed","output":[item]}}),
        ];
        let (result, _) =
            attempt(&WireApi::OpenAiResponses, 200, &Value::Null, Some(&frames)).await;
        assert_eq!(
            result.unwrap_err().kind,
            ModelClientErrorKind::InvalidResponse
        );
    }
    let mut changed = item.clone();
    changed["name"] = json!("write");
    let frames = [
        json!({"type":"response.output_item.done","item":item}),
        json!({"type":"response.completed","response":{"id":"r","status":"completed","output":[changed]}}),
    ];
    let (result, _) = attempt(&WireApi::OpenAiResponses, 200, &Value::Null, Some(&frames)).await;
    assert_eq!(
        result.unwrap_err().kind,
        ModelClientErrorKind::InvalidResponse
    );
}

struct SuspendedStream(Vec<Value>);

impl JsonHttpTransport for SuspendedStream {
    fn execute_json<'a>(&'a self, _request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        panic!("expected streaming generation")
    }
    fn execute_sse<'a>(
        &'a self,
        _request: &'a JsonHttpRequest,
        on_data: &'a mut (dyn FnMut(String) -> ControlFlow<()> + Send),
    ) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            for frame in &self.0 {
                if on_data(frame.to_string()).is_break() {
                    return Ok(JsonHttpResponse {
                        timings: None,
                        status_code: 200,
                        headers: HashMap::new(),
                        body_json: String::new(),
                    });
                }
            }
            std::future::pending().await
        })
    }
}

#[tokio::test]
async fn cancellation_keeps_observed_usage_without_committing_the_stream() {
    for (api, frame) in [
        (
            WireApi::OpenAiChatCompletions,
            json!({"id":"a","choices":[{"delta":{"content":"draft"}}],"usage":{"completion_tokens":2}}),
        ),
        (
            WireApi::OpenAiResponses,
            json!({"type":"response.in_progress","response":{"id":"a","usage":{"output_tokens":2}}}),
        ),
        (
            WireApi::AnthropicMessages,
            json!({"type":"message_start","message":{"id":"a","usage":{"output_tokens":2}}}),
        ),
    ] {
        let (client, request) = client_for_protocol(&api, SuspendedStream(vec![frame]));
        let mut events = Vec::new();
        {
            let mut sink = |event| events.push(event);
            let generation = client.generate_stream(&request, &mut sink);
            tokio::select! {
                biased;
                result=generation=>panic!("stream unexpectedly settled: {result:?}"),
                _=std::future::ready(())=>{}
            }
        }
        assert!(events.iter().any(|event|matches!(event,ModelClientStreamEvent::Usage {usage} if usage.output_tokens==Some(2))));
        assert!(!events.iter().any(|event| matches!(
            event,
            ModelClientStreamEvent::ToolCallReady { .. } | ModelClientStreamEvent::Done { .. }
        )));
    }
}

#[tokio::test]
async fn chat_tool_batches_reject_non_text_or_malformed_content_parts() {
    let tool = json!({"index":0,"id":"a","function":{"name":"read","arguments":"{}"}});
    for part in [
        json!({"type":"reasoning","text":"private"}),
        json!({"type":"text","text":42}),
    ] {
        let message = json!({"content":[part],"tool_calls":[tool]});
        let body = json!({"choices":[{"message":message,"finish_reason":"tool_calls"}],"usage":{"completion_tokens":2}});
        let frames = [
            json!({"choices":[{"delta":message,"finish_reason":"tool_calls"}],"usage":{"completion_tokens":2}}),
        ];
        for frames in [None, Some(frames.as_slice())] {
            let (result, events) =
                attempt(&WireApi::OpenAiChatCompletions, 200, &body, frames).await;
            let error = result.expect_err("invalid content cannot commit a tool batch");
            assert_eq!(error.kind, ModelClientErrorKind::InvalidResponse);
            assert_eq!(error.usage.unwrap().output_tokens, Some(2));
            assert!(!events
                .iter()
                .any(|event| matches!(event, ModelClientStreamEvent::Token { .. })));
        }
    }
}

#[tokio::test]
async fn responses_error_without_a_repeated_id_keeps_the_active_attempts_usage() {
    for fault in [
        json!({"type":"error","code":"server_error","usage":{"output_tokens":2}}),
        json!({"type":"response.failed","response":{"status":"failed","error":{"code":"server_error"},"usage":{"output_tokens":2}}}),
    ] {
        let frames = [
            json!({"type":"response.created","response":{"id":"a","usage":{"input_tokens":8}}}),
            fault,
        ];
        let (result, events) =
            attempt(&WireApi::OpenAiResponses, 200, &Value::Null, Some(&frames)).await;
        let error = result.unwrap_err();
        assert_eq!(error.kind, ModelClientErrorKind::ProviderUnavailable);
        let usage = error.usage.unwrap();
        assert_eq!(
            (usage.input_tokens, usage.output_tokens),
            (Some(8), Some(2))
        );
        assert!(
            matches!(events.last(),Some(ModelClientStreamEvent::Usage {usage:last}) if last==usage.as_ref())
        );
    }
}

#[tokio::test]
async fn anthropic_message_stop_finishes_before_a_comment_or_a_stalled_connection() {
    for with_tool in [false, true] {
        let (block, reason) = if with_tool {
            (
                json!({"type":"tool_use","id":"call","name":"read","input":{"path":"a"}}),
                "tool_use",
            )
        } else {
            (json!({"type":"text","text":"answer"}), "end_turn")
        };
        for comment in [false, true] {
            let mut frames = vec![
                json!({"type":"message_start","message":{"id":"a","usage":{"input_tokens":8}}}),
                json!({"type":"content_block_start","index":0,"content_block":block}),
                json!({"type":"content_block_stop","index":0}),
                json!({"type":"message_delta","delta":{"stop_reason":reason},"usage":{"output_tokens":2}}),
                json!({"type":"message_stop"}),
            ];
            if comment {
                frames.push(json!({"type":MODEL_PROVIDER_WAITING_STREAM_EVENT_TYPE,"processState":RuntimeProcessState::ProviderWaiting.as_str()}));
            }
            let (client, request) =
                client_for_protocol(&WireApi::AnthropicMessages, SuspendedStream(frames));
            let mut events = Vec::new();
            let result = {
                let mut sink = |event| events.push(event);
                tokio::select! {
                    biased;
                    result=client.generate_stream(&request,&mut sink)=>result.unwrap(),
                    _=std::future::ready(())=>panic!("message_stop must finish before EOF")
                }
            };
            assert_eq!(result.generate_result.usage.output_tokens, Some(2));
            assert_eq!(
                result.generate_result.tool_calls.len(),
                usize::from(with_tool)
            );
            assert_eq!(
                result.generate_result.content,
                if with_tool { "" } else { "answer" }
            );
            assert_eq!(
                events
                    .iter()
                    .filter(|event| matches!(event, ModelClientStreamEvent::ToolCallReady { .. }))
                    .count(),
                usize::from(with_tool)
            );
            assert!(matches!(
                events.last(),
                Some(ModelClientStreamEvent::Done { .. })
            ));
            assert!(!events.iter().any(|event| matches!(
                event,
                ModelClientStreamEvent::Status {
                    process_state: RuntimeProcessState::ProviderWaiting,
                    ..
                }
            )));
        }
    }
}

#[tokio::test]
async fn quota_unknown_codes_and_malformed_usage_block_rate_limit_replay() {
    for api in [
        WireApi::OpenAiChatCompletions,
        WireApi::OpenAiResponses,
        WireApi::AnthropicMessages,
    ] {
        let malformed = if api == WireApi::OpenAiChatCompletions {
            json!({"prompt_tokens":"bad","completion_tokens":2})
        } else {
            json!({"input_tokens":"bad","output_tokens":2})
        };
        for (body, allowed, output) in [
            (json!({"error":{"code":"rate_limit_exceeded"}}), true, None),
            (
                json!({"type":"error","error":{"type":"rate_limit_error"}}),
                true,
                None,
            ),
            (json!({"error":{"code":"insufficient_quota"}}), false, None),
            (json!({"error":{"type":"insufficient_quota"}}), false, None),
            (json!({"error":{"code":"unrecognised"}}), false, None),
            (json!({"error":{"code":42}}), false, None),
            (
                json!({"error":{"code":"rate_limit_exceeded"},"usage":malformed}),
                false,
                Some(2),
            ),
            (
                json!({"error":{"code":"rate_limit_exceeded"},"usage":{"unknown_tokens":1}}),
                false,
                None,
            ),
            (json!({"usage":{"input_tokens":"bad"}}), false, None),
            (json!({"usage":"invalid"}), false, None),
        ] {
            for frames in [None, Some([].as_slice())] {
                let error = attempt(&api, 429, &body, frames).await.0.unwrap_err();
                assert_eq!(error.kind, ModelClientErrorKind::ProviderBusyOrRateLimited);
                assert_eq!(error.delivery, ModelDelivery::Rejected);
                assert_eq!(error.retryable, allowed, "{api:?} {body}");
                assert_eq!(error.can_retry_generation(), allowed, "{api:?} {body}");
                assert_eq!(
                    error.usage.as_ref().and_then(|usage| usage.output_tokens),
                    output
                );
                assert!(error.usage.is_none_or(
                    |usage| usage.input_tokens.is_none() && usage.total_tokens.is_none()
                ));
            }
        }
    }
}

#[tokio::test]
async fn malformed_cache_counts_do_not_turn_into_zero_on_anthropic_rejections() {
    for (creation, read, known_creation, known_read, miss) in [
        (json!("bad"), json!(4), None, Some(4), None),
        (json!(3), json!("bad"), Some(3), None, Some(11)),
    ] {
        let body = json!({"usage":{
            "input_tokens":8,"output_tokens":2,
            "cache_creation_input_tokens":creation,"cache_read_input_tokens":read
        }});
        for frames in [None, Some([].as_slice())] {
            let error = attempt(&WireApi::AnthropicMessages, 429, &body, frames)
                .await
                .0
                .unwrap_err();
            assert!(!error.can_retry_generation());
            let usage = error.usage.unwrap();
            assert_eq!(usage.output_tokens, Some(2));
            assert_eq!(usage.cache_creation_input_tokens, known_creation);
            assert_eq!(usage.prompt_cache_hit_tokens, known_read);
            assert_eq!(usage.prompt_cache_miss_tokens, miss);
            assert_eq!((usage.input_tokens, usage.total_tokens), (None, None));
        }
    }
}
