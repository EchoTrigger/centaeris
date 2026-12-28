mod admission;
use crate::api_model_client::{
    set_native_failure, shared_material_context_denied, SharedMaterialCheck, SubagentDispatch,
    SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED,
};
use crate::contract::AgentRunStart;
use crate::postgres_store::PostgresRuntimeStore;
use admission::{deliver, Admitted, AttemptHost, Dispatch, Owner};
use base64::Engine as _;
use centaeris_core::model::{
    AuthSpec, ModelClient, ModelClientError, ModelClientErrorKind, ModelClientRequest,
    ModelClientResponse, ModelClientStreamEvent, ModelDelivery, ModelProviderKind,
    ModelProviderRegistry, ModelSessionConfig, RetryAfter, WireApi,
    CUSTOM_OPENAI_COMPATIBLE_PROVIDER_ID,
};
use centaeris_core::runtime::contracts::ProviderTokenUsageV1;
use centaeris_model_client::GatewayModelClient;
use centaeris_model_gateway::{
    JsonHttpFuture, JsonHttpRequest, JsonHttpResponse, JsonHttpTransport, TransportError,
};
use centaeris_model_http::{build_model_http_client, ReqwestJsonHttpTransport};
use hmac::{Hmac, Mac};
use serde::{Deserialize, Serialize};
use sha2::{Digest, Sha256};
use std::ops::ControlFlow;
use std::sync::{
    atomic::{AtomicBool, Ordering},
    Arc, LazyLock, Mutex, OnceLock,
};
use std::time::{Duration, SystemTime};
use tokio::time::Instant;

static AUTHORITY_SQL: LazyLock<String> = LazyLock::new(|| {
    include_str!("../../api/app_core/native_model_authority.sql")
        .replace(
            "/* model_execution_authority */",
            include_str!("../../api/app_core/model_execution_authority.sql"),
        )
        .replace(
            "/* dispatch_columns */",
            ", statement_timestamp() AS admitted_at",
        )
});
const GRANT_REQUEST_SCHEMA: &str = "runtime.native_model_grant.request.v1";
const GRANT_SCHEMA: &str = "workspace.native_model_grant.v1";
const SEALED_GRANT_SCHEMA: &str = "workspace.native_model_grant.sealed.v1";
const REPLY_DOMAIN: &[u8] = b"workspace:native-model-grant:reply:v1\0";
const GRANT_DOMAIN: &[u8] = b"workspace:native-model-grant:v1\0";
const GRANT_MAX_BYTES: usize = 16 * 1024;

#[derive(Clone)]
pub(crate) struct NativeModelGateway {
    http: reqwest::Client,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct GrantRequest<'a> {
    schema: &'static str,
    agent_run_id: &'a str,
    authorization_ref: &'a str,
    authorization_digest: &'a str,
    lease_owner: &'a str,
    provider_id: &'a str,
    #[serde(flatten, skip_serializing_if = "Option::is_none")]
    child: Option<&'a SubagentDispatch>,
    proof: String,
}

