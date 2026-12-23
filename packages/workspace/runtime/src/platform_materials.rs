//! First-party platform identity and credentials; MCP owns protocol semantics.

use std::collections::BTreeSet;
use std::future::Future;
use std::pin::Pin;
use std::sync::Arc;
use std::time::Duration;

use centaeris_core::tool::layer::{
    DynamicToolProvider, DynamicToolProviderRequest, DynamicToolProviderResponse,
};
use centaeris_core::tool::{DynamicToolContract, DynamicToolRegistry, ToolTurnBehavior};
use centaeris_mcp::HttpMcpClient;
use serde::Deserialize;
use serde_json::{json, Value};
use tokio::sync::{Mutex, OnceCell};

pub(crate) const PROVIDER_ID: &str = "workspace.materials";
const TIMEOUT: Duration = Duration::from_secs(30);
const CATALOG_HEADER: &str = "x-workspace-material-catalog";

#[derive(Clone)]
pub(crate) struct PlatformMaterialsProvider {
    api_url: String,
    internal_token: String,
    credential_request: Value,
    http: reqwest::Client,
    pub(crate) contracts: Vec<DynamicToolContract>,
    client: Arc<HttpMcpClient>,
    primary_slot: Arc<Mutex<()>>,
    secondary_slot: Arc<Mutex<()>>,
    secondary_client: Arc<OnceCell<HttpMcpClient>>,
    catalog_digest: String,
    execution_delivery: Option<Arc<crate::material_execution::MaterialExecutionDelivery>>,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Credential {
    schema: String,
    access_token: String,
    expires_at: u64,
}

impl PlatformMaterialsProvider {
    pub(crate) fn for_child(
        &self,
        host: Arc<crate::docker_execution_host::DockerExecutionHostRunner>,
        child: &crate::api_model_client::SubagentDispatch,
    ) -> Self {
        // MCP call_scoped binds credentials per request. Keep the same catalog
        // and connection slots, but never use the parent's lease for delivery.
        let mut provider = self.clone();
        child.bind_request(&mut provider.credential_request);
        provider.execution_delivery = self
            .execution_delivery
            .as_ref()
            .map(|delivery| Arc::new(delivery.for_child(host, child)));
        provider
    }

    pub(crate) fn with_execution_delivery(
        mut self,
        delivery: Arc<crate::material_execution::MaterialExecutionDelivery>,
    ) -> Self {
        self.execution_delivery = Some(delivery);
        self
    }

    pub(crate) async fn connect_current(
        api_url: String,
        internal_token: String,
        agent_run_id: String,
        authorization_digest: String,
    ) -> Result<Self, String> {
        #[derive(Deserialize)]
        #[serde(rename_all = "camelCase", deny_unknown_fields)]
        struct Processor {
            schema: String,
            processing_specification: Value,
            spec_digest: String,
        }
        let client = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(TIMEOUT)
            .build()
            .map_err(|_| "platform processor client failed")?;
        let mut response = client
            .post(format!(
                "{}/internal/materials/processor",
                api_url.trim_end_matches('/')
            ))
            .header("X-Internal-Token", &internal_token)
            .json(&json!({"schema":"workspace.material.processor.v1"}))
            .send()
            .await
            .map_err(|_| "platform processor unavailable")?
            .error_for_status()
            .map_err(|_| "platform processor unavailable")?;
        let mut bytes = Vec::new();
        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|_| "platform processor response failed")?
        {
            if bytes.len().saturating_add(chunk.len()) > 16 * 1024 {
                return Err("platform processor response oversized".into());
            }
            bytes.extend_from_slice(&chunk);
        }
        let processor: Processor =
            serde_json::from_slice(&bytes).map_err(|_| "platform processor response invalid")?;
        if processor.schema != "workspace.material.processor.result.v1" {
            return Err("platform processor response invalid".into());
        }
        Self::connect(
            api_url,
            internal_token,
            agent_run_id,
            authorization_digest,
            processor.processing_specification,
            processor.spec_digest,
        )
        .await
    }

    async fn connect_client(
        api_url: &str,
        credential: &Credential,
    ) -> Result<HttpMcpClient, String> {
        HttpMcpClient::connect(
            &format!("{}/internal/mcp", api_url.trim_end_matches('/')),
            &credential.access_token,
            &[],
            TIMEOUT,
        )
        .await
        .map_err(|_| "platform MCP connection failed".to_string())
    }

