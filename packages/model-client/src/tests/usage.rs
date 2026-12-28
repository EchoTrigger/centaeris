use super::*;
use centaeris_core::runtime::contracts::ProviderTokenUsageV1;

fn http(status_code: u16, body: Value) -> JsonHttpResponse {
    JsonHttpResponse {
        timings: None,
        status_code,
        headers: HashMap::new(),
        body_json: body.to_string(),
    }
}

async fn generate(
    api: &WireApi,
    response: Result<JsonHttpResponse, TransportError>,
    frames: Option<Vec<Value>>,
) -> Result<ModelClientResponse, ModelClientError> {
    let streaming = frames.is_some();
    let transport = MockJsonHttpTransport::with_sse_response_chunks(
        vec![response],
        vec![frames
            .unwrap_or_default()
            .into_iter()
            .map(|frame| frame.to_string())
            .collect()],
    );
    let (client, request) = client_for_protocol(api, transport);
    if !streaming {
        return client.generate(&request).await;
    }
    let mut latest = None;
    let result = client
        .generate_stream(&request, &mut |event| {
            if let ModelClientStreamEvent::Usage { usage } = event {
                latest = Some(usage);
            }
        })
        .await;
    let usage = match &result {
        Ok(response) => Some(&response.generate_result.usage),
        Err(error) => error.usage.as_deref(),
    };
    assert_eq!(latest.as_ref(), usage, "{api:?} cancellation snapshot");
    result
}

#[tokio::test]
async fn openai_preserves_independent_counts_and_details_on_success_and_truncation() {
    for (output, total, written) in [
        (Some(2), Some(12), None),
        (Some(0), Some(12), None),
        (None, Some(12), None),
        (Some(2), None, None),
        (Some(2), Some(12), Some(0)),
        (Some(2), Some(12), Some(2)),
    ] {
        let mut details = json!({"cached_tokens":3});
        if let Some(count) = written {
            details["cache_write_tokens"] = json!(count);
        }
        let expected = ProviderTokenUsageV1 {
            input_tokens: Some(8),
            output_tokens: output,
            total_tokens: total,
            prompt_cache_hit_tokens: Some(3),
            prompt_cache_miss_tokens: Some(5),
            cache_creation_input_tokens: written,
            reasoning_tokens: output.map(|n| n.min(1)),
        };
        for capped in [false, true] {
            let finish = if capped { "length" } else { "stop" };
            let status = if capped { "incomplete" } else { "completed" };
            let chat_usage = json!({
                "prompt_tokens":8, "completion_tokens":output, "total_tokens":total,
                "prompt_tokens_details":details,
                "completion_tokens_details":{"reasoning_tokens":expected.reasoning_tokens}
            });
            let responses = json!({
                "id":"r", "status":status, "output_text":"ok",
                "incomplete_details":capped.then(||json!({"reason":"max_output_tokens"})),
                "usage":{
                    "input_tokens":8, "output_tokens":output, "total_tokens":total,
                    "input_tokens_details":details,
                    "output_tokens_details":{"reasoning_tokens":expected.reasoning_tokens}
                }
            });
            for (api, body, frames) in [
                (
                    WireApi::OpenAiChatCompletions,
                    json!({"choices":[{"message":{"content":"ok"},"finish_reason":finish}],"usage":chat_usage}),
                    vec![
                        json!({"choices":[{"delta":{"content":"ok"}}],"usage":{"prompt_tokens":8}}),
                        json!({"choices":[{"delta":{},"finish_reason":finish}]}),
                        json!({"choices":[],"usage":chat_usage}),
                    ],
                ),
                (
                    WireApi::OpenAiResponses,
                    responses.clone(),
                    vec![json!({"type":format!("response.{status}"),"response":responses})],
                ),
            ] {
                for frames in [None, Some(frames)] {
                    let result = generate(&api, Ok(http(200, body.clone())), frames).await;
                    let usage = if capped {
                        let error = result.unwrap_err();
                        assert!(error.kind.is_output_token_limit());
                        *error.usage.unwrap()
                    } else {
                        let result = result.unwrap().generate_result;
                        assert_eq!(result.content, "ok");
                        result.usage
                    };
                    assert_eq!(usage, expected, "{api:?}");
                    assert_eq!(
                        usage.has_inconsistent_total(),
                        output.is_some() && total.is_some()
                    );
                }
            }
        }
    }
}