impl GrantRequest<'_> {
    fn sign(&mut self, key: &[u8]) -> Result<(), String> {
        let mut mac = Hmac::<Sha256>::new_from_slice(key)
            .map_err(|_| "native model grant signing key invalid")?;
        mac.update(GRANT_DOMAIN);
        mac.update(
            [
                self.agent_run_id,
                self.authorization_ref,
                self.authorization_digest,
                self.lease_owner,
                self.provider_id,
            ]
            .join("\0")
            .as_bytes(),
        );
        if let Some(child) = self.child {
            mac.update(b"\0");
            mac.update(child.job_id.as_bytes());
            mac.update(b"\0");
            mac.update(child.lease_owner.as_bytes());
        }
        self.proof = format!("hmac-sha256:{:x}", mac.finalize().into_bytes());
        Ok(())
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct SealedGrant {
    schema: String,
    nonce: String,
    ciphertext: String,
}

impl SealedGrant {
    fn open(self, key: &[u8], proof: &str) -> Result<Grant, String> {
        use base64::engine::general_purpose::URL_SAFE_NO_PAD;
        use ring::aead::{Aad, LessSafeKey, Nonce, UnboundKey, AES_256_GCM};

        let invalid = || "native model grant response invalid".to_owned();
        if self.schema != SEALED_GRANT_SCHEMA {
            return Err(invalid());
        }
        let nonce = URL_SAFE_NO_PAD.decode(self.nonce).map_err(|_| invalid())?;
        let nonce = Nonce::try_assume_unique_for_key(&nonce).map_err(|_| invalid())?;
        let mut body = URL_SAFE_NO_PAD
            .decode(self.ciphertext)
            .map_err(|_| invalid())?;
        let mut mac = Hmac::<Sha256>::new_from_slice(key).map_err(|_| invalid())?;
        mac.update(REPLY_DOMAIN);
        mac.update(proof.as_bytes());
        let key = LessSafeKey::new(
            UnboundKey::new(&AES_256_GCM, mac.finalize().into_bytes().as_slice())
                .map_err(|_| invalid())?,
        );
        let plaintext = key
            .open_in_place(nonce, Aad::from(proof.as_bytes()), &mut body)
            .map_err(|_| invalid())?;
        serde_json::from_slice(plaintext).map_err(|_| invalid())
    }
}

#[derive(Clone, Copy, Debug, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "kebab-case")]
enum Protocol {
    OpenaiResponses,
    OpenaiCompletions,
    AnthropicMessages,
}

impl Protocol {
    fn path(self) -> &'static str {
        match self {
            Self::OpenaiResponses => "responses",
            Self::OpenaiCompletions => "chat/completions",
            Self::AnthropicMessages => "messages",
        }
    }

    fn client<T: JsonHttpTransport>(
        self,
        registry: Arc<ModelProviderRegistry>,
        transport: T,
    ) -> GatewayModelClient<T> {
        let wire_api = match self {
            Self::OpenaiResponses => WireApi::OpenAiResponses,
            Self::OpenaiCompletions => WireApi::OpenAiChatCompletions,
            Self::AnthropicMessages => WireApi::AnthropicMessages,
        };
        GatewayModelClient::new(wire_api, registry, transport)
    }

    fn adapter(self) -> &'static str {
        match self {
            Self::OpenaiResponses => "openai.default",
            Self::OpenaiCompletions => CUSTOM_OPENAI_COMPATIBLE_PROVIDER_ID,
            Self::AnthropicMessages => "anthropic.default",
        }
    }
}

// Provider IDs are workspace-scoped. Only a signed catalog identity may
// opt a request into a provider-specific conversation header.
fn conversation_provider(template: Option<&str>) -> &'static str {
    match template {
        Some("command_code_goat") => "command-code-goat.default",
        Some("opencode_zen_go") => "opencode-go.default",
        _ => "",
    }
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Grant {
    api: Protocol,
    session_id: String,
    #[serde(deserialize_with = "Option::deserialize")]
    provider_template: Option<String>,
    schema: String,
    authority_digest: String,
    api_base: String,
    model: String,
    max_output_tokens: u32,
    thinking_mode: Option<String>,
    provider_timeout_ms: u64,
    bearer_token: String,
}

impl Grant {
    fn model_session(
        &self,
        provider_id: &str,
    ) -> Result<(ModelProviderRegistry, ModelSessionConfig), String> {
        let mut registry = ModelProviderRegistry::new();
        let mut provider = registry
            .get(self.api.adapter())
            .ok_or("native model protocol adapter missing")?
            .clone();
        let template = self.provider_template.as_deref();
        if self.api == Protocol::OpenaiCompletions {
            provider.provider_kind = match template {
                Some("command_code_goat") => ModelProviderKind::CommandCode,
                Some("google") => ModelProviderKind::Gemini,
                _ => ModelProviderKind::Custom,
            };
        } else if self.api == Protocol::AnthropicMessages && template != Some("anthropic") {
            provider.provider_kind = ModelProviderKind::Custom;
        }
        // The gateway uses these catalog keys to retain signed MiniMax
        // thinking blocks. Authorization always uses the workspace provider ID.
        provider.provider_key = match (self.api, template) {
            (Protocol::AnthropicMessages, Some("minimax")) => "minimax.default".to_owned(),
            (Protocol::AnthropicMessages, Some("minimax_cn")) => "minimax-cn.default".to_owned(),
            _ => provider_id.to_owned(),
        };
        provider.base_url = None;
        provider.auth = AuthSpec::None;
        provider.env_http_headers.clear();
        provider.default_max_retries = Some(0);
        let base = self.api_base.trim_end_matches('/');
        // Hosted Anthropic endpoints may be configured at a provider prefix
        // (MiniMax) or at the versioned API (Anthropic).
        let api_base = if self.api == Protocol::AnthropicMessages
            && !base
                .split_once("://")
                .is_some_and(|(_, host_path)| host_path.ends_with("/v1"))
        {
            format!("{base}/v1")
        } else {
            base.to_owned()
        };
        let config = ModelSessionConfig {
            provider_id: provider.provider_key.clone(),
            provider_kind: provider.provider_kind.clone(),
            api_base: Some(api_base),
            model: self.model.clone(),
            thinking_mode: self.thinking_mode.clone(),
            max_output_tokens: Some(self.max_output_tokens),
            timeout_ms: self.provider_timeout_ms,
            max_retries: 0,
            ..ModelSessionConfig::default()
        };
        registry.insert_user_defined(provider);
        Ok((registry.with_authorized_thinking_mode(&config), config))
    }
}

