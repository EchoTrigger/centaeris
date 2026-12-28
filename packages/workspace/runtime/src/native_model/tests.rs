//! Opt-in acceptance against a disposable, API-migrated PostgreSQL database.
//!
//! CENTAERIS_TEST_POSTGRES_URL must point to that isolated database. Set
//! CENTAERIS_NATIVE_FIXTURE_API to the loopback Django fixture, and supply its
//! internal token and the synthetic provider CA through CENTAERIS_NATIVE_FIXTURE_TOKEN
//! and CENTAERIS_NATIVE_FIXTURE_CA. Use the same test signing key in both processes.
//! The fixture seeds a Run at POST /__native_fixture/seed after Runtime schema
//! initialization, rotates its credential at POST /__native_fixture/rotate, and
//! reports provider and legacy gateway call counts at GET /__native_fixture/counts.
//! The TLS provider returns fixture-ok and explicit 8/2/12 usage.

use super::*;
use crate::api_model_client::{ApiModelClient, ApiModelClientConfig};
use centaeris_core::model::prepared_prompt::{
    ModelMessageRoleV1, ModelMessageV1, PreparedPromptV1,
};
use centaeris_core::model::ModelSessionConfigStore;
use centaeris_core::tool::ModelToolChoice;

#[test]
fn native_message_only_uses_structured_error_and_masks_the_grant() {
    for body in [
        r#"{"error":{"message":"Quota for synthetic-key exceeded"}}"#,
        r#"{"type":"response.failed","response":{"error":{"message":"Quota for synthetic-key exceeded"}}}"#,
    ] {
        let message = native_provider_message(body, "Bearer synthetic-key").unwrap();
        assert_eq!(message, "Quota for [redacted] exceeded");
    }
    assert!(native_provider_message(r#"{"message":"not an error"}"#, "Bearer secret").is_none());
}

#[test]
fn response_loss_and_authority_denial_are_not_retried() {
    for kind in [
        ModelClientErrorKind::Network,
        ModelClientErrorKind::ProviderResponseInterrupted,
    ] {
        let mut error = ModelClientError::new(kind, "private diagnostic", true);
        assert_eq!(
            classify_attempt_failure(&mut error, None, None),
            "model_provider_outcome_unknown"
        );
        assert!(!error.retryable);
        assert_eq!(error.delivery, ModelDelivery::Unknown);
        assert_eq!(error.kind, kind);
        assert!(!error.message.contains("private diagnostic"));
        assert_eq!(
            error.provider_code.as_deref(),
            Some("provider_stream_interrupted")
        );
    }
    for mut error in [
        ModelClientError::new(
            ModelClientErrorKind::InvalidRequest,
            "native_model_authority_denied",
            false,
        ),
        ModelClientError::invalid_response("malformed response"),
    ] {
        assert_ne!(
            classify_attempt_failure(&mut error, None, None),
            "model_provider_outcome_unknown"
        );
        assert!(!error.retryable);
    }
}

fn fixture_request(
    session_id: &str,
    turn_id: &str,
    session_config: ModelSessionConfig,
) -> ModelClientRequest {
    ModelClientRequest {
        session_id: session_id.to_owned(),
        turn_id: turn_id.to_owned(),
        loop_index: 0,
        provider_prompt_cache_key: None,
        provider_prompt_cache_retention: None,
        system_prompt_manifest_json: None,
        compression_stats_json: None,
        context_token_estimate: 8,
        prepared_prompt: PreparedPromptV1::new(
            None,
            vec![ModelMessageV1 {
                message_id: "fixture-message".into(),
                role: ModelMessageRoleV1::User,
                content: "Reply with fixture-ok.".into(),
                tool_calls: Vec::new(),
                tool_call_id: None,
                reasoning_content: None,
            }],
            Vec::new(),
            ModelToolChoice::None,
            64,
        )
        .expect("fixture prompt"),
        session_config,
    }
}

#[test]
fn child_grant_signs_the_job_and_lease_but_never_accepts_a_session_id() {
    let child = SubagentDispatch::new("job-a", "session-from-store", "lease-a");
    let mut request = GrantRequest {
        schema: GRANT_REQUEST_SCHEMA,
        agent_run_id: "run",
        authorization_ref: "auth",
        authorization_digest: "digest",
        lease_owner: "owner",
        provider_id: "provider",
        child: None,
        proof: String::new(),
    };
    request.sign(b"test").unwrap();
    let parent = serde_json::to_value(&request).unwrap();
    assert!(parent.get("subagentJobId").is_none());
    assert!(parent.get("subagentLeaseOwner").is_none());
    request.child = Some(&child);
    request.sign(b"test").unwrap();
    let body = serde_json::to_value(&request).unwrap();
    assert_eq!(body["subagentJobId"], "job-a");
    assert_eq!(body["subagentLeaseOwner"], "lease-a");
    assert!(!body.to_string().contains("session-from-store"));
    assert_ne!(parent["proof"], body["proof"]);
    let replacement = SubagentDispatch::new("job-a", "session-from-store", "lease-b");
    request.child = Some(&replacement);
    request.sign(b"test").unwrap();
    assert_ne!(body["proof"], request.proof);
}

fn completions_grant() -> serde_json::Value {
    serde_json::json!({
        "api": "openai-completions", "sessionId": "root", "providerTemplate": "command_code_goat",
        "schema": GRANT_SCHEMA, "authorityDigest":"digest","apiBase": "https://provider.invalid/v1",
        "model": "sample", "maxOutputTokens":64, "thinkingMode":"high",
        "providerTimeoutMs":3000,"bearerToken":"test",
    })
}

#[test]
fn native_grant_requires_a_recognized_protocol_and_explicit_template() {
    let mut grant = completions_grant();
    let parsed = serde_json::from_value::<Grant>(grant.clone()).unwrap();
    assert_eq!(
        conversation_provider(parsed.provider_template.as_deref()),
        "command-code-goat.default"
    );
    assert_eq!(parsed.api, Protocol::OpenaiCompletions);
    assert_eq!(conversation_provider(None), "");
    grant["providerTemplate"] = serde_json::Value::Null;
    assert!(serde_json::from_value::<Grant>(grant.clone()).is_ok());
    grant["api"] = "openai-chat".into();
    assert!(serde_json::from_value::<Grant>(grant.clone()).is_err());
    grant["api"] = "openai-responses".into();
    grant.as_object_mut().unwrap().remove("providerTemplate");
    assert!(serde_json::from_value::<Grant>(grant).is_err());
}

const PNG: &str =
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=";
struct CommandReply;

impl JsonHttpTransport for CommandReply {
    fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            let body: serde_json::Value = serde_json::from_str(request.body_json.as_str()).unwrap();
            assert_eq!(body["model"], "sample");
            assert_eq!(body["reasoning_effort"], "high");
            assert_eq!(body["max_tokens"], 64);
            assert_eq!(
                body["messages"][0],
                serde_json::json!({"role":"system","content":"workspace prompt"})
            );
            assert_eq!(
                body["messages"][1]["content"],
                serde_json::json!([
                    {"type":"text","text":"before "},
                    {"type":"image_url","image_url":{"url":format!("data:image/png;base64,{PNG}")}},
                    {"type":"text","text":" after"},
                ])
            );
            assert_eq!(body["tools"][0]["function"]["name"], "read_material");
            assert_eq!(body["tool_choice"], "auto");
            Ok(JsonHttpResponse {
                status_code:200, headers:Default::default(),timings:None,
                body_json:serde_json::json!({
                    "choices":[{"finish_reason":"tool_calls","message":{"content":null,
                        "tool_calls":[{"type":"function","id":"call_1","function":{"name":"read_material","arguments":"{}"}}]}}],
                    "usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":10},
                }).to_string()
            })
        })
    }
}

