//! Adapts canonical Session event order to the shared observation codec.

use centaeris_core::runtime::canonical_json;
use centaeris_core::session::observation_log::ObservationLog;
use postgres::fallible_iterator::FallibleIterator;
use postgres::types::ToSql;
use postgres::GenericClient;
use serde_json::Value;

const DISPATCH_BINDING: &str = "dispatchMessageDigest";
const DISPATCH_DOMAIN: &str = "workspace.model_dispatch_messages.v1";

pub(super) fn dispatch_message_digest(observations: &[Value]) -> Result<String, String> {
    let messages = observations
        .iter()
        .filter(|observation| {
            matches!(
                observation["kind"].as_str(),
                Some("message" | "compaction_prompt")
            )
        })
        .map(|observation| &observation["message"])
        .collect::<Vec<_>>();
    canonical_json::sha256(DISPATCH_DOMAIN, &messages)
}

#[derive(Clone, Default)]
pub(crate) struct WorkspaceObservationLog(ObservationLog);

impl WorkspaceObservationLog {
    pub(in crate::postgres_store) fn encode(
        &mut self,
        wire: &mut Value,
        sequence: u64,
    ) -> Result<(), String> {
        if wire["type"] != "model_request_started" {
            return self.0.encode(wire, sequence);
        }
        let observations = wire
            .pointer("/payload/observations")
            .ok_or("model request observations are missing")?
            .as_array()
            .ok_or("complete model observations are required before storage")?;
        let digest = dispatch_message_digest(observations)?;
        self.0
            .encode_with_binding(wire, sequence, DISPATCH_BINDING, &digest)
    }

    pub(in crate::postgres_store) fn decode(
        &mut self,
        wire: &mut Value,
        sequence: u64,
    ) -> Result<(), String> {
        self.0.decode_with_binding(wire, sequence, DISPATCH_BINDING)
    }

    pub(in crate::postgres_store) fn advance(
        &mut self,
        wire: &Value,
        sequence: u64,
    ) -> Result<(), String> {
        self.0
            .advance_with_binding(wire, sequence, DISPATCH_BINDING)
    }
}

#[derive(Default)]
pub(crate) struct SessionWireHydrator {
    ordered: bool,
    cursor: Option<(String, i32)>,
    observations: WorkspaceObservationLog,
}

impl SessionWireHydrator {
    pub(crate) fn ordered() -> Self {
        Self {
            ordered: true,
            ..Self::default()
        }
    }

    pub(crate) fn into_source_observations(self) -> WorkspaceObservationLog {
        self.observations
    }

    pub(crate) fn hydrate_record(
        &mut self,
        client: &mut impl GenericClient,
        wire: &mut Value,
    ) -> Result<(), String> {
        super::super::session_payload::decode(wire)?;
        crate::source_reconstruction::session_record(wire)?;
        let (session, sequence) = wire_position(wire)?;
        require_ordered_observations(wire)?;
        if self.ordered {
            return self.observations.decode(wire, sequence as u64);
        }
        let is_request = wire["type"] == "model_request_started";
        if is_request && wire["payload"]["purpose"] == "main" {
            match &self.cursor {
                Some((owner, previous)) if owner == session && sequence > *previous => {
                    if sequence > previous + 1 {
                        advance_prefix(
                            client,
                            session,
                            *previous,
                            sequence - 1,
                            &mut self.observations,
                        )?;
                    }
                }
                _ => {
                    self.observations = load_epoch(client, session, sequence - 1)?;
                }
            }
            self.cursor = Some((session.to_owned(), sequence));
            self.observations.decode(wire, sequence as u64)?;
        } else {
            // Sparse non-request reads are independent of earlier main facts.
            // A contiguous fact can move the cursor. Gaps are filled only when
            // another main request actually needs the intermediate window.
            if let Some((owner, previous)) = &mut self.cursor {
                if owner == session && previous.checked_add(1) == Some(sequence) {
                    if wire["type"] == "compaction" {
                        self.observations.advance(wire, sequence as u64)?;
                    }
                    *previous = sequence;
                }
            }
            if is_request {
                WorkspaceObservationLog::default().decode(wire, sequence as u64)?;
            }
        }
        Ok(())
    }
}

