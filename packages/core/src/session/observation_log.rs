//! Storage-only encoding for ordered model observations. Hosts decode records
//! before applying Core's Session contract or returning a public event.

use crate::runtime::canonical_json;
use serde::{Deserialize, Serialize};
use serde_json::Value;

const RECORD_DOMAIN: &str = "centaeris.model_observation_record.v1";
const DISPATCH_DOMAIN: &str = "workspace.model_dispatch_messages.v1";

#[derive(Clone, Default)]
pub struct ObservationLog {
    epoch: Option<Epoch>,
}

#[derive(Clone)]
struct Epoch {
    base_sequence: u64,
    last_sequence: u64,
    observations: Vec<Value>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct StoredObservations {
    base_sequence: u64,
    previous_sequence: Option<u64>,
    observation_count: usize,
    // This is canonical JSON carried as a string. The dispatch reader can
    // verify the exact bytes after PostgreSQL has normalized the outer JSONB.
    changes: String,
    observation_digest: String,
    dispatch_message_digest: String,
}

impl StoredObservations {
    fn digest(&self, wire: &Value, sequence: u64) -> Result<String, String> {
        canonical_json::sha256(
            RECORD_DOMAIN,
            &(
                wire["sessionId"].as_str(),
                wire["agentRunId"].as_str(),
                wire["eventId"].as_str(),
                wire["payload"]["purpose"].as_str(),
                sequence,
                self.base_sequence,
                self.previous_sequence,
                self.observation_count,
                &self.changes,
                &self.dispatch_message_digest,
            ),
        )
    }
}

impl ObservationLog {
    /// Returns the sequence of the full base for a stored model request.
    /// An expanded historical record or a different event has no encoded base.
    pub fn base_sequence(wire: &Value) -> Result<Option<u64>, String> {
        let Some((observations, _)) = request(wire)? else {
            return Ok(None);
        };
        if observations.is_array() {
            return Ok(None);
        }
        let stored = StoredObservations::deserialize(observations)
            .map_err(|error| format!("invalid stored model observations: {error}"))?;
        Ok(Some(stored.base_sequence))
    }

    /// Replaces a complete observation vector with its ordered storage record.
    pub fn encode(&mut self, wire: &mut Value, sequence: u64) -> Result<(), String> {
        if wire["type"] == "compaction" {
            self.epoch = None;
            return Ok(());
        }
        let Some((observations, standalone)) = request(wire)? else {
            return Ok(());
        };
        let current = observations
            .as_array()
            .ok_or("complete model observations are required before storage")?;
        let epoch = self.epoch.as_ref().filter(|_| !standalone);
        if sequence == 0 || epoch.is_some_and(|epoch| sequence <= epoch.last_sequence) {
            return Err("model observation sequence did not advance".into());
        }
        let previous = epoch.map_or(&[][..], |epoch| epoch.observations.as_slice());
        let suffix = previous
            .iter()
            .rev()
            .zip(current.iter().rev())
            .take_while(|(previous, current)| previous == current)
            .count();
        let suffix_start = current.len() - suffix;
        let previous_suffix_start = previous.len() - suffix;
        let changes = current
            .iter()
            .enumerate()
            .filter(|(index, value)| previous.get(*index) != Some(*value))
            .map(|(index, value)| {
                // Tool catalogs and image descriptors can move when messages
                // are appended. Reuse the previous position of that suffix.
                let stored = if index >= suffix_start {
                    Value::from(previous_suffix_start + (index - suffix_start))
                } else {
                    value.clone()
                };
                (index, stored)
            })
            .collect::<Vec<_>>();
        let messages = current
            .iter()
            .filter(|observation| {
                matches!(
                    observation["kind"].as_str(),
                    Some("message" | "compaction_prompt")
                )
            })
            .map(|observation| &observation["message"])
            .collect::<Vec<_>>();
        let changes = canonical_json::to_vec(&changes)?;
        let mut stored = StoredObservations {
            base_sequence: epoch.map_or(sequence, |epoch| epoch.base_sequence),
            previous_sequence: epoch.map(|epoch| epoch.last_sequence),
            observation_count: current.len(),
            changes: String::from_utf8(changes).map_err(|error| error.to_string())?,
            observation_digest: String::new(),
            dispatch_message_digest: canonical_json::sha256(DISPATCH_DOMAIN, &messages)?,
        };
        stored.observation_digest = stored.digest(wire, sequence)?;
        let base_sequence = stored.base_sequence;
        let encoded = serde_json::to_value(stored).map_err(|error| error.to_string())?;
        let observations = std::mem::replace(observations_mut(wire)?, encoded);
        if !standalone {
            let Value::Array(observations) = observations else {
                unreachable!("model observation array validated before encoding")
            };
            self.epoch = Some(Epoch {
                base_sequence,
                last_sequence: sequence,
                observations,
            });
        }
        Ok(())
    }