#[tokio::test]
async fn hosted_command_preserves_images_effort_system_prompt_and_tool_call() {
    use centaeris_core::model::prepared_prompt::ModelInputImageV1;
    use centaeris_core::tool::ModelToolDefinition;
    let grant = serde_json::from_value::<Grant>(completions_grant()).unwrap();
    let (registry, config) = grant.model_session("scoped-provider").unwrap();
    assert_eq!(config.provider_kind, ModelProviderKind::CommandCode);
    let client = grant.api.client(Arc::new(registry), CommandReply);
    let mut request = fixture_request("root", "turn", config);
    let prompt = &mut request.prepared_prompt;
    prompt.system_prompt = Some("workspace prompt".into());
    prompt.messages[0].content = "before [image] after".into();
    prompt.tool_definitions.push(ModelToolDefinition {
        name: "read_material".into(),
        description: "Read a material".into(),
        input_schema: serde_json::json!({"type":"object"}),
    });
    prompt.tool_choice = ModelToolChoice::Auto;
    let image = ModelInputImageV1 {
        message_id: "fixture-message".into(),
        content_type: "image/png".into(),
        placeholder: "[image]".into(),
        data_base64: PNG.into(),
    };
    prompt.set_input_images(vec![image.clone()]).unwrap();
    let result = client.generate(&request).await.unwrap();
    let call = &result.generate_result.tool_calls[0];
    assert_eq!(
        (&*call.id, &*call.name, &*call.args_json),
        ("call_1", "read_material", "{}")
    );
    request
        .prepared_prompt
        .input_images
        .push(ModelInputImageV1 {
            placeholder: "image".into(),
            ..image
        });
    let error = client
        .generate(&request)
        .await
        .expect_err("overlapping image spans must not be sent");
    assert_eq!(error.kind, ModelClientErrorKind::InvalidRequest);
}

struct ThinkingReply(Protocol, Option<&'static str>);

impl JsonHttpTransport for ThinkingReply {
    fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            let body: serde_json::Value = serde_json::from_str(request.body_json.as_str()).unwrap();
            let (field, reply) = match self.0 {
                Protocol::OpenaiCompletions => (
                    "reasoning_effort",
                    r#"{"choices":[{"message":{"content":"ok"},"finish_reason":"stop"}]}"#,
                ),
                Protocol::OpenaiResponses => (
                    "reasoning",
                    r#"{"id":"r","status":"completed","output_text":"ok"}"#,
                ),
                Protocol::AnthropicMessages => (
                    "output_config",
                    r#"{"content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn"}"#,
                ),
            };
            let expected = self.1.map(|mode| match self.0 {
                Protocol::OpenaiCompletions => serde_json::json!(mode),
                Protocol::OpenaiResponses if mode != "none" => {
                    serde_json::json!({"effort":mode,"summary":"auto"})
                }
                _ => serde_json::json!({"effort":mode}),
            });
            assert_eq!(body.get(field), expected.as_ref());
            Ok(JsonHttpResponse {
                status_code: 200,
                headers: Default::default(),
                timings: None,
                body_json: reply.into(),
            })
        })
    }
}

