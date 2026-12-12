//! Ordered model observation encoding for Session persistence.

use crate::runtime::canonical_json;
use serde::de::value::MapDeserializer;
use serde::{Deserialize, Serialize};
use serde_json::Value;

const RECORD_DOMAIN: &str = "centaeris.model_observation_record.v1";

/// Encodes and reconstructs ordered model observations within a session.
#[derive(Clone, Debug, Default)]
pub struct ObservationLog {
    epoch: Option<Epoch>,
}

#[derive(Clone, Debug)]
struct Epoch {
    base_sequence: u64,
    last_sequence: u64,
    observations: Vec<Value>,
}

#[derive(Deserialize, Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct StoredObservations<'a> {
    base_sequence: u64,
    previous_sequence: Option<u64>,
    observation_count: usize,
    // Keep the canonical change bytes intact across storage serialization.
    changes: &'a str,
    observation_digest: &'a str,
}

impl StoredObservations<'_> {
    fn digest(&self, wire: &Value, sequence: u64, binding: Option<&str>) -> Result<String, String> {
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
                self.changes,
                binding,
            ),
        )
    }
}

impl ObservationLog {
    /// Returns the full base sequence of an unbound record, if present.
    ///
    /// Expanded historical records and other event types have no encoded base.
    ///
    /// # Errors
    ///
    /// Returns an error if the model request or its encoded observations are malformed.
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
    ///
    /// # Errors
    ///
    /// Returns an error if observations are missing or the sequence fails to advance.
    pub fn encode(&mut self, wire: &mut Value, sequence: u64) -> Result<(), String> {
        self.encode_record(wire, sequence, None)
    }

    /// Stores a caller-supplied string in the record and includes it in the record digest.
    ///
    /// # Errors
    ///
    /// Returns an error if encoding fails or the binding key is already a record field.
    pub fn encode_with_binding(
        &mut self,
        wire: &mut Value,
        sequence: u64,
        key: &str,
        value: &str,
    ) -> Result<(), String> {
        self.encode_record(wire, sequence, Some((key, value)))
    }

    fn encode_record(
        &mut self,
        wire: &mut Value,
        sequence: u64,
        binding: Option<(&str, &str)>,
    ) -> Result<(), String> {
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
        let changes = String::from_utf8(canonical_json::to_vec(&changes)?)
            .map_err(|error| error.to_string())?;
        let mut stored = StoredObservations {
            base_sequence: epoch.map_or(sequence, |epoch| epoch.base_sequence),
            previous_sequence: epoch.map(|epoch| epoch.last_sequence),
            observation_count: current.len(),
            changes: &changes,
            observation_digest: "",
        };
        let digest = stored.digest(wire, sequence, binding.map(|(_, value)| value))?;
        stored.observation_digest = &digest;
        let base_sequence = stored.base_sequence;
        let Value::Object(mut encoded) =
            serde_json::to_value(stored).map_err(|error| error.to_string())?
        else {
            unreachable!("stored model observations serialize as an object");
        };
        if let Some((key, value)) = binding {
            if encoded.insert(key.into(), Value::from(value)).is_some() {
                return Err("model observation binding key is already a record field".into());
            }
        }
        let observations = std::mem::replace(observations_mut(wire)?, Value::Object(encoded));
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
    ///
    /// # Errors
    ///
    /// Returns an error if the encoded record or its position in the epoch is invalid.
    pub fn decode(&mut self, wire: &mut Value, sequence: u64) -> Result<(), String> {
        self.decode_record(wire, sequence, None)
    }

    /// Reconstructs the ordinary wire record from a record with the named binding.
    ///
    /// # Errors
    ///
    /// Returns an error if the record is invalid or the encoded record lacks the string binding.
    pub fn decode_with_binding(
        &mut self,
        wire: &mut Value,
        sequence: u64,
        key: &str,
    ) -> Result<(), String> {
        self.decode_record(wire, sequence, Some(key))
    }

    fn decode_record(
        &mut self,
        wire: &mut Value,
        sequence: u64,
        binding_key: Option<&str>,
    ) -> Result<(), String> {
        if let Some(observations) = self.consume(wire, sequence, binding_key, true)? {
            *observations_mut(wire)? = Value::Array(observations);
        }
        Ok(())
    }

    /// Validates and applies an intermediate record without expanding its wire.
    ///
    /// # Errors
    ///
    /// Returns an error if the encoded record or its position in the epoch is invalid.
    pub fn advance(&mut self, wire: &Value, sequence: u64) -> Result<(), String> {
        self.consume(wire, sequence, None, false)?;
        Ok(())
    }

    /// Applies an intermediate record with the named binding without expanding its wire.
    ///
    /// # Errors
    ///
    /// Returns an error if the record is invalid or the encoded record lacks the string binding.
    pub fn advance_with_binding(
        &mut self,
        wire: &Value,
        sequence: u64,
        key: &str,
    ) -> Result<(), String> {
        self.consume(wire, sequence, Some(key), false)?;
        Ok(())
    }

    fn consume(
        &mut self,
        wire: &Value,
        sequence: u64,
        binding_key: Option<&str>,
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
        let (stored, binding) = stored_observations(observations, binding_key)?;
        if sequence == 0
            || stored.base_sequence == 0
            || stored.base_sequence > sequence
            || stored.digest(wire, sequence, binding)? != stored.observation_digest
        {
            return Err("stored model observation sequence or digest mismatch".into());
        }
        let changes: Vec<(usize, Value)> = serde_json::from_str(stored.changes)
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

fn stored_observations<'a>(
    observations: &'a Value,
    binding_key: Option<&str>,
) -> Result<(StoredObservations<'a>, Option<&'a str>), String> {
    let (stored, binding) = match binding_key {
        Some(key) => {
            let fields = observations
                .as_object()
                .ok_or("stored model observations must be an object")?;
            let binding = fields
                .get(key)
                .and_then(Value::as_str)
                .ok_or("stored model observation binding must be a string")?;
            let fields = fields
                .iter()
                .filter_map(|(field, value)| (field != key).then_some((field.as_str(), value)));
            let deserializer = MapDeserializer::<_, serde_json::Error>::new(fields);
            (StoredObservations::deserialize(deserializer), Some(binding))
        }
        None => (StoredObservations::deserialize(observations), None),
    };
    let stored = stored.map_err(|error| format!("invalid stored model observations: {error}"))?;
    Ok((stored, binding))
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
    fn bound_records_require_the_binding_and_verify_its_value() {
        let original = main(&["observation"]);
        let mut valid = original.clone();
        let mut producer = ObservationLog::default();
        producer
            .encode_with_binding(&mut valid, 1, "hostChecksum", "opaque-value")
            .unwrap();
        let mut consumer = ObservationLog::default();

        let mut missing = valid.clone();
        missing["payload"]["observations"]
            .as_object_mut()
            .unwrap()
            .remove("hostChecksum");
        assert!(consumer
            .advance_with_binding(&missing, 1, "hostChecksum")
            .is_err());

        let mut changed = valid.clone();
        changed["payload"]["observations"]["hostChecksum"] = json!("modified");
        assert!(consumer
            .advance_with_binding(&changed, 1, "hostChecksum")
            .is_err());

        let mut unknown = valid.clone();
        unknown["payload"]["observations"]["otherField"] = json!("unrecognized");
        assert!(consumer
            .advance_with_binding(&unknown, 1, "hostChecksum")
            .is_err());

        assert!(consumer.advance(&valid, 1).is_err());
        consumer
            .decode_with_binding(&mut valid, 1, "hostChecksum")
            .unwrap();
        assert_eq!(valid, original);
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