#[tokio::test]
async fn openai_writes_require_the_native_input_detail_and_block_rate_limit_replay() {
    for (api, input, other) in [
        (
            WireApi::OpenAiChatCompletions,
            "prompt_tokens_details",
            "input_tokens_details",
        ),
        (
            WireApi::OpenAiResponses,
            "input_tokens_details",
            "prompt_tokens_details",
        ),
    ] {
        for (reported, expected) in [
            (json!(2), Some(2)),
            (json!(0), Some(0)),
            (json!(-1), None),
            (json!("bad"), None),
            (Value::Null, None),
        ] {
            let body = json!({"error":{"code":"rate_limit_exceeded","usage":{
                (input):{"cached_tokens":3,"cache_write_tokens":reported},
                (other):{"cache_write_tokens":50},
                "cache_creation_input_tokens":60
            }}});
            let err = generate(&api, Ok(http(429, body)), None).await.unwrap_err();
            assert!(!err.can_retry_generation());
            assert_eq!(err.provider_attempts, 1);
            let usage = err.usage.unwrap();
            assert_eq!(usage.cache_creation_input_tokens, expected);
            assert_eq!(usage.prompt_cache_hit_tokens, Some(3));
        }
    }
}

#[tokio::test]
async fn anthropic_preserves_cache_creation_and_cumulative_output() {
    for (ordinary, creation) in [(10, 20), (30, 0)] {
        let start = json!({"input_tokens":ordinary, "cache_creation_input_tokens":creation, "cache_read_input_tokens":40});
        let mut usage = start.clone();
        usage["output_tokens"] = json!(300);
        let body = json!({"id":"m","content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":usage});
        let frames = vec![
            json!({"type":"message_start","message":{"id":"m","usage":start}}),
            json!({"type":"content_block_start","index":0,"content_block":{"type":"text","text":"ok"}}),
            json!({"type":"message_delta","usage":{"output_tokens":100}}),
            json!({"type":"message_delta","usage":{"output_tokens":100}}),
            json!({"type":"message_delta","delta":{"stop_reason":"end_turn"},"usage":{"output_tokens":300}}),
            json!({"type":"message_stop"}),
        ];
        for frames in [None, Some(frames)] {
            let result = generate(
                &WireApi::AnthropicMessages,
                Ok(http(200, body.clone())),
                frames,
            )
            .await
            .unwrap()
            .generate_result;
            assert_eq!(result.content, "ok");
            assert_eq!(
                result.usage,
                ProviderTokenUsageV1 {
                    input_tokens: Some(70),
                    output_tokens: Some(300),
                    total_tokens: Some(370),
                    prompt_cache_hit_tokens: Some(40),
                    prompt_cache_miss_tokens: Some(30),
                    cache_creation_input_tokens: Some(creation),
                    ..Default::default()
                }
            );
        }
    }
}

#[tokio::test]
async fn http_rejection_and_disconnected_stream_keep_partial_usage() {
    for (api, usage, frame, expected) in [
        (
            WireApi::OpenAiChatCompletions,
            json!({"prompt_tokens":8,"total_tokens":12}),
            json!({"choices":[],"usage":{"prompt_tokens":8,"total_tokens":12}}),
            ProviderTokenUsageV1 {
                input_tokens: Some(8),
                total_tokens: Some(12),
                ..Default::default()
            },
        ),
        (
            WireApi::OpenAiResponses,
            json!({"input_tokens":8,"total_tokens":12}),
            json!({"type":"response.in_progress","response":{"id":"r","usage":{"input_tokens":8,"total_tokens":12}}}),
            ProviderTokenUsageV1 {
                input_tokens: Some(8),
                total_tokens: Some(12),
                ..Default::default()
            },
        ),
        (
            WireApi::AnthropicMessages,
            json!({"cache_creation_input_tokens":20}),
            json!({"type":"message_start","message":{"id":"m","usage":{"cache_creation_input_tokens":20}}}),
            ProviderTokenUsageV1 {
                cache_creation_input_tokens: Some(20),
                ..Default::default()
            },
        ),
    ] {
        let rejected = http(
            400,
            json!({"error":{"message":"invalid request"},"usage":usage}),
        );
        let error = generate(&api, Ok(rejected), None).await.unwrap_err();
        assert_eq!(error.kind, ModelClientErrorKind::InvalidRequest);
        assert_eq!(error.usage.as_deref(), Some(&expected), "{api:?}");
        let interrupted = TransportError::StreamInterrupted("disconnected".into());
        let error = generate(&api, Err(interrupted), Some(vec![frame]))
            .await
            .unwrap_err();
        assert_eq!(error.usage.as_deref(), Some(&expected), "{api:?}");
    }
}