#[tokio::test]
async fn only_sealed_model_modes_bypass_protocol_effort_defaults() {
    for api in [
        "openai-responses",
        "openai-completions",
        "anthropic-messages",
    ] {
        for effort in [
            None,
            Some("vendor-high"),
            Some("Vendor-HIGH"),
            Some("none"),
            Some("default"),
        ] {
            let mut grant = completions_grant();
            grant["providerTemplate"] = serde_json::Value::Null;
            grant["api"] = api.into();
            grant["thinkingMode"] = serde_json::json!(effort);
            let grant: Grant = serde_json::from_value(grant).unwrap();
            let (registry, config) = grant.model_session("workspace-provider").unwrap();
            let client = grant
                .api
                .client(Arc::new(registry), ThinkingReply(grant.api, effort));
            let mut request = fixture_request("root", "turn", config);
            client
                .generate(&request)
                .await
                .expect("authorized mode accepted");
            request.session_config.thinking_mode = Some("unlisted-effort".into());
            let error = client
                .generate(&request)
                .await
                .expect_err("mode outside the bound grant");
            assert_eq!(error.kind, ModelClientErrorKind::InvalidRequest);
        }
    }
}

#[tokio::test]
async fn anthropic_grant_normalizes_the_messages_path_once() {
    for (base, target) in [
        (
            "https://api.minimax.io/anthropic",
            "https://api.minimax.io/anthropic/v1/messages",
        ),
        (
            "https://api.minimaxi.com/anthropic/",
            "https://api.minimaxi.com/anthropic/v1/messages",
        ),
        (
            "https://api.anthropic.com/v1",
            "https://api.anthropic.com/v1/messages",
        ),
        (
            "https://provider.invalid/v1beta/v1/",
            "https://provider.invalid/v1beta/v1/messages",
        ),
    ] {
        let mut grant = completions_grant();
        grant["providerTemplate"] = "minimax".into();
        grant["api"] = "anthropic-messages".into();
        grant["apiBase"] = base.into();
        let grant: Grant = serde_json::from_value(grant).unwrap();
        let (registry, config) = grant.model_session("workspace-provider").unwrap();
        assert_eq!(
            format!(
                "{}/{}",
                config.api_base.as_deref().unwrap(),
                grant.api.path()
            ),
            target
        );
        let reply = FixtureReply(
            target,
            200,
            r#"{"content":[{"type":"text","text":"ok"}],"stop_reason":"end_turn","usage":{"input_tokens":1,"output_tokens":1}}"#,
        );
        let client = grant.api.client(Arc::new(registry), reply);
        client
            .generate(&fixture_request("root", "turn", config))
            .await
            .unwrap();
    }
}

struct FixtureReply(&'static str, u16, &'static str);

impl JsonHttpTransport for FixtureReply {
    fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            assert_eq!(request.url, self.0);
            assert_eq!(request.method, "POST");
            Ok(JsonHttpResponse {
                status_code: self.1,
                headers: Default::default(),
                body_json: self.2.into(),
                timings: None,
            })
        })
    }
}

#[test]
fn native_receipt_preserves_nullable_bigints_and_rejects_overflow() {
    assert_eq!(log_token_count(None), Ok(None));
    assert_eq!(log_token_count(Some(0)), Ok(Some(0)));
    assert_eq!(log_token_count(Some(i64::MAX as u64)), Ok(Some(i64::MAX)));
    assert_eq!(
        log_token_count(Some(i64::MAX as u64 + 1)),
        Err("native_model_usage_out_of_range")
    );
}

impl AttemptHost for tokio::sync::mpsc::UnboundedSender<AttemptOutcome> {
    fn admit<'a>(
        &'a self,
        _: &'a Dispatch,
        _: [u8; 32],
        _: Option<&'a SubagentDispatch>,
    ) -> futures::future::BoxFuture<'a, Result<(), String>> {
        Box::pin(async { Ok(()) })
    }
    fn record(&self, _: &Dispatch, outcome: &AttemptOutcome) -> Result<(), &'static str> {
        self.send(outcome.clone())
            .map_err(|_| "fixture disconnected")
    }
}

fn fixture_attempt(log: &tokio::sync::mpsc::UnboundedSender<AttemptOutcome>) -> Attempt<'static> {
    let owner = Arc::new(Owner {
        organization_id: "org".into(),
        workspace_id: "workspace".into(),
        user_id: "user".into(),
        agent_run_id: "run".into(),
        model_config_ref: "config".into(),
    });
    Attempt::new(
        Arc::new(log.clone()),
        Dispatch {
            id: "model_run_fixture".into(),
            owner,
            estimated_tokens: 0,
            has_request_id: true,
        },
        None,
    )
}

#[tokio::test]
async fn a_native_timeout_records_an_attempt_only_after_transport_dispatch() {
    for dispatched in [false, true] {
        let (log, mut records) = tokio::sync::mpsc::unbounded_channel();
        let attempt = fixture_attempt(&log);
        attempt.dispatched.store(dispatched, Ordering::Relaxed);
        let error = attempt
            .finish(Err(ModelClientError::new(
                ModelClientErrorKind::Timeout,
                "timed out",
                false,
            )))
            .await
            .unwrap_err();
        drop(log);
        assert!(!error.retryable);
        assert_eq!(error.provider_code.as_deref(), Some("provider_timeout"));
        if dispatched {
            assert_eq!(error.delivery, ModelDelivery::Unknown);
            assert_eq!(records.recv().await.unwrap().error, "provider_timeout");
        } else {
            assert_eq!(error.delivery, ModelDelivery::NotSent);
        }
        assert!(records.recv().await.is_none());
    }
}

