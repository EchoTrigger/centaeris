//! Read-only discovery against a provider route selected by the host.
//! A complete list offers candidates for configuration and never grants access.

use std::collections::{HashMap, HashSet};
use std::time::Duration;

use centaeris_model_catalog::{model_catalog, ModelProviderDefinition};
use serde::{Deserialize, Serialize};
use url::Url;

use crate::{JsonHttpRequest, JsonHttpTransport, ModelApi, ModelProviderKind, TransportError};

mod candidate;
use candidate::UpstreamModel;

const INVALID_PROVIDER: &str = "model_discovery_invalid_provider";
const UNAUTHORIZED: &str = "model_discovery_unauthorized";
const UNSUPPORTED: &str = "model_discovery_unsupported";
const UNAVAILABLE: &str = "model_discovery_unavailable";
const INVALID_RESPONSE: &str = "model_discovery_invalid_response";

const TIMEOUT_MS: u64 = 15_000;
const MAX_PAGES: usize = 32;
const MAX_MODELS: usize = 10_000;
const MAX_BYTES: usize = 16 * 1024 * 1024;

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct DiscoveredModel {
    pub model: String,
    pub display_name: String,
    pub context_tokens: Option<u32>,
    pub max_output_tokens: Option<u32>,
    pub thinking_mode: Option<String>,
    pub thinking_modes: Vec<String>,
    pub supports_vision: bool,
}

#[derive(Deserialize)]
struct Page {
    #[serde(deserialize_with = "read_models")]
    data: Vec<UpstreamModel>,
    #[serde(default)]
    has_more: bool,
    last_id: Option<String>,
    error: Option<serde::de::IgnoredAny>,
}

// A single bounded response can still contain millions of tiny entries.
// Stop while decoding, before allocating a profile for every one of them.
fn read_models<'de, D: serde::Deserializer<'de>>(
    deserializer: D,
) -> Result<Vec<UpstreamModel>, D::Error> {
    struct Models;
    impl<'de> serde::de::Visitor<'de> for Models {
        type Value = Vec<UpstreamModel>;

        fn expecting(&self, f: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
            write!(f, "an array of up to {MAX_MODELS} models")
        }

        fn visit_seq<A: serde::de::SeqAccess<'de>>(
            self,
            mut seq: A,
        ) -> Result<Self::Value, A::Error> {
            let mut models = Vec::new();
            while let Some(model) = seq.next_element()? {
                if models.len() == MAX_MODELS {
                    return Err(serde::de::Error::invalid_length(MAX_MODELS + 1, &self));
                }
                models.push(model);
            }
            Ok(models)
        }
    }
    deserializer.deserialize_seq(Models)
}

/// Fetch all candidates in provider order, without starting a model attempt.
///
/// The host supplies a trusted route and a transport that disables redirects.
/// A custom route has no catalog ID, even if its model IDs match built-in ones.
///
/// # Errors
/// Returns a stable public code on invalid configuration, rejected credentials,
/// unsupported discovery, transport failure or an incomplete or malformed list.
pub async fn list_models(
    transport: &dyn JsonHttpTransport,
    catalog_id: Option<&str>,
    api: ModelApi,
    api_base: &str,
    api_key: Option<&str>,
) -> Result<Vec<DiscoveredModel>, &'static str> {
    let provider = catalog_id
        .map(|id| {
            model_catalog()
                .providers
                .iter()
                .find(|p| {
                    p.catalog_id == id
                        && p.api == api
                        && p.api_base.trim_end_matches('/') == api_base.trim_end_matches('/')
                })
                .ok_or(INVALID_PROVIDER)
        })
        .transpose()?;
    let request = list_request(api, api_base, api_key)?;
    tokio::time::timeout(
        Duration::from_millis(TIMEOUT_MS),
        fetch_pages(transport, request, api, provider, api_key),
    )
    .await
    .map_err(|_| UNAVAILABLE)?
}