impl NativeModelGateway {
    pub(crate) fn new() -> Result<Self, String> {
        Ok(Self {
            http: build_model_http_client()?,
        })
    }

    pub(crate) async fn authorize(
        &self,
        api_url: &str,
        token: &str,
        start: &AgentRunStart,
        lease_owner: &str,
        store: Arc<PostgresRuntimeStore>,
        child: Option<&SubagentDispatch>,
    ) -> Result<Option<NativeModelClient>, String> {
        let model = start.authorization.model_config_ref.clone();
        let lookup = store.clone();
        let provider_id = tokio::task::spawn_blocking(move || {
            lookup.with_execution_control_client(|client| {
                client
                    .query_one(
                        "SELECT provider_id FROM public.app_core_modelconfig WHERE id = $1",
                        &[&model],
                    )
                    .and_then(|row| row.try_get::<_, Option<String>>(0))
                    .map_err(|_| "native_model_grant_unavailable".to_owned())
            })
        })
        .await
        .map_err(|_| "native_model_grant_unavailable")??;
        // Only the providerless fixture model is served by the API.
        let Some(provider_id) = provider_id else {
            return Ok(None);
        };
        let mut request = GrantRequest {
            schema: GRANT_REQUEST_SCHEMA,
            agent_run_id: &start.agent_run_id,
            authorization_ref: &start.authorization.id,
            authorization_digest: &start.authorization_digest,
            lease_owner,
            provider_id: &provider_id,
            child,
            proof: String::new(),
        };
        let key = std::env::var("AGENT_RUN_AUTHORIZATION_SIGNING_KEY")
            .map_err(|_| "native model grant signing key is required")?;
        request.sign(key.as_bytes())?;
        let mut response = self
            .http
            .post(format!(
                "{}/internal/model-runs/native-grant",
                api_url.trim_end_matches('/')
            ))
            .header("X-Internal-Token", token)
            .timeout(Duration::from_secs(10))
            .json(&request)
            .send()
            .await
            .map_err(|_| "native_model_grant_unavailable")?;
        match response.status() {
            reqwest::StatusCode::OK => {}
            status if status.is_server_error() => {
                return Err("native_model_grant_unavailable".into())
            }
            _ => return Err("native model grant rejected".into()),
        }
        let mut body = Vec::new();
        while let Some(bytes) = response
            .chunk()
            .await
            .map_err(|_| "native_model_grant_unavailable")?
        {
            if bytes.len() > GRANT_MAX_BYTES - body.len() {
                return Err("native model grant response too large".into());
            }
            body.extend_from_slice(&bytes);
        }
        let sealed: SealedGrant =
            serde_json::from_slice(&body).map_err(|_| "native model grant response invalid")?;
        let grant = sealed.open(key.as_bytes(), &request.proof)?;
        let endpoint = reqwest::Url::parse(&grant.api_base)
            .map_err(|_| "native model grant endpoint invalid")?;
        let digest = grant.authority_digest.strip_prefix("sha256:").unwrap_or("");
        if grant.schema != GRANT_SCHEMA
            || grant.session_id != start.authorization.session_id
            || grant.model.trim().is_empty()
            || grant.max_output_tokens != start.model_max_output_tokens
            || grant.thinking_mode != start.authorization.thinking_mode
            || grant.provider_timeout_ms == 0
            || grant.bearer_token.trim().is_empty()
            || endpoint.scheme() != "https"
            || !endpoint.has_host()
            || !endpoint.username().is_empty()
            || endpoint.password().is_some()
            || endpoint.query().is_some()
            || endpoint.fragment().is_some()
            || digest.len() != 64
            || !digest
                .bytes()
                .all(|byte| byte.is_ascii_digit() || (b'a'..=b'f').contains(&byte))
        {
            return Err("native model grant response invalid".into());
        }
        let bearer = format!("Bearer {}", grant.bearer_token);
        reqwest::header::HeaderValue::from_str(&bearer)
            .map_err(|_| "native model grant bearer invalid")?;
        let (registry, config) = grant.model_session(&provider_id)?;
        let base = config
            .api_base
            .as_deref()
            .ok_or("native model endpoint missing")?;
        let url = format!("{base}/{}", grant.api.path());
        Ok(Some(NativeModelClient(Arc::new(NativeRun {
            registry: Arc::new(registry),
            config,
            http: self.http.clone(),
            api: grant.api,
            conversation_provider: conversation_provider(grant.provider_template.as_deref()),
            session_id: grant.session_id,
            bearer,
            url,
            owner: Arc::new(Owner {
                organization_id: start.authorization.organization_id.clone(),
                workspace_id: start.authorization.workspace_id.clone(),
                user_id: start.authorization.user_id.clone(),
                agent_run_id: start.agent_run_id.clone(),
                model_config_ref: start.authorization.model_config_ref.clone(),
            }),
            host: Arc::new(Authority {
                admitted: Arc::default(),
                store,
                agent_run_id: start.agent_run_id.clone(),
                authorization_ref: start.authorization.id.clone(),
                authorization_digest: start.authorization_digest.clone(),
                lease_owner: lease_owner.to_owned(),
                provider_id,
                digest: grant.authority_digest,
            }),
        }))))
    }
}

