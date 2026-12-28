//! Both hosts send the same prepared prompt through their own client and HTTP transport.
use std::time::Duration;

use centaeris_core::model::{
    ModelClient, ModelClientErrorKind, ModelClientRequest, ModelClientStreamEvent as Event,
    ModelDelivery, ModelSessionConfig, ModelSessionConfigStore,
};
use serde_json::Value;
use tokio::io::{AsyncBufReadExt, AsyncReadExt, AsyncWriteExt, BufReader};
use tokio::net::{TcpListener, TcpStream};
use tokio::time::timeout;

pub const APIS: [&str; 3] = [
    "openai-completions",
    "openai-responses",
    "anthropic-messages",
];

use centaeris_core::runtime::contracts::ProviderTokenUsageV1;

#[derive(Clone, Copy, PartialEq, Eq)]
pub enum Scenario {
    Prepared,
    CoreTurn,
    LostResponse,
    MeteredRejection,
    FailedStream,
    Tools,
    Truncated,
}

pub fn cases() -> impl Iterator<Item = (&'static str, bool, Scenario)> {
    APIS.into_iter()
        .flat_map(|api| [false, true].map(|stream| (api, stream, Scenario::Prepared)))
        .chain([
            ("openai-responses", true, Scenario::CoreTurn),
            ("openai-responses", true, Scenario::FailedStream),
            ("openai-responses", false, Scenario::MeteredRejection),
            ("openai-responses", true, Scenario::MeteredRejection),
        ])
        .chain([false, true].into_iter().flat_map(|stream| {
            [Scenario::LostResponse, Scenario::Tools, Scenario::Truncated]
                .map(|kind| ("openai-completions", stream, kind))
        }))
}

pub struct Case {
    scenario: Scenario,
    pub base: String,
    listener: TcpListener,
    pub api: &'static str,
    stream: bool,
    key: &'static str,
}

