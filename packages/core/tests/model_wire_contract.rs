//! These synthetic requests and results matched the CLI and Workspace clients at a local provider.
//! Replay the provider frames in memory so the same contract also runs without either host.

use std::ops::ControlFlow;
use std::sync::atomic::{AtomicUsize, Ordering};

use centaeris_core::model::prepared_prompt::PreparedPromptV1;
use centaeris_core::model::{
    AnthropicMessagesModelClient, AuthSpec, JsonHttpFuture, JsonHttpRequest, JsonHttpResponse,
    JsonHttpTransport, ModelClient, ModelClientErrorKind, ModelClientRequest,
    ModelClientStreamEvent as Event, ModelProviderKind, ModelProviderRegistry, ModelSessionConfig,
    ModelWireApi, OpenAiCompatibleModelClient, OpenAiResponsesModelClient, ANTHROPIC_PROVIDER_ID,
    CUSTOM_OPENAI_COMPATIBLE_PROVIDER_ID, OPENAI_PROVIDER_ID,
};
use serde::Deserialize;
use serde_json::{Map, Value};

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Fixture {
    model: String,
    thinking_mode: String,
    provider_prompt_cache_key: String,
    prompt: PreparedPromptV1,
    protocols: Protocols,
    rejection: Value,
    expected_rejection_kind: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "kebab-case", deny_unknown_fields)]
struct Protocols {
    openai_completions: Script,
    openai_responses: Script,
    anthropic_messages: Script,
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Script {
    path: String,
    json: Value,
    sse: Vec<Value>,
    expected: Expected,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Expected {
    request: Map<String, Value>,
    stream_overrides: Map<String, Value>,
    result: Value,
    finish_reason: String,
}

struct Provider<'a> {
    script: &'a Script,
    stream: bool,
    rejection: Option<&'a Value>,
    arrivals: &'a AtomicUsize,
}

impl Provider<'_> {
    fn reply(
        &self,
        request: &JsonHttpRequest,
        sink: Option<&mut (dyn FnMut(String) -> ControlFlow<()> + Send)>,
    ) -> JsonHttpResponse {
        self.arrivals.fetch_add(1, Ordering::Relaxed);
        assert_eq!(request.method, "POST");
        assert_eq!(
            request.url,
            format!("https://provider.invalid{}", self.script.path)
        );
        assert_eq!(sink.is_some(), self.stream, "unexpected transport mode");
        assert_eq!(request.headers["content-type"], "application/json");
        let mut expected = self.script.expected.request.clone();
        if self.stream {
            expected.extend(self.script.expected.stream_overrides.clone());
        }
        let body: Value = serde_json::from_str(request.body_json.as_str()).expect("provider JSON");
        assert_eq!(body, Value::Object(expected), "{}", self.script.path);

        let (status_code, body_json) = if let Some(error) = self.rejection {
            (400, error.to_string())
        } else if let Some(on_data) = sink {
            for frame in &self.script.sse {
                // The HTTP decoder consumes the SSE sentinel before invoking the protocol.
                if frame == "[DONE]" {
                    continue;
                }
                if on_data(frame.to_string()).is_break() {
                    break;
                }
            }
            (200, String::new())
        } else {
            (200, self.script.json.to_string())
        };
        JsonHttpResponse {
            status_code,
            body_json,
            headers: Default::default(),
            timings: None,
        }
    }
}

impl JsonHttpTransport for Provider<'_> {
    fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        Box::pin(async move { Ok(self.reply(request, None)) })
    }

    fn execute_sse<'a>(
        &'a self,
        request: &'a JsonHttpRequest,
        on_data: &'a mut (dyn FnMut(String) -> ControlFlow<()> + Send),
    ) -> JsonHttpFuture<'a> {
        Box::pin(async move { Ok(self.reply(request, Some(on_data))) })
    }
}

