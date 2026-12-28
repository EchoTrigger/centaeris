use centaeris_model_catalog::{model_catalog, ModelDefinition, ModelProviderDefinition};
use serde::Deserialize;
use serde_json::Value;

use super::{valid_text, DiscoveredModel, ModelApi, ModelProviderKind, INVALID_RESPONSE};
use crate::protocol_adapters::accepts_chat_thinking;

// Providers may add metadata. Only fields with known semantics reach the host.
#[derive(Deserialize)]
pub(super) struct UpstreamModel {
    pub(super) id: String,
    display_name: Option<String>,
    name: Option<String>,
    object: Option<String>,
    r#type: Option<String>,
    lifecycle: Option<String>,
    context_window: Option<u32>,
    context_length: Option<u32>,
    max_output_tokens: Option<u32>,
    max_tokens: Option<u32>,
    input_modalities: Option<Vec<String>>,
    output_modalities: Option<Vec<String>>,
    effort: Option<Effort>,
    #[serde(default)]
    capabilities: Value,
}

#[derive(Deserialize)]
struct Effort {
    supported_levels: Vec<String>,
    default_level: Option<String>,
}

impl UpstreamModel {
    pub(super) fn candidate(
        self,
        api: ModelApi,
        provider: Option<&ModelProviderDefinition>,
        kind: &ModelProviderKind,
        key: Option<&str>,
    ) -> Result<Option<DiscoveredModel>, &'static str> {
        if !valid_text(&self.id, key, 160) {
            return Err(INVALID_RESPONSE);
        }
        if self.excluded() {
            return Ok(None);
        }

        let known = provider.and_then(|p| {
            p.models.iter().find(|model| {
                model.model == self.id
                    && model.api_override.unwrap_or(p.api) == p.api
                    && model.api_base_override.as_ref().unwrap_or(&p.api_base) == &p.api_base
            })
        });
        let (thinking_mode, thinking_modes) = self.thinking(known, api, kind);
        let display_name = self
            .display_name
            .or(self.name)
            .or_else(|| known.map(|m| m.display_name.clone()))
            .unwrap_or_else(|| self.id.clone());
        if !valid_text(&display_name, key, 160) {
            return Err(INVALID_RESPONSE);
        }
        // max_input_tokens is not a combined context window.
        let context_tokens = limit(
            self.context_window.or(self.context_length),
            known.map(|m| m.context_tokens),
        );
        let reported_output = match api {
            ModelApi::AnthropicMessages => self.max_tokens.or(self.max_output_tokens),
            ModelApi::OpenAiCompletions | ModelApi::OpenAiResponses => self.max_output_tokens,
        };
        let max_output_tokens = limit(reported_output, known.map(|m| m.max_output_tokens));
        // Both hosts must be able to store the candidate's effective limits.
        if context_tokens.is_some_and(|c| c > i32::MAX as u32)
            || max_output_tokens.is_some_and(|o| o > i32::MAX as u32)
            || matches!((context_tokens, max_output_tokens), (Some(c), Some(o)) if o >= c)
        {
            return Err(INVALID_RESPONSE);
        }
        let vision = self
            .input_modalities
            .as_ref()
            .map(|values| values.iter().any(|v| v == "image"))
            .or_else(|| self.capabilities["image_input"]["supported"].as_bool())
            .or_else(|| self.capabilities["vision"].as_bool());
        let supports_vision = known.map_or(vision.unwrap_or(false), |m| {
            m.supports_vision && vision.unwrap_or(true)
        });
        Ok(Some(DiscoveredModel {
            model: self.id,
            display_name,
            context_tokens,
            max_output_tokens,
            thinking_mode,
            thinking_modes,
            supports_vision,
        }))
    }

    fn excluded(&self) -> bool {
        self.lifecycle.as_deref() == Some("retired")
            || self.capabilities["completion_chat"] == false
            || [
                self.input_modalities.as_ref(),
                self.output_modalities.as_ref(),
            ]
            .into_iter()
            .flatten()
            .any(|values| !values.iter().any(|value| value == "text"))
            || [self.object.as_deref(), self.r#type.as_deref()]
                .into_iter()
                .any(|kind| {
                    matches!(
                        kind,
                        Some(
                            "embedding"
                                | "embeddings"
                                | "rerank"
                                | "reranker"
                                | "systemone"
                                | "image"
                                | "audio"
                                | "moderation"
                        )
                    )
                })
            || model_catalog()
                .decision_models
                .iter()
                .any(|d| d.model == self.id)
            || [
                "text-embedding-",
                "text-moderation-",
                "omni-moderation-",
                "whisper-",
                "tts-",
                "gpt-image-",
                "dall-e-",
            ]
            .iter()
            .any(|prefix| self.id.starts_with(prefix))
    }

    fn thinking(
        &self,
        known: Option<&ModelDefinition>,
        api: ModelApi,
        kind: &ModelProviderKind,
    ) -> (Option<String>, Vec<String>) {
        const LEVELS: [&str; 5] = ["low", "medium", "high", "xhigh", "max"];
        let mut levels = Vec::new();
        let default = if let Some(effort) = &self.effort {
            for level in &effort.supported_levels {
                let supported = LEVELS.contains(&level.as_str())
                    || (level == "none" && api != ModelApi::AnthropicMessages);
                if supported && !levels.contains(level) {
                    levels.push(level.clone());
                }
            }
            effort.default_level.clone()
        } else if let Some(effort) = self.capabilities.get("effort") {
            if effort["supported"] == true {
                for level in LEVELS {
                    if effort[level]["supported"] == true {
                        levels.push(level.to_owned());
                    }
                }
            }
            None
        } else {
            return known.map_or_else(Default::default, |m| {
                (m.thinking_mode.clone(), m.thinking_modes.clone())
            });
        };
        if let Some(model) = known {
            levels.retain(|level| model.thinking_modes.contains(level));
        }
        if api == ModelApi::OpenAiCompletions {
            levels.retain(|level| accepts_chat_thinking(kind, &self.id, level));
        }
        let default = default.or_else(|| known.and_then(|m| m.thinking_mode.clone()));
        (default.filter(|level| levels.contains(level)), levels)
    }
}

fn limit(reported: Option<u32>, reviewed: Option<u32>) -> Option<u32> {
    reported
        .filter(|v| *v > 0)
        .into_iter()
        .chain(reviewed)
        .min()
}
