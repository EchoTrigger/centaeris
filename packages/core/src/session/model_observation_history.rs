//! Read-only conversion of archived model request observations.

use super::{SessionLogRecord, SessionStateSnapshot};
use crate::runtime::ModelObservationV1;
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
    }
    Ok(())
}

pub(super) fn decode_request(event: &SessionLogRecord) -> Result<Vec<ModelObservationV1>, String> {
    let observations = event.payload["observations"].as_array().ok_or_else(|| {
        format!(
            "session.event.v1 {} payload.observations must be an array",
            event.event_id
        )
    })?;
    let mut converted = Vec::with_capacity(observations.len());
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
        } else {
            converted.push(decode(value, event)?);
        }
    }
    Ok(converted)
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