#[derive(Clone)]
struct Authority {
    store: Arc<PostgresRuntimeStore>,
    agent_run_id: String,
    authorization_ref: String,
    authorization_digest: String,
    lease_owner: String,
    provider_id: String,
    digest: String,
    admitted: Arc<Admitted>,
}

impl Authority {
    fn verify(&self, child: Option<&SubagentDispatch>) -> Result<SystemTime, String> {
        self.store
            .with_execution_control_client(|client| {
                let row = client
                    .query_opt(
                        AUTHORITY_SQL.as_str(),
                        &[
                            &self.agent_run_id,
                            &self.authorization_ref,
                            &self.authorization_digest,
                            &self.lease_owner,
                            &self.provider_id,
                            &child.map(|child| child.job_id.as_str()),
                            &child.map(|child| child.lease_owner.as_str()),
                        ],
                    )
                    .map_err(|_| "native_model_authority_unavailable")?;
                let row = row.ok_or("native_model_authority_denied")?;
                let session: Option<String> = row.get(1);
                if child.map(|dispatch| dispatch.session_id.as_str()) != session.as_deref() {
                    return Err("native_model_authority_denied".into());
                }
                let stamp: String = row.get(0);
                if format!("sha256:{:x}", Sha256::digest(stamp.as_bytes())) != self.digest {
                    return Err("native_model_authority_denied".into());
                }
                Ok(row.get("admitted_at"))
            })
            .map_err(|reason| match reason.as_str() {
                "native_model_authority_denied" => reason,
                _ => "native_model_authority_unavailable".to_owned(),
            })
    }

