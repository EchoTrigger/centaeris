use super::*;
use crate::agent_runtime::model_session_config_and_registry;
use crate::handlers::{handle_request_async, RuntimeHostState};
use crate::protocol::HostCommandRequest;
use crate::runtime_rpc_transport::RuntimeServerClientHub;
use crate::subagent_scheduler::queue_tests::Profile;
use serde_json::{json, Value};
use std::sync::Arc;
use tokio::io::{AsyncBufReadExt, AsyncWriteExt, BufReader};

const CUSTOM: &str = "custom.discovery";
const KEY: &str = "synthetic-discovery-key";
const MODEL: &str = "Org/Chat:2026-A";

fn configure(request: Value) -> Result<AgentRuntimeConfigResponse, String> {
    set(serde_json::from_value(request).unwrap())
}

#[test]
fn discovery_rejects_route_and_credential_overrides() {
    for payload in [
        json!({"request": {"providerId": CUSTOM, "apiKey": KEY}}),
        json!({"request": {"providerId": CUSTOM, "baseUrl": "https://example.org"}}),
        json!({"request": {"provider_id": CUSTOM}}),
        json!({"request": {"providerId": CUSTOM}, "api": "openai-responses"}),
    ] {
        assert!(serde_json::from_value::<Discover>(payload).is_err());
    }
    assert!(serde_json::from_value::<AgentRuntimeConfigSetRequest>(json!({
        "modelAdditions": {"providerId":CUSTOM, "routeRevision":"v", "models":[], "baseUrl":"https://example.org"}
    })).is_err());
}

#[test]
fn custom_discovery_is_read_only_and_saves_only_reviewed_additions() {
    let _guard = crate::message_log::test_env_mutex()
        .lock()
        .unwrap_or_else(|p| p.into_inner());
    let isolated = Profile::new();
    assert_eq!(user_data_layout::profile_root(), isolated.root);
    user_data_layout::ensure_user_data_layout().unwrap();
    tokio::runtime::Builder::new_current_thread()
        .enable_all()
        .build()
        .unwrap()
        .block_on(check_custom_discovery());
}

async fn check_custom_discovery() {
    let server = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let base = format!("http://{}/v1", server.local_addr().unwrap());
    let mut providers = json!([{
        "providerId": CUSTOM, "name":"Test", "baseUrl":base, "api":"openai-completions",
        "models":[{"model":"previous","contextTokens":"32k","maxOutputTokens":"4k","supportsVision":false}]
    }]);
    configure(json!({"customModelProviders":providers})).unwrap();
    configure(json!({"modelProviderId":CUSTOM,"modelApiKey":KEY})).unwrap();
    configure(json!({"modelProviderId":CUSTOM,"model":"previous"})).unwrap();
    let config_bytes = || fs::read(runtime_config_file_path()).unwrap();
    let before = config_bytes();
    let secret_before = fs::read(runtime_secret_file_path()).unwrap();
    providers[0]["baseUrl"] = json!("https://example.org");
    assert!(configure(json!({"customModelProviders":providers})).is_err());
    let hub = Arc::new(RuntimeServerClientHub::default());
    let (writer, _outbound) = hub.connect().unwrap().unwrap();
    let request = || {
        handle_request_async(
            Arc::new(Mutex::new(RuntimeHostState::default())),
            HostCommandRequest {
                command: "agent_runtime_model_discover".into(),
                payload: json!({"request":{"providerId":CUSTOM}}),
            },
            writer.clone(),
        )
    };
    let reply = |body: Value| async move {
        let body = body.to_string();
        let (stream, _) = server.accept().await.unwrap();
        let mut reader = BufReader::new(stream);
        let mut header = String::new();
        while !header.ends_with("\r\n\r\n") {
            assert_ne!(reader.read_line(&mut header).await.unwrap(), 0);
        }
        assert!(header.starts_with("GET /v1/models HTTP/1.1"));
        assert!(header
            .to_lowercase()
            .contains(&format!("authorization: bearer {KEY}\r\n")));
        let current = tokio::task::spawn_blocking(|| get(AgentRuntimeConfigGetRequest {}))
            .await
            .unwrap()
            .unwrap();
        assert_eq!(current.model.as_deref(), Some("previous"));
        let response = format!(
            "HTTP/1.1 200 OK\r\nContent-Length: {}\r\n\r\n{body}",
            body.len()
        );
        reader
            .get_mut()
            .write_all(response.as_bytes())
            .await
            .unwrap();
    };
    let list = json!({"data":[
        {"id":"previous","context_window":9000,"max_output_tokens":7000},
        {"id":MODEL,"display_name":"Chat","context_window":64000,"max_output_tokens":4096,
            "input_modalities":["text","image"],"effort":{"supported_levels":["low","high"],"default_level":"low"}},
        {"id":"other"}
    ]});
    let (result, ()) = tokio::time::timeout(std::time::Duration::from_secs(5), async {
        tokio::join!(request(), reply(list))
    })
    .await
    .unwrap();
    let result = result.unwrap();
    assert!(!result.to_string().contains(KEY));
    assert_eq!(result["configuredModels"], json!(["previous"]));
    assert_eq!(result["models"][2]["contextTokens"], Value::Null);
    let mut additions = json!({"modelAdditions":{
        "providerId":CUSTOM, "routeRevision":result["routeRevision"], "models":result["models"]
    }});
    assert!(configure(additions.clone()).is_err());
    additions["modelAdditions"]["models"]
        .as_array_mut()
        .unwrap()
        .pop();
    let mut stale = additions.clone();
    stale["modelAdditions"]["routeRevision"] = json!("stale");
    assert!(configure(stale).is_err());
    let mut mixed = additions.clone();
    mixed["model"] = json!(MODEL);
    assert!(configure(mixed).is_err());
    assert_eq!(before, config_bytes());
    let saved = configure(additions.clone()).unwrap();
    assert_eq!(saved.model.as_deref(), Some("previous"));
    assert_eq!(saved.model_context_tokens, Some(32768));
    let bytes = config_bytes();
    configure(additions).unwrap();
    assert_eq!(bytes, config_bytes());
    assert_eq!(secret_before, fs::read(runtime_secret_file_path()).unwrap());
    assert!(!String::from_utf8(bytes).unwrap().contains(KEY));
    let mut providers = saved.custom_model_providers;
    providers[0].models[1].display_name = Some("Reviewed".into());
    configure(json!({"customModelProviders":providers})).unwrap();
    assert!(
        configure(json!({"modelProviderId":CUSTOM,"model":MODEL,"modelThinkingMode":"max"}))
            .is_err()
    );
    configure(json!({"modelProviderId":CUSTOM,"model":MODEL,"modelThinkingMode":"high"})).unwrap();
    let reloaded = get(AgentRuntimeConfigGetRequest {}).unwrap();
    let (session, registry) = model_session_config_and_registry(&reloaded).unwrap();
    assert_eq!(session.model, MODEL);
    assert_eq!(session.api_base.as_ref(), Some(&base));
    assert_eq!(session.max_output_tokens, Some(4096));
    assert_eq!(reloaded.model_context_tokens, Some(64000));
    assert_eq!(session.thinking_mode.as_deref(), Some("high"));
    assert!(
        registry
            .get(CUSTOM)
            .unwrap()
            .capability_profile
            .supports_vision
    );
    let entry = reloaded
        .selectable_models
        .iter()
        .find(|item| item.provider_id == CUSTOM && item.model == MODEL)
        .unwrap();
    assert_eq!(entry.display_name.as_deref(), Some("Reviewed"));
    assert_eq!(entry.model_thinking_modes, ["low", "high"]);
}

