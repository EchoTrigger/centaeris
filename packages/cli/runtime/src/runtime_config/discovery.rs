use super::*;
use centaeris_model_catalog::{ModelApi, ModelProviderDefinition};
use centaeris_model_gateway::discovery::list_models;
pub use centaeris_model_gateway::discovery::DiscoveredModel;
use centaeris_model_http::ReqwestJsonHttpTransport;
use sha2::{Digest, Sha256};

const INVALID_PROVIDER: &str = "model_discovery_invalid_provider";
const UNAVAILABLE: &str = "model_discovery_unavailable";

#[cfg(test)]
mod tests;

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
pub(crate) struct Discover {
    request: ProviderRequest,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct ProviderRequest {
    provider_id: String,
}

#[derive(Debug, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ModelDiscovery {
    pub provider_id: String,
    pub route_revision: String,
    pub models: Vec<DiscoveredModel>,
    pub configured_models: Vec<String>,
}

#[derive(Clone, Debug, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ModelAdditions {
    pub provider_id: String,
    pub route_revision: String,
    pub models: Vec<DiscoveredModel>,
}

struct ProviderRoute {
    catalog_id: Option<&'static str>,
    api: ModelApi,
    base: String,
    key: String,
    revision: String,
}

pub(crate) fn template(id: &str) -> Option<&'static ModelProviderDefinition> {
    embedded_model_catalog()
        .providers
        .iter()
        .find(|p| p.provider_id == id)
}

fn route(
    state: &PersistedRuntimeConfigState,
    secrets: &PersistedRuntimeSecretState,
    id: &str,
) -> Result<ProviderRoute, &'static str> {
    let (catalog_id, api, base) = if let Some(provider) = template(id) {
        (
            Some(provider.catalog_id.as_str()),
            provider.api,
            provider.api_base.clone(),
        )
    } else {
        let provider = state
            .custom_model_providers
            .iter()
            .find(|p| p.provider_id == id)
            .ok_or(INVALID_PROVIDER)?;
        let api = match provider.api {
            ModelWireApi::OpenAiCompletions => ModelApi::OpenAiCompletions,
            ModelWireApi::OpenAiResponses => ModelApi::OpenAiResponses,
            ModelWireApi::AnthropicMessages => ModelApi::AnthropicMessages,
        };
        (None, api, provider.base_url.clone())
    };
    let stored = secrets
        .model_api_keys
        .iter()
        .find(|item| item.provider_id == id);
    let key = stored
        .map(|item| item.model_api_key.clone())
        .or_else(|| env_model_api_key_for_provider(id))
        .ok_or("model_discovery_unauthorized")?;
    // Bind the selection to the route and credential generation, never to key bytes.
    let identity = serde_json::to_vec(&(id, api, &base, stored.map(|s| s.updated_at)))
        .map_err(|_| INVALID_PROVIDER)?;
    Ok(ProviderRoute {
        catalog_id,
        api,
        base,
        key,
        revision: format!("{:x}", Sha256::digest(identity)),
    })
}

fn configured_models(state: &PersistedRuntimeConfigState, id: &str) -> Vec<String> {
    template(id)
        .into_iter()
        .flat_map(|provider| &provider.models)
        .map(|model| model.model.clone())
        .chain(
            state
                .models
                .iter()
                .filter(|m| m.provider_id == id)
                .map(|m| m.model.clone()),
        )
        .collect()
}

pub(crate) async fn discover(payload: Discover) -> Result<ModelDiscovery, &'static str> {
    let provider_id = payload.request.provider_id;
    let (mut response, route) = tokio::task::spawn_blocking(move || {
        let _guard = runtime_config_store_guard().map_err(|_| UNAVAILABLE)?;
        let state = load_state().map_err(|err| error_code(&err))?;
        let secrets = load_secret_state(&state).map_err(|err| error_code(&err))?;
        let route = route(&state, &secrets, &provider_id)?;
        let response = ModelDiscovery {
            configured_models: configured_models(&state, &provider_id),
            provider_id,
            route_revision: route.revision.clone(),
            models: Vec::new(),
        };
        Ok::<_, &'static str>((response, route))
    })
    .await
    .map_err(|_| UNAVAILABLE)??;
    let transport = ReqwestJsonHttpTransport::for_discovery().map_err(|_| UNAVAILABLE)?;
    response.models = list_models(
        &transport,
        route.catalog_id,
        route.api,
        &route.base,
        Some(&route.key),
    )
    .await?;
    Ok(response)
}