#[tokio::test]
async fn failed_responses_stream_keeps_sparse_usage_and_a_conflicting_total() {
    let frames = vec![
        json!({"type":"response.in_progress","response":{"id":"r","usage":{
            "input_tokens":8,"input_tokens_details":{"cached_tokens":3,"cache_write_tokens":2}
        }}}),
        json!({"type":"response.failed","response":{"id":"r","error":{"code":"server_error"},"usage":{
            "input_tokens_details":{},"output_tokens":2,"total_tokens":6
        }}}),
    ];
    let error = generate(
        &WireApi::OpenAiResponses,
        Ok(http(200, Value::Null)),
        Some(frames),
    )
    .await
    .unwrap_err();
    assert_eq!(error.kind, ModelClientErrorKind::ProviderUnavailable);
    let usage = *error.usage.unwrap();
    assert!(usage.has_inconsistent_total());
    assert_eq!(
        usage,
        ProviderTokenUsageV1 {
            input_tokens: Some(8),
            output_tokens: Some(2),
            total_tokens: Some(6),
            prompt_cache_hit_tokens: Some(3),
            prompt_cache_miss_tokens: Some(5),
            cache_creation_input_tokens: Some(2),
            ..Default::default()
        }
    );
}

#[tokio::test]
async fn chat_receipt_after_finish_replaces_a_complete_provisional_count() {
    let frames = vec![
        json!({"choices":[{"delta":{"content":"ok"}}],"usage":{
            "prompt_tokens":8,"completion_tokens":1,"total_tokens":9,
            "prompt_tokens_details":{"cache_write_tokens":2}
        }}),
        json!({"choices":[{"delta":{},"finish_reason":"stop"}],"usage":{}}),
        json!({"choices":[],"usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":12}}),
    ];
    let response = generate(
        &WireApi::OpenAiChatCompletions,
        Ok(http(200, Value::Null)),
        Some(frames),
    )
    .await
    .unwrap();
    assert_eq!(
        response.generate_result.usage,
        ProviderTokenUsageV1 {
            input_tokens: Some(8),
            output_tokens: Some(2),
            total_tokens: Some(12),
            ..Default::default()
        }
    );
}

#[tokio::test]
async fn foreign_and_unrelated_stream_frames_cannot_supply_usage() {
    for (api, frames) in [
        (
            WireApi::OpenAiResponses,
            vec![
                json!({"type":"response.created","response":{"id":"a"}}),
                json!({"type":"response.in_progress","response":{"id":"b","usage":{"output_tokens":999}}}),
                json!({"type":"response.output_text.delta","delta":"ok","response":{"id":"a","usage":{"output_tokens":998}}}),
                json!({"type":"response.in_progress","response":{"usage":{"output_tokens":997}}}),
            ],
        ),
        (
            WireApi::OpenAiChatCompletions,
            vec![
                json!({"id":"a","choices":[{"delta":{"content":"ok"}}]}),
                json!({"id":"b","choices":[],"usage":{"completion_tokens":999}}),
                json!({"id":"a","type":"unrelated","usage":{"completion_tokens":998}}),
            ],
        ),
        (
            WireApi::AnthropicMessages,
            vec![
                json!({"type":"message_start","message":{"id":"a"}}),
                json!({"type":"message_delta","message_id":"b","usage":{"output_tokens":999}}),
                json!({"type":"ping","usage":{"output_tokens":998}}),
            ],
        ),
    ] {
        let interrupted = TransportError::StreamInterrupted("disconnected".into());
        let error = generate(&api, Err(interrupted), Some(frames))
            .await
            .unwrap_err();
        assert!(error.usage.is_none(), "{api:?}");
    }
}