    pub(crate) async fn connect(
        api_url: String,
        internal_token: String,
        agent_run_id: String,
        authorization_digest: String,
        specification: Value,
        spec_digest: String,
    ) -> Result<Self, String> {
        let http = reqwest::Client::builder()
            .redirect(reqwest::redirect::Policy::none())
            .timeout(TIMEOUT)
            .build()
            .map_err(|_| "build platform credential client failed")?;
        let credential_request = json!({"schema":"workspace.mcp.credential.issue.v1", "agentRunId":agent_run_id,
            "authorizationDigest":authorization_digest,"processingSpecification":specification,"specDigest":spec_digest});
        let (credential, catalog_digest) =
            Self::issue_credential(&http, &api_url, &internal_token, &credential_request).await?;
        let client = Self::connect_client(&api_url, &credential).await?;
        validate_tool_names(
            &client
                .tools()
                .iter()
                .map(|tool| tool.name.to_string())
                .collect::<Vec<_>>(),
        )?;
        let contracts: Vec<_> = client
            .tools()
            .iter()
            .map(|tool| DynamicToolContract {
                name: tool.name.to_string(),
                category: "platform.materials".into(),
                summary: tool
                    .description
                    .as_deref()
                    .unwrap_or(tool.name.as_ref())
                    .to_string(),
                input_schema: Value::Object(tool.input_schema.as_ref().clone()),
                provider_id: PROVIDER_ID.into(),
                scopes: Vec::new(),
                concurrency_safe: tool.name == "search_materials",
                turn_behavior: ToolTurnBehavior::ContinueTurn,
            })
            .collect();
        DynamicToolRegistry::from_contracts(contracts.clone())?;
        Ok(Self {
            api_url,
            internal_token,
            credential_request,
            http,
            contracts,
            client: Arc::new(client),
            primary_slot: Arc::default(),
            secondary_slot: Arc::default(),
            secondary_client: Arc::default(),
            catalog_digest,
            execution_delivery: None,
        })
    }

    async fn issue_credential(
        http: &reqwest::Client,
        api_url: &str,
        internal_token: &str,
        credential_request: &Value,
    ) -> Result<(Credential, String), String> {
        let mut response = http
            .post(format!(
                "{}/internal/mcp/credential",
                api_url.trim_end_matches('/')
            ))
            .header("X-Internal-Token", internal_token)
            .json(credential_request)
            .send()
            .await
            .map_err(|_| "platform credential request failed")?;
        if !response.status().is_success() {
            return Err("platform credential rejected".into());
        }
        let mut catalogs = response.headers().get_all(CATALOG_HEADER).iter();
        let catalog = catalogs
            .next()
            .and_then(|value| value.to_str().ok())
            .ok_or("platform material catalog binding missing")?;
        if catalogs.next().is_some()
            || crate::agent_run_authorization::validate_sha256("material catalog digest", catalog)
                .is_err()
        {
            return Err("platform material catalog binding invalid".into());
        }
        let catalog = catalog.to_owned();
        let mut bytes = Vec::new();
        while let Some(chunk) = response
            .chunk()
            .await
            .map_err(|_| "platform credential response failed")?
        {
            if bytes.len() + chunk.len() > 16 * 1024 {
                return Err("platform credential response too large".into());
            }
            bytes.extend_from_slice(&chunk);
        }
        let credential: Credential =
            serde_json::from_slice(&bytes).map_err(|_| "platform credential response invalid")?;
        let now = std::time::SystemTime::now()
            .duration_since(std::time::UNIX_EPOCH)
            .map_err(|_| "clock unavailable")?
            .as_secs();
        if credential.schema != "workspace.mcp.credential.result.v1"
            || credential.expires_at <= now
            || credential.expires_at > now + 300
        {
            return Err("platform credential response invalid".into());
        }
        Ok((credential, catalog))
    }

