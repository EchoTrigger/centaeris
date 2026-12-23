//! Authenticated, single-batch decision calls. Django checks access for every batch.
use super::{
    authorize_internal_request, bounded_json_error_response, http_response, now_ms,
    prepare_http_operation, Body, HttpServerState, Request, Response, State,
};
use base64::{engine::general_purpose::URL_SAFE, Engine as _};
use centaeris_core::model::typed::{TypedAnswer, TypedModelRequest, TypedQuestion};
use centaeris_model_catalog::{model_catalog, DecisionApi};
use hmac::{Hmac, Mac};
use ring::aead::{Aad, LessSafeKey, Nonce, UnboundKey, AES_256_GCM};
use ring::rand::SecureRandom;
use serde::{de::DeserializeOwned, Deserialize};
use serde_json::{json, Value};
use sha2::Sha256;
use std::collections::HashMap;
use std::sync::{LazyLock, Mutex};
use std::time::Duration;

const SCHEMA: &str = "workspace.material_rerank.sealed.v1";
const BUDGET_MS: i64 = 8_000;
const MAX_RESPONSE: usize = 32 * 1024;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct Envelope {
    schema: String,
    nonce: String,
    ciphertext: String,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Batch {
    endpoint: String,
    body: String,
    issued_at_ms: i64,
    deadline_ms: i64,
}

impl Envelope {
    fn open<T: DeserializeOwned>(self, secret: &[u8]) -> Option<([u8; 12], T)> {
        if self.schema != SCHEMA || secret.is_empty() {
            return None;
        }
        let nonce: [u8; 12] = URL_SAFE.decode(self.nonce).ok()?.try_into().ok()?;
        let mut bytes = URL_SAFE.decode(self.ciphertext).ok()?;
        let mut mac = Hmac::<Sha256>::new_from_slice(secret).ok()?;
        mac.update(SCHEMA.as_bytes());
        let key = UnboundKey::new(&AES_256_GCM, &mac.finalize().into_bytes()).ok()?;
        let payload = LessSafeKey::new(key)
            .open_in_place(
                Nonce::assume_unique_for_key(nonce),
                Aad::from(SCHEMA.as_bytes()),
                &mut bytes,
            )
            .ok()?;
        Some((nonce, serde_json::from_slice(payload).ok()?))
    }
}

#[derive(Debug, PartialEq)]
enum GrantFailure {
    Denied,
    Timeout,
    Busy,
}

impl Batch {
    fn validated(&self) -> Option<TypedModelRequest> {
        if self.body.len() > 96 * 1024 {
            return None;
        }
        let request: TypedModelRequest = serde_json::from_str(&self.body).ok()?;
        if !model_catalog().decision_models.iter().any(|route| {
            route.api == DecisionApi::SystemOne
                && route.endpoint == self.endpoint
                && route.model == request.model
        }) || !request.state.is_string()
            || request.questions.len() > 50
            || request
                .questions
                .values()
                .any(|question| !matches!(question, TypedQuestion::Noul { .. }))
        {
            return None;
        }
        request.validate().ok()?;
        Some(request)
    }

    fn stage(self, nonce: [u8; 12], now: i64) -> Result<String, GrantFailure> {
        if self.issued_at_ms > now
            || self.deadline_ms < self.issued_at_ms
            || self.deadline_ms.saturating_sub(self.issued_at_ms) > BUDGET_MS
        {
            return Err(GrantFailure::Denied);
        }
        if self.deadline_ms <= now {
            return Err(GrantFailure::Timeout);
        }
        let deadline =
            tokio::time::Instant::now() + Duration::from_millis((self.deadline_ms - now) as u64);
        let request = self.validated().ok_or(GrantFailure::Denied)?;
        let mut random = [0u8; 24];
        ring::rand::SystemRandom::new()
            .fill(&mut random)
            .map_err(|_| GrantFailure::Busy)?;
        let challenge = URL_SAFE.encode(random);
        let (cancel, dropped) = tokio::sync::oneshot::channel();
        let mut pending = PENDING.lock().map_err(|_| GrantFailure::Busy)?;
        if pending.len() >= 64 || pending.contains_key(&challenge) {
            return Err(GrantFailure::Busy);
        }
        pending.insert(
            challenge.clone(),
            Pending {
                batch: self,
                request,
                nonce: URL_SAFE.encode(nonce),
                deadline,
                _cancel: cancel,
            },
        );
        drop(pending);
        let expiry_key = challenge.clone();
        tokio::spawn(async move {
            if tokio::time::timeout_at(deadline, dropped).await.is_err() {
                if let Ok(mut pending) = PENDING.lock() {
                    pending.remove(&expiry_key);
                }
            }
        });
        Ok(challenge)
    }
}

// No credentials are retained. Unconfirmed bodies expire even on an idle server.
struct Pending {
    batch: Batch,
    request: TypedModelRequest,
    nonce: String,
    deadline: tokio::time::Instant,
    _cancel: tokio::sync::oneshot::Sender<()>,
}
static PENDING: LazyLock<Mutex<HashMap<String, Pending>>> = LazyLock::new(Mutex::default);

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Permit {
    challenge: String,
    request_nonce: String,
    bearer_token: String,
    issued_at_ms: i64,
    deadline_ms: i64,
}

impl Permit {
    fn claim(&self, now: i64) -> Result<Pending, GrantFailure> {
        if self.bearer_token.trim().is_empty() || now < self.issued_at_ms {
            return Err(GrantFailure::Denied);
        }
        if now >= self.deadline_ms || now.saturating_sub(self.issued_at_ms) > 200 {
            return Err(GrantFailure::Timeout);
        }
        let pending = PENDING
            .lock()
            .map_err(|_| GrantFailure::Busy)?
            .remove(&self.challenge)
            .ok_or(GrantFailure::Denied)?;
        if pending.nonce != self.request_nonce
            || pending.batch.deadline_ms != self.deadline_ms
            || self.issued_at_ms < pending.batch.issued_at_ms
        {
            return Err(GrantFailure::Denied);
        }
        if pending.deadline <= tokio::time::Instant::now() {
            return Err(GrantFailure::Timeout);
        }
        Ok(pending)
    }
}

impl GrantFailure {
    fn response(self) -> Response<Body> {
        match self {
            Self::Denied => bounded_json_error_response(403, "material_rerank_denied"),
            Self::Timeout => bounded_json_error_response(504, "request_deadline_exceeded"),
            Self::Busy => bounded_json_error_response(503, "material_rerank_unavailable"),
        }
    }
}

fn scores(request: &TypedModelRequest, body: &[u8]) -> Option<Value> {
    let result = request
        .decode_response(std::str::from_utf8(body).ok()?)
        .ok()?;
    let usage = result.usage.as_ref();
    let count = |field: &str, alternate: &str| {
        let usage = usage?;
        usage
            .get(field)
            .or_else(|| usage.get(alternate))?
            .as_i64()
            .filter(|n| *n >= 0)
    };
    let mut scores = HashMap::new();
    for (id, answer) in result.answers {
        let TypedAnswer::Noul { noul } = answer else {
            return None;
        };
        scores.insert(id, noul);
    }
    Some(
        json!({"schema":"runtime.material_rerank.result.v1","model":request.model,"scores":scores,
        "inputTokens":count("input_tokens","prompt_tokens"),
        "outputTokens":count("output_tokens","completion_tokens")}),
    )
}

async fn send(builder: reqwest::RequestBuilder, request: &TypedModelRequest) -> Option<Value> {
    let mut response = builder.send().await.ok()?;
    if response.status() != reqwest::StatusCode::OK
        || response
            .headers()
            .get_all("content-encoding")
            .iter()
            .any(|header| !header.as_bytes().eq_ignore_ascii_case(b"identity"))
    {
        return None;
    }
    let mut data = Vec::new();
    while let Some(chunk) = response.chunk().await.ok()? {
        if data.len() + chunk.len() > MAX_RESPONSE {
            return None;
        }
        data.extend_from_slice(&chunk);
    }
    scores(request, &data)
}

fn client() -> Option<&'static reqwest::Client> {
    static CLIENT: LazyLock<Option<reqwest::Client>> = LazyLock::new(|| {
        reqwest::Client::builder()
            .no_proxy()
            .https_only(true)
            .retry(reqwest::retry::never())
            .redirect(reqwest::redirect::Policy::none())
            .build()
            .ok()
    });
    CLIENT.as_ref()
}