#[tokio::test]
async fn responses_final_usage_does_not_inherit_a_provisional_output_count() {
    for source_id in ["a", "b"] {
        let frames = vec![
            json!({"type":"response.created","response":{"id":"a"}}),
            json!({"type":"response.in_progress","response":{"id":source_id,"usage":{
                "output_tokens":999,"input_tokens_details":{"cache_write_tokens":2}
            }}}),
            json!({"type":"response.completed","response":{"id":"a","status":"completed","output_text":"ok",
                "usage":{"input_tokens":8,"total_tokens":12}}}),
        ];
        let response = generate(
            &WireApi::OpenAiResponses,
            Ok(http(200, Value::Null)),
            Some(frames),
        )
        .await
        .unwrap();
        assert_eq!(
            response.generate_result.usage,
            ProviderTokenUsageV1 {
                input_tokens: Some(8),
                total_tokens: Some(12),
                ..Default::default()
            }
        );
    }
}

#[tokio::test]
async fn responses_missing_final_usage_clears_provisional_counts() {
    for value in [None, Some(Value::Null), Some(json!({}))] {
        let mut final_response = json!({"id":"a","status":"completed","output_text":"ok"});
        if let Some(value) = value {
            final_response["usage"] = value;
        }
        let frames = vec![
            json!({"type":"response.in_progress","response":{"id":"a","usage":{"input_tokens":8,"output_tokens":2,"total_tokens":12}}}),
            json!({"type":"response.completed","response":final_response}),
        ];
        let response = generate(
            &WireApi::OpenAiResponses,
            Ok(http(200, Value::Null)),
            Some(frames),
        )
        .await
        .unwrap();
        assert_eq!(response.generate_result.content, "ok");
        assert_eq!(
            response.generate_result.usage,
            ProviderTokenUsageV1::default()
        );
    }
}

#[tokio::test]
async fn anthropic_stream_errors_only_attach_usage_for_the_active_message() {
    for (message_id, output) in [("a", Some(9)), ("b", None)] {
        let frames = vec![
            json!({"type":"message_start","message":{"id":"a"}}),
            json!({"type":"error","message_id":message_id,"error":{"type":"overloaded_error"},"usage":{"output_tokens":9}}),
        ];
        let error = generate(
            &WireApi::AnthropicMessages,
            Ok(http(200, Value::Null)),
            Some(frames),
        )
        .await
        .unwrap_err();
        assert_eq!(error.kind, ModelClientErrorKind::ProviderUnavailable);
        assert_eq!(error.usage.and_then(|usage| usage.output_tokens), output);
    }
}

#[tokio::test]
async fn failed_stream_keeps_valid_counts_beside_a_malformed_field() {
    for (api, frame) in [
        (
            WireApi::OpenAiResponses,
            json!({"type":"response.failed","response":{"id":"r","error":{"code":"server_error"},"usage":{"input_tokens":"bad","output_tokens":2,"total_tokens":12}}}),
        ),
        (
            WireApi::OpenAiChatCompletions,
            json!({"id":"c","choices":[],"usage":{"prompt_tokens":"bad","completion_tokens":2,"total_tokens":12}}),
        ),
        (
            WireApi::AnthropicMessages,
            json!({"type":"error","error":{"type":"overloaded_error"},"usage":{"input_tokens":8,"cache_read_input_tokens":"bad","output_tokens":2}}),
        ),
    ] {
        let error = generate(&api, Ok(http(200, Value::Null)), Some(vec![frame]))
            .await
            .unwrap_err();
        let usage = error
            .usage
            .unwrap_or_else(|| panic!("lost usage for {api:?}"));
        assert_eq!(usage.output_tokens, Some(2));
        assert_eq!(usage.input_tokens, None);
        assert_eq!(
            usage.total_tokens,
            (api != WireApi::AnthropicMessages).then_some(12)
        );
    }
}

