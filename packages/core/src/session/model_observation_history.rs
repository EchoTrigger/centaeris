//! Read-only conversion of archived model request observations.

use super::turn_input::recovery::{bind_restored_user_context, PreparedUserContext};
use super::{SessionLogRecord, SessionStateSnapshot};
use crate::model::prepared_prompt::ModelMessageRoleV1;
use crate::runtime::context_window::is_reliable_tool_chain_user_anchor;
use crate::runtime::ModelObservationV1;
use crate::tool::ModelToolChoice;
use serde::Deserialize;
use serde_json::Value;
use std::collections::HashSet;

const RETIRED_KIND: &str = "required_completion_delivery";
const RETIRED_METADATA_KEY: &str = "required_completion_delivery_v1_json";

pub(crate) fn retire_snapshot_state(snapshot: &mut SessionStateSnapshot) -> Result<(), String> {
    if let Some(raw) = snapshot.metadata.remove(RETIRED_METADATA_KEY) {
        let state: RetiredDeliveryState = serde_json::from_str(&raw)
            .map_err(|error| format!("decode archived delivery snapshot state failed: {error}"))?;
        state.validate()?;
        if state.has_pending_repair() {
            if let (Some(turn_id), Some(anchor)) = (
                state.turn_ids.last(),
                snapshot
                    .context_window
                    .iter()
                    .rfind(|message| is_reliable_tool_chain_user_anchor(message)),
            ) {
                let context = PreparedUserContext {
                    message_id: anchor.message_id.clone(),
                    authorization_digest: state.authorization_digest,
                };
                bind_restored_user_context(snapshot, &state.agent_run_id, turn_id, context)?;
            }
        }
    }
    Ok(())
}

pub(super) struct DecodedRequest {
    pub(super) observations: Vec<ModelObservationV1>,
    request_only_message_ids: HashSet<String>,
    pub(super) restored_user_context: Option<PreparedUserContext>,
}

impl DecodedRequest {
    pub(super) fn into_history_observations(mut self) -> Vec<ModelObservationV1> {
        self.observations.retain(|observation| {
            let message_id = match observation {
                ModelObservationV1::ContextMessage { message } => &message.message_id,
                ModelObservationV1::InputImage { image } => &image.message_id,
                _ => return true,
            };
            !self.request_only_message_ids.contains(message_id)
        });
        self.observations
    }
}

pub(super) fn decode_request(event: &SessionLogRecord) -> Result<DecodedRequest, String> {
    let request_only_message_ids = decode_request_only_message_ids(event)?;
    let observations = event.payload["observations"].as_array().ok_or_else(|| {
        format!(
            "session.event.v1 {} payload.observations must be an array",
            event.event_id
        )
    })?;
    let mut converted = Vec::with_capacity(observations.len());
    let mut restored_user_context = None;
    for (index, value) in observations.iter().enumerate() {
        if kind(value) == Some(RETIRED_KIND) {
            let valid_position = match &observations[index + 1..] {
                [] => true,
                [last] => kind(last) == Some("input_uptake"),
                _ => false,
            } && !matches!(
                converted.last(),
                Some(ModelObservationV1::InputUptake { .. })
            );
            if event.payload["purpose"] != "main" || !valid_position {
                return Err(format!(
                    "session.event.v1 {} model observations are not canonical",
                    event.event_id
                ));
            }
            let observation: RetiredObservation = decode(value, event)?;
            let state = observation.state;
            state.validate()?;
            if event.agent_run_id.as_deref() != Some(state.agent_run_id.as_str())
                || !state
                    .turn_ids
                    .iter()
                    .any(|id| event.turn_id.as_ref() == Some(id))
            {
                return Err("completion_tool_delivery_observation_owner_mismatch".into());
            }
            if state.has_pending_repair()
                && event.payload["toolChoice"]
                    == serde_json::json!(ModelToolChoice::Specific {
                        name: state.tool_name
                    })
            {
                restored_user_context =
                    converted
                        .iter()
                        .rev()
                        .find_map(|observation| match observation {
                            ModelObservationV1::ContextMessage { message }
                                if message.role == ModelMessageRoleV1::User
                                    && !request_only_message_ids.contains(&message.message_id) =>
                            {
                                Some(PreparedUserContext {
                                    message_id: message.message_id.clone(),
                                    authorization_digest: state.authorization_digest.clone(),
                                })
                            }
                            _ => None,
                        });
            }
        } else {
            converted.push(decode(value, event)?);
        }
    }
    if !request_only_message_ids.is_empty() {
        let mut unobserved = request_only_message_ids.iter().collect::<HashSet<_>>();
        for message in converted
            .iter()
            .filter_map(|observation| match observation {
                ModelObservationV1::ContextMessage { message } => Some(message),
                _ => None,
            })
        {
            if request_only_message_ids.contains(&message.message_id)
                && !unobserved.remove(&message.message_id)
            {
                return Err(request_only_message_ids_error(event));
            }
        }
        if !unobserved.is_empty() {
            return Err(request_only_message_ids_error(event));
        }
    }
    Ok(DecodedRequest {
        observations: converted,
        request_only_message_ids,
        restored_user_context,
    })
}