fn fixture_client(
    api: Protocol,
    transport: impl JsonHttpTransport + 'static,
    attempt: &Attempt<'_>,
) -> (impl ModelClient, ModelClientRequest) {
    let mut registry = ModelProviderRegistry::new();
    let mut provider = registry.get(api.adapter()).unwrap().clone();
    provider.auth = AuthSpec::None;
    provider.default_max_retries = Some(0);
    let config = ModelSessionConfig {
        provider_id: provider.provider_key.clone(),
        provider_kind: provider.provider_kind.clone(),
        api_base: Some("https://provider.invalid/v1".into()),
        model: "sample".into(),
        max_output_tokens: Some(64),
        max_retries: 0,
        ..Default::default()
    };
    registry.insert_user_defined(provider);
    attempt.dispatched.store(true, Ordering::Relaxed);
    (
        api.client(Arc::new(registry), transport),
        fixture_request("session", "turn", config),
    )
}

async fn fixture_result(
    api: Protocol,
    reply: FixtureReply,
) -> (
    Result<ModelClientResponse, ModelClientError>,
    AttemptOutcome,
) {
    let (log, mut records) = tokio::sync::mpsc::unbounded_channel();
    let attempt = fixture_attempt(&log);
    let (client, request) = fixture_client(api, reply, &attempt);
    let result = attempt.finish(client.generate(&request).await).await;
    drop(log);
    let outcome = records.recv().await.expect("dispatched attempt receipt");
    assert!(records.recv().await.is_none());
    (result, outcome)
}

const COMPLETIONS: &str = "https://provider.invalid/v1/chat/completions";

#[tokio::test]
async fn completions_and_messages_report_actual_provider_usage() {
    for (api, url, reply, total) in [
        (
            Protocol::OpenaiCompletions,
            COMPLETIONS,
            r#"{"choices":[{"message":{"content":"fixture-ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":12}}"#,
            12,
        ),
        (
            Protocol::AnthropicMessages,
            "https://provider.invalid/v1/messages",
            r#"{"content":[{"type":"text","text":"fixture-ok"}],"stop_reason":"end_turn","usage":{"input_tokens":8,"output_tokens":2}}"#,
            10,
        ),
    ] {
        let (response, log) = fixture_result(api, FixtureReply(url, 200, reply)).await;
        let result = response.unwrap().generate_result;
        assert_eq!(result.content, "fixture-ok");
        assert_eq!(log.status, AttemptStatus::Success);
        assert_eq!(log.error, "");
        assert_eq!(log.usage, result.usage);
        assert_eq!(log.usage.input_tokens, Some(8));
        assert_eq!(log.usage.output_tokens, Some(2));
        assert_eq!(log.usage.total_tokens, Some(total));
    }
}

#[tokio::test]
async fn responses_preserve_cache_writes_without_adding_them_to_the_reported_total() {
    let payload = r#"{"id":"resp_1","status":"completed","output":[{"type":"message","role":"assistant","content":[{"type":"output_text","text":"ok"}]}],"usage":{"input_tokens":8,"output_tokens":2,"total_tokens":12,"input_tokens_details":{"cached_tokens":3,"cache_write_tokens":2}}}"#;
    let (response, log) = fixture_result(
        Protocol::OpenaiResponses,
        FixtureReply("https://provider.invalid/v1/responses", 200, payload),
    )
    .await;
    assert_eq!(log.usage, response.unwrap().generate_result.usage);
    assert_eq!(log.usage.cache_creation_input_tokens, Some(2));
    assert_eq!(log.usage.prompt_cache_miss_tokens, Some(5));
    assert_eq!(log.usage.prompt_cache_hit_tokens, Some(3));
    assert_eq!(log.usage.input_tokens, Some(8));
    assert_eq!(log.usage.output_tokens, Some(2));
    assert_eq!(log.usage.total_tokens, Some(12));
}

#[tokio::test]
async fn an_answer_survives_absent_partial_and_zero_usage() {
    for (reply, expected) in [
        (
            r#"{"choices":[{"message":{"content":"fixture-ok"},"finish_reason":"stop"}]}"#,
            ProviderTokenUsageV1::default(),
        ),
        (
            r#"{"choices":[{"message":{"content":"fixture-ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":8,"total_tokens":12}}"#,
            ProviderTokenUsageV1 {
                input_tokens: Some(8),
                total_tokens: Some(12),
                ..Default::default()
            },
        ),
        (
            r#"{"choices":[{"message":{"content":"fixture-ok"},"finish_reason":"stop"}],"usage":{"prompt_tokens":0,"completion_tokens":0,"total_tokens":0}}"#,
            ProviderTokenUsageV1 {
                input_tokens: Some(0),
                output_tokens: Some(0),
                total_tokens: Some(0),
                ..Default::default()
            },
        ),
    ] {
        let (response, log) = fixture_result(
            Protocol::OpenaiCompletions,
            FixtureReply(COMPLETIONS, 200, reply),
        )
        .await;
        let result = response.unwrap().generate_result;
        assert_eq!(result.content, "fixture-ok");
        assert_eq!(result.usage, expected);
        assert_eq!(log.status, AttemptStatus::Success);
        assert_eq!(log.usage, expected);
    }
}

