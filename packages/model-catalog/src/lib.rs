use std::collections::HashMap;
use std::sync::OnceLock;

use serde::{Deserialize, Serialize};

pub mod continuation;
pub mod strict_json;

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ModelProviderKind {
    OpenAi,
    Anthropic,
    Gemini,
    Kimi,
    DeepSeek,
    Zai,
    Xai,
    Mistral,
    CommandCode,
    OpenRouter,
    Local,
    Custom,
}

pub const MODEL_CATALOG_SCHEMA: &str = "centaeris.model_catalog.v1";

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ModelCatalog {
    pub schema: String,
    pub providers: Vec<ModelProviderDefinition>,
    pub decision_models: Vec<DecisionModelDefinition>,
}

/// A typed decision route. Its endpoint can differ from the provider's chat API.
#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct DecisionModelDefinition {
    pub provider_id: String,
    pub model: String,
    pub display_name: String,
    pub api: DecisionApi,
    pub endpoint: String,
    pub credential_env: String,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub enum DecisionApi {
    #[serde(rename = "systemone")]
    SystemOne,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ModelProviderDefinition {
    pub provider_id: String,
    pub catalog_id: String,
    pub display_name: String,
    pub tier: ModelProviderTier,
    pub logo_id: String,
    #[serde(default, skip_deserializing)]
    pub logo_svg: Option<String>,
    pub provider_kind: String,
    pub api: ModelApi,
    pub api_base: String,
    pub credential: ModelCredentialDefinition,
    #[serde(default)]
    pub http_headers: HashMap<String, String>,
    pub models: Vec<ModelDefinition>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "snake_case")]
pub enum ModelProviderTier {
    DirectApi,
    CodingPlan,
    TokenPlan,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ModelCredentialDefinition {
    pub env: String,
    pub header: String,
    pub prefix: Option<String>,
}

#[derive(Clone, Copy, Debug, Deserialize, Serialize, PartialEq, Eq)]
pub enum ModelApi {
    #[serde(rename = "openai-completions")]
    OpenAiCompletions,
    #[serde(rename = "openai-responses")]
    OpenAiResponses,
    #[serde(rename = "anthropic-messages")]
    AnthropicMessages,
}

#[derive(Clone, Debug, Deserialize, Serialize, PartialEq, Eq)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ModelDefinition {
    pub model: String,
    pub display_name: String,
    pub context_tokens: u32,
    pub max_output_tokens: u32,
    pub thinking_mode: Option<String>,
    #[serde(default)]
    pub thinking_modes: Vec<String>,
    #[serde(default)]
    pub supports_vision: bool,
    pub api_override: Option<ModelApi>,
    pub api_base_override: Option<String>,
}

pub fn model_catalog() -> &'static ModelCatalog {
    static CATALOG: OnceLock<ModelCatalog> = OnceLock::new();
    CATALOG.get_or_init(|| {
        let mut catalog: ModelCatalog = serde_json::from_value(
            strict_json::parse(include_str!("../centaeris_model_catalog/catalog.json"))
                .expect("catalog keys must be unique"),
        )
        .expect("embedded model catalog must be valid JSON");
        assert_eq!(catalog.schema, MODEL_CATALOG_SCHEMA, "model catalog schema");
        for provider in &mut catalog.providers {
            provider.logo_svg = Some(
                logo_svg(provider.logo_id.as_str())
                    .unwrap_or_else(|| panic!("unknown provider logo: {}", provider.logo_id))
                    .to_string(),
            );
        }
        catalog
    })
}

pub fn logo_svg(logo_id: &str) -> Option<&'static str> {
    let svg = match logo_id {
        "openai" => include_str!("../centaeris_model_catalog/logos/openai.svg"),
        "anthropic" => include_str!("../centaeris_model_catalog/logos/anthropic.svg"),
        "deepseek" => include_str!("../centaeris_model_catalog/logos/deepseek.svg"),
        "moonshot" => include_str!("../centaeris_model_catalog/logos/moonshot.svg"),
        "minimax" => include_str!("../centaeris_model_catalog/logos/minimax.svg"),
        "xiaomimimo" => include_str!("../centaeris_model_catalog/logos/xiaomimimo.svg"),
        "zai" => include_str!("../centaeris_model_catalog/logos/zai.svg"),
        "zhipu" => include_str!("../centaeris_model_catalog/logos/zhipu.svg"),
        "qwen" => include_str!("../centaeris_model_catalog/logos/qwen.svg"),
        "opencode" => include_str!("../centaeris_model_catalog/logos/opencode.svg"),
        "kimi" => include_str!("../centaeris_model_catalog/logos/kimi.svg"),
        "xai" => include_str!("../centaeris_model_catalog/logos/xai.svg"),
        "mistral" => include_str!("../centaeris_model_catalog/logos/mistral.svg"),
        "google" => include_str!("../centaeris_model_catalog/logos/google.svg"),
        "commandcode" => include_str!("../centaeris_model_catalog/logos/commandcode.svg"),
        _ => return None,
    };
    Some(svg)
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::collections::HashSet;

    #[test]
    fn decision_routes_are_distinct_from_chat_models() {
        let catalog = model_catalog();
        let mut ids = HashSet::new();
        for route in &catalog.decision_models {
            assert!(ids.insert((&route.provider_id, &route.model)));
            assert!(route.endpoint.starts_with("https://"));
            assert!(route.endpoint.ends_with("/systemone"));
            assert!(!route.display_name.is_empty());
            if let Some(provider) = catalog
                .providers
                .iter()
                .find(|p| p.provider_id == route.provider_id)
            {
                assert_eq!(route.credential_env, provider.credential.env);
                assert!(provider.models.iter().all(|m| m.model != route.model));
            }
        }
    }

    #[test]
    fn catalog_identity_and_routes_are_unique_and_bounded() {
        let catalog = model_catalog();
        let mut provider_ids = HashSet::new();
        let mut catalog_ids = HashSet::new();
        assert!(!catalog.providers.is_empty());
        for provider in &catalog.providers {
            assert!(provider_ids.insert(provider.provider_id.as_str()));
            assert!(catalog_ids.insert(provider.catalog_id.as_str()));
            assert!(provider
                .logo_svg
                .as_deref()
                .is_some_and(|svg| svg.contains("<svg")));
            assert!(matches!(
                provider.provider_kind.as_str(),
                "open_ai"
                    | "anthropic"
                    | "kimi"
                    | "deep_seek"
                    | "zai"
                    | "xai"
                    | "mistral"
                    | "gemini"
                    | "command_code"
                    | "custom"
            ));
            assert!(!provider.credential.env.is_empty());
            assert!(!provider.credential.header.is_empty());
            assert!(provider.api_base.starts_with("https://"));
            assert!(!provider.models.is_empty());
            let mut model_ids = HashSet::new();
            for model in &provider.models {
                assert!(model_ids.insert(model.model.as_str()));
                assert!(model.max_output_tokens > 0);
                assert!(model.max_output_tokens < model.context_tokens);
                assert!(model
                    .api_base_override
                    .as_deref()
                    .is_none_or(|value| value.starts_with("https://")));
                assert!(
                    model.thinking_modes.is_empty()
                        || model
                            .thinking_mode
                            .as_ref()
                            .is_none_or(|value| model.thinking_modes.contains(value))
                );
            }
        }
    }
}