fn decode_request_only_message_ids(event: &SessionLogRecord) -> Result<HashSet<String>, String> {
    let mut seen = HashSet::new();
    let Some(ids) = event.payload.get("requestOnlyMessageIds") else {
        return Ok(seen);
    };
    let ids = ids
        .as_array()
        .ok_or_else(|| request_only_message_ids_error(event))?;
    if !ids.is_empty() && event.payload["purpose"] != "main" {
        return Err(request_only_message_ids_error(event));
    }
    for id in ids {
        let id = id
            .as_str()
            .filter(|id| !id.trim().is_empty())
            .ok_or_else(|| request_only_message_ids_error(event))?;
        if !seen.insert(id.to_owned()) {
            return Err(request_only_message_ids_error(event));
        }
    }
    Ok(seen)
}

fn request_only_message_ids_error(event: &SessionLogRecord) -> String {
    format!(
        "session.event.v1 {} payload.requestOnlyMessageIds is invalid",
        event.event_id
    )
}

fn kind(value: &Value) -> Option<&str> {
    value.get("kind").and_then(Value::as_str)
}

fn decode<T: serde::de::DeserializeOwned>(
    value: &Value,
    event: &SessionLogRecord,
) -> Result<T, String> {
    T::deserialize(value).map_err(|error| {
        format!(
            "session.event.v1 {} payload.observations is invalid: {error}",
            event.event_id
        )
    })
}

#[derive(Deserialize)]
#[serde(deny_unknown_fields)]
struct RetiredObservation {
    #[serde(rename = "kind")]
    _kind: String,
    state: RetiredDeliveryState,
}

#[derive(Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct RetiredDeliveryState {
    schema: String,
    agent_run_id: String,
    authorization_digest: String,
    tool_name: String,
    input_key: String,
    turn_ids: Vec<String>,
    #[serde(deserialize_with = "Option::deserialize")]
    delivered_call_id: Option<String>,
    repair_attempted: bool,
    #[serde(deserialize_with = "Option::deserialize")]
    draft: Option<String>,
}

impl RetiredDeliveryState {
    fn has_pending_repair(&self) -> bool {
        self.repair_attempted && self.delivered_call_id.is_none()
    }

    fn validate(&self) -> Result<(), String> {
        if self.schema != "runtime.completion_delivery.v1"
            || self.agent_run_id.trim().is_empty()
            || !valid_sha256_digest(&self.authorization_digest)
            || !valid_sha256_digest(&self.input_key)
            || self.tool_name.is_empty()
            || self
                .tool_name
                .bytes()
                .any(|b| !(b.is_ascii_lowercase() || b.is_ascii_digit() || b == b'_'))
            || self.turn_ids.is_empty()
            || self.turn_ids.iter().any(|id| id.trim().is_empty())
            || self.turn_ids.iter().collect::<HashSet<_>>().len() != self.turn_ids.len()
            || self
                .delivered_call_id
                .as_ref()
                .is_some_and(|id| id.trim().is_empty())
            || self.draft.is_some() && !self.repair_attempted
        {
            return Err("completion_tool_delivery_state_invalid".into());
        }
        Ok(())
    }
}

fn valid_sha256_digest(value: &str) -> bool {
    value.strip_prefix("sha256:").is_some_and(|digest| {
        digest.len() == 64
            && digest
                .bytes()
                .all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b))
    })
}