    async fn invoke(
        &self,
        request: &DynamicToolProviderRequest,
    ) -> Result<DynamicToolProviderResponse, String> {
        if request.contract.provider_id.as_deref() != Some(PROVIDER_ID)
            || !self
                .contracts
                .iter()
                .any(|contract| contract.name == request.tool_name)
            || request.tool_call_id.is_empty()
            || request.tool_call_id.len() > 160
            || !request.tool_call_id.is_ascii()
        {
            return Err("platform material invocation binding invalid".into());
        }
        // A single MCP HTTP worker waits for the JSON response before its next POST.
        // Reserve a connection before issuing the call's short-lived credential.
        let (_slot, secondary) = tokio::select! {
            biased;
            slot = self.primary_slot.lock() => (slot, false),
            slot = self.secondary_slot.lock(), if request.tool_name == "search_materials" => (slot, true),
        };
        ensure_active(request)?;
        let (credential, catalog) = Self::issue_credential(
            &self.http,
            &self.api_url,
            &self.internal_token,
            &self.credential_request,
        )
        .await?;
        if catalog != self.catalog_digest {
            return Err("platform material catalog changed during run".into());
        }
        let arguments = serde_json::from_str::<Value>(&request.args_json)
            .map_err(|_| "invalid material arguments")?
            .as_object()
            .cloned()
            .ok_or("invalid material arguments")?;
        if request.tool_name == "read_material"
            && arguments.get("delivery").and_then(Value::as_str) == Some("execution_file")
        {
            if arguments.len() != 2 || !arguments.contains_key("input_ref") {
                return Err("execution file delivery requires only input_ref and delivery".into());
            }
            let input_ref = arguments["input_ref"]
                .as_str()
                .filter(|value| !value.trim().is_empty())
                .ok_or("material input ref invalid")?;
            let result = self
                .execution_delivery
                .as_ref()
                .ok_or("execution file delivery unavailable")?
                .fetch(input_ref, &request.tool_call_id)
                .await?;
            return Ok(DynamicToolProviderResponse {
                content: result.to_string(),
                details: json!({"schema":"runtime.material_execution.result.v1","result":result}),
                is_error: false,
                facts: Vec::new(),
                transition_reason: Some("material_execution_delivery".into()),
            });
        }
        let client = if secondary {
            self.secondary_client
                .get_or_try_init(|| async {
                    let client = Self::connect_client(&self.api_url, &credential).await?;
                    if client.tools() != self.client.tools() {
                        return Err("platform material catalog changed during run".to_string());
                    }
                    Ok(client)
                })
                .await?
        } else {
            self.client.as_ref()
        };
        ensure_active(request)?;
        let result = client
            .call_scoped(
                &request.tool_name,
                arguments,
                &credential.access_token,
                &[("x-workspace-tool-call-id", &request.tool_call_id)],
                TIMEOUT,
            )
            .await?;
        // Do not acknowledge a successful citable result that Core would clip.
        if result.content.len() > centaeris_core::tool::layer::MODEL_TOOL_RESULT_MAX_BYTES {
            return Err("material result exceeds model budget; retry with a smaller limit".into());
        }
        Ok(result)
    }
}

fn ensure_active(request: &DynamicToolProviderRequest) -> Result<(), String> {
    if let Some(probe) = &request.cancellation_probe {
        if probe()?.is_some() {
            return Err("platform material call cancelled".into());
        }
    }
    Ok(())
}

impl DynamicToolProvider for PlatformMaterialsProvider {
    fn provider_id(&self) -> &str {
        PROVIDER_ID
    }
    fn execute<'a>(
        &'a self,
        request: DynamicToolProviderRequest,
    ) -> Pin<Box<dyn Future<Output = Result<DynamicToolProviderResponse, String>> + Send + 'a>>
    {
        Box::pin(async move {
            let execution_file = request.tool_name == "read_material"
                && serde_json::from_str::<Value>(&request.args_json)
                    .ok()
                    .and_then(|args| {
                        args.get("delivery")
                            .and_then(Value::as_str)
                            .map(str::to_owned)
                    })
                    .as_deref()
                    == Some("execution_file");
            if execution_file {
                ensure_active(&request)?;
                // A started installation must settle its host/API responsibility.
                // Dropping a blocking helper future would leave an unacknowledged file.
                let result = self.invoke(&request).await;
                ensure_active(&request)?;
                return result;
            }
            tokio::select! {
                biased;
                _ = request.wait_for_cancellation() => Err("platform material call cancelled".into()),
                result = tokio::time::timeout(TIMEOUT, self.invoke(&request)) =>
                    result.map_err(|_| "platform material call timed out".to_string())?,
            }
        })
    }
}

fn validate_tool_names(names: &[String]) -> Result<(), String> {
    let expected = BTreeSet::from([
        "list_materials",
        "read_material",
        "search_materials",
        "get_operation",
        "cancel_operation",
    ]);
    if names.len() != expected.len()
        || names.iter().map(String::as_str).collect::<BTreeSet<_>>() != expected
    {
        return Err("platform material catalog invalid".into());
    }
    Ok(())
}