#[test]
fn template_additions_use_the_catalog_route_and_survive_custom_provider_edits() {
    const ID: &str = "deepseek.default";
    let _guard = crate::message_log::test_env_mutex()
        .lock()
        .unwrap_or_else(|p| p.into_inner());
    let isolated = Profile::new();
    assert_eq!(user_data_layout::profile_root(), isolated.root);
    user_data_layout::ensure_user_data_layout().unwrap();
    configure(json!({"modelProviderId":ID,"modelApiKey":KEY})).unwrap();
    let state = load_state().unwrap();
    let source = route(&state, &load_secret_state(&state).unwrap(), ID).unwrap();
    assert_eq!(source.catalog_id, Some("deepseek"));
    let existing = &template(ID).unwrap().models[0];
    let candidate = |model: &str| {
        json!({
            "model":model,"displayName":"New","contextTokens":128000,"maxOutputTokens":8192,
            "thinkingMode":"low","thinkingModes":["low","high"],"supportsVision":true
        })
    };
    let config = configure(json!({"modelAdditions":{
        "providerId":ID,"routeRevision":source.revision,"models":[candidate(&existing.model),candidate(MODEL)]
    }})).unwrap();
    assert_eq!(config.model, None);
    configure(json!({"customModelProviders":[]})).unwrap();
    let config = configure(json!({"modelProviderId":ID,"model":MODEL})).unwrap();
    assert_eq!(config.model_thinking_mode.as_deref(), Some("low"));
    let reloaded = get(AgentRuntimeConfigGetRequest {}).unwrap();
    let (session, registry) = model_session_config_and_registry(&reloaded).unwrap();
    assert_eq!(session.api_base, Some(source.base));
    assert_eq!(
        session.provider_kind,
        centaeris_model_catalog::ModelProviderKind::DeepSeek
    );
    assert_eq!(session.max_output_tokens, Some(8192));
    assert!(registry.get(ID).unwrap().capability_profile.supports_vision);
    let mut state = load_state().unwrap();
    assert_eq!(state.models.len(), 1);
    state.models[0].model_api_base = Some("https://example.org".into());
    assert!(validate_persisted_model_state(&state).is_err());
}