fn require_ordered_observations(wire: &Value) -> Result<(), String> {
    if wire["type"] == "model_request_started" && !wire["payload"]["observations"].is_object() {
        return Err("ordered model observation record is required".into());
    }
    Ok(())
}

fn wire_position(wire: &Value) -> Result<(&str, i32), String> {
    let session = wire["sessionId"]
        .as_str()
        .filter(|session| !session.is_empty())
        .ok_or("stored observation record Session is invalid")?;
    let sequence = wire["sequence"]
        .as_i64()
        .and_then(|sequence| i32::try_from(sequence).ok())
        .filter(|sequence| *sequence > 0)
        .ok_or("stored observation record sequence is invalid")?;
    Ok((session, sequence))
}

pub(super) fn load_epoch(
    client: &mut impl GenericClient,
    session: &str,
    upper: i32,
) -> Result<WorkspaceObservationLog, String> {
    let mut observations = WorkspaceObservationLog::default();
    if upper == 0 {
        return Ok(observations);
    }
    let epoch = client
        .query_opt(
            "SELECT sequence FROM public.app_core_sessionevent WHERE session_id=$1 AND sequence<=$2 AND payload->>'type'='compaction' ORDER BY sequence DESC LIMIT 1",
            &[&session, &upper],
        )
        .map_err(|error| format!("load observation epoch failed: {error}"))?
        .map(|row| row.get::<_, i32>(0));
    advance_prefix(
        client,
        session,
        epoch.map_or(0, |sequence| sequence - 1),
        upper,
        &mut observations,
    )?;
    Ok(observations)
}

fn advance_prefix(
    client: &mut impl GenericClient,
    session: &str,
    lower: i32,
    upper: i32,
    observations: &mut WorkspaceObservationLog,
) -> Result<(), String> {
    let params: [&(dyn ToSql + Sync); 3] = [&session, &lower, &upper];
    let mut rows = client.query_raw(
        r#"SELECT sequence,"eventId",agent_run_id,payload::text FROM public.app_core_sessionevent
           WHERE session_id=$1 AND sequence>$2 AND sequence<=$3
           AND payload->>'type' IN ('model_request_started','compaction')
           AND (payload->>'type'='compaction' OR payload->'payload'->>'purpose'='main') ORDER BY sequence"#,
        params,
    ).map_err(|error| format!("load ordered observation records failed: {error}"))?;
    while let Some(row) = rows.next().map_err(|error| error.to_string())? {
        let sequence: i32 = row.get(0);
        let mut wire: Value = serde_json::from_str(&row.get::<_, String>(3))
            .map_err(|error| format!("decode ordered observation record failed: {error}"))?;
        super::super::session_payload::decode(&mut wire)?;
        crate::recovery_read::validate_wire_binding(
            &wire,
            row.get(1),
            session,
            sequence,
            row.get(2),
        )?;
        require_ordered_observations(&wire)?;
        observations.advance(&wire, sequence as u64)?;
    }
    Ok(())
}

pub(crate) fn hydrate_session_wire_values(
    client: &mut impl GenericClient,
    wires: &mut [Value],
) -> Result<(), String> {
    let mut ordered = wires.iter_mut().collect::<Vec<_>>();
    ordered.sort_unstable_by(|left, right| {
        left["sessionId"]
            .as_str()
            .cmp(&right["sessionId"].as_str())
            .then_with(|| left["sequence"].as_u64().cmp(&right["sequence"].as_u64()))
    });
    let mut hydrator = SessionWireHydrator::default();
    for wire in ordered {
        hydrator.hydrate_record(client, wire)?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn dispatch_record_matches_shared_storage_fixture() {
        let fixture: Value = serde_json::from_str(include_str!(
            "../../../../../../tests/workspace/fixtures/model_observation_record.json"
        ))
        .unwrap();
        let sequence = fixture["sequence"].as_u64().unwrap();
        let mut wire = fixture["wire"].clone();
        let mut encoder = WorkspaceObservationLog::default();
        encoder.encode(&mut wire, sequence).unwrap();
        assert_eq!(wire["payload"]["observations"], fixture["encoded"]);

        let mut decoder = WorkspaceObservationLog::default();
        decoder.decode(&mut wire, sequence).unwrap();
        assert_eq!(wire, fixture["wire"]);
    }
}