#[tokio::test]
async fn native_failure_preserves_the_protocol_retry_decision_for_429() {
    for (body, temporary) in [
        (r#"{"error":{"code":"rate_limit_exceeded"}}"#, true),
        (r#"{"error":{"code":"insufficient_quota"}}"#, false),
        (
            r#"{"error":{"code":"rate_limit_exceeded"},"usage":{"total_tokens":12}}"#,
            false,
        ),
        (
            r#"{"error":{"code":"rate_limit_exceeded"},"usage":{"total_tokens":"unknown"}}"#,
            false,
        ),
    ] {
        let (result, log) = fixture_result(
            Protocol::OpenaiCompletions,
            FixtureReply(COMPLETIONS, 429, body),
        )
        .await;
        let error = result.unwrap_err();
        assert_eq!(error.kind, ModelClientErrorKind::ProviderBusyOrRateLimited);
        assert_eq!(error.delivery, ModelDelivery::Rejected);
        assert_eq!(error.can_retry_generation(), temporary);
        assert_eq!(error.retryable, temporary);
        assert_eq!(log.error, "provider_rate_limited");
        assert_eq!(
            log.status,
            if temporary {
                AttemptStatus::UnmeteredRejection
            } else {
                AttemptStatus::Error
            }
        );
    }
}

#[tokio::test]
async fn failed_answer_keeps_usage_and_only_a_stable_reason_in_the_receipt() {
    let reply = FixtureReply(
        COMPLETIONS,
        200,
        r#"{"choices":[{"message":{"content":"private answer"},"finish_reason":"length"}],"usage":{"prompt_tokens":8,"completion_tokens":2,"total_tokens":12}}"#,
    );
    let (result, log) = fixture_result(Protocol::OpenaiCompletions, reply).await;
    let error = result.unwrap_err();
    assert!(error.kind.is_output_token_limit());
    assert_eq!(log.status, AttemptStatus::Error);
    assert_eq!(Some(log.error), error.terminal_response_reason());
    assert_eq!(error.usage.as_deref(), Some(&log.usage));
    assert_eq!(log.usage.input_tokens, Some(8));
    assert_eq!(log.usage.output_tokens, Some(2));
    assert_eq!(log.usage.total_tokens, Some(12));
}

struct PendingUsageStream;

impl JsonHttpTransport for PendingUsageStream {
    fn execute_json<'a>(&'a self, _: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        panic!("expected streaming request")
    }

    fn execute_sse<'a>(
        &'a self,
        _: &'a JsonHttpRequest,
        on_data: &'a mut (dyn FnMut(String) -> ControlFlow<()> + Send),
    ) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            for count in [100, 100, 300] {
                let frame = serde_json::json!({
                    "choices": [],
                    "usage": {"prompt_tokens":8,"completion_tokens":count}
                });
                assert!(on_data(frame.to_string()).is_continue());
            }
            std::future::pending().await
        })
    }
}

