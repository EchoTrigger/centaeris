use serde::{Deserialize, Serialize};
#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct ToolCallEnvelope {
    pub id: String,
    pub name: String,
    pub args_json: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct GenerateResult {
    pub content: String,
    pub tool_calls: Vec<ToolCallEnvelope>,
    pub reasoning_content: Option<String>,
    /// Provider-specific continuation state, separate from display reasoning. It may
    /// contain the exact signed blocks needed for a multi-step tool call.
    pub continuation_reasoning_content: Option<String>,
    pub usage: crate::runtime::contracts::ProviderTokenUsageV1,
}

pub mod prepared_prompt;
pub mod prompt;
pub mod provider_polling;
mod provider_registry;
mod settings;
mod store;
mod timings;

pub use provider_registry::*;
pub use settings::*;
pub use store::EmptyModelSessionConfigStore;
pub use timings::{HttpAttemptTimings, HttpTimings, ModelRequestTimings, RetryAfter};