#[tokio::test]
async fn http_errors_retain_usage_inside_the_error_object() {
    for (api, usage) in [
        (
            WireApi::OpenAiChatCompletions,
            json!({"completion_tokens":2}),
        ),
        (WireApi::OpenAiResponses, json!({"output_tokens":2})),
        (WireApi::AnthropicMessages, json!({"output_tokens":2})),
    ] {
        let body = json!({"error":{"code":"rate_limit_exceeded","usage":usage}});
        let err = generate(&api, Ok(http(429, body)), None).await.unwrap_err();
        assert_eq!(err.usage.and_then(|u| u.output_tokens), Some(2), "{api:?}");
    }
}

#[tokio::test]
async fn positional_arrays_are_not_provider_usage() {
    let body = json!({"error":{"type":"overloaded_error","usage":[8,2,0,0]}});
    let err = generate(&WireApi::AnthropicMessages, Ok(http(429, body)), None)
        .await
        .unwrap_err();
    assert_eq!(err.usage, None);
}

#[tokio::test]
async fn repeated_counter_does_not_supply_a_fabricated_total() {
    let mut reply = http(429, Value::Null);
    reply.body_json =
        r#"{"usage":{"input_tokens":8,"output_tokens":2,"output_tokens":900}}"#.into();
    let err = generate(&WireApi::AnthropicMessages, Ok(reply), None)
        .await
        .unwrap_err();
    let usage = err.usage.unwrap();
    assert_eq!(usage.input_tokens, Some(8));
    assert_eq!((usage.output_tokens, usage.total_tokens), (None, None));
}

#[tokio::test]
async fn conflicting_cache_writes_do_not_overwrite_independent_reads() {
    for (api, details) in [
        (WireApi::OpenAiResponses, "input_tokens_details"),
        (WireApi::OpenAiChatCompletions, "prompt_tokens_details"),
    ] {
        let mut reply = http(429, Value::Null);
        reply.body_json = format!(
            r#"{{"usage":{{"{details}":{{"cached_tokens":3,"cache_write_tokens":0,"cache_write_tokens":5}}}}}}"#
        );
        let err = generate(&api, Ok(reply), None).await.unwrap_err();
        assert!(!err.can_retry_generation());
        let usage = err.usage.unwrap();
        assert_eq!(usage.prompt_cache_hit_tokens, Some(3));
        assert_eq!(usage.cache_creation_input_tokens, None);
    }
}

#[tokio::test]
async fn ambiguous_usage_cache_is_not_an_omitted_cache() {
    for cache in [
        r#""cache_read_input_tokens":3,"cache_read_input_tokens":5"#,
        r#""cache_creation_input_tokens":null"#,
    ] {
        let mut reply = http(429, Value::Null);
        reply.body_json = format!(r#"{{"usage":{{"input_tokens":8,"output_tokens":2,{cache}}}}}"#);
        let err = generate(&WireApi::AnthropicMessages, Ok(reply), None)
            .await
            .unwrap_err();
        let u = err.usage.unwrap();
        assert_eq!(u.output_tokens, Some(2));
        assert_eq!((u.input_tokens, u.total_tokens), (None, None));
    }
}

#[tokio::test]
async fn ambiguous_usage_in_one_error_has_no_update_order() {
    let body = json!({"error":{"usage":{"input_tokens":8,"output_tokens":2,
        "input_tokens_details":{"cached_tokens":1,"cache_write_tokens":2}}},
        "usage":{"output_tokens":4,"total_tokens":12,
        "input_tokens_details":{"cached_tokens":3,"cache_write_tokens":4}}});
    let err = generate(&WireApi::OpenAiResponses, Ok(http(429, body)), None)
        .await
        .unwrap_err();
    let u = err.usage.unwrap();
    assert_eq!(
        (u.input_tokens, u.output_tokens, u.total_tokens),
        (Some(8), None, Some(12))
    );
    assert_eq!(u.prompt_cache_hit_tokens, None);
    assert_eq!(u.cache_creation_input_tokens, None);
}