    fn write_log(&self, dispatch: &Dispatch, log: &AttemptOutcome) -> Result<(), &'static str> {
        let input = log_token_count(log.usage.input_tokens)?;
        let output = log_token_count(log.usage.output_tokens)?;
        let total = log_token_count(log.usage.total_tokens)?;
        let cache_hit = log_token_count(log.usage.prompt_cache_hit_tokens)?;
        let cache_miss = log_token_count(log.usage.prompt_cache_miss_tokens)?;
        let cache_creation = log_token_count(log.usage.cache_creation_input_tokens)?;
        let reasoning = log_token_count(log.usage.reasoning_tokens)?;
        let admitted_at = dispatch.admitted_at.get().ok_or(LOG_REJECTED)?;
        // A session purge may erase the diagnostic. Compare its digest on replay.
        let digest = format!(
            "{:x}",
            Sha256::digest(format!("{}\0{}", log.status, log.error))
        );
        let matches = self.store.with_client(|client| {
            let values: &[&(dyn postgres::types::ToSql + Sync)] = &[
                &dispatch.owner.agent_run_id, &dispatch.owner.model_config_ref, &log.status,
                &input, &output, &total, &cache_hit, &cache_miss,
                &cache_creation, &reasoning, &digest, &dispatch.id,
                &dispatch.owner.workspace_id, &dispatch.owner.user_id,
            ];
            let inserted = client.execute(
                r#"INSERT INTO app_core_modelrunlog
                    (id,"agentRunId","modelConfig_id",status,"promptTokens","completionTokens",
                    "totalTokens","promptCacheHitTokens","promptCacheMissTokens",
                    "cacheCreationInputTokens","reasoningTokens","receiptDigest","workspaceId","userId",
                    error,"admittedAt","createdAt")
                    VALUES ($12,$1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$13,$14::text::bigint,
                            $15,$16,clock_timestamp())
                    ON CONFLICT (id) DO NOTHING"#,
                &[values, &[&log.error, admitted_at]].concat(),
            ).map_err(receipt_write_error)?;
            if inserted == 1 {
                return Ok(true);
            }
            // A separate statement sees a concurrent insert that won the unique-key race.
            client.query_one(
                r#"SELECT ROW("agentRunId","modelConfig_id",status,"promptTokens","completionTokens",
                              "totalTokens","promptCacheHitTokens","promptCacheMissTokens",
                              "cacheCreationInputTokens","reasoningTokens","receiptDigest","workspaceId","userId")
                          IS NOT DISTINCT FROM ROW($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$13,$14::text::bigint)
                   FROM app_core_modelrunlog WHERE id=$12"#,
                values,
            ).map(|row| row.get::<_, bool>(0))
                .map_err(receipt_write_error)
        }).map_err(|reason| match reason.as_str() {
            LOG_REJECTED => LOG_REJECTED,
            _ => "native_model_log_unavailable",
        })?;
        if !matches {
            return Err(admission::RECEIPT_CONFLICT);
        }
        Ok(())
    }
}

const LOG_REJECTED: &str = "native_model_log_rejected";

fn receipt_write_error(error: postgres::Error) -> String {
    use postgres::error::SqlState;
    // Retry a broken connection (including a lost acknowledgement) or transient SQL failures.
    let transient = error.is_closed()
        || error.code().is_some_and(|code| {
            code.code().starts_with("08")
                || matches!(
                    *code,
                    SqlState::T_R_SERIALIZATION_FAILURE
                        | SqlState::T_R_DEADLOCK_DETECTED
                        | SqlState::LOCK_NOT_AVAILABLE
                        | SqlState::ADMIN_SHUTDOWN
                        | SqlState::CRASH_SHUTDOWN
                        | SqlState::CANNOT_CONNECT_NOW
                )
        });
    if transient {
        "native_model_log_unavailable"
    } else {
        LOG_REJECTED
    }
    .to_owned()
}

fn log_token_count(value: Option<u64>) -> Result<Option<i64>, &'static str> {
    value
        .map(i64::try_from)
        .transpose()
        .map_err(|_| "native_model_usage_out_of_range")
}

#[derive(Clone)]
pub(crate) struct NativeModelClient(Arc<NativeRun>);

struct NativeRun {
    registry: Arc<ModelProviderRegistry>,
    config: ModelSessionConfig,
    http: reqwest::Client,
    api: Protocol,
    conversation_provider: &'static str,
    session_id: String,
    bearer: String,
    url: String,
    owner: Arc<Owner>,
    host: Arc<dyn AttemptHost>,
}

impl NativeModelClient {
    pub(crate) fn config(&self) -> &ModelSessionConfig {
        &self.0.config
    }

    pub(crate) fn dispatch(
        &self,
        request: &ModelClientRequest,
        witness: Option<&centaeris_core::model::ModelDispatchWitness>,
        child: Option<&SubagentDispatch>,
        ordinal: u32,
    ) -> Result<Dispatch, ModelClientError> {
        Dispatch::new(self.0.owner.clone(), request, witness, child, ordinal)
    }

