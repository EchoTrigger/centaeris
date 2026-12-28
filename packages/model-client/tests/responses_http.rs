use std::time::Duration;

use centaeris_model_client::GatewayModelClient;
use centaeris_model_http::ReqwestJsonHttpTransport;
use tokio::io::{AsyncReadExt, AsyncWriteExt};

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
async fn responses_adapter_completes_without_http_body_eof() {
    use centaeris_core::model::prepared_prompt::{
        ModelMessageRoleV1, ModelMessageV1, PreparedPromptV1,
    };
    use centaeris_core::model::{
        AuthSpec, ModelClient, ModelClientRequest, ModelClientStreamEvent, ModelProviderRegistry,
        ModelSessionConfig, WireApi,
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
    let client = GatewayModelClient::new(WireApi::OpenAiResponses, providers, transport);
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