#[cfg(test)]
mod search_tests;

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    #[ignore = "scripts/workspace/platform-mcp-client-gate.py owns the real API and isolated PostgreSQL fixture"]
    fn python_http_interoperability() {
        use centaeris_core::model::ToolCallEnvelope;
        use centaeris_core::runtime::{canonical_tool_call_record, canonical_tool_result_record};
        use centaeris_core::tool::build_model_tool_definitions_for_names_with_dynamic;
        use centaeris_core::tool::layer::ToolInvocationRequest;
        use std::sync::Arc;

        let fixture: Value = serde_json::from_str(
            &std::env::var("PLATFORM_MCP_CLIENT_FIXTURE").expect("client gate fixture"),
        )
        .unwrap();
        let text = |key: &str| fixture[key].as_str().unwrap().to_string();
        let runtime = tokio::runtime::Runtime::new().unwrap();
        let provider = runtime
            .block_on(PlatformMaterialsProvider::connect(
                text("apiUrl"),
                text("token"),
                text("runId"),
                text("authorizationDigest"),
                fixture["specification"].clone(),
                text("specDigest"),
            ))
            .expect("first-party discovery");
        let registry = DynamicToolRegistry::from_contracts(provider.contracts.clone()).unwrap();
        let names = ["read_material".into(), "search_materials".into()];
        let definitions =
            build_model_tool_definitions_for_names_with_dynamic(names.len(), &names, &registry);
        assert_eq!(definitions.len(), names.len());
        for definition in definitions {
            let advertised = provider
                .client
                .tools()
                .iter()
                .find(|tool| tool.name.as_ref() == definition.name)
                .expect("material tool advertised by the API");
            assert_eq!(
                advertised.description.as_deref(),
                Some(definition.description.as_str())
            );
            assert!(definition.description.contains("citationRef"));
            assert!(definition.description.contains("[[cite:S201,S305]]"));
        }
        let mut layer = crate::tests::hosted_context()
            .tool_layer
            .with_dynamic_tool_registry(Arc::new(registry));
        layer
            .register_dynamic_tool_provider(Arc::new(provider))
            .unwrap();
        let db = &fixture["database"];
        let mut config = postgres::Config::new();
        config
            .host(db["HOST"].as_str().unwrap())
            .port(db["PORT"].as_str().unwrap().parse().unwrap())
            .dbname(db["NAME"].as_str().unwrap())
            .user(db["USER"].as_str().unwrap())
            .password(db["PASSWORD"].as_str().unwrap());
        assert!(db["NAME"]
            .as_str()
            .unwrap()
            .starts_with("test_platform_mcp_"));
        let mut database = config.connect(postgres::NoTls).unwrap();
        // Gate-only persistence of Core-generated records. Production keeps its
        // existing atomic Session store; this is not a lease-fencing acceptance test.
        let mut append = |record: centaeris_core::session::SessionLogRecord, sequence: i32| {
            let event = serde_json::to_value(record).unwrap();
            database.execute("INSERT INTO app_core_sessionevent (\"eventId\",workspace_id,session_id,agent_run_id,sequence,agent_run_sequence,projects_to_agent_run_stream,payload,\"createdAtMs\",\"insertedAt\") VALUES ($1,$2,$3,$4,$5,$5,true,$6::text::jsonb,1,now())",
                &[&event["eventId"].as_str().unwrap(), &text("workspaceId"), &text("sessionId"), &text("runId"), &sequence, &event.to_string()]).unwrap();
        };
        let shared = fixture["sharedSource"].as_bool().unwrap_or(false);
        let read = |input_ref: &str| json!({"tool":"read_material", "arguments":{"input_ref":input_ref,"max_lines":10}});
        let mut next = if shared {
            json!({"tool":"search_materials","arguments":{"query":"资料证据编号","limit":1}})
        } else {
            read(&text("inputRef"))
        };
        let mut collected = String::new();
        for index in 0..100 {
            let reject = next.is_null();
            if reject {
                next = json!({"tool":"read_material", "arguments":{"input_ref":"not-authorized"}});
            }
            let call = ToolCallEnvelope {
                id: format!("material-client-{index}"),
                name: next["tool"].as_str().unwrap().into(),
                args_json: next["arguments"].to_string(),
            };
            append(
                canonical_tool_call_record(
                    &text("sessionId"),
                    &text("turnId"),
                    &text("runId"),
                    &call,
                    PROVIDER_ID,
                    &format!("sha256:{}", "a".repeat(64)),
                    "material",
                    1,
                )
                .unwrap(),
                index * 2 + 1,
            );
            let result = runtime.block_on(layer.execute_async(ToolInvocationRequest {
                tool_call_id: call.id.clone(),
                tool_name: call.name.clone(),
                args_json: call.args_json.clone(),
            }));
            assert_eq!(
                result.status,
                if reject { "error" } else { "ok" },
                "{}",
                result.content
            );
            if reject {
                assert_eq!(result.content, "knowledge_input_not_authorized");
            }
            if !reject {
                assert!(
                    result.content.len()
                        <= centaeris_core::tool::layer::MODEL_TOOL_RESULT_MAX_BYTES
                );
                let page: Value = serde_json::from_str(&result.content).unwrap();
                let passages = if call.name == "search_materials" {
                    &page["hits"]
                } else {
                    &page["items"]
                };
                let item = &passages[0];
                let mut original = String::new();
                if let Some(numbered) = item["numberedContent"].as_str() {
                    assert!(item.get("citationRef").is_none());
                    assert!(item.get("content").is_none());
                    // This fixture has no literal annotation markers. Remove only
                    // the model labels before checking each canonical slice.
                    let annotated = numbered.replace("[context]", "");
                    let mut chunks = annotated.split("[S");
                    original.push_str(chunks.next().unwrap());
                    let mut refs = BTreeSet::new();
                    for chunk in chunks {
                        let (id, sentence) = chunk.split_once(']').unwrap();
                        assert!(!id.is_empty() && id.bytes().all(|b| b.is_ascii_digit()));
                        assert!(refs.insert(id));
                        original.push_str(sentence);
                    }
                    assert!(!refs.is_empty());
                } else {
                    let reference = item["citationRef"].as_str().unwrap();
                    assert!(
                        reference.strip_prefix('S').is_some_and(
                            |id| !id.is_empty() && id.bytes().all(|b| b.is_ascii_digit())
                        )
                    );
                    original.push_str(item["content"].as_str().unwrap());
                }
                {
                    use sha2::{Digest, Sha256};
                    assert_eq!(
                        format!("sha256:{:x}", Sha256::digest(original.as_bytes())),
                        item["evidenceSha256"].as_str().unwrap()
                    );
                }
                if call.name == "search_materials" {
                    assert_eq!(page["status"], "hits");
                    let hit = &page["hits"][0];
                    assert_eq!(hit["ownerKind"], "sourceObject");
                    assert!(original.contains("资料证据编号"));
                    assert_eq!(page["coverage"]["unprocessedMaterials"], 1);
                    assert_eq!(page["coverage"]["complete"], false);
                    assert!(page["citationIds"][0].is_string());
                    next = read(hit["inputRef"].as_str().unwrap());
                } else {
                    collected.push_str(&original);
                    next = page["page"]["nextCursor"]
                        .as_str()
                        .map(
                            |cursor| json!({"tool":"read_material", "arguments":{"cursor":cursor}}),
                        )
                        .unwrap_or(Value::Null);
                }
            }
            assert!(result.facts.is_empty());
            append(
                canonical_tool_result_record(
                    &text("sessionId"),
                    &text("turnId"),
                    &text("runId"),
                    &call,
                    &result,
                    2,
                )
                .unwrap(),
                index * 2 + 2,
            );
            if reject {
                use sha2::{Digest, Sha256};
                assert_eq!(
                    format!("sha256:{:x}", Sha256::digest(collected.as_bytes())),
                    text("expectedTextSha256")
                );
                assert!(index > 1, "large fixture must require continuation");
                let drift = runtime.block_on(layer.execute_async(ToolInvocationRequest {
                    tool_call_id: "material-client-catalog-drift".into(),
                    tool_name: "list_materials".into(),
                    args_json: "{}".into(),
                }));
                assert_eq!(drift.status, "error");
                return;
            }
        }
        panic!("material continuation did not terminate");
    }

    #[test]
    fn material_registry_requires_the_complete_first_party_surface() {
        assert!(validate_tool_names(&["read_material".to_string()]).is_err());
        let names = [
            "list_materials",
            "read_material",
            "search_materials",
            "get_operation",
            "cancel_operation",
        ]
        .map(str::to_string);
        assert!(validate_tool_names(&names).is_ok());
        let mut foreign = names.to_vec();
        foreign.push("external_tool".to_string());
        assert!(validate_tool_names(&foreign).is_err());
    }
}