    fn validate_request(
        &self,
        request: &ModelClientRequest,
        dispatch: &Dispatch,
        child: Option<&SubagentDispatch>,
    ) -> Result<(), ModelClientError> {
        let session = child.map_or(self.0.session_id.as_str(), |child| {
            child.session_id.as_str()
        });
        let requested = &request.session_config;
        let granted = &self.0.config;
        // Compaction can lower the token budget and adjust its timeout.
        if !Arc::ptr_eq(&dispatch.owner, &self.0.owner)
            || request.session_id != session
            || requested.provider_id != granted.provider_id
            || requested.provider_kind != granted.provider_kind
            || requested.api_base != granted.api_base
            || requested.model != granted.model
            || requested.thinking_mode != granted.thinking_mode
            || requested.max_retries != 0
            || Some(request.prepared_prompt.max_output_tokens) > granted.max_output_tokens
        {
            return Err(crate::api_model_client::dispatch_denied(
                "native_model_authority_denied",
                0,
            ));
        }
        Ok(())
    }

    pub(crate) async fn generate(
        &self,
        request: &ModelClientRequest,
        dispatch: Dispatch,
        shared_material: Option<SharedMaterialCheck<'_>>,
        child: Option<&SubagentDispatch>,
        deadline: Instant,
    ) -> Result<ModelClientResponse, ModelClientError> {
        self.validate_request(request, &dispatch, child)?;
        let attempt = Attempt::new(self.0.host.clone(), dispatch, shared_material);
        let result = self
            .client(&attempt, child, deadline)
            .generate(request)
            .await;
        attempt.finish(result).await
    }

    pub(crate) async fn generate_stream(
        &self,
        request: &ModelClientRequest,
        sink: &mut (dyn FnMut(ModelClientStreamEvent) + Send),
        dispatch: Dispatch,
        shared_material: Option<SharedMaterialCheck<'_>>,
        child: Option<&SubagentDispatch>,
        deadline: Instant,
    ) -> Result<ModelClientResponse, ModelClientError> {
        self.validate_request(request, &dispatch, child)?;
        let attempt = Attempt::new(self.0.host.clone(), dispatch, shared_material);
        let mut completion = Vec::new();
        let result = self
            .client(&attempt, child, deadline)
            .generate_stream(request, &mut |event| {
                attempt.forward_event(event, &mut completion, sink);
            })
            .await;
        let response = attempt.finish(result).await?;
        for event in completion {
            sink(event);
        }
        Ok(response)
    }

    fn client<'a>(
        &'a self,
        attempt: &'a Attempt<'a>,
        child: Option<&'a SubagentDispatch>,
        deadline: Instant,
    ) -> GatewayModelClient<FencedTransport<'a>> {
        self.0.api.client(
            self.0.registry.clone(),
            FencedTransport {
                run: &self.0,
                attempt,
                child,
                deadline,
            },
        )
    }
}

struct FencedTransport<'a> {
    run: &'a NativeRun,
    attempt: &'a Attempt<'a>,
    child: Option<&'a SubagentDispatch>,
    deadline: Instant,
}

fn native_provider_message(body: &str, bearer: &str) -> Option<String> {
    let value: serde_json::Value = serde_json::from_str(body).ok()?;
    let details = match value.get("type").and_then(|kind| kind.as_str()) {
        Some("response.failed") => value.pointer("/response/error")?,
        Some("error") => value.get("error").unwrap_or(&value),
        _ => value.get("error")?,
    };
    let message = details.get("message")?.as_str()?.trim();
    let key = bearer.strip_prefix("Bearer ")?;
    if key.is_empty() || message.is_empty() {
        return None;
    }
    let mut text = message.replace(key, "[redacted]");
    if let Some((limit, _)) = text.char_indices().nth(1023) {
        if text[limit..].chars().nth(1).is_some() {
            text.truncate(limit);
            text.push('…');
        }
    }
    Some(text)
}