pub(super) async fn prepare(
    state: State<HttpServerState>,
    request: Request<Body>,
) -> Response<Body> {
    let Opened {
        nonce,
        payload: batch,
        ..
    } = match read_grant::<Batch>(state, request).await {
        Ok(opened) => opened,
        Err(error) => return error,
    };
    if client().is_none() {
        return GrantFailure::Busy.response();
    }
    let Ok(now) = now_ms() else {
        return GrantFailure::Denied.response();
    };
    match batch.stage(nonce, now) {
        Ok(challenge) => http_response(
            200,
            "application/json",
            json!({
                "schema":"runtime.material_rerank.ready.v1","requestNonce":URL_SAFE.encode(nonce),
                "challenge":challenge
            })
            .to_string()
            .into_bytes(),
        ),
        Err(error) => error.response(),
    }
}

pub(super) async fn dispatch(
    state: State<HttpServerState>,
    request: Request<Body>,
) -> Response<Body> {
    let Opened {
        payload: permit,
        deadline,
        ..
    } = match read_grant::<Permit>(state, request).await {
        Ok(opened) => opened,
        Err(error) => return error,
    };
    let Some(client) = client() else {
        return GrantFailure::Busy.response();
    };
    let Ok(now) = now_ms() else {
        return GrantFailure::Denied.response();
    };
    let pending = match permit.claim(now) {
        Ok(pending) => pending,
        Err(error) => return error.response(),
    };
    let deadline = deadline.map_or(pending.deadline, |end| pending.deadline.min(end.into()));
    if deadline <= tokio::time::Instant::now() {
        return GrantFailure::Timeout.response();
    }
    let builder = client
        .post(pending.batch.endpoint)
        .bearer_auth(permit.bearer_token)
        .header("X-Request-Id", pending.nonce)
        .header("Content-Type", "application/json")
        .header("Accept-Encoding", "identity")
        .body(pending.batch.body);
    match tokio::time::timeout_at(deadline, send(builder, &pending.request)).await {
        Ok(Some(value)) => http_response(200, "application/json", value.to_string().into_bytes()),
        Ok(None) => bounded_json_error_response(502, "material_rerank_failed"),
        Err(_) => GrantFailure::Timeout.response(),
    }
}