impl Case {
    pub async fn start(
        (api, stream, scenario): (&'static str, bool, Scenario),
        key: &'static str,
    ) -> Self {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        Self {
            base: format!("http://{}/v1", listener.local_addr().unwrap()),
            listener,
            scenario,
            api,
            stream,
            key,
        }
    }

    pub fn is_turn(&self) -> bool {
        self.scenario == Scenario::CoreTurn
    }

    async fn once<T>(&self, script: &Value, call: impl std::future::Future<Output = T>) -> T {
        let mut arrived = false;
        let result = timeout(Duration::from_secs(15), async {
            tokio::select! {
                biased;
                _ = async {
                    let (mut socket,_)=self.listener.accept().await.unwrap();
                    arrived=true;
                    self.reply(&mut socket,script).await;
                    drop(socket);
                    self.listener.accept().await.unwrap()
                }=>panic!("unexpected second provider connection"),
                result=call=>result,
            }
        })
        .await
        .expect("local provider timeout");
        assert!(arrived, "no provider request");
        result
    }

    pub async fn check(
        self,
        client: &impl ModelClient,
        config: ModelSessionConfig,
        store: &impl ModelSessionConfigStore,
    ) -> (bool, ProviderTokenUsageV1) {
        let fixture: Value =
            serde_json::from_str(include_str!("../fixtures/model-client-parity.json")).unwrap();
        let mut script = fixture["protocols"][self.api].clone();
        assert_eq!(config.api_base.as_ref(), Some(&self.base));
        assert_eq!(config.model, fixture["model"].as_str().unwrap());
        let expected_usage: ProviderTokenUsageV1 =
            serde_json::from_value(script["expected"]["result"]["usage"].clone()).unwrap();
        if self.scenario == Scenario::FailedStream {
            script["sse"] = serde_json::json!([{"type":"response.failed","response":{
                "id":"probe-failed","status":"failed","error":{"code":"server_error"},
                "usage":{"input_tokens":"bad","output_tokens":2,"total_tokens":12}
            }}]);
        }
        if self.is_turn() {
            let usage = self.once(&script, run_turn(client, store)).await;
            assert_eq!(usage, expected_usage);
            return (true, usage);
        }
        if matches!(self.scenario, Scenario::Tools | Scenario::Truncated) {
            tool_batch(&mut script, self.scenario == Scenario::Truncated);
        }
        let request = ModelClientRequest {
            session_id: "probe-session".into(),
            turn_id: "probe-turn".into(),
            loop_index: 1,
            provider_prompt_cache_key: Some(
                fixture["providerPromptCacheKey"].as_str().unwrap().into(),
            ),
            provider_prompt_cache_retention: None,
            system_prompt_manifest_json: None,
            compression_stats_json: None,
            context_token_estimate: 64,
            prepared_prompt: serde_json::from_value(fixture["prompt"].clone()).unwrap(),
            session_config: config,
        };
        let mut preview = String::new();
        let mut usage = None;
        let mut done = None;
        let mut ready = Vec::new();
        let mut sink = |event| {
            assert!(done.is_none(), "event after terminal response");
            match event {
                Event::ToolCallPreparing { .. } => {}
                Event::ToolCallReady {
                    call_id,
                    name,
                    args_json,
                    ..
                } => {
                    ready.push((
                        call_id,
                        name,
                        serde_json::from_str::<Value>(&args_json).unwrap(),
                    ));
                }
                Event::Token { content } => preview.push_str(&content),
                Event::ReplaceContent { content } => preview = content,
                Event::Usage { usage: observed } => usage = Some(observed),
                Event::Done { finish_reason } => done = Some(finish_reason),
                Event::RequestStart { .. } | Event::Status { .. } => {}
                _ => panic!("unexpected event in text response"),
            }
        };
        let call = if self.stream {
            client.generate_stream(&request, &mut sink)
        } else {
            client.generate(&request)
        };
        let result = self.once(&script, call).await;
        assert!(
            !format!("{result:?}").contains(self.key),
            "credential in model result"
        );
        if matches!(
            self.scenario,
            Scenario::FailedStream | Scenario::MeteredRejection
        ) {
            let error = result.unwrap_err();
            assert!(ready.is_empty() && done.is_none());
            assert_eq!(error.provider_attempts, 1);
            assert!(!error.retryable);
            let counts = ProviderTokenUsageV1 {
                output_tokens: Some(2),
                total_tokens: (self.scenario == Scenario::FailedStream).then_some(12),
                ..Default::default()
            };
            assert_eq!(error.usage.as_deref(), Some(&counts));
            return (false, counts);
        }
        if matches!(self.scenario, Scenario::Truncated | Scenario::LostResponse) {
            let error = result.unwrap_err();
            assert!(ready.is_empty() && done.is_none());
            assert!(!error.retryable);
            assert_eq!(error.provider_attempts, 1);
            if self.scenario == Scenario::LostResponse {
                assert_eq!(error.kind, ModelClientErrorKind::Network);
                assert_eq!(error.delivery, ModelDelivery::Unknown);
                assert!(error.usage.is_none());
                return (false, ProviderTokenUsageV1::default());
            }
            assert_eq!(error.kind, ModelClientErrorKind::InvalidResponse);
            assert_eq!(error.usage.as_deref(), Some(&expected_usage));
            return (false, expected_usage);
        }
        let response = result.expect("successful model call");
        assert_eq!(response.provider_attempts, 1);
        let actual = response.generate_result;
        assert_eq!(actual.usage, expected_usage);
        if self.scenario == Scenario::Tools {
            let expected = [
                (
                    "call_a".to_owned(),
                    "read_material".to_owned(),
                    serde_json::json!({"item_id":8}),
                ),
                (
                    "call_b".to_owned(),
                    "read_material".to_owned(),
                    serde_json::json!({"item_id":9}),
                ),
            ];
            let calls = actual
                .tool_calls
                .into_iter()
                .map(|call| {
                    (
                        call.id,
                        call.name,
                        serde_json::from_str::<Value>(&call.args_json).unwrap(),
                    )
                })
                .collect::<Vec<_>>();
            assert_eq!(calls, expected);
            if self.stream {
                assert_eq!(ready, expected);
                assert_eq!(done.unwrap().as_deref(), Some("tool_calls"));
            }
        } else {
            assert!(ready.is_empty());
            assert_eq!(
                serde_json::to_value(&actual).unwrap(),
                script["expected"]["result"]
            );
            if self.stream {
                assert_eq!(preview, actual.content);
                assert_eq!(usage.as_ref(), Some(&actual.usage));
                assert_eq!(
                    done.unwrap().as_deref(),
                    script["expected"]["finishReason"].as_str()
                );
            }
        }
        (true, actual.usage)
    }

    async fn reply(&self, socket: &mut TcpStream, script: &Value) {
        let mut reader = BufReader::new(&mut *socket);
        let mut line = String::new();
        reader.read_line(&mut line).await.unwrap();
        assert!(
            line == format!("POST {} HTTP/1.1\r\n", script["path"].as_str().unwrap()),
            "unexpected provider route"
        );
        let mut length = None;
        let mut json = false;
        let mut authenticated = false;
        let mut version = false;
        let messages = self.api == "anthropic-messages";
        loop {
            line.clear();
            reader.read_line(&mut line).await.unwrap();
            if line == "\r\n" {
                break;
            }
            let (name, value) = line.split_once(':').expect("malformed request header");
            let value = value.trim();
            match name.to_ascii_lowercase().as_str() {
                "content-length" => length = Some(value.parse::<usize>().unwrap()),
                "content-type" => json = value == "application/json",
                "authorization" | "x-api-key" => {
                    assert!(!authenticated, "duplicate provider credentials");
                    if messages {
                        assert!(name.eq_ignore_ascii_case("x-api-key") && value == self.key);
                    } else {
                        assert!(
                            name.eq_ignore_ascii_case("authorization")
                                && value.strip_prefix("Bearer ") == Some(self.key)
                        );
                    }
                    authenticated = true;
                }
                "anthropic-version" => {
                    assert!(value == "2023-06-01");
                    version = true;
                }
                "x-internal-token" | "x-opencode-session" | "commandcode-session-id" => {
                    panic!("unexpected host header on custom provider")
                }
                _ => assert!(
                    !value.contains(self.key),
                    "credential outside authentication header"
                ),
            }
        }
        assert!(json && authenticated);
        assert_eq!(version, messages);
        let mut bytes = vec![0; length.filter(|n| (1..=100_000).contains(n)).unwrap()];
        reader.read_exact(&mut bytes).await.unwrap();
        let body = std::str::from_utf8(&bytes).unwrap();
        assert!(
            !body.contains(self.key) && !body.contains("mock-internal"),
            "credential in body"
        );
        let mut expected = script["expected"]["request"].clone();
        if self.stream {
            expected.as_object_mut().unwrap().extend(
                script["expected"]["streamOverrides"]
                    .as_object()
                    .unwrap()
                    .clone(),
            );
        }
        if self.is_turn() {
            let value = serde_json::from_str::<Value>(body).unwrap();
            assert_eq!(value["model"], "fixture-model");
            assert_eq!(value["stream"], true);
            assert!(value["input"]
                .to_string()
                .contains("Reply with fixture-ok."));
        } else {
            assert_eq!(serde_json::from_str::<Value>(body).unwrap(), expected);
        }
        if self.scenario == Scenario::LostResponse {
            return;
        }

        let (mime, payload) = if self.scenario == Scenario::MeteredRejection {
            (
                "application/json",
                serde_json::json!({"error":{
                    "code":"rate_limit_exceeded","usage":{"output_tokens":2}
                }})
                .to_string(),
            )
        } else if self.stream {
            let mut frames = String::new();
            for event in script["sse"].as_array().unwrap() {
                frames.push_str("data: ");
                if let Some(text) = event.as_str() {
                    frames.push_str(text);
                } else {
                    frames.push_str(&event.to_string());
                }
                frames.push_str("\n\n");
            }
            ("text/event-stream", frames)
        } else {
            ("application/json", script["json"].to_string())
        };
        let status = if self.scenario == Scenario::MeteredRejection {
            "429 Too Many Requests"
        } else {
            "200 OK"
        };
        let reply = format!(
            "HTTP/1.1 {status}\r\nContent-Type: {mime}\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{payload}",
            payload.len()
        );
        socket.write_all(reply.as_bytes()).await.unwrap();
    }
}

async fn run_turn(
    client: &impl ModelClient,
    store: &impl ModelSessionConfigStore,
) -> ProviderTokenUsageV1 {
    use centaeris_core::{
        execution::*,
        runtime::{
            AgentRunInitialInput, AgentRunRequest, AgentRuntime, AgentRuntimeConfig,
            ToolConcurrencyCoordinator, ToolSafePoint,
        },
        tool::layer::ToolLayer,
    };
    use centaeris_runtime_sqlite::SqliteRuntimeStore;
    use std::sync::Arc;

    struct NoCommands;
    impl ExecutionHostRunner for NoCommands {
        fn status(&self, _: &ExecutionPolicy) -> Result<ExecutionHostStatus, ExecutionError> {
            Ok(ExecutionHostStatus::transient_ready(false))
        }
        fn run_file_system_operation(
            &self,
            _: ExecutionFileSystemRequest,
        ) -> Result<ExecutionFileSystemOutput, ExecutionFileSystemError> {
            Err(ExecutionFileSystemError::new(
                ExecutionFileSystemErrorKind::NotFound,
                "empty fixture workspace",
            ))
        }
        fn run_host_command(
            &self,
            _: Option<&str>,
            _: ExecutionCommandRequest,
            _: Option<&ExecutionCancellationProbe>,
        ) -> Result<ExecutionHostCommandOutput, ExecutionError> {
            panic!("a text-only turn must not execute commands")
        }
    }
    let root = tempfile::tempdir().unwrap();
    let db = SqliteRuntimeStore::new(root.path().join("runtime.sqlite")).unwrap();
    let jobs = Arc::new(db.job_store(129).unwrap());
    let binding = ExecutionHostBinding::new(
        ExecutionHostMode::Remote,
        Arc::new(NoCommands),
        root.path().to_owned(),
        ExecutionPolicy::workspace_write_no_network(root.path()),
    )
    .unwrap();
    let tools = ToolLayer::try_new_with_skill_catalog_config_and_execution_host_binding(
        Default::default(),
        Arc::new(binding),
    )
    .unwrap();
    let engine = AgentRuntime::new(
        jobs,
        db,
        tools,
        AgentRuntimeConfig {
            enable_prompt_compaction: false,
            model_max_output_tokens: 1024,
            ..Default::default()
        },
        ToolConcurrencyCoordinator::new(1),
    );
    let mut usage = Vec::new();
    let mut started = 0;
    let result = engine
        .process_turn_loop_online_with_model_client_stream_cancellable_and_tool_safe_point_async(
            AgentRunRequest {
                session_id: "probe-session".into(),
                initial_turn_id: "probe-turn".into(),
                initial_input: AgentRunInitialInput::UserMessage("Reply with fixture-ok.".into()),
                agent_run_identity: None,
                runtime_scope: centaeris_core::model::prompt::PromptCompactionScopeV1::main(),
                resume_from_turn_id: None,
                auto_continue_after_resume_wait: None,
            },
            client,
            store,
            &mut |_| {},
            &|| Ok(None),
            &mut |point| {
                match point {
                    ToolSafePoint::ProviderUsage {
                        usage: reported, ..
                    } => usage.push(reported),
                    ToolSafePoint::ModelRequestStarted(request) => {
                        assert!(!request.request_id().is_empty());
                        started += 1;
                    }
                    _ => {}
                }
                Ok(())
            },
        )
        .await
        .expect("main turn through the selected host");
    assert_eq!(started, 1);
    assert_eq!(result.final_reply.as_deref(), Some("fixture-ok"));
    let totals = result.last_turn.unwrap().agent_run_resource_usage;
    assert_eq!(
        (
            totals.actual_input_tokens,
            totals.output_tokens,
            totals.total_tokens
        ),
        (Some(8), Some(2), Some(12))
    );
    assert_eq!(totals.provider_attempts, 1);
    assert_eq!(usage.len(), 1);
    usage.pop().unwrap()
}

fn tool_batch(script: &mut Value, truncated: bool) {
    let calls = serde_json::json!([
        {"id":"call_a","type":"function","function":{"name":"read_material","arguments":"{\"item_id\":8}"}},
        {"id":"call_b","type":"function","function":{"name":"read_material","arguments":if truncated {"{\"item_id\":"}else{"{\"item_id\":9}"}}}
    ]);
    let choice = &mut script["json"]["choices"][0];
    choice["message"] = serde_json::json!({"role":"assistant","content":null,"tool_calls":calls});
    choice["finish_reason"] = "tool_calls".into();
    for i in 0..2 {
        let mut call = calls[i].clone();
        call["index"] = i.into();
        script["sse"][i]["choices"][0]["delta"] = serde_json::json!({"tool_calls":[call]});
    }
    script["sse"][2]["choices"][0]["finish_reason"] = "tool_calls".into();
}