impl FencedTransport<'_> {
    fn capture_error(&self, body: &str) {
        if body.contains("\"error\"") || body.contains("\"response.failed\"") {
            if let Some(message) = native_provider_message(body, &self.run.bearer) {
                let _ = self.attempt.provider_message.set(message);
            }
        }
    }

    async fn authorize(
        &self,
        request: &JsonHttpRequest,
    ) -> Result<(ReqwestJsonHttpTransport, JsonHttpRequest), TransportError> {
        if request.url != self.run.url || request.method != "POST" {
            return Err(TransportError::Build("native_model_route_mismatch".into()));
        }
        let mut request = request.clone();
        let session_id = self.child.map_or(self.run.session_id.as_str(), |child| {
            child.session_id.as_str()
        });
        let transport = ReqwestJsonHttpTransport::for_session(
            session_id,
            self.run.conversation_provider,
            || Ok(self.run.http.clone()),
        )
        .map_err(TransportError::Build)?;
        if self.run.conversation_provider == "opencode-go.default" {
            request
                .headers
                .insert("user-agent".into(), "CentaerisWorkspace".into());
        }
        if self.run.api == Protocol::AnthropicMessages {
            request.headers.insert(
                "x-api-key".into(),
                self.run.bearer["Bearer ".len()..].to_owned(),
            );
        } else {
            request
                .headers
                .insert("authorization".into(), self.run.bearer.clone());
        }
        if let Some(check) = self.attempt.shared_material {
            if !check.authorize().await {
                self.attempt
                    .shared_material_denied
                    .store(true, Ordering::Relaxed);
                return Err(TransportError::Build(
                    SHARED_MATERIAL_CONTEXT_AUTHORITY_DENIED.into(),
                ));
            }
        }
        let fingerprint = Sha256::digest(request.body_json.as_bytes()).into();
        self.attempt
            .host
            .admit(&self.attempt.dispatch, fingerprint, self.child)
            .await
            .map_err(TransportError::Build)?;
        let remaining = self.deadline.saturating_duration_since(Instant::now());
        if remaining.as_millis() == 0 {
            let _delivery = deliver(
                self.attempt.host.clone(),
                self.attempt.dispatch.clone(),
                AttemptOutcome {
                    status: "error",
                    error: "provider_timeout",
                    usage: ProviderTokenUsageV1::default(),
                    not_sent: true,
                },
            );
            return Err(TransportError::Timeout(
                "native_model_dispatch_timeout".into(),
            ));
        }
        request.timeout_ms = request.timeout_ms.min(remaining.as_millis() as u64);
        self.attempt.dispatched.store(true, Ordering::Relaxed);
        Ok((transport, request))
    }

    fn observed(
        &self,
        result: Result<JsonHttpResponse, TransportError>,
    ) -> Result<JsonHttpResponse, TransportError> {
        match result {
            Ok(response) => {
                self.capture_error(&response.body_json);
                if let Ok(mut http) = self.attempt.http.lock() {
                    *http = Some((
                        response.status_code,
                        RetryAfter::from_headers(&response.headers),
                    ));
                }
                Ok(response)
            }
            Err(error) => Err(error),
        }
    }
}

impl JsonHttpTransport for FencedTransport<'_> {
    fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            let (transport, request) = self.authorize(request).await?;
            self.observed(transport.execute_json(&request).await)
        })
    }

    fn execute_sse<'a>(
        &'a self,
        request: &'a JsonHttpRequest,
        on_data: &'a mut (dyn FnMut(String) -> ControlFlow<()> + Send),
    ) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            let (transport, request) = self.authorize(request).await?;
            let mut observe = |frame: String| {
                self.capture_error(&frame);
                on_data(frame)
            };
            self.observed(transport.execute_sse(&request, &mut observe).await)
        })
    }
}

struct Attempt<'a> {
    host: Arc<dyn AttemptHost>,
    dispatch: Dispatch,
    dispatched: AtomicBool,
    shared_material: Option<SharedMaterialCheck<'a>>,
    shared_material_denied: AtomicBool,
    http: Mutex<Option<(u16, Option<RetryAfter>)>>,
    provider_message: OnceLock<String>,
    observed_usage: Mutex<ProviderTokenUsageV1>,
}

impl<'a> Attempt<'a> {
    fn new(
        host: Arc<dyn AttemptHost>,
        dispatch: Dispatch,
        shared_material: Option<SharedMaterialCheck<'a>>,
    ) -> Self {
        Self {
            host,
            dispatch,
            dispatched: AtomicBool::new(false),
            shared_material,
            shared_material_denied: AtomicBool::new(false),
            http: Mutex::new(None),
            provider_message: OnceLock::new(),
            observed_usage: Mutex::default(),
        }
    }

    fn forward_event(
        &self,
        event: ModelClientStreamEvent,
        completion: &mut Vec<ModelClientStreamEvent>,
        sink: &mut (dyn FnMut(ModelClientStreamEvent) + Send),
    ) {
        match &event {
            ModelClientStreamEvent::Done { .. } | ModelClientStreamEvent::ToolCallReady { .. } => {
                completion.push(event);
                return;
            }
            ModelClientStreamEvent::Usage { usage } => {
                *self
                    .observed_usage
                    .lock()
                    .unwrap_or_else(|err| err.into_inner()) = usage.clone();
            }
            _ => {}
        }
        sink(event);
    }

