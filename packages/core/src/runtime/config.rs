use super::*;

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub struct HostPrompt {
    pub(super) system_instructions: String,
    pub(super) legacy: Option<LegacyHostPrompt>,
}

#[derive(Debug, Clone, Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(super) struct LegacyHostPrompt {
    pub(super) workspace_instructions: String,
    pub(super) user_message_prefix: String,
}

impl HostPrompt {
    /// Decode instructions supplied by the trusted runtime host at startup.
    pub fn from_json(raw: &str) -> Result<Self, String> {
        let prompt: Self = serde_json::from_str(raw)
            .map_err(|_| "invalid host prompt configuration".to_string())?;
        let valid_text = |text: &str| !text.trim().is_empty() && text.chars().count() <= 16_000;
        if !valid_text(&prompt.system_instructions)
            || prompt.legacy.as_ref().is_some_and(|legacy| {
                !valid_text(&legacy.workspace_instructions)
                    || !valid_text(&legacy.user_message_prefix)
            })
        {
            return Err("invalid host prompt text".into());
        }
        Ok(prompt)
    }
}

#[derive(Debug, Clone)]
pub struct AgentRuntimeConfig {
    /// Trusted Agent Prompt override. An empty string selects the built-in prompt.
    pub agent_instructions: String,
    pub host_prompt: Option<HostPrompt>,
    pub run_user_message_context: Option<RunUserMessageContext>,
    pub max_message_chars: usize,
    pub max_recovery_attempts: u32,
    pub tool_parallelism: usize,
    pub provider_prompt_cache_retention: Option<String>,
    pub enable_prompt_compaction: bool,
    pub model_context_tokens: u32,
    pub model_max_output_tokens: u32,
    pub prompt_token_estimate_scale_basis_points: u32,
    pub prompt_compaction_trigger_headroom_tokens: u32,
    pub prompt_compaction_user_replay_tokens: u32,
    pub prompt_compaction_summary_max_tokens: u32,
    pub enable_system_prompt_template: bool,
    pub enable_tool_use_summary: bool,
    pub auto_continue_after_resume_wait: bool,
    pub question_input: question::QuestionInputCapability,
    pub allowed_tools: Option<Vec<String>>,
    /// A user-input run may require a committed successful call before Final.
    /// Hosts configure the tool; Core owns enforcement and durable recovery.
    pub required_completion_tool: Option<String>,
    pub plugin_activation_digest: Option<String>,
    pub resolved_model_binding: Option<crate::extension::composition::ResolvedModelBindingV1>,
}

impl Default for AgentRuntimeConfig {
    fn default() -> Self {
        Self {
            agent_instructions: String::new(),
            host_prompt: None,
            run_user_message_context: None,
            max_message_chars: 72_000,
            max_recovery_attempts: 2,
            tool_parallelism: DEFAULT_TOOL_PARALLELISM,
            provider_prompt_cache_retention: Some(
                DEFAULT_PROVIDER_PROMPT_CACHE_RETENTION.to_string(),
            ),
            enable_prompt_compaction: true,
            model_context_tokens: DEFAULT_MODEL_CONTEXT_TOKENS,
            model_max_output_tokens: DEFAULT_MODEL_OUTPUT_TOKENS,
            prompt_token_estimate_scale_basis_points: 10_000,
            prompt_compaction_trigger_headroom_tokens: PROMPT_COMPACTION_TRIGGER_HEADROOM_TOKENS,
            prompt_compaction_user_replay_tokens: PROMPT_COMPACTION_USER_REPLAY_TOKENS,
            prompt_compaction_summary_max_tokens: PROMPT_COMPACTION_MAX_OUTPUT_TOKENS,
            enable_system_prompt_template: true,
            enable_tool_use_summary: true,
            auto_continue_after_resume_wait: false,
            question_input: question::QuestionInputCapability::Disabled,
            allowed_tools: None,
            required_completion_tool: None,
            plugin_activation_digest: None,
            resolved_model_binding: None,
        }
    }
}
