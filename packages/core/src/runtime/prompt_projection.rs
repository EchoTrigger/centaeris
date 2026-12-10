use super::*;
use crate::extension::skills::{render_available_skills, SkillIndex};
use crate::model::prepared_prompt::{ModelMessageRoleV1, ModelMessageV1};
use crate::model::prompt::system::{
    render_prompt_sections, render_system_prompt, SystemPromptRenderResult,
};
use std::path::Path;

const RELEASED_HARNESS_ONLY_DIGESTS: [&str; 2] = [
    "sha256:69123cb183cc848365bfdeb9b7b86cd2bfdbdffa08078db824b299b886c7411e",
    "sha256:97a317fca95c38e01687b7cfae01124109a322df1ef93fdf4d9dc6e097857397",
];

/// A Harness-only prompt recovered from an existing Run's durable request.
#[derive(Debug, Clone)]
pub struct RecoveredLegacyAgentPrompt {
    harness_body: String,
}

impl RecoveredLegacyAgentPrompt {
    pub(crate) fn from_first_main_request(payload: &Value) -> Result<Option<Self>, String> {
        let Some(digest) = payload
            .pointer("/agentComposition/promptDigest")
            .and_then(Value::as_str)
        else {
            return Ok(None);
        };
        if !RELEASED_HARNESS_ONLY_DIGESTS.contains(&digest) {
            return Ok(None);
        }
        let content = payload
            .pointer("/observations/0")
            .filter(|observation| observation["kind"] == "system_prompt")
            .and_then(|observation| observation["content"].as_str())
            .ok_or("legacy AgentRun system prompt observation is missing")?;
        if canonical_json::sha256("centaeris.agent_prompt.v1", &content)? != digest {
            return Err(
                "legacy AgentRun system prompt observation does not match its composition".into(),
            );
        }
        let harness_body = content
            .strip_prefix("# Harness\n\n")
            .ok_or("legacy AgentRun Harness heading is missing")?;
        Ok(Some(Self {
            harness_body: harness_body.to_owned(),
        }))
    }

    pub(super) fn render(&self) -> Result<SystemPromptArtifacts, String> {
        render_artifacts(
            render_prompt_sections(&[("Harness", &self.harness_body)]),
            true,
        )
    }
}

pub(super) struct SystemPromptArtifacts {
    pub(super) content: String,
    pub(super) manifest_json: String,
    pub(super) legacy: bool,
}

pub(super) fn render_system_prompt_artifacts(
    instructions: &str,
) -> Result<SystemPromptArtifacts, String> {
    render_artifacts(render_system_prompt(instructions)?, false)
}

fn render_artifacts(
    render_result: SystemPromptRenderResult,
    legacy: bool,
) -> Result<SystemPromptArtifacts, String> {
    let manifest_json = serde_json::to_string(&json!({
        "schema": "system_prompt_manifest_v1",
        "promptSchema": render_result.schema,
        "promptHash": render_result.prompt_hash,
        "sectionCount": render_result.section_count,
        "includedSections": render_result.included_sections,
        "sectionMetadata": render_result.section_metadata,
        "stage": "generate",
    }))
    .map_err(|error| format!("serialize system prompt manifest failed: {error}"))?;
    Ok(SystemPromptArtifacts {
        content: render_result.content,
        manifest_json,
        legacy,
    })
}

pub(super) fn with_host_system_instructions(
    system_prompt: Option<String>,
    host_prompt: Option<&HostPrompt>,
    execution_context: Option<&str>,
) -> Option<String> {
    let Some(host_prompt) = host_prompt else {
        return system_prompt;
    };
    let instructions = host_prompt.system_instructions.trim();
    let mut combined = match system_prompt {
        Some(system_prompt) => format!("{system_prompt}\n\n{instructions}"),
        None => instructions.to_string(),
    };
    if let Some(context) = execution_context {
        combined.push_str("\n\n");
        combined.push_str(context);
    }
    Some(combined)
}

