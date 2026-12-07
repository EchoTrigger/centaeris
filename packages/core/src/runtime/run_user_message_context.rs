use crate::model::prepared_prompt::{ModelMessageRoleV1, ModelMessageV1};
use crate::model::prompt::compaction::user_replay_source;
use crate::session::stable_session_event_id;
use crate::session::state::{ChatMessage, MessageRole};

use super::prompt_projection::driver_user_message_id;
use super::{MESSAGE_SEMANTIC_KIND_META_KEY, MESSAGE_SEMANTIC_USER_REQUEST};

const MESSAGE_ID_KIND: &str = "run-user-message-context";
const MESSAGE_ID_PREFIX: &str = "evt_v1_run-user-message-context:sha256:";

/// Trusted host context projected beside the initial user message of one Run.
#[derive(Debug, Clone)]
pub struct RunUserMessageContext {
    session_id: String,
    agent_run_id: String,
    initial_turn_id: String,
    content: String,
}

impl RunUserMessageContext {
    /// Bind context to the host-admitted Session, Run and initial user turn.
    pub fn new(
        session_id: String,
        agent_run_id: String,
        initial_turn_id: String,
        content: String,
    ) -> Self {
        Self {
            session_id,
            agent_run_id,
            initial_turn_id,
            content,
        }
    }

    /// Identify a Core-owned, request-only context message by its reserved identity.
    pub fn is_context_message_id(message_id: &str) -> bool {
        message_id
            .strip_prefix(MESSAGE_ID_PREFIX)
            .is_some_and(|digest| {
                digest.len() == 64
                    && digest
                        .bytes()
                        .all(|byte| matches!(byte, b'0'..=b'9' | b'a'..=b'f'))
            })
    }

    pub(super) fn belongs_to(&self, session_id: &str, agent_run_id: Option<&str>) -> bool {
        self.session_id == session_id && agent_run_id == Some(self.agent_run_id.as_str())
    }

    pub(super) fn project(&self, messages: &[ChatMessage]) -> Option<(String, ModelMessageV1)> {
        let driver_id = driver_user_message_id(&self.session_id, &self.initial_turn_id);
        let admitted_id = format!("message:{}:user", self.initial_turn_id);
        let originals = messages.iter().filter(|message| {
            message.role == MessageRole::User
                && message
                    .metadata
                    .get(MESSAGE_SEMANTIC_KIND_META_KEY)
                    .map(String::as_str)
                    == Some(MESSAGE_SEMANTIC_USER_REQUEST)
        });
        let anchor = originals
            .clone()
            .find(|message| message.message_id == driver_id)
            .or_else(|| {
                originals
                    .clone()
                    .find(|message| message.message_id == admitted_id)
            })
            .or_else(|| {
                originals
                    .filter_map(|message| user_replay_source(message).map(|id| (id, message)))
                    .find_map(|(id, message)| {
                        (id == driver_id || id == admitted_id).then_some(message)
                    })
            })?;
        Some((
            anchor.message_id.clone(),
            ModelMessageV1 {
                message_id: stable_session_event_id(
                    MESSAGE_ID_KIND,
                    &[&self.session_id, &self.agent_run_id, &driver_id],
                ),
                role: ModelMessageRoleV1::User,
                content: self.content.clone(),
                tool_calls: Vec::new(),
                tool_call_id: None,
                reasoning_content: None,
            },
        ))
    }
}