#[tokio::test]
async fn cancelling_after_dispatch_records_the_latest_usage_once() {
    use futures::FutureExt;

    let (log, mut records) = tokio::sync::mpsc::unbounded_channel();
    drop(fixture_attempt(&log));
    let mut forwarded = None;
    let pending = async {
        let attempt = fixture_attempt(&log);
        let (client, request) =
            fixture_client(Protocol::OpenaiCompletions, PendingUsageStream, &attempt);
        let mut completion = Vec::new();
        let result = client
            .generate_stream(&request, &mut |event| {
                attempt.forward_event(event, &mut completion, &mut |event| {
                    if let ModelClientStreamEvent::Usage { usage } = event {
                        forwarded = Some(usage);
                    }
                });
            })
            .await;
        attempt.finish(result).await
    };
    assert!(pending.now_or_never().is_none());
    drop(log);
    let outcome = records.recv().await.expect("cancelled attempt receipt");
    assert_eq!(outcome.status, AttemptStatus::Error);
    assert_eq!(outcome.error, "provider_stream_cancelled");
    assert_eq!(outcome.usage.input_tokens, Some(8));
    assert_eq!(outcome.usage.output_tokens, Some(300));
    assert_eq!(Some(outcome.usage), forwarded);
    assert!(records.recv().await.is_none());
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase")]
struct Seed {
    start: AgentRunStart,
    lease_owner: String,
}

#[derive(Debug, PartialEq, Deserialize)]
#[serde(rename_all = "camelCase")]
struct Counts {
    provider_requests: u32,
    legacy_requests: u32,
}

#[tokio::test(flavor = "multi_thread")]
#[ignore = "requires exclusively owned Django, PostgreSQL and TLS provider fixtures"]
async fn hosted_responses_fixture() {
    let env = |name| std::env::var(name).unwrap_or_else(|_| panic!("{name} required"));
    let db_url = env("CENTAERIS_TEST_POSTGRES_URL");
    let api_url = env("CENTAERIS_NATIVE_FIXTURE_API");
    let token = env("CENTAERIS_NATIVE_FIXTURE_TOKEN");
    let key = env("AGENT_RUN_AUTHORIZATION_SIGNING_KEY");
    let certificate = std::fs::read(env("CENTAERIS_NATIVE_FIXTURE_CA")).expect("read fixture CA");
    let http = reqwest::Client::builder()
        .add_root_certificate(reqwest::Certificate::from_pem(&certificate).expect("fixture CA"))
        .retry(reqwest::retry::never())
        .redirect(reqwest::redirect::Policy::none())
        .no_proxy()
        .timeout(Duration::from_secs(10))
        .build()
        .expect("construct fixture client");
    let store = Arc::new(PostgresRuntimeStore::new(&db_url).expect("bootstrap Runtime schema"));
    let seed = http
        .post(format!("{api_url}/__native_fixture/seed"))
        .send()
        .await
        .expect("seed fixture")
        .error_for_status()
        .expect("fixture seed accepted")
        .json::<Seed>()
        .await
        .expect("fixture seed result");
    let start = seed
        .start
        .validate(key.as_bytes())
        .expect("verify signed fixture start");
    let gateway = NativeModelGateway { http: http.clone() };
    let authorize = || async {
        gateway
            .authorize(
                &api_url,
                &token,
                &start,
                &seed.lease_owner,
                store.clone(),
                None,
            )
            .await
            .expect("Django issues native grant")
            .expect("fixture provider selected for native route")
    };
    let make_client = |native| {
        ApiModelClient::new(ApiModelClientConfig {
            api_internal_url: api_url.clone(),
            internal_api_token: token.clone(),
            agent_run_id: start.agent_run_id.clone(),
            model_config_ref: start.authorization.model_config_ref.clone(),
            authorization_ref: start.authorization.id.clone(),
            authorization_digest: start.authorization_digest.clone(),
            thinking_mode: start.authorization.thinking_mode.clone(),
            model_max_output_tokens: start.model_max_output_tokens,
        })
        .with_native(Some(native))
    };
    struct Captured {
        host: Arc<dyn AttemptHost>,
        accepted: OnceLock<Dispatch>,
        writes: std::sync::atomic::AtomicUsize,
    }
    impl AttemptHost for Captured {
        fn admit<'a>(
            &'a self,
            dispatch: &'a Dispatch,
            fingerprint: [u8; 32],
            child: Option<&'a SubagentDispatch>,
        ) -> futures::future::BoxFuture<'a, Result<(), String>> {
            Box::pin(async move {
                self.host.admit(dispatch, fingerprint, child).await?;
                self.accepted
                    .set(dispatch.clone())
                    .expect("one admitted request");
                Ok(())
            })
        }
        fn record(
            &self,
            dispatch: &Dispatch,
            outcome: &AttemptOutcome,
        ) -> Result<(), &'static str> {
            assert_eq!(self.accepted.get(), Some(dispatch));
            self.writes.fetch_add(1, Ordering::Relaxed);
            self.host.record(dispatch, outcome)
        }
    }
    let mut native = authorize().await;
    let captured = Arc::new(Captured {
        host: native.0.host.clone(),
        accepted: OnceLock::new(),
        writes: Default::default(),
    });
    Arc::get_mut(&mut native.0).unwrap().host = captured.clone();
    let client = make_client(native.clone());
    let session_id = &start.authorization.session_id;
    let request = fixture_request(
        session_id,
        &start.turn_id,
        client
            .get_session_config(session_id)
            .expect("read native session model configuration")
            .expect("native model configuration"),
    );
    let mut events = Vec::new();
    let result = client
        .generate_stream(&request, &mut |event| events.push(event))
        .await
        .expect("native provider returns a complete response");
    assert_eq!(result.generate_result.content, "fixture-ok");
    assert_eq!(result.generate_result.usage.input_tokens, Some(8));
    assert_eq!(result.generate_result.usage.output_tokens, Some(2));
    assert_eq!(result.generate_result.usage.total_tokens, Some(12));
    assert_eq!(result.provider_attempts, 1);
    assert_eq!(
        events
            .iter()
            .filter(|event| matches!(event, ModelClientStreamEvent::Done { .. }))
            .count(),
        1,
    );
    // Reuse the recorded ID as if the acknowledgement was lost. No prompt or
    // credential is needed to deliver a receipt a second time.
    let id = store
        .with_client(|db| {
            db.query_one(
                r#"SELECT id FROM public.app_core_modelrunlog WHERE "agentRunId"=$1"#,
                &[&start.agent_run_id],
            )
            .map(|row| row.get::<_, String>(0))
            .map_err(|err| err.to_string())
        })
        .expect("one provider attempt");
    let dispatch = captured
        .accepted
        .get()
        .expect("admission received the final request");
    assert_eq!(dispatch.id, id);
    assert_eq!(dispatch.owner.user_id, start.authorization.user_id);
    assert_eq!(
        dispatch.owner.workspace_id,
        start.authorization.workspace_id
    );
    assert_eq!(
        dispatch.owner.model_config_ref,
        start.authorization.model_config_ref
    );
    assert_eq!(dispatch.estimated_tokens, 72);
    let fact = AttemptOutcome {
        status: AttemptStatus::Success,
        error: "",

        usage: result.generate_result.usage.clone(),
    };
    let diagnostic = format!("{dispatch:?} {fact:?}");
    for secret in [
        "Reply with fixture-ok.",
        "fixture-ok",
        native.0.bearer.trim_start_matches("Bearer "),
    ] {
        assert!(!diagnostic.contains(secret));
    }
    let host = captured.host.clone();
    let retry = dispatch.clone();
    let mut different = fact.clone();
    different.usage.total_tokens = Some(13);
    let writes = captured.writes.load(Ordering::Relaxed);
    deliver(captured.clone(), retry.clone(), different.clone())
        .await
        .unwrap();
    assert_eq!(captured.writes.load(Ordering::Relaxed), writes + 1);
    let mut overflow = fact.clone();
    overflow.usage.total_tokens = Some(u64::MAX);
    deliver(captured.clone(), retry.clone(), overflow)
        .await
        .unwrap();
    assert_eq!(captured.writes.load(Ordering::Relaxed), writes + 2);
    // A NUL in a text parameter is rejected permanently by PostgreSQL.
    let mut invalid = fact.clone();
    invalid.error = "invalid\0receipt";
    deliver(captured.clone(), retry.clone(), invalid.clone())
        .await
        .unwrap();
    assert_eq!(captured.writes.load(Ordering::Relaxed), writes + 3);
    tokio::task::spawn_blocking(move || {
        assert_eq!(
            host.record(&retry, &invalid),
            Err("native_model_log_rejected")
        );
        let conflict = Err("native_model_receipt_conflict");
        assert_eq!(host.record(&retry, &different), conflict);
        let mut changed_usage = fact.clone();
        changed_usage.usage.cache_creation_input_tokens =
            match fact.usage.cache_creation_input_tokens {
                Some(0) => None,
                None => Some(0),
                Some(_) => panic!("fixture expects omitted or explicit zero cache creation"),
            };
        assert_eq!(host.record(&retry, &changed_usage), conflict);
        let mut failed = fact.clone();
        failed.status = AttemptStatus::Error;
        assert_eq!(host.record(&retry, &failed), conflict);
        failed.status = fact.status;
        failed.error = "provider_stream_cancelled";
        assert_eq!(host.record(&retry, &failed), conflict);
        let mut other_model = retry.clone();
        Arc::make_mut(&mut other_model.owner)
            .model_config_ref
            .push_str("-other");
        assert_eq!(host.record(&other_model, &fact), conflict);
        let mut other_run = retry.clone();
        Arc::make_mut(&mut other_run.owner)
            .agent_run_id
            .push_str("-other");
        assert_eq!(host.record(&other_run, &fact), conflict);
        host.record(&retry, &fact).expect("unchanged receipt");
    })
    .await
    .unwrap();
    for changed in [false, true] {
        let mut redelivery = request.clone();
        if changed {
            redelivery.prepared_prompt.messages[0]
                .content
                .push_str("changed");
        }
        let duplicate = native
            .generate_stream(
                &redelivery,
                &mut |_| panic!("refused replay emitted output"),
                dispatch.clone(),
                None,
                None,
                Instant::now() + Duration::from_secs(10),
            )
            .await
            .expect_err("the same dispatch must not reach the provider twice");
        assert_eq!(
            duplicate.provider_code.as_deref(),
            Some(if changed {
                "native_model_dispatch_conflict"
            } else {
                "native_model_dispatch_duplicate"
            })
        );
        assert_eq!(duplicate.delivery, ModelDelivery::NotSent);
        assert!(!duplicate.retryable);
    }
    // The first call reported 12 tokens before this limit existed. Its native
    // total must block the next dispatch, even though input plus output is 10.
    store
        .with_client(|db| {
            db.execute(
                r#"INSERT INTO public.app_core_modelquota
                 (id,workspace_id,user_id,scope,"limit","windowKind",
                  "durationSeconds","timeZone","resetDay","resetMinute",enabled)
               VALUES ('quota_fixture',$1,$2::text::bigint,'member',12,
                       'rolling',18000,'UTC',1,0,true)"#,
                &[&dispatch.owner.workspace_id, &dispatch.owner.user_id],
            )
            .map_err(|err| err.to_string())
        })
        .expect("activate a member token limit");
    for (has_id, reason) in [
        (false, "model_quota_unavailable"),
        (true, "model_quota_exhausted"),
    ] {
        let mut probe = dispatch.clone();
        probe.id.push_str("-quota");
        probe.has_request_id = has_id;
        let refused = native
            .generate_stream(
                &request,
                &mut |_| panic!("quota rejection emitted output"),
                probe,
                None,
                None,
                Instant::now() + Duration::from_secs(10),
            )
            .await
            .expect_err("member limit must prevent dispatch");
        assert_eq!(refused.provider_code.as_deref(), Some(reason));
        assert_eq!(refused.delivery, ModelDelivery::NotSent);
        assert!(!refused.retryable);
    }
    let unselected_context = serde_json::from_value(serde_json::json!({"sources": [{
        "sourceId": "src_aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "name": "Unselected source name",
    }]}))
    .expect("test context");
    let material_client = client.clone().with_shared_material_context(
        Some(&unselected_context),
        session_id,
        &seed.lease_owner,
    );
    let mut material_request = request.clone();
    material_request.prepared_prompt.messages = material_client
        .prepare_main_messages(&material_request.prepared_prompt.messages)
        .expect("prepare fixture material")
        .expect("fixture includes a material message");
    let denied = material_client
        .generate_stream(&material_request, &mut |_| {})
        .await
        .expect_err("native material dispatch requires a committed request witness");
    assert_eq!(
        denied.provider_code.as_deref(),
        Some(SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED)
    );
    assert_eq!(denied.provider_attempts, 0);
    let authorized = authorize().await;
    let revoked = authorized
        .generate_stream(
            &material_request,
            &mut |_| {},
            authorized
                .dispatch(&material_request, None, None, 1)
                .unwrap(),
            material_client.shared_material_authority(),
            None,
            Instant::now() + Duration::from_secs(10),
        )
        .await
        .expect_err(
            "material revalidation must deny an unselected context before the native provider",
        );
    assert_eq!(
        revoked.provider_code.as_deref(),
        Some(SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED)
    );
    assert_eq!(revoked.provider_attempts, 0);

    // Once bound to a root turn, neither entry point may dispatch without its witness.
    let bound = client
        .clone()
        .with_shared_material_context(None, session_id, &seed.lease_owner);
    for denied in [
        bound.generate(&request).await,
        bound
            .generate_stream(&request, &mut |_| {
                panic!("missing witness emitted a preview")
            })
            .await,
    ] {
        let error = denied.expect_err("missing dispatch witness");
        assert_eq!(error.delivery, ModelDelivery::NotSent);
        assert_eq!(error.provider_attempts, 0);
        assert_eq!(
            error.provider_code.as_deref(),
            Some(SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED)
        );
    }

    let assert_no_dispatch = |client: ApiModelClient, request: ModelClientRequest| async move {
        let failure = client
            .generate(&request)
            .await
            .expect_err("non-streaming dispatch must also recheck authority");
        assert_eq!(
            failure.provider_code.as_deref(),
            Some("native_model_authority_denied")
        );
        assert_eq!(failure.delivery, ModelDelivery::NotSent);
        assert!(!failure.retryable);
        let error = client
            .generate_stream(&request, &mut |_| {})
            .await
            .expect_err("native provider dispatch must be denied");
        assert_eq!(
            error.provider_code.as_deref(),
            Some("native_model_authority_denied")
        );
        assert!(!error.retryable);
    };

    let mut unbound = request.clone();
    unbound.session_id = "child-session".into();

    // PostgreSQL rejects NUL in a text parameter, so authority lookup fails
    // before it can decide whether this child is allowed to dispatch.
    let unavailable = client
        .clone()
        .for_subagent(crate::api_model_client::SubagentDispatch::new(
            "subagent.run:\0",
            &unbound.session_id,
            "fixture-child-lease",
        ));
    for result in [
        unavailable.generate(&unbound).await,
        unavailable.generate_stream(&unbound, &mut |_| {}).await,
    ] {
        let error = result.expect_err("authority lookup failed before dispatch");
        assert_eq!(
            error.provider_code.as_deref(),
            Some("native_model_authority_unavailable")
        );
        assert_eq!(error.delivery, ModelDelivery::NotSent);
        assert!(!error.retryable);
        assert_eq!(error.provider_attempts, 0);
        let failure = crate::api_model_client::hosted_model_failure(&error.message).unwrap();
        assert_eq!(failure.reason_type, "native_model_authority_unavailable");
    }

    let missing_child =
        client
            .clone()
            .for_subagent(crate::api_model_client::SubagentDispatch::new(
                "subagent.run:missing",
                &unbound.session_id,
                "fixture-child-lease",
            ));
    assert_no_dispatch(missing_child, unbound).await;

    let set_cancelled = |cancelled: bool| {
        let changed = store
            .with_execution_control_client(|db| {
                db.execute(
                    r#"UPDATE public.app_core_agentrun SET "preAdmissionCancelledAt" =
                     CASE WHEN $2 THEN clock_timestamp() ELSE NULL END WHERE id=$1"#,
                    &[&start.agent_run_id, &cancelled],
                )
                .map_err(|error| error.to_string())
            })
            .expect("toggle fixture cancellation");
        assert_eq!(changed, 1);
    };
    set_cancelled(true);
    assert_no_dispatch(client.clone(), request.clone()).await;
    set_cancelled(false);

    http.post(format!("{api_url}/__native_fixture/rotate"))
        .send()
        .await
        .expect("request fixture credential rotation")
        .error_for_status()
        .expect("fixture credential rotated");
    assert_no_dispatch(client, request.clone()).await;
    let client = make_client(authorize().await);

    store
        .with_execution_control_client(|db| {
            db.execute(
                "UPDATE runtime.runtime_jobs SET lease_expires_at_ms=0 WHERE job_id=$1",
                &[&format!("agent_run.lifecycle:{}", start.agent_run_id)],
            )
            .map_err(|error| error.to_string())
        })
        .expect("expire fixture execute lease");
    assert_no_dispatch(client.clone(), request.clone()).await;
    store
        .with_execution_control_client(|db| {
            db.execute(
                "UPDATE runtime.runtime_jobs SET lease_expires_at_ms=(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint+60000 WHERE job_id=$1",
                &[&format!("agent_run.lifecycle:{}", start.agent_run_id)],
            ).map_err(|error| error.to_string())?;
            db.execute(
                "DELETE FROM public.app_core_workspacemembership WHERE id=(SELECT membership_ref FROM public.app_core_agentrun WHERE id=$1)",
                &[&start.agent_run_id],
            ).map_err(|error| error.to_string())
        })
        .expect("restore fixture lease and revoke membership");
    assert_no_dispatch(client, request).await;

    let counts = http
        .get(format!("{api_url}/__native_fixture/counts"))
        .send()
        .await
        .expect("read fixture traffic counts")
        .json::<Counts>()
        .await
        .expect("fixture traffic counts");
    assert_eq!(
        counts,
        Counts {
            provider_requests: 1,
            legacy_requests: 0
        }
    );
    let usage = store
        .with_client(|db| {
            db.query_one(
                r#"SELECT status,"promptTokens","completionTokens","totalTokens",
                          "promptCacheHitTokens","promptCacheMissTokens","cacheCreationInputTokens","reasoningTokens"
                   FROM public.app_core_modelrunlog WHERE "agentRunId"=$1"#,
                &[&start.agent_run_id],
            )
            .map(|row| {
                (
                    row.get::<_, String>(0),
                    row.get::<_, i64>(1),
                    row.get::<_, i64>(2),
                    row.get::<_, i64>(3),
                    row.get::<_, Option<i64>>(4),
                    row.get::<_, Option<i64>>(5),
                    row.get::<_, Option<i64>>(6),
                    row.get::<_, Option<i64>>(7),
                )
            })
            .map_err(|error| error.to_string())
        })
        .expect("read durable fixture usage");
    let reported = result.generate_result.usage;
    let count = |tokens: Option<u64>| tokens.map(|value| i64::try_from(value).unwrap());
    assert_eq!(
        usage,
        (
            "success".to_owned(),
            8,
            2,
            12,
            count(reported.prompt_cache_hit_tokens),
            count(reported.prompt_cache_miss_tokens),
            count(reported.cache_creation_input_tokens),
            count(reported.reasoning_tokens),
        )
    );
}