struct Opened<T> {
    nonce: [u8; 12],
    payload: T,
    deadline: Option<std::time::Instant>,
}

async fn read_grant<T: DeserializeOwned>(
    state: State<HttpServerState>,
    request: Request<Body>,
) -> Result<Opened<T>, Response<Body>> {
    let prepared = prepare_http_operation(
        state,
        request,
        Some(Duration::from_millis(BUDGET_MS as u64)),
    )
    .await?;
    if prepared.request.uri().query().is_some() {
        return Err(http_response(404, "text/plain", b"not_found".to_vec()));
    }
    match authorize_internal_request(&prepared.request, true) {
        Ok(None) => {}
        Ok(Some(error)) => return Err(error),
        Err(_) => {
            return Err(bounded_json_error_response(
                500,
                "internal_token_unavailable",
            ))
        }
    }
    let envelope: Envelope = serde_json::from_slice(prepared.request.body())
        .map_err(|_| bounded_json_error_response(400, "invalid_rerank_request"))?;
    let secret = std::env::var("AGENT_RUN_AUTHORIZATION_SIGNING_KEY")
        .map_err(|_| GrantFailure::Denied.response())?;
    let (nonce, payload) = envelope
        .open(secret.as_bytes())
        .ok_or_else(|| GrantFailure::Denied.response())?;
    Ok(Opened {
        nonce,
        payload,
        deadline: prepared.deadline,
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    // Python AESGCM test vector using bytes(range(12)) and "test-key".
    fn envelope() -> Envelope {
        Envelope {
            schema: SCHEMA.to_owned(),
            nonce: "AAECAwQFBgcICQoL".to_owned(),
            ciphertext:"LvqBXzbDhn_iX8_Ef-EvKGY4uK7GJj-FFlJeftQO0-poHNs3nl6fEFwv_lSDYo4Q1UTO09MaF9GpIVn_OKIU-Bj_4KhlSjKeVMhiEdwwbUENd6PzsoY61g==".to_owned(),
        }
    }

    fn batch() -> Batch {
        let route = &model_catalog().decision_models[0];
        Batch {
            endpoint: route.endpoint.clone(),
            body: json!({"model":route.model,"state":"evidence","questions":{"c2":{
                "type":"noul","instructions":{"candidateRef":"c2"},
                "criteria":{"true":"yes","false":"no"}
            }}})
            .to_string(),
            issued_at_ms: 50_000,
            deadline_ms: 58_000,
        }
    }

    #[test]
    fn sealed_body_is_not_a_permit() {
        let mut altered = envelope();
        altered.ciphertext.replace_range(0..1, "W");
        assert!(altered.open::<Batch>(b"test-key").is_none());
        assert!(envelope().open::<Batch>(b"wrong-key").is_none());
        assert!(envelope().open::<Permit>(b"test-key").is_none());
        let (_, grant) = envelope().open::<Batch>(b"test-key").unwrap();
        assert_eq!(grant.endpoint, "invalid");
        assert!(grant.validated().is_none());
        let mut batch = batch();
        assert!(batch.validated().is_some());
        batch.endpoint.push_str("?redirect=1");
        assert!(batch.validated().is_none());
    }

    #[test]
    fn dispatch_requires_fresh_permission_for_this_specific_batch() {
        tokio::runtime::Runtime::new().unwrap().block_on(async {
            let mut permit = Permit {
                challenge: batch().stage([1; 12], 50_000).unwrap(),
                request_nonce: URL_SAFE.encode([1; 12]),
                issued_at_ms: 50_400,
                deadline_ms: 58_000,
                bearer_token: "test".into(),
            };
            assert!(permit.claim(50_405).is_ok());
            assert!(matches!(permit.claim(50_406), Err(GrantFailure::Denied)));
            permit.challenge = batch().stage([2; 12], 50_000).unwrap();
            assert!(matches!(permit.claim(50_410), Err(GrantFailure::Denied)));
            permit.challenge = batch().stage([1; 12], 50_000).unwrap();
            assert!(matches!(permit.claim(50_601), Err(GrantFailure::Timeout)));
            assert!(matches!(permit.claim(58_000), Err(GrantFailure::Timeout)));
            PENDING.lock().unwrap().remove(&permit.challenge);
        });
    }

    #[test]
    fn abandoned_batch_expires_without_another_request() {
        tokio::runtime::Builder::new_current_thread()
            .enable_time()
            .start_paused(true)
            .build()
            .unwrap()
            .block_on(async {
                let challenge = batch().stage([3; 12], 57_960).unwrap();
                assert!(PENDING.lock().unwrap().contains_key(&challenge));
                tokio::time::sleep(Duration::from_millis(45)).await;
                assert!(!PENDING.lock().unwrap().contains_key(&challenge));
            });
    }

    #[test]
    fn decisions_return_only_scores_and_counts() {
        let request = batch().validated().unwrap();
        let ok = json!({"model":request.model,"id":"private","usage":{"detail":"private","input_tokens":3},
            "answers":{"c2":{"type":"noul","noul":0.3}}});
        assert_eq!(
            scores(&request, &serde_json::to_vec(&ok).unwrap()).unwrap(),
            json!({
                "schema":"runtime.material_rerank.result.v1","model":request.model,
                "scores":{"c2":0.3},"inputTokens":3,"outputTokens":null
            })
        );
        for invalid in [
            json!({"model":"other","answers":ok["answers"]}),
            json!({"model":request.model,"answers":{"c0":ok["answers"]["c2"]}}),
            json!({"model":request.model,"answers":{"c2":{"type":"noul","noul":1.5}}}),
            json!({"model":request.model,"answers":{"c2":{"type":"noul","noul":true}}}),
            json!({"model":request.model,"answers":ok["answers"],"extra":1}),
        ] {
            assert!(scores(&request, &serde_json::to_vec(&invalid).unwrap()).is_none());
        }
    }

    #[test]
    fn provider_transport_bounds_encoded_and_oversized_responses() {
        tokio::runtime::Runtime::new().unwrap().block_on(async {
            let request = batch().validated().unwrap();
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await.unwrap();
            let address = listener.local_addr().unwrap();
            let payload =
                json!({"model":request.model,"answers":{"c2":{"type":"noul","noul":0.6}}})
                    .to_string();
            let encoded = payload.clone();
            let router = axum::Router::new()
                .route("/ok", axum::routing::post(move || async move { payload }))
                .route(
                    "/encoded",
                    axum::routing::post(move || async move {
                        ([("content-encoding", "gzip")], encoded)
                    }),
                )
                .route(
                    "/large",
                    axum::routing::post(|| async { vec![b' '; MAX_RESPONSE + 1] }),
                );
            let server = tokio::spawn(crate::accept_http_connections(listener, router));
            let client = reqwest::Client::builder().no_proxy().build().unwrap();
            let call = |path: &str| client.post(format!("http://{address}/{path}"));
            assert!(send(call("ok"), &request).await.is_some());
            assert!(send(call("encoded"), &request).await.is_none());
            assert!(send(call("large"), &request).await.is_none());
            server.abort();
        });
    }
}