    /// Reconstructs the ordinary wire record at this sequence.
    pub fn decode(&mut self, wire: &mut Value, sequence: u64) -> Result<(), String> {
        if let Some(observations) = self.consume(wire, sequence, true)? {
            *observations_mut(wire)? = Value::Array(observations);
        }
        Ok(())
    }

    /// Validates and applies an intermediate record without expanding its wire.
    pub fn advance(&mut self, wire: &Value, sequence: u64) -> Result<(), String> {
        self.consume(wire, sequence, false)?;
        Ok(())
    }

    fn consume(
        &mut self,
        wire: &Value,
        sequence: u64,
        expand: bool,
    ) -> Result<Option<Vec<Value>>, String> {
        if wire["type"] == "compaction" {
            self.epoch = None;
            return Ok(None);
        }
        let Some((observations, standalone)) = request(wire)? else {
            return Ok(None);
        };
        if observations.is_array() {
            if !standalone {
                self.epoch = None;
            }
            return Ok(None);
        }
        let stored = StoredObservations::deserialize(observations)
            .map_err(|error| format!("invalid stored model observations: {error}"))?;
        if sequence == 0
            || stored.base_sequence == 0
            || stored.base_sequence > sequence
            || stored.digest(wire, sequence)? != stored.observation_digest
        {
            return Err("stored model observation sequence or digest mismatch".into());
        }
        let changes: Vec<(usize, Value)> = serde_json::from_str(&stored.changes)
            .map_err(|error| format!("invalid ordered model observation changes: {error}"))?;
        if stored.base_sequence == sequence {
            if stored.previous_sequence.is_some() || (!standalone && self.epoch.is_some()) {
                return Err("unexpected model observation base".into());
            }
            let mut observations = Vec::new();
            apply(&mut observations, stored.observation_count, changes)?;
            if standalone {
                return Ok(expand.then_some(observations));
            }
            self.epoch = Some(Epoch {
                base_sequence: sequence,
                last_sequence: sequence,
                observations,
            });
        } else {
            let epoch = self
                .epoch
                .as_mut()
                .filter(|epoch| {
                    !standalone
                        && epoch.base_sequence == stored.base_sequence
                        && epoch.last_sequence < sequence
                        && stored.previous_sequence == Some(epoch.last_sequence)
                })
                .ok_or("stored model observation base is missing or out of order")?;
            apply(&mut epoch.observations, stored.observation_count, changes)?;
            epoch.last_sequence = sequence;
        }
        Ok(expand.then(|| {
            self.epoch
                .as_ref()
                .expect("main observation record always establishes an epoch")
                .observations
                .clone()
        }))
    }
}

fn request(wire: &Value) -> Result<Option<(&Value, bool)>, String> {
    if wire["type"] != "model_request_started" {
        return Ok(None);
    }
    let observations = wire
        .pointer("/payload/observations")
        .ok_or("model request observations are missing")?;
    Ok(Some((
        observations,
        wire["payload"]["purpose"] == "compaction",
    )))
}

fn observations_mut(wire: &mut Value) -> Result<&mut Value, String> {
    wire.pointer_mut("/payload/observations")
        .ok_or_else(|| "model request observations are missing".into())
}

fn apply(
    observations: &mut Vec<Value>,
    count: usize,
    mut changes: Vec<(usize, Value)>,
) -> Result<(), String> {
    let mut length = observations.len().min(count);
    let mut previous = None;
    for (index, value) in &mut changes {
        if let Some(source) = value.as_u64() {
            let source = usize::try_from(source)
                .ok()
                .and_then(|source| observations.get(source))
                .ok_or("stored model observation move is outside the previous view")?;
            *value = source.clone();
        }
        if *index >= count
            || *index > length
            || previous.is_some_and(|previous| previous >= *index)
            || !value.is_object()
        {
            return Err("stored model observation positions are invalid".into());
        }
        length += usize::from(*index == length);
        previous = Some(*index);
    }
    if length != count {
        return Err("stored model observation count does not match changes".into());
    }
    observations.truncate(count);
    for (index, value) in changes {
        if index == observations.len() {
            observations.push(value);
        } else {
            observations[index] = value;
        }
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::json;

    fn main(values: &[&str]) -> Value {
        let observations = values
            .iter()
            .map(|value| json!({"kind":"system_prompt","content":value}))
            .collect::<Vec<_>>();
        json!({"type":"model_request_started","payload":{"purpose":"main","observations":observations}})
    }

    #[test]
    fn dispatch_record_matches_shared_storage_fixture() {
        let fixture: Value = serde_json::from_str(include_str!(
            "../../../../tests/workspace/fixtures/model_observation_record.json"
        ))
        .unwrap();
        let sequence = fixture["sequence"].as_u64().unwrap();
        let mut wire = fixture["wire"].clone();
        let mut encoder = ObservationLog::default();
        encoder.encode(&mut wire, sequence).unwrap();
        assert_eq!(wire["payload"]["observations"], fixture["encoded"]);
    }

    #[test]
    fn ordered_epochs_preserve_old_requests_and_standalone_compaction() {
        let compact = json!({"type":"model_request_started","payload":{
            "purpose":"compaction","observations":[{"kind":"compaction_prompt","message":{"content":"summarize"}}]}});
        let source = [
            (1, main(&["start", "tail"])),
            (4, compact),
            (8, main(&["changed", "tail", "added"])),
            (9, main(&["tail"])),
            (10, json!({"type":"compaction"})),
            (11, main(&["summary"])),
            (12, main(&["summary", "new"])),
        ];
        let mut write = ObservationLog::default();
        let mut read = ObservationLog::default();
        for (seq, original) in source {
            let mut wire = original.clone();
            write.encode(&mut wire, seq).unwrap();
            if seq == 8 {
                assert_eq!(ObservationLog::base_sequence(&wire).unwrap(), Some(1));
                let changes: Value = serde_json::from_str(
                    wire["payload"]["observations"]["changes"].as_str().unwrap(),
                )
                .unwrap();
                assert_eq!(changes.as_array().unwrap().len(), 2);
                assert!(ObservationLog::default().advance(&wire, seq).is_err());
            }
            if seq == 11 {
                assert_eq!(ObservationLog::base_sequence(&wire).unwrap(), Some(11));
                let mut across_restart = ObservationLog::default();
                across_restart.decode(&mut wire.clone(), seq).unwrap();
            }
            read.decode(&mut wire, seq).unwrap();
            assert_eq!(wire, original);
        }
    }

    #[test]
    fn reuses_the_shifted_catalog_without_repeating_its_body() {
        let body = "catalog".repeat(2048);
        let catalog = json!({"kind":"tool_catalog","body":body});
        let mut previous = main(&["system"]);
        previous["payload"]["observations"]
            .as_array_mut()
            .unwrap()
            .push(catalog.clone());
        let mut appended = main(&["system", "new"]);
        appended["payload"]["observations"]
            .as_array_mut()
            .unwrap()
            .push(catalog);
        let mut first = previous.clone();
        let mut second = appended.clone();
        let mut writer = ObservationLog::default();
        writer.encode(&mut first, 1).unwrap();
        writer.encode(&mut second, 2).unwrap();
        let changes = second["payload"]["observations"]["changes"]
            .as_str()
            .unwrap();
        assert!(changes.contains("[2,1]"));
        assert!(!changes.contains("catalog"));
        let mut reader = ObservationLog::default();
        reader.advance(&first, 1).unwrap();
        reader.decode(&mut second, 2).unwrap();
        assert_eq!(second, appended);
    }

    #[test]
    fn rejects_a_skipped_request_and_an_observation_from_another_event() {
        let mut encoder = ObservationLog::default();
        let mut first = main(&["start"]);
        let mut second = main(&["updated"]);
        let mut last = main(&["updated", "tail"]);
        last["sessionId"] = json!("source");
        last["eventId"] = json!("event-3");
        encoder.encode(&mut first, 1).unwrap();
        encoder.encode(&mut second, 2).unwrap();
        encoder.encode(&mut last, 3).unwrap();

        let mut decoder = ObservationLog::default();
        decoder.advance(&first, 1).unwrap();
        assert!(decoder.advance(&last, 3).is_err());
        decoder.advance(&second, 2).unwrap();
        let mut moved = last.clone();
        moved["sessionId"] = json!("different");
        assert!(decoder.advance(&moved, 3).is_err());
        let mut moved = last.clone();
        moved["eventId"] = json!("different");
        assert!(decoder.advance(&moved, 3).is_err());
        decoder.advance(&last, 3).unwrap();
    }

    #[test]
    fn verifies_ordered_record_digest_before_changing_the_epoch() {
        let mut encoder = ObservationLog::default();
        let mut first = main(&["prior", "tail"]);
        let mut second = main(&["current", "tail"]);
        encoder.encode(&mut first, 1).unwrap();
        encoder.encode(&mut second, 2).unwrap();
        let mut decoder = ObservationLog::default();
        decoder.advance(&first, 1).unwrap();
        let mut corrupt = second.clone();
        corrupt["payload"]["observations"]["changes"] = json!("[]");
        assert!(decoder.advance(&corrupt, 2).is_err());
        assert!(decoder.advance(&second, 3).is_err());
        decoder.decode(&mut second, 2).unwrap();
        assert_eq!(second, main(&["current", "tail"]));
    }
}
