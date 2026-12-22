use super::*;
use axum::body::Bytes;
use axum::extract::State;
use axum::http::{HeaderMap, StatusCode};
use axum::response::{IntoResponse, Response};
use axum::routing::post;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering::SeqCst};
use tokio::sync::Notify;

#[derive(Default)]
struct Probe {
    credentials: AtomicUsize,
    initialized: AtomicUsize,
    active: AtomicUsize,
    peak: AtomicUsize,
    started: Notify,
    release: Notify,
}

async fn credential(State(probe): State<Arc<Probe>>, body: Bytes) -> impl IntoResponse {
    let request: Value = serde_json::from_slice(&body).unwrap();
    let access_token = match (
        request.get("subagentJobId"),
        request.get("subagentLeaseOwner"),
    ) {
        (Some(job), Some(lease)) => {
            format!("{}-{}", job.as_str().unwrap(), lease.as_str().unwrap())
        }
        (None, None) => "scoped".to_string(),
        _ => panic!("partial child identity"),
    };
    probe.credentials.fetch_add(1, SeqCst);
    let now = std::time::SystemTime::now()
        .duration_since(std::time::UNIX_EPOCH)
        .unwrap()
        .as_secs();
    (
        [(CATALOG_HEADER, format!("sha256:{}", "a".repeat(64)))],
        json!({"schema":"workspace.mcp.credential.result.v1", "accessToken":access_token,
               "expiresAt":now + 120})
        .to_string(),
    )
}

async fn rpc(State(probe): State<Arc<Probe>>, headers: HeaderMap, body: Bytes) -> Response {
    let req: Value = serde_json::from_slice(&body).unwrap();
    let result = match req["method"].as_str().unwrap() {
        "server/discover" => {
            return (
                [("content-type", "application/json")],
                json!({"jsonrpc":"2.0", "id":req["id"],
                   "error":{"code":-32601,"message":"Method not found"}})
                .to_string(),
            )
                .into_response()
        }
        "initialize" => {
            probe.initialized.fetch_add(1, SeqCst);
            json!({"protocolVersion":req["params"]["protocolVersion"], "capabilities":{"tools":{}},
                   "serverInfo":{"name":"materials","version":"1"}})
        }
        "notifications/initialized" => return StatusCode::ACCEPTED.into_response(),
        "tools/list" => {
            let tools = [
                "list_materials",
                "read_material",
                "search_materials",
                "get_operation",
                "cancel_operation",
            ]
            .map(|name| json!({"name":name, "inputSchema":{"type":"object"}}));
            json!({"tools": tools})
        }
        "tools/call" => {
            let id = headers["x-workspace-tool-call-id"].to_str().unwrap();
            let token = match id {
                "delegated" => "Bearer job-a-lease-a",
                _ => "Bearer scoped",
            };
            assert_eq!(headers["authorization"], token);
            let active = probe.active.fetch_add(1, SeqCst) + 1;
            probe.peak.fetch_max(active, SeqCst);
            if id == "held" {
                probe.started.notify_one();
                probe.release.notified().await;
            }
            probe.active.fetch_sub(1, SeqCst);
            json!({"content": [{"type":"text", "text":format!("{id}:{}",req["params"]["arguments"]["query"].as_str().unwrap())}],
                   "isError": id == "failed"})
        }
        _ => return StatusCode::BAD_REQUEST.into_response(),
    };
    (
        [("content-type", "application/json")],
        json!({"jsonrpc":"2.0", "id":req["id"], "result":result}).to_string(),
    )
        .into_response()
}