async fn check_protocol(api: ModelWireApi, stream: bool) {
    let fixture: Fixture = serde_json::from_str(include_str!("fixtures/model-client-parity.json"))
        .expect("model client parity fixture");
    let (script, provider_id) = match api {
        ModelWireApi::OpenAiCompletions => (
            &fixture.protocols.openai_completions,
            CUSTOM_OPENAI_COMPATIBLE_PROVIDER_ID,
        ),
        ModelWireApi::OpenAiResponses => (&fixture.protocols.openai_responses, OPENAI_PROVIDER_ID),
        ModelWireApi::AnthropicMessages => {
            (&fixture.protocols.anthropic_messages, ANTHROPIC_PROVIDER_ID)
        }
    };
    let request = ModelClientRequest {
        session_id: "session".into(),
        turn_id: "turn".into(),
        loop_index: 1,
        provider_prompt_cache_key: Some(fixture.provider_prompt_cache_key),
        provider_prompt_cache_retention: None,
        system_prompt_manifest_json: None,
        compression_stats_json: None,
        context_token_estimate: 64,
        prepared_prompt: fixture.prompt,
        session_config: ModelSessionConfig {
            provider_id: provider_id.into(),
            provider_kind: ModelProviderKind::Custom,
            model: fixture.model,
            api_base: Some("https://provider.invalid/v1".into()),
            max_output_tokens: Some(4096),
            thinking_mode: Some(fixture.thinking_mode),
            ..Default::default()
        },
    };

    for rejection in [None, Some(&fixture.rejection)] {
        let mut registry = ModelProviderRegistry::new();
        let mut info = registry
            .get(provider_id)
            .expect("protocol template")
            .clone();
        info.provider_kind = ModelProviderKind::Custom;
        info.auth = AuthSpec::None;
        info.env_http_headers.clear();
        registry.insert_user_defined(info);
        let arrivals = AtomicUsize::new(0);
        let provider = Provider {
            script,
            stream,
            rejection,
            arrivals: &arrivals,
        };
        let client: Box<dyn ModelClient + '_> = match api {
            ModelWireApi::OpenAiCompletions => {
                Box::new(OpenAiCompatibleModelClient::new(registry, provider))
            }
            ModelWireApi::OpenAiResponses => {
                Box::new(OpenAiResponsesModelClient::new(registry, provider))
            }
            ModelWireApi::AnthropicMessages => {
                Box::new(AnthropicMessagesModelClient::new(registry, provider))
            }
        };
        let mut preview = String::new();
        let mut usage = None;
        let mut done = None;
        let result = if stream {
            client
                .generate_stream(&request, &mut |event| {
                    assert!(done.is_none(), "event after Done: {event:?}");
                    match event {
                        Event::Token { content } => preview.push_str(&content),
                        Event::ReplaceContent { content } => preview = content,
                        Event::Usage { usage: snapshot } => usage = Some(snapshot),
                        Event::Done { finish_reason } => done = Some(finish_reason),
                        Event::Status { .. } | Event::RequestStart { .. } => {}
                        other => panic!("unexpected event in a text-only response: {other:?}"),
                    }
                })
                .await
        } else {
            client.generate(&request).await
        };
        assert_eq!(arrivals.load(Ordering::Relaxed), 1, "{api:?}");
        if rejection.is_some() {
            let error = result.expect_err("provider rejected the request");
            let expected = match fixture.expected_rejection_kind.as_str() {
                "InvalidRequest" => ModelClientErrorKind::InvalidRequest,
                other => panic!("unknown fixture rejection {other}"),
            };
            assert_eq!(error.kind, expected);
            assert_eq!(error.provider_attempts, 1);
            assert!(!error.retryable && done.is_none() && preview.is_empty());
            continue;
        }
        let response = result.expect("complete provider response");
        assert_eq!(response.provider_attempts, 1);
        let actual = response.generate_result;
        assert_eq!(
            serde_json::to_value(&actual).unwrap(),
            script.expected.result
        );
        if stream {
            assert_eq!(preview, actual.content);
            assert_eq!(usage.as_ref(), Some(&actual.usage));
            assert_eq!(done, Some(Some(script.expected.finish_reason.clone())));
        }
    }
}

#[tokio::test]
async fn chat_completions_json() {
    check_protocol(ModelWireApi::OpenAiCompletions, false).await;
}

#[tokio::test]
async fn chat_completions_stream() {
    check_protocol(ModelWireApi::OpenAiCompletions, true).await;
}

#[tokio::test]
async fn responses_json() {
    check_protocol(ModelWireApi::OpenAiResponses, false).await;
}

#[tokio::test]
async fn responses_stream() {
    check_protocol(ModelWireApi::OpenAiResponses, true).await;
}

#[tokio::test]
async fn messages_json() {
    check_protocol(ModelWireApi::AnthropicMessages, false).await;
}

#[tokio::test]
async fn messages_stream() {
    check_protocol(ModelWireApi::AnthropicMessages, true).await;
}
