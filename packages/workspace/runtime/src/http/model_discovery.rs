//! Only the Workspace API supplies the saved connection. This operation
//! queries the model list without opening a model session or consuming quota.

use super::{
    authorize_internal_request, bounded_json_error_response, http_response, now_ms,
    prepare_http_operation, Body, HttpServerState, Request, Response, State,
};
use crate::model_envelope::SealedModelPayload;
use centaeris_model_gateway::{
    discovery::{list_models, DiscoveredModel},
    JsonHttpTransport, ModelApi,
};
use centaeris_model_http::ReqwestJsonHttpTransport;
use serde::{Deserialize, Serialize};
use std::time::Duration;

const SCHEMA: &str = "workspace.model_discovery.sealed.v1";
const DOMAIN: &[u8] = b"workspace:model-discovery:v1\0";
const INVALID: &str = "model_discovery_invalid_provider";
const UNAVAILABLE: &str = "model_discovery_unavailable";

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct Connection {
    issued_at: i64,
    #[serde(deserialize_with = "Option::deserialize")]
    catalog_id: Option<String>,
    api: ModelApi,
    api_base: String,
    api_key: String,
}

#[derive(Serialize)]
struct Candidates {
    schema: &'static str,
    models: Vec<DiscoveredModel>,
}

fn connection(body: &[u8], key: &[u8], now: i64) -> Option<Connection> {
    if body.len() > 32 * 1024 {
        return None;
    }
    let connection: Connection =
        SealedModelPayload::parse(body)?.open(key, SCHEMA, DOMAIN, SCHEMA.as_bytes())?;
    let age = now.checked_sub(connection.issued_at)?;
    if !(-5..=20).contains(&age)
        || reqwest::Url::parse(&connection.api_base).ok()?.scheme() != "https"
        || connection.api_key.is_empty()
    {
        return None;
    }
    Some(connection)
}

async fn preview(transport: &dyn JsonHttpTransport, route: Connection) -> Response<Body> {
    match list_models(
        transport,
        route.catalog_id.as_deref(),
        route.api,
        &route.api_base,
        Some(&route.api_key),
    )
    .await
    {
        Ok(models) => match serde_json::to_vec(&Candidates {
            schema: "runtime.model_discovery.result.v1",
            models,
        }) {
            Ok(bytes) => http_response(200, "application/json", bytes),
            Err(_) => bounded_json_error_response(502, UNAVAILABLE),
        },
        Err(code) => bounded_json_error_response(if code == INVALID { 400 } else { 502 }, code),
    }
}

pub(super) async fn discover(
    state: State<HttpServerState>,
    request: Request<Body>,
) -> Response<Body> {
    let prepared = match prepare_http_operation(state, request, Some(Duration::from_secs(18))).await
    {
        Ok(value) => value,
        Err(response) => return response,
    };
    if prepared.request.uri().query().is_some() {
        return http_response(404, "text/plain", b"not_found".to_vec());
    }
    match authorize_internal_request(&prepared.request, true) {
        Ok(None) => {}
        Ok(Some(error)) => return error,
        Err(_) => return bounded_json_error_response(500, "internal_token_unavailable"),
    }
    let Ok(now) = now_ms() else {
        return bounded_json_error_response(502, UNAVAILABLE);
    };
    let key = std::env::var("AGENT_RUN_AUTHORIZATION_SIGNING_KEY").unwrap_or_default();
    let Some(route) = connection(prepared.request.body(), key.as_bytes(), now / 1000) else {
        return bounded_json_error_response(400, INVALID);
    };
    let Ok(transport) = ReqwestJsonHttpTransport::for_discovery() else {
        return bounded_json_error_response(502, UNAVAILABLE);
    };
    let Some(deadline) = prepared.deadline else {
        return bounded_json_error_response(502, UNAVAILABLE);
    };
    tokio::time::timeout_at(deadline.into(), preview(&transport, route))
        .await
        .unwrap_or_else(|_| bounded_json_error_response(502, UNAVAILABLE))
}

#[cfg(test)]
mod tests;