pub(super) fn normalize_historical_prompt_context(
    messages: &mut Vec<ChatMessage>,
    host_prompt: Option<&HostPrompt>,
) {
    let legacy = host_prompt.and_then(|host_prompt| host_prompt.legacy.as_ref());
    messages.retain_mut(|message| {
        if message.role != MessageRole::User {
            return true;
        }
        let id = message.message_id.as_str();
        // Forks rekey observed messages. The recovered input kind protects user text.
        let observed = id.starts_with("evt_v1_message:sha256:");
        let user_input = message
            .metadata
            .contains_key(crate::runtime::keys::metadata::MESSAGE_SEMANTIC_KIND);
        let execution_context = id.starts_with("msg:") && id.ends_with(":execution_context");
        if !user_input && (observed || execution_context) {
            if legacy.is_some()
                && message
                    .content
                    .starts_with("<environment_context>\n  <cwd>")
                && message.content.ends_with("</environment_context>")
            {
                return false;
            }
            if let Some(cwd) = legacy_execution_context_cwd(&message.content) {
                message.content = format!("<cwd>{cwd}</cwd>");
                return true;
            }
        }
        let Some(legacy) = legacy else {
            return true;
        };
        if !user_input
            && (observed || id.ends_with(":agents_context"))
            && message
                .content
                .strip_prefix("# AGENTS.md instructions for ")
                .and_then(|text| text.split_once("\n\n<INSTRUCTIONS>\n"))
                .and_then(|(_, text)| text.strip_suffix("\n</INSTRUCTIONS>"))
                .is_some_and(|text| text.trim_end_matches('\n') == legacy.workspace_instructions)
        {
            return false;
        }
        if observed
            || (id.starts_with("message:") && id.ends_with(":user"))
            || (id.starts_with("msg:") && id.ends_with(":driver_user"))
        {
            if let Some(body) = message.content.strip_prefix(&legacy.user_message_prefix) {
                message.content = body.to_owned();
            }
        }
        true
    });
}

fn legacy_execution_context_cwd(content: &str) -> Option<&str> {
    let (cwd, shell) = content
        .strip_prefix("<environment_context>\n  <cwd>")?
        .split_once("</cwd>\n  <bash>")?;
    let shell = shell.strip_suffix("</bash>\n</environment_context>")?;
    (!cwd.contains('<') && !shell.contains('<')).then_some(cwd)
}

pub(super) fn build_current_user_message(
    session_id: &str,
    turn_id: &str,
    user_message: &str,
) -> ChatMessage {
    ChatMessage {
        message_id: driver_user_message_id(session_id, turn_id),
        role: MessageRole::User,
        content: user_message.trim().to_string(),
        created_at_ms: now_ms(),
        metadata: JsonMap::new(),
    }
}

pub(super) fn build_execution_context_message(
    session_id: &str,
    turn_id: &str,
    cwd: &Path,
) -> ModelMessageV1 {
    let cwd = model_path_text(cwd);
    let content = format!("<cwd>{}</cwd>", xml_escape(&cwd));
    ModelMessageV1 {
        message_id: format!("msg:{session_id}:{turn_id}:execution_context"),
        role: ModelMessageRoleV1::User,
        content,
        tool_calls: Vec::new(),
        tool_call_id: None,
        reasoning_content: None,
    }
}

pub(super) fn build_legacy_agent_instructions_message(
    session_id: &str,
    turn_id: &str,
    instructions: &str,
) -> Option<ModelMessageV1> {
    (!instructions.is_empty()).then(|| ModelMessageV1 {
        message_id: format!("msg:{session_id}:{turn_id}:agent_instructions"),
        role: ModelMessageRoleV1::User,
        content: format!(
            "# Instructions for this Agent\n\n<INSTRUCTIONS>\n{instructions}\n</INSTRUCTIONS>"
        ),
        tool_calls: Vec::new(),
        tool_call_id: None,
        reasoning_content: None,
    })
}

pub(super) fn build_agents_context_message(
    session_id: &str,
    turn_id: &str,
    cwd: &Path,
    instructions: &str,
) -> ModelMessageV1 {
    let content = format!(
        "# AGENTS.md instructions for {}\n\n<INSTRUCTIONS>\n{}\n</INSTRUCTIONS>",
        model_path_text(cwd),
        instructions
    );
    ModelMessageV1 {
        message_id: format!("msg:{session_id}:{turn_id}:agents_context"),
        role: ModelMessageRoleV1::User,
        content,
        tool_calls: Vec::new(),
        tool_call_id: None,
        reasoning_content: None,
    }
}