fn list_request(
    api: ModelApi,
    base: &str,
    key: Option<&str>,
) -> Result<JsonHttpRequest, &'static str> {
    let mut url = Url::parse(base).map_err(|_| INVALID_PROVIDER)?;
    if !matches!(url.scheme(), "http" | "https")
        || !url.has_host()
        || url.port() == Some(0)
        || !url.username().is_empty()
        || url.password().is_some()
        || url.query().is_some()
        || url.fragment().is_some()
        || base.chars().any(|c| c.is_whitespace() || c == '\\')
        || key.is_some_and(|k| k.is_empty() || !k.bytes().all(|b| b.is_ascii_graphic()))
    {
        return Err(INVALID_PROVIDER);
    }
    let mut headers = HashMap::new();
    let path = url.path().trim_end_matches('/');
    let suffix = if api == ModelApi::AnthropicMessages {
        headers.insert("anthropic-version".into(), "2023-06-01".into());
        if let Some(key) = key {
            headers.insert("x-api-key".into(), key.to_owned());
        }
        if path.ends_with("/v1") {
            "/models"
        } else {
            "/v1/models"
        }
    } else {
        if let Some(key) = key {
            headers.insert("authorization".into(), format!("Bearer {key}"));
        }
        "/models"
    };
    url.set_path(&format!("{path}{suffix}"));
    Ok(JsonHttpRequest {
        method: "GET".into(),
        url: url.into(),
        headers,
        timeout_ms: TIMEOUT_MS,
        sse_idle_timeout_ms: TIMEOUT_MS,
        body_json: "".into(),
    })
}

async fn fetch_pages(
    transport: &dyn JsonHttpTransport,
    mut request: JsonHttpRequest,
    api: ModelApi,
    provider: Option<&ModelProviderDefinition>,
    key: Option<&str>,
) -> Result<Vec<DiscoveredModel>, &'static str> {
    let kind = provider
        .map(|p| ModelProviderKind::deserialize(serde_json::Value::String(p.provider_kind.clone())))
        .transpose()
        .map_err(|_| INVALID_PROVIDER)?
        .unwrap_or(ModelProviderKind::Custom);
    let endpoint_len = request.url.len();
    let cursor_param = match api {
        ModelApi::AnthropicMessages => "after_id",
        ModelApi::OpenAiCompletions | ModelApi::OpenAiResponses => "after",
    };
    let mut models = Vec::new();
    // Keep excluded IDs too. Eligibility must agree across all pages.
    let mut seen = HashMap::<String, Option<usize>>::new();
    let mut cursors = HashSet::new();
    let mut bytes = 0;
    let mut count = 0;
    for _ in 0..MAX_PAGES {
        let response = transport
            .execute_json(&request)
            .await
            .map_err(|err| match err {
                TransportError::InvalidResponse(_) | TransportError::ResponseTooLarge { .. } => {
                    INVALID_RESPONSE
                }
                _ => UNAVAILABLE,
            })?;
        match response.status_code {
            200 => {}
            401 | 403 => return Err(UNAUTHORIZED),
            404 | 405 | 501 => return Err(UNSUPPORTED),
            _ => return Err(UNAVAILABLE),
        }
        bytes += response.body_json.len();
        if bytes > MAX_BYTES {
            return Err(INVALID_RESPONSE);
        }
        let page: Page = serde_json::from_str(&response.body_json).map_err(|_| INVALID_RESPONSE)?;
        count += page.data.len();
        if page.error.is_some() || count > MAX_MODELS || (page.has_more && page.data.is_empty()) {
            return Err(INVALID_RESPONSE);
        }
        for item in page.data {
            let id = item.id.clone();
            let model = item.candidate(api, provider, &kind, key)?;
            if let Some(&index) = seen.get(&id) {
                if index.map(|i| &models[i]) != model.as_ref() {
                    return Err(INVALID_RESPONSE);
                }
            } else {
                seen.insert(id, model.as_ref().map(|_| models.len()));
                models.extend(model);
            }
        }
        if !page.has_more {
            return Ok(models);
        }
        let cursor = page.last_id.ok_or(INVALID_RESPONSE)?;
        if !valid_text(&cursor, key, 512) || !cursors.insert(cursor.clone()) {
            return Err(INVALID_RESPONSE);
        }
        // Only copy the opaque cursor. Never follow a provider-supplied URL.
        let query = url::form_urlencoded::Serializer::new(String::new())
            .append_pair(cursor_param, &cursor)
            .finish();
        request.url.truncate(endpoint_len);
        request.url.push('?');
        request.url.push_str(&query);
    }
    Err(INVALID_RESPONSE)
}

fn valid_text(value: &str, key: Option<&str>, max: usize) -> bool {
    !value.is_empty()
        && value.trim() == value
        && value.chars().count() <= max
        && !value
            .chars()
            .any(|c| c.is_control() || c == char::REPLACEMENT_CHARACTER)
        && !key.is_some_and(|key| value.contains(key))
}

#[cfg(test)]
mod tests;