    async fn finish(
        self,
        mut result: Result<ModelClientResponse, ModelClientError>,
    ) -> Result<ModelClientResponse, ModelClientError> {
        if self.shared_material_denied.load(Ordering::Relaxed) {
            return Err(shared_material_context_denied(0));
        }
        let outcome = match &mut result {
            Ok(response) => AttemptOutcome {
                status: "success",
                not_sent: false,
                error: "",
                usage: response.generate_result.usage.clone(),
            },
            Err(error) => {
                if !self.dispatched.load(Ordering::Relaxed) {
                    error.delivery = ModelDelivery::NotSent;
                    error.retryable = false;
                }
                let status =
                    self.http
                        .lock()
                        .ok()
                        .and_then(|http| *http)
                        .and_then(|(status, advice)| {
                            error.retry_after = advice.or(error.retry_after);
                            (400..=599).contains(&status).then_some(status)
                        });
                let reason =
                    classify_attempt_failure(error, status, self.provider_message.get().cloned());
                AttemptOutcome {
                    status: "error",
                    error: reason,
                    not_sent: error.delivery == ModelDelivery::NotSent,
                    usage: error.usage.as_deref().cloned().unwrap_or_default(),
                }
            }
        };
        if self.dispatched.swap(false, Ordering::Relaxed) {
            let _ = deliver(self.host.clone(), self.dispatch.clone(), outcome).await;
        }
        result
    }
}

impl Drop for Attempt<'_> {
    fn drop(&mut self) {
        if self.dispatched.swap(false, Ordering::Relaxed) {
            let usage = std::mem::take(
                self.observed_usage
                    .get_mut()
                    .unwrap_or_else(|err| err.into_inner()),
            );
            let _delivery = deliver(
                self.host.clone(),
                self.dispatch.clone(),
                AttemptOutcome {
                    not_sent: false,
                    status: "error",
                    error: "provider_stream_cancelled",
                    usage,
                },
            );
        }
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct AttemptOutcome {
    not_sent: bool,
    status: &'static str,
    error: &'static str,
    usage: ProviderTokenUsageV1,
}

fn classify_attempt_failure(
    error: &mut ModelClientError,
    status: Option<u16>,
    message: Option<String>,
) -> &'static str {
    error.retryable = error.can_retry_generation();
    let reason = failure_reason(error);
    let public_reason = if reason == "model_provider_outcome_unknown" {
        "provider_stream_interrupted"
    } else {
        reason
    };
    set_native_failure(error, public_reason, status, message);
    reason
}

fn failure_reason(error: &ModelClientError) -> &'static str {
    if let Some(reason) = error.terminal_response_reason() {
        return reason;
    }
    match error.message.as_str() {
        "native_model_authority_denied" => return "native_model_authority_denied",
        "native_model_dispatch_duplicate" => return "native_model_dispatch_duplicate",
        "native_model_dispatch_conflict" => return "native_model_dispatch_conflict",
        "native_model_authority_unavailable" => return "native_model_authority_unavailable",
        _ => {}
    }
    match error.kind {
        ModelClientErrorKind::Network | ModelClientErrorKind::ProviderResponseInterrupted
            if error.delivery == ModelDelivery::Unknown =>
        {
            "model_provider_outcome_unknown"
        }
        ModelClientErrorKind::Timeout => "provider_timeout",
        ModelClientErrorKind::Network => "provider_unreachable",
        ModelClientErrorKind::ProviderBusyOrRateLimited => "provider_rate_limited",
        ModelClientErrorKind::ProviderUnavailable | ModelClientErrorKind::ModelUnavailable => {
            "provider_unavailable"
        }
        ModelClientErrorKind::AuthFailed => "provider_authentication_failed",
        ModelClientErrorKind::ProviderResponseInterrupted => "provider_stream_interrupted",
        ModelClientErrorKind::InvalidRequest => "provider_request_rejected",
        ModelClientErrorKind::Cancelled => "model_run_cancelled",
        _ => "model_adapter_failed",
    }
}

#[cfg(test)]
mod tests;

#[cfg(test)]
mod host_parity_tests;