async fn fixture() -> (
    PlatformMaterialsProvider,
    Arc<Probe>,
    tokio::task::JoinHandle<()>,
) {
    let probe = Arc::new(Probe::default());
    let app = axum::Router::new()
        .route("/internal/mcp/credential", post(credential))
        .route("/internal/mcp", post(rpc))
        .with_state(probe.clone());
    let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
    let url = format!("http://{}", listener.local_addr().unwrap());
    let server = tokio::spawn(async move { axum::serve(listener, app).await.unwrap() });
    let provider = PlatformMaterialsProvider::connect(
        url,
        "internal".into(),
        "run".into(),
        "authorization".into(),
        json!({}),
        "spec".into(),
    )
    .await
    .unwrap();
    (provider, probe, server)
}

fn request(provider: &PlatformMaterialsProvider, id: &str) -> DynamicToolProviderRequest {
    let contract = DynamicToolRegistry::from_contracts(provider.contracts.clone())
        .unwrap()
        .find_contract("search_materials")
        .unwrap();
    DynamicToolProviderRequest {
        tool_call_id: id.into(),
        tool_name: contract.name.clone(),
        contract,
        args_json: json!({"query":format!("find-{id}")}).to_string(),
        cancellation_probe: None,
    }
}

#[test]
fn child_and_parent_use_distinct_credentials_on_the_same_connection() {
    let host = Arc::new(crate::docker_execution_host::material_delivery_test_host());
    tokio::runtime::Runtime::new().unwrap().block_on(async {
        let (provider, probe, server) = fixture().await;
        let child = provider.for_child(
            host.clone(),
            &crate::api_model_client::SubagentDispatch::new("job-a", "branch-a", "lease-a"),
        );
        child.execute(request(&child, "delegated")).await.unwrap();
        provider
            .execute(request(&provider, "parent"))
            .await
            .unwrap();
        assert_eq!(probe.initialized.load(SeqCst), 1);
        assert_eq!(probe.credentials.load(SeqCst), 3);
        server.abort();
    });
}

#[tokio::test]
async fn cancelled_queued_search_does_not_request_a_credential_or_dispatch() {
    let (provider, probe, server) = fixture().await;
    let primary = provider.primary_slot.lock().await;
    let secondary = provider.secondary_slot.lock().await;
    let cancelled = Arc::new(AtomicBool::new(false));
    let mut queued = request(&provider, "queued");
    let signal = cancelled.clone();
    queued.cancellation_probe = Some(Arc::new(move || {
        Ok(signal.load(SeqCst).then(|| "cancelled".to_string()))
    }));
    let mut call = provider.execute(queued);
    assert!(futures::poll!(call.as_mut()).is_pending());

    // Release both slots before the periodic cancellation watcher can poll again.
    cancelled.store(true, SeqCst);
    drop((primary, secondary));
    assert_eq!(call.await.unwrap_err(), "platform material call cancelled");
    assert_eq!(probe.credentials.load(SeqCst), 1);
    assert_eq!(probe.peak.load(SeqCst), 0);
    server.abort();
}

#[tokio::test]
async fn only_search_overlaps_and_reuses_two_connections_with_independent_results() {
    let (provider, probe, server) = fixture().await;
    for tool in &provider.contracts {
        assert_eq!(tool.concurrency_safe, tool.name == "search_materials");
    }
    let search = |id: &'static str| {
        let result = provider.execute(request(&provider, id));
        async move {
            let response = result.await.unwrap();
            assert_eq!(response.is_error, id == "failed");
            assert_eq!(response.content, format!("{id}:find-{id}"));
        }
    };
    search("single").await;
    assert_eq!(probe.initialized.load(SeqCst), 1);
    // Hold the first response until all three later calls have completed on the other connection.
    let remaining = async {
        probe.started.notified().await;
        tokio::join!(search("second"), search("failed"), search("fourth"));
        probe.release.notify_one();
    };
    tokio::time::timeout(Duration::from_secs(10), async {
        tokio::join!(search("held"), remaining);
    })
    .await
    .expect("the second search must not queue behind the held request");
    assert_eq!(probe.peak.load(SeqCst), 2);
    assert_eq!(probe.initialized.load(SeqCst), 2);
    server.abort();
}