pub(super) fn append(
    state: &mut PersistedRuntimeConfigState,
    secrets: &PersistedRuntimeSecretState,
    additions: ModelAdditions,
) -> Result<bool, String> {
    let id = additions.provider_id;
    let route = route(state, secrets, &id)?;
    if route.revision != additions.route_revision {
        return Err("Provider changed. Fetch models again.".into());
    }
    let custom = state
        .custom_model_providers
        .iter()
        .find(|p| p.provider_id == id);
    let mut configured: HashSet<_> = configured_models(state, &id).into_iter().collect();
    let mut models = Vec::new();
    let now = current_timestamp_ms();
    for model in additions.models {
        if !configured.insert(model.model.clone()) {
            continue;
        }
        let valid_text = |text: &str| {
            !text.is_empty()
                && text.trim() == text
                && text.chars().count() <= 160
                && !text.chars().any(char::is_control)
                && !text.contains(&route.key)
        };
        if !valid_text(&model.model) || !valid_text(&model.display_name) {
            return Err("Invalid model name".into());
        }
        let (Some(context), Some(output)) = (model.context_tokens, model.max_output_tokens) else {
            return Err("Context and output token limits are required".into());
        };
        if output == 0 || output >= context {
            return Err("Output tokens must be positive and below the context limit".into());
        }
        models.push(CustomModelRecord {
            provider_id: id.clone(),
            model: model.model,
            display_name: Some(model.display_name),
            model_api_base: custom.map(|p| p.base_url.clone()),
            model_timeout_ms: Some(DEFAULT_MODEL_TIMEOUT_MS),
            model_max_retries: Some(DEFAULT_MODEL_MAX_RETRIES),
            model_retry_backoff_ms: Some(DEFAULT_MODEL_RETRY_BACKOFF_MS),
            model_context_tokens: context.to_string(),
            model_max_output_tokens: output.to_string(),
            model_thinking_mode: model.thinking_mode,
            model_thinking_modes: Some(model.thinking_modes),
            model_api: custom.map(|p| p.api),
            supports_vision: model.supports_vision,
            updated_at: now,
        });
    }
    let changed = !models.is_empty();
    state.models.extend(models);
    Ok(changed)
}

pub(super) fn template_profile(
    configured: &CustomModelRecord,
) -> Result<BuiltInModelProfile, String> {
    let provider = template(&configured.provider_id)
        .ok_or("Custom model records require a configured provider")?;
    if provider
        .models
        .iter()
        .any(|model| model.model == configured.model)
    {
        return Err("Persisted model duplicates a built-in model".into());
    }
    if configured.model_api_base.is_some() || configured.model_api.is_some() {
        return Err("A template model cannot override its provider route".into());
    }
    let context_tokens =
        centaeris_core::model::parse_model_token_quantity(&configured.model_context_tokens)?;
    let max_output_tokens =
        centaeris_core::model::parse_model_token_quantity(&configured.model_max_output_tokens)?;
    if max_output_tokens == 0 || max_output_tokens >= context_tokens {
        return Err("Invalid template model token limits".into());
    }
    Ok(BuiltInModelProfile {
        provider_id: configured.provider_id.clone(),
        model: configured.model.clone(),
        display_name: configured
            .display_name
            .clone()
            .unwrap_or_else(|| configured.model.clone()),
        context_tokens,
        max_output_tokens,
        thinking_mode: configured.model_thinking_mode.clone(),
        thinking_modes: configured
            .model_thinking_modes
            .clone()
            .ok_or("Missing template model thinking modes")?,
        supports_vision: configured.supports_vision,
        api_override: None,
        api_base_override: None,
    })
}
