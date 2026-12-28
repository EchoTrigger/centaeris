//! Core's tool_context_writer tests run these tool failures through PreparedPromptV1.
//! Replay their public message shapes through the shared Chat Completions client.

use std::sync::Mutex;

use centaeris_core::model::prepared_prompt::{
    project_chat_message_to_model_message, ModelMessageRoleV1, ModelMessageV1, ModelToolCallV1,
    PreparedPromptV1,
};
use centaeris_core::model::{
    ModelClient, ModelClientRequest, ModelProviderKind, ModelProviderRegistry, ModelSessionConfig,
    WireApi, CUSTOM_OPENAI_COMPATIBLE_PROVIDER_ID,
};
use centaeris_core::session::state::{ChatMessage, MessageRole, ModelMessageSemanticsV1};
use centaeris_core::tool::{ModelToolChoice, ModelToolDefinition};
use centaeris_model_client::GatewayModelClient;
use centaeris_model_gateway::{
    JsonHttpFuture, JsonHttpRequest, JsonHttpResponse, JsonHttpTransport,
};
use serde_json::{json, Value};

struct Provider<'a>(&'a Mutex<Vec<JsonHttpRequest>>);

impl JsonHttpTransport for Provider<'_> {
    fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            self.0.lock().unwrap().push(request.clone());
            Ok(JsonHttpResponse {
                timings: None,
                status_code: 200,
                headers: Default::default(),
                body_json: json!({
                    "id":"response-after-tool",
                    "choices":[{"message":{"content":"done"},"finish_reason":"stop"}]
                })
                .to_string(),
            })
        })
    }
}

async fn assert_tool_error_request(
    instruction: &str,
    call_id: &str,
    name: &str,
    description: &str,
    parameter: &str,
    argument: &str,
    content: &str,
) {
    let result = project_chat_message_to_model_message(
        &ChatMessage {
            message_id: "result".into(),
            role: MessageRole::Tool,
            content: content.into(),
            created_at_ms: 2,
            metadata: [
                ("executionHost".into(), "/workspace/private".into()),
                ("runtimeDiagnostics".into(), "host-only diagnostic".into()),
            ]
            .into(),
        },
        &ModelMessageSemanticsV1::ToolResult {
            tool_call_id: call_id.into(),
            tool_name: name.into(),
            status: "error".into(),
            result_state: "failed".into(),
            error_kind: None,
            object_refs: Vec::new(),
            transition_reason: None,
        },
    )
    .unwrap();
    let prompt = PreparedPromptV1::new(
        Some("You are Centaeris.".into()),
        vec![
            ModelMessageV1 {
                message_id: "user".into(),
                role: ModelMessageRoleV1::User,
                content: instruction.into(),
                tool_calls: Vec::new(),
                tool_call_id: None,
                reasoning_content: None,
            },
            ModelMessageV1 {
                message_id: "assistant".into(),
                role: ModelMessageRoleV1::Assistant,
                content: String::new(),
                tool_calls: vec![ModelToolCallV1 {
                    id: call_id.into(),
                    name: name.into(),
                    args_json: json!({(parameter):argument}).to_string(),
                }],
                tool_call_id: None,
                reasoning_content: None,
            },
            result,
        ],
        vec![ModelToolDefinition {
            name: name.into(),
            description: description.into(),
            input_schema: json!({
                "type":"object", "properties":{(parameter):{"type":"string"}},
                "required":[parameter], "additionalProperties":false
            }),
        }],
        ModelToolChoice::Auto,
        512,
    )
    .unwrap();
    let requests = Mutex::new(Vec::new());
    let client = GatewayModelClient::new(
        WireApi::OpenAiChatCompletions,
        ModelProviderRegistry::new(),
        Provider(&requests),
    );
    let response = client
        .generate(&ModelClientRequest {
            session_id: "chat-tool-boundary".into(),
            turn_id: "turn-after-tool-error".into(),
            loop_index: 1,
            provider_prompt_cache_key: None,
            provider_prompt_cache_retention: None,
            system_prompt_manifest_json: None,
            compression_stats_json: None,
            context_token_estimate: 256,
            prepared_prompt: prompt,
            session_config: ModelSessionConfig {
                provider_kind: ModelProviderKind::Custom,
                provider_id: CUSTOM_OPENAI_COMPATIBLE_PROVIDER_ID.into(),
                model: "test-model".into(),
                api_base: Some("https://provider.invalid/v1".into()),
                timeout_ms: 5_000,
                max_retries: 0,
                retry_backoff_ms: 0,
                max_output_tokens: Some(512),
                ..Default::default()
            },
        })
        .await
        .expect("serialize next OpenAI-compatible request");
    assert_eq!(response.generate_result.content, "done");
    let requests = requests.lock().unwrap();
    assert_eq!(requests.len(), 1);
    assert_eq!(requests[0].method, "POST");
    let body = requests[0].body_json.as_str();
    let request: Value = serde_json::from_str(body).unwrap();
    let messages = request["messages"].as_array().unwrap();
    let tool = messages.last().expect("tool result message");
    assert_eq!(tool["role"], "tool");
    assert_eq!(tool["tool_call_id"], call_id);
    assert_eq!(tool["content"], content);
    for private in [
        "executionHost",
        "runtimeDiagnostics",
        "/workspace/",
        "host-only diagnostic",
    ] {
        assert!(!body.contains(private));
    }
}

#[tokio::test]
async fn bash_exit_127_stderr_reaches_openai_request_without_host_details() {
    assert_tool_error_request(
        "Run the requested command.",
        "call-bash-exit-127",
        "bash",
        "Run a foreground command.",
        "command",
        "centaeris_command_that_does_not_exist_127",
        "Command failed with exit code 127.\nstderr:\nbash: centaeris_command_that_does_not_exist_127: command not found",
    ).await;
}

#[tokio::test]
async fn file_io_failure_reaches_openai_request_with_actionable_logical_path() {
    assert_tool_error_request(
        "Read the requested project file.",
        "call-read-missing-file",
        "read",
        "Read a project file.",
        "path",
        "missing/report.txt",
        "path does not exist: missing/report.txt",
    )
    .await;
}