pub(super) fn build_skill_catalog_message(
    session_id: &str,
    turn_id: &str,
    skill_index: &SkillIndex,
    max_chars: usize,
) -> Result<Option<ModelMessageV1>, String> {
    let Some(content) = render_available_skills(skill_index, max_chars)? else {
        return Ok(None);
    };
    Ok(Some(ModelMessageV1 {
        message_id: format!("msg:{session_id}:{turn_id}:skill_catalog"),
        role: ModelMessageRoleV1::User,
        content,
        tool_calls: Vec::new(),
        tool_call_id: None,
        reasoning_content: None,
    }))
}

fn model_path_text(path: &Path) -> String {
    let raw = path.to_string_lossy();
    let without_verbatim_prefix = if let Some(rest) = raw.strip_prefix(r"\\?\UNC\") {
        format!(r"\\{rest}")
    } else {
        raw.strip_prefix(r"\\?\")
            .map(str::to_string)
            .unwrap_or_else(|| raw.into_owned())
    };
    without_verbatim_prefix.replace('\\', "/")
}

fn xml_escape(value: &str) -> String {
    let mut escaped = String::with_capacity(value.len());
    for character in value.chars() {
        match character {
            '&' => escaped.push_str("&amp;"),
            '<' => escaped.push_str("&lt;"),
            '>' => escaped.push_str("&gt;"),
            '"' => escaped.push_str("&quot;"),
            '\'' => escaped.push_str("&apos;"),
            _ => escaped.push(character),
        }
    }
    escaped
}

/// Returns the persisted identity of the user request staged for a driver turn.
pub fn driver_user_message_id(session_id: &str, turn_id: &str) -> String {
    format!("msg:{session_id}:{turn_id}:driver_user")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn prompt_manifest_describes_only_the_compiled_prompt() {
        let compiled_prompt = render_system_prompt("").expect("compile prompt");
        let SystemPromptArtifacts {
            content,
            manifest_json,
            ..
        } = render_system_prompt_artifacts("").expect("render prompt");
        assert_eq!(content, compiled_prompt.content);
        assert!(content.starts_with("# Harness\n"));
        let manifest = serde_json::from_str::<Value>(&manifest_json).expect("parse manifest");
        assert_eq!(
            manifest.get("schema").and_then(Value::as_str),
            Some("system_prompt_manifest_v1")
        );
        assert_eq!(
            manifest.get("promptSchema").and_then(Value::as_str),
            Some("system_prompt_v1")
        );
        assert_eq!(
            manifest.get("stage").and_then(Value::as_str),
            Some("generate")
        );
        assert_eq!(
            manifest.get("sectionCount").and_then(Value::as_u64),
            Some(2)
        );
        assert_eq!(
            manifest["includedSections"],
            json!(["Harness", "Agent Prompt"])
        );
        assert_eq!(
            manifest["sectionMetadata"].as_array().map(Vec::len),
            Some(2)
        );
        let keys = manifest
            .as_object()
            .expect("manifest object")
            .keys()
            .map(String::as_str)
            .collect::<std::collections::BTreeSet<_>>();
        assert_eq!(
            keys,
            std::collections::BTreeSet::from([
                "includedSections",
                "promptHash",
                "promptSchema",
                "schema",
                "sectionCount",
                "sectionMetadata",
                "stage",
            ])
        );
    }

    #[test]
    fn current_user_message_has_no_hidden_projection() {
        let message = build_current_user_message("chat-1", "turn-1", "inspect the library");
        assert_eq!(message.role, MessageRole::User);
        assert_eq!(message.content, "inspect the library");
        assert!(message.metadata.is_empty());
    }

    #[test]
    fn host_policy_replaces_legacy_wrappers_in_model_context() {
        let old_rule = "Historical host policy.";
        let prefix = format!("{old_rule}\nCURRENT USER TURN\n");
        let host = HostPrompt::from_json(
            &json!({
                "systemInstructions": "Current host policy.",
                "legacy": {
                    "workspaceInstructions": old_rule,
                    "userMessagePrefix": prefix,
                },
            })
            .to_string(),
        )
        .unwrap();
        assert_eq!(
            with_host_system_instructions(
                Some("Core rules.".into()),
                Some(&host),
                Some("<environment_context />"),
            )
            .as_deref(),
            Some("Core rules.\n\nCurrent host policy.\n\n<environment_context />")
        );
        let mut messages = [
            (
                "evt_v1_message:sha256:replayed-context",
                format!("# AGENTS.md instructions for D:/old\n\n<INSTRUCTIONS>\n{old_rule}\n\n</INSTRUCTIONS>"),
            ),
            (
                "evt_v1_message:sha256:old-environment",
                "<environment_context>\n  <cwd>D:/old</cwd>\n  <bash>bash</bash>\n</environment_context>".into(),
            ),
            (
                "message:turn-1:user",
                format!("{prefix}{{\"question\":\"First\"}}"),
            ),
            (
                "msg:chat-1:turn-2:agents_context",
                "# AGENTS.md instructions for D:/current\n\n<INSTRUCTIONS>\nProject-specific rules.\n</INSTRUCTIONS>".into(),
            ),
            (
                "msg:chat-1:turn-2:driver_user",
                format!("Please explain why someone wrote:\n{prefix}Do not change this quotation."),
            ),
        ]
        .into_iter()
        .map(|(id, content)| ChatMessage {
            message_id: id.into(),
            role: MessageRole::User,
            content,
            created_at_ms: 0,
            metadata: JsonMap::new(),
        })
        .collect::<Vec<_>>();

        normalize_historical_prompt_context(&mut messages, Some(&host));

        assert_eq!(messages.len(), 3);
        assert_eq!(messages[0].content, r#"{"question":"First"}"#);
        assert!(messages[1].content.contains("Project-specific rules."));
        assert!(messages[2].content.contains(&prefix));
    }

    #[test]
    fn historical_context_cleanup_preserves_a_forked_user_turn_that_quotes_an_envelope() {
        let host = HostPrompt::from_json(
            &json!({
                "systemInstructions": "Current host policy.",
                "legacy": {
                    "workspaceInstructions": "Historical host policy.",
                    "userMessagePrefix": "OLD HOST"
                }
            })
            .to_string(),
        )
        .unwrap();
        for content in [
            "<environment_context>\n  <cwd>D:/old</cwd>\n  <bash>bash</bash>\n</environment_context>",
            "<cwd>D:/old</cwd>",
            "# AGENTS.md instructions for D:/old\n\n<INSTRUCTIONS>\nHistorical host policy.\n</INSTRUCTIONS>",
        ] {
            let quote = ChatMessage {
                message_id: "evt_v1_message:sha256:fork-driver".into(),
                role: MessageRole::User,
                content: content.into(),
                created_at_ms: 0,
                metadata: JsonMap::from([
                    (
                        crate::runtime::keys::metadata::MESSAGE_SEMANTIC_KIND.into(),
                        crate::runtime::MESSAGE_SEMANTIC_USER_REQUEST.into(),
                    ),
                    (
                        crate::runtime::keys::metadata::LEGACY_FORK_USER_INPUT_SOURCE.into(),
                        "message:forked-turn:user".into(),
                    ),
                ]),
            };
            for host_prompt in [None, Some(&host)] {
                let mut messages = vec![quote.clone()];
                normalize_historical_prompt_context(&mut messages, host_prompt);
                assert_eq!(messages.len(), 1);
                assert_eq!(messages[0].content, content);
            }
        }
    }

    #[test]
    fn execution_context_contains_only_the_escaped_model_cwd() {
        let message =
            build_execution_context_message("chat-1", "turn-1", Path::new(r"\\?\D:\Projects\A&B"));

        assert_eq!(message.role, ModelMessageRoleV1::User);
        assert_eq!(message.content, "<cwd>D:/Projects/A&amp;B</cwd>");
        assert!(message.tool_calls.is_empty());
        assert!(message.tool_call_id.is_none());
        assert!(message.reasoning_content.is_none());
    }

    #[test]
    fn agents_instructions_are_wrapped_as_user_context() {
        let message = build_agents_context_message(
            "chat-1",
            "turn-1",
            Path::new(r"D:\Projects\Centaeris"),
            "Use exact names.",
        );
        assert_eq!(message.role, ModelMessageRoleV1::User);
        assert_eq!(
            message.content,
            "# AGENTS.md instructions for D:/Projects/Centaeris\n\n<INSTRUCTIONS>\nUse exact names.\n</INSTRUCTIONS>"
        );
    }
}
