//! Streaming recovery at a fixed Session high-water mark.
//!
//! The caller first supplies ordered envelopes to the filter, then hydrates and
//! feeds validated active records and inactive provenance separately. Historical request bodies are validated and dropped;
//! their small input/delivery facts and compaction source digests remain authoritative.
use super::*;
use crate::runtime::prompt_compaction_commit::{
    reconstructed_source_request, CompactionSourceRequest,
};
use crate::runtime::{build_provider_prompt_cache_key, stable_text_hash};

/// First-pass tombstone decisions. This intentionally does not validate external
/// CAS bodies: all records must still pass full validation in the second pass.
pub struct SessionRecoveryFilter {
    session_id: String,
    ledger: ActiveTombstoneLedger,
}
impl SessionRecoveryFilter {
    pub fn new(session_id: &str) -> Self {
        Self {
            session_id: session_id.into(),
            ledger: ActiveTombstoneLedger::default(),
        }
    }
    pub fn push_wire_envelope(&mut self, wire: &Value) -> Result<(), String> {
        let root = wire
            .as_object()
            .ok_or("Session recovery envelope must be an object")?;
        const FIELDS: &[&str] = &[
            "schemaVersion",
            "eventVersion",
            "sequence",
            "type",
            "eventId",
            "sessionId",
            "turnId",
            "agentRunId",
            "createdAtMs",
            "payload",
        ];
        if root.keys().any(|key| !FIELDS.contains(&key.as_str())) {
            return Err("Session recovery envelope has unknown fields".into());
        }
        if wire["schemaVersion"] != SESSION_EVENT_SCHEMA_VERSION
            || wire["eventVersion"] != SESSION_EVENT_VERSION
        {
            return Err("unsupported Session recovery envelope schema/version".into());
        }
        if wire["sequence"]
            .as_u64()
            .is_none_or(|sequence| sequence == 0)
            || wire["createdAtMs"].as_i64().is_none()
            || !wire["payload"].is_object()
        {
            return Err("invalid Session recovery envelope fields".into());
        }
        let event_id = wire["eventId"]
            .as_str()
            .filter(|id| !id.trim().is_empty() && id.len() <= SESSION_EVENT_ID_MAX_BYTES)
            .ok_or("invalid Session recovery eventId")?;
        let session_id = wire["sessionId"]
            .as_str()
            .filter(|id| !id.trim().is_empty())
            .ok_or("invalid Session recovery sessionId")?;
        for field in ["agentRunId", "turnId"] {
            if let Some(value) = root.get(field) {
                if !value.is_null() && value.as_str().is_none_or(|id| id.trim().is_empty()) {
                    return Err(format!("invalid Session recovery {field}"));
                }
            }
        }
        let event_type: SessionRecordType = serde_json::from_value(wire["type"].clone())
            .map_err(|error| format!("unsupported Session recovery type: {error}"))?;
        let targets = if event_type == SessionRecordType::Tombstone {
            let record = parse_wire_record(wire)
                .map_err(|error| error.to_string())?
                .event;
            record.payload["targetEventIds"]
                .as_array()
                .ok_or("invalid tombstone targets")?
                .iter()
                .map(|value| {
                    value
                        .as_str()
                        .map(str::to_owned)
                        .ok_or_else(|| "invalid tombstone target".to_string())
                })
                .collect::<Result<Vec<_>, _>>()?
        } else {
            Vec::new()
        };
        self.ledger
            .apply_fact(&self.session_id, event_id, session_id, event_type, &targets)
    }
    pub fn is_inactive(&self, event_id: &str) -> bool {
        self.ledger.is_inactive(event_id)
    }
}

/// Minimal original ToolCall identity retained even when its record is inactive.
/// Admission historically checks every origin, not only the active transcript.
pub(crate) struct ToolCallRecoveryOrigin {
    pub(crate) call_id: String,
    pub(crate) agent_run_id: String,
    pub(crate) turn_id: String,
    pub(crate) event_id: String,
}
impl ToolCallRecoveryOrigin {
    pub(crate) fn from_record(record: &SessionLogRecord) -> Result<Option<Self>, String> {
        if record.event_type != SessionRecordType::ToolCall {
            return Ok(None);
        }
        Ok(Some(Self {
            call_id: required_payload_string(payload_object(record)?, "callId", record)?,
            agent_run_id: required_event_agent_run_id(record)?,
            turn_id: required_event_turn_id(record)?,
            event_id: record.event_id.clone(),
        }))
    }
}

pub struct SessionRecoveryResult {
    pub snapshot: SessionStateSnapshot,
    /// Real active source facts for admission closure identity, never synthetic
    /// request records with missing observations.
    pub source_records: Vec<SessionLogRecord>,
    /// Exact plaintext message identities retired by canonical tombstones,
    /// excluding every identity still present in the active source history.
    pub retired_message_ids: Vec<String>,
    pub(crate) tool_call_origins: Vec<ToolCallRecoveryOrigin>,
}

pub fn recover_session_records(
    session_id: &str,
    records: &[SessionLogRecord],
) -> Result<SessionRecoveryResult, String> {
    let references = records.iter().collect::<Vec<_>>();
    let inactive = active_tombstone_targets(session_id, &references)?;
    let mut recovery = SessionRecoveryAccumulator::new(session_id);
    for record in records {
        if inactive.contains(&record.event_id) {
            recovery.push_inactive_record(record.clone())?;
        } else if record.event_type != SessionRecordType::Tombstone {
            recovery.push(record.clone())?;
        }
    }
    recovery.finish()
}

/// Original plaintext identities can be retired exactly; tool message identities
/// are supplied by runtime/model observations and are not invented from call IDs.
pub fn plaintext_source_message_id(record: &SessionLogRecord) -> Result<Option<String>, String> {
    if matches!(
        record.event_type,
        SessionRecordType::UserMessage
            | SessionRecordType::TurnSupplement
            | SessionRecordType::AssistantMessage
            | SessionRecordType::HostEventInput
    ) {
        return required_payload_string(payload_object(record)?, "messageId", record).map(Some);
    }
    Ok(None)
}

pub fn retired_plaintext_source_message_ids(
    session_id: &str,
    records: &[SessionLogRecord],
) -> Result<Vec<String>, String> {
    let references = records.iter().collect::<Vec<_>>();
    let inactive = active_tombstone_targets(session_id, &references)?;
    let mut retired = HashSet::new();
    let mut active = HashSet::new();
    for record in records {
        if let Some(id) = plaintext_source_message_id(record)? {
            if inactive.contains(&record.event_id) {
                retired.insert(id);
            } else {
                active.insert(id);
            }
        }
    }
    let mut retired = retired.difference(&active).cloned().collect::<Vec<_>>();
    retired.sort();
    Ok(retired)
}

/// Advance a verified bounded Session view with the actual committed records of
/// a new-user admission. Source ordering, the lease and receipt preconditions
/// remain the host's commit responsibility; no historical records are invented.
pub fn apply_new_user_turn_admission(
    mut snapshot: SessionStateSnapshot,
    records: &[SessionLogRecord],
) -> Result<SessionStateSnapshot, String> {
    let mut result_ids = snapshot
        .model_semantics
        .values()
        .filter_map(|semantics| match semantics {
            ModelMessageSemanticsV1::ToolResult { tool_call_id, .. } => Some(tool_call_id.clone()),
            _ => None,
        })
        .collect::<HashSet<_>>();
    let first_new_message = snapshot.messages.len();
    for record in records {
        validate_event_shape(record)?;
        if record.session_id != snapshot.session_id {
            return Err("admission delta crosses Session boundary".into());
        }
        match record.event_type {
            SessionRecordType::ToolCallClosure => {
                append_restored_tool_result(&mut snapshot, record, &mut result_ids)?;
            }
            SessionRecordType::UserMessage => {
                append_plain_session_message(
                    &mut snapshot,
                    record,
                    "messageId",
                    "text",
                    MessageRole::User,
                )?;
                let id = required_payload_string(payload_object(record)?, "messageId", record)?;
                let message = snapshot
                    .messages
                    .iter_mut()
                    .find(|message| message.message_id == id)
                    .ok_or("admitted UserMessage is missing")?;
                message.metadata.insert(
                    crate::runtime::keys::metadata::MESSAGE_SEMANTIC_KIND.into(),
                    crate::runtime::MESSAGE_SEMANTIC_USER_REQUEST.into(),
                );
            }
            SessionRecordType::AgentRunStarted | SessionRecordType::AgentRunExecutionStarted => {}
            _ => {
                return Err(format!(
                    "unsupported admission delta record: {}",
                    record.event_type.as_str()
                ))
            }
        }
        snapshot.updated_at_ms = record.created_at_ms;
    }
    snapshot
        .context_window
        .extend_from_slice(&snapshot.messages[first_new_message..]);
    snapshot.completed_turn = None;
    Ok(snapshot)
}

#[derive(Default)]
pub(super) struct ModelControlFacts {
    context_overflow_run_id: Option<String>,
    committed_by_run: BTreeMap<String, std::collections::BTreeSet<String>>,
    by_turn: HashMap<(String, String), Vec<String>>,
    delivery: Option<(crate::runtime::RequiredCompletionDeliveryV1, String, String)>,
    pub(super) legacy_fork_user_inputs: HashMap<String, String>,
    pub(super) replaced_fork_prompt_context: HashSet<String>,
    fork_supplement_drivers: HashMap<String, String>,
}
impl ModelControlFacts {
    fn apply(
        &mut self,
        record: &SessionLogRecord,
        projection: Option<&SessionProjection>,
    ) -> Result<(), String> {
        if record.event_type == SessionRecordType::ProviderUsage
            && record.payload.get("contextOverflowRequestId").is_some()
        {
            self.context_overflow_run_id = Some(required_event_agent_run_id(record)?);
        }
        if record.event_type != SessionRecordType::ModelRequestStarted
            || record.payload["purpose"] != "main"
        {
            return Ok(());
        }
        let run = required_event_agent_run_id(record)?;
        let turn = required_event_turn_id(record)?;
        let observations: Vec<ModelObservationV1> =
            serde_json::from_value(record.payload["observations"].clone())
                .map_err(|error| format!("decode Session model observations failed: {error}"))?;
        if let Some(projection) =
            projection.filter(|_| super::fork::is_fork_inherited_event_id(&record.event_id))
        {
            self.capture_fork_observation_origins(record, &run, &turn, projection, &observations);
        }
        for observation in observations {
            match observation {
                ModelObservationV1::InputUptake { input_ids } => {
                    self.committed_by_run
                        .entry(run.clone())
                        .or_default()
                        .extend(input_ids.iter().cloned());
                    let ids = self.by_turn.entry((run.clone(), turn.clone())).or_default();
                    for id in input_ids {
                        if !ids.contains(&id) {
                            ids.push(id);
                        }
                    }
                }
                ModelObservationV1::RequiredCompletionDelivery { state } => {
                    // Invoke the existing owner/state contract before retiring an
                    // older observation; invalid intermediate states still fail.
                    let mut scratch = SessionStateSnapshot::new(String::new(), 0);
                    crate::runtime::completion_delivery::restore_observation(
                        &mut scratch,
                        &state,
                        &run,
                        &turn,
                    )?;
                    self.delivery = Some((state, run.clone(), turn.clone()));
                }
                _ => {}
            }
        }
        Ok(())
    }

    fn capture_fork_observation_origins(
        &mut self,
        record: &SessionLogRecord,
        run: &str,
        turn: &str,
        projection: &SessionProjection,
        observations: &[ModelObservationV1],
    ) {
        let mut messages = observations
            .iter()
            .rev()
            .filter_map(|item| match item {
                ModelObservationV1::ContextMessage { message } => Some(message),
                _ => None,
            })
            .peekable();
        let Some(tail) = messages.peek().copied() else {
            return;
        };
        if record.payload["loopIndex"] == 0 {
            self.bind_fork_opening_driver(run, turn, projection, tail);
        }

        if tail.role == ModelMessageRoleV1::User
            && tail.message_id.starts_with("evt_v1_message:sha256:")
            && !self.legacy_fork_user_inputs.contains_key(&tail.message_id)
            && projection.messages.values().any(|source| {
                source.role == ReducedMessageRole::User
                    && source.agent_run_id.as_deref() == Some(run)
                    && source.turn_id.as_deref() == Some(turn)
                    && source
                        .message_id
                        .starts_with(&format!("message:{turn}:supplement:"))
                    && matches_projected_input(tail, source)
            })
        {
            self.fork_supplement_drivers
                .insert(tail.message_id.clone(), run.to_owned());
        }
        if tail.role == ModelMessageRoleV1::User {
            messages.next();
            let follows_provisional_output = !self.is_fork_input_anchor(tail, run, projection)
                && messages.peek().is_some_and(|message| {
                    matches!(
                        message.role,
                        ModelMessageRoleV1::Assistant | ModelMessageRoleV1::Tool
                    )
                });
            if follows_provisional_output
                && !skip_fork_provisional_output(&mut messages, projection)
            {
                return;
            }
        } else if messages
            .find(|message| self.is_fork_input_anchor(message, run, projection))
            .is_none()
        {
            return;
        }
        self.capture_fork_prompt_context(record, observations, messages, projection);
    }

    fn is_fork_input_anchor(
        &self,
        message: &ModelMessageV1,
        run: &str,
        projection: &SessionProjection,
    ) -> bool {
        if message.role != ModelMessageRoleV1::User {
            return false;
        }
        let id = &message.message_id;
        let source_id = self.legacy_fork_user_inputs.get(id).unwrap_or(id);
        self.fork_supplement_drivers
            .get(id)
            .is_some_and(|owner| owner == run)
            || projection
                .host_event_owning_runs
                .get(id)
                .is_some_and(|owner| owner == run)
            || projection.messages.get(source_id).is_some_and(|source| {
                source.role == ReducedMessageRole::User
                    && source.agent_run_id.as_deref() == Some(run)
            })
    }

    fn bind_fork_opening_driver(
        &mut self,
        run: &str,
        turn: &str,
        projection: &SessionProjection,
        driver: &ModelMessageV1,
    ) {
        if driver.role != ModelMessageRoleV1::User
            || !driver.message_id.starts_with("evt_v1_message:sha256:")
            || projection
                .agent_runs
                .get(run)
                .is_none_or(|run| run.initial_turn_id != turn)
        {
            return;
        }
        let source_id = format!("message:{turn}:user");
        if projection.messages.get(&source_id).is_some_and(|source| {
            source.role == ReducedMessageRole::User
                && source.agent_run_id.as_deref() == Some(run)
                && source.turn_id.as_deref() == Some(turn)
                && matches_projected_input(driver, source)
        }) {
            self.legacy_fork_user_inputs
                .insert(driver.message_id.clone(), source_id);
        }
    }

    fn capture_fork_prompt_context<'a>(
        &mut self,
        record: &SessionLogRecord,
        observations: &[ModelObservationV1],
        messages_before_anchor: impl Iterator<Item = &'a ModelMessageV1>,
        projection: &SessionProjection,
    ) {
        let Some(recorded_cache_key) = record.payload["promptCacheKey"].as_str() else {
            return;
        };
        let recorded_skill_hash = record.payload["agentComposition"]["skillCatalogDigest"]
            .as_str()
            .and_then(|digest| digest.strip_prefix("sha256:"))
            .filter(|_| {
                record.payload["contextTokenBreakdown"]["skillsTokens"]
                    .as_u64()
                    .is_some_and(|tokens| tokens != 0)
            });
        let system = match observations.first() {
            Some(ModelObservationV1::SystemPrompt { content }) => Some(content.as_str()),
            _ => None,
        };
        let tools = observations
            .iter()
            .rev()
            .find_map(|observation| match observation {
                ModelObservationV1::ToolCatalog { tool_definitions } => {
                    Some(tool_definitions.as_slice())
                }
                _ => None,
            })
            .unwrap_or(&[]);

        let adjacent = messages_before_anchor.take_while(|message| {
            message.role == ModelMessageRoleV1::User
                && message.message_id.starts_with("evt_v1_message:sha256:")
                && !projection.messages.contains_key(&message.message_id)
                && !projection
                    .host_event_inputs
                    .contains_key(&message.message_id)
                && !self
                    .fork_supplement_drivers
                    .contains_key(&message.message_id)
                && !self
                    .legacy_fork_user_inputs
                    .contains_key(&message.message_id)
        });
        let (mut skill_catalog, mut agents, mut instructions) = (None, None, None);
        for message in adjacent {
            let content = message.content.as_str();
            if skill_catalog.is_none() && agents.is_none() && instructions.is_none()
                && recorded_skill_hash.is_some()
                && content.starts_with("<available_skills>\n  <instructions>Use a skill when its description matches the task.")
                && content.ends_with("</available_skills>")
            {
                skill_catalog = Some(message);
            } else if agents.is_none() && instructions.is_none()
                && content.starts_with("# AGENTS.md instructions for ")
                && content.ends_with("\n</INSTRUCTIONS>")
            {
                agents = Some(message);
            } else if instructions.is_none() && content
                .strip_prefix("# Instructions for this Agent\n\n<INSTRUCTIONS>\n")
                .and_then(|text| text.strip_suffix("\n</INSTRUCTIONS>"))
                .is_some_and(|instructions| {
                    !instructions.is_empty()
                        && crate::model::prompt::system::validate_agent_instructions(instructions).is_ok()
                })
            {
                instructions = Some(message);
            } else {
                break;
            }

            if skill_catalog.is_none() && instructions.is_none() {
                continue;
            }
            let agents_hash = agents.map(|message| stable_text_hash(&message.content));
            let instructions_hash = instructions.map(|message| stable_text_hash(&message.content));
            let matches_key = [true, false].into_iter().any(|template_enabled| {
                build_provider_prompt_cache_key(
                    system,
                    tools,
                    skill_catalog.and(recorded_skill_hash),
                    agents_hash.as_deref(),
                    instructions_hash.as_deref(),
                    template_enabled,
                )
                .is_ok_and(|key| key.as_deref() == Some(recorded_cache_key))
            });
            if matches_key {
                self.replaced_fork_prompt_context.extend(
                    [instructions, skill_catalog]
                        .into_iter()
                        .flatten()
                        .map(|message| message.message_id.clone()),
                );
                break;
            }
        }
    }

    pub(super) fn restore_into(
        &self,
        snapshot: &mut SessionStateSnapshot,
        current: Option<&SessionLogRecord>,
    ) -> Result<(), String> {
        if let Some(run) = &self.context_overflow_run_id {
            snapshot.metadata.insert(
                crate::runtime::keys::metadata::CONTEXT_OVERFLOW_RUN_ID.into(),
                run.clone(),
            );
        }
        if let Some((state, run, turn)) = &self.delivery {
            crate::runtime::completion_delivery::restore_observation(snapshot, state, run, turn)?;
        }
        for (run, ids) in &self.committed_by_run {
            turn_input::recovery::record_committed(
                snapshot,
                run,
                &ids.iter().cloned().collect::<Vec<_>>(),
            )?;
        }
        if let Some(current) = current {
            let run = required_event_agent_run_id(current)?;
            let turn = required_event_turn_id(current)?;
            let ids = self
                .by_turn
                .get(&(run.clone(), turn.clone()))
                .map_or(&[][..], Vec::as_slice);
            turn_input::recovery::freeze_prepared(snapshot, &run, &turn, ids)?;
        }
        Ok(())
    }
}
fn skip_fork_provisional_output<'a>(
    messages: &mut impl Iterator<Item = &'a ModelMessageV1>,
    projection: &SessionProjection,
) -> bool {
    let mut provisional_calls = Vec::new();
    for message in messages {
        match message.role {
            ModelMessageRoleV1::Tool => match message.tool_call_id.as_deref() {
                Some(id) if !projection.tool_calls.contains_key(id) => provisional_calls.push(id),
                _ => return false,
            },
            ModelMessageRoleV1::Assistant => {
                return message.message_id.starts_with("evt_v1_message:sha256:")
                    && !projection.messages.contains_key(&message.message_id)
                    && message.tool_calls.len() == provisional_calls.len()
                    && message
                        .tool_calls
                        .iter()
                        .rev()
                        .zip(provisional_calls)
                        .all(|(call, id)| call.id == id);
            }
            _ => return false,
        }
    }
    false
}

fn matches_projected_input(message: &ModelMessageV1, source: &ReducedMessage) -> bool {
    message.content == source.text.trim()
        || (!source.text.is_empty()
            && message
                .content
                .strip_prefix(&source.text)
                .is_some_and(|suffix| suffix.is_empty() || suffix.starts_with("\n\n")))
}

#[cfg(test)]
pub(super) fn control_facts(records: &[SessionLogRecord]) -> Result<ModelControlFacts, String> {
    let mut facts = ModelControlFacts::default();
    for record in records {
        facts.apply(record, None)?;
    }
    Ok(facts)
}
#[cfg(test)]
pub(super) fn compaction_sources(
    records: &[SessionLogRecord],
) -> Result<HashMap<String, CompactionSourceRequest>, String> {
    let mut latest = HashMap::new();
    let mut sources = HashMap::new();
    for record in records {
        capture_source(record, &mut latest, &mut sources)?;
    }
    Ok(sources)
}
fn capture_source(
    record: &SessionLogRecord,
    latest: &mut HashMap<String, CompactionSourceRequest>,
    sources: &mut HashMap<String, CompactionSourceRequest>,
) -> Result<(), String> {
    if record.event_type == SessionRecordType::ModelRequestStarted
        && record.payload["purpose"] == "compaction"
    {
        latest.insert(
            required_event_agent_run_id(record)?,
            reconstructed_source_request(record)?,
        );
    } else if record.event_type == SessionRecordType::Compaction {
        if let Some(source) = record.agent_run_id.as_ref().and_then(|run| latest.get(run)) {
            sources.insert(record.event_id.clone(), source.clone());
        }
    }
    Ok(())
}

/// Consumes active records in canonical order. Full model observations are owned
/// only for the latest main request; other retained source facts grow linearly
/// with actual transcript/control history, not with repeated context snapshots.
pub struct SessionRecoveryAccumulator {
    session_id: String,
    records: Vec<SessionLogRecord>,
    tool_call_origins: Vec<ToolCallRecoveryOrigin>,
    latest_context: Option<(usize, SessionLogRecord)>,
    controls: ModelControlFacts,
    latest_sources: HashMap<String, CompactionSourceRequest>,
    sources: HashMap<String, CompactionSourceRequest>,
    projection: SessionProjection,
    seen: HashSet<String>,
    open_calls: HashMap<String, (String, String, String)>,
    updated_at_ms: i64,
    inactive_message_ids: HashSet<String>,
    active_message_ids: HashSet<String>,
}
impl SessionRecoveryAccumulator {
    pub fn new(session_id: &str) -> Self {
        Self {
            session_id: session_id.into(),
            records: Vec::new(),
            tool_call_origins: Vec::new(),
            latest_context: None,
            controls: ModelControlFacts::default(),
            latest_sources: HashMap::new(),
            sources: HashMap::new(),
            projection: SessionProjection::default(),
            seen: HashSet::new(),
            open_calls: HashMap::new(),
            updated_at_ms: 0,
            inactive_message_ids: HashSet::new(),
            active_message_ids: HashSet::new(),
        }
    }
    pub fn push(&mut self, record: SessionLogRecord) -> Result<(), String> {
        if record.event_type == SessionRecordType::Tombstone {
            return Err("Session recovery requires prefiltered active records".into());
        }
        reduce_event(
            &self.session_id,
            &mut self.projection,
            &mut self.seen,
            &mut self.open_calls,
            &record,
        )?;
        if let Some(id) = plaintext_source_message_id(&record)? {
            self.active_message_ids.insert(id);
        }
        if let Some(origin) = ToolCallRecoveryOrigin::from_record(&record)? {
            self.tool_call_origins.push(origin);
        }
        capture_source(&record, &mut self.latest_sources, &mut self.sources)?;
        self.controls.apply(&record, Some(&self.projection))?;
        self.updated_at_ms = record.created_at_ms;
        if record.event_type == SessionRecordType::ModelRequestStarted {
            if record.payload["purpose"] == "main" {
                self.latest_context = Some((self.records.len(), record));
            }
        } else if record.event_type == SessionRecordType::Compaction
            && record.payload.get("contextObservations").is_some()
        {
            self.latest_context = Some((self.records.len(), record));
        } else {
            self.records.push(record);
        }
        Ok(())
    }
    /// Validate and retire an inactive record without adding it to the active projection.
    pub fn push_inactive_record(&mut self, record: SessionLogRecord) -> Result<(), String> {
        validate_event_shape(&record)?;
        if record.session_id != self.session_id {
            return Err("cross-session inactive recovery record".into());
        }
        if let Some(id) = plaintext_source_message_id(&record)? {
            self.inactive_message_ids.insert(id);
        }
        if let Some(origin) = ToolCallRecoveryOrigin::from_record(&record)? {
            self.tool_call_origins.push(origin);
        }
        Ok(())
    }
    /// Serialized bytes of the actually owned model observations, excluding
    /// allocation/container overhead; this is not a heap or disk-I/O estimate.
    #[cfg(test)]
    pub(super) fn retained_model_observation_bytes(&self) -> usize {
        self.records
            .iter()
            .filter(|record| record.event_type == SessionRecordType::ModelRequestStarted)
            .map(|record| record.payload["observations"].to_string().len())
            .sum::<usize>()
            + self.latest_context.as_ref().map_or(0, |(_, record)| {
                record
                    .payload
                    .get("contextObservations")
                    .unwrap_or(&record.payload["observations"])
                    .to_string()
                    .len()
            })
    }
    pub fn finish(mut self) -> Result<SessionRecoveryResult, String> {
        if self.session_id.trim().is_empty() {
            return Err("expected sessionId is required".into());
        }
        if let Some((index, context)) = self.latest_context {
            self.records.insert(index, context);
        }
        let snapshot = restore_active_runtime_snapshot(
            &self.session_id,
            &self.records,
            &self.projection,
            &self.controls,
            &self.sources,
            self.updated_at_ms,
        )?;
        self.records
            .retain(|record| record.event_type != SessionRecordType::ModelRequestStarted);
        let mut retired_message_ids = self
            .inactive_message_ids
            .difference(&self.active_message_ids)
            .cloned()
            .collect::<Vec<_>>();
        retired_message_ids.sort();
        Ok(SessionRecoveryResult {
            snapshot,
            source_records: self.records,
            retired_message_ids,
            tool_call_origins: self.tool_call_origins,
        })
    }
}

#[cfg(test)]
mod fork_prompt_context_tests {
    use super::*;
    use crate::model::prepared_prompt::ModelToolCallV1;
    use serde_json::json;

    #[test]
    fn forked_prompt_context_uses_the_current_request_boundary_and_cache_key() {
        let session_id = "forked-session";
        let run = "forked-run";
        let initial_turn = "opening-turn";
        let records =
            started_agent_run_records(session_id, initial_turn, run, "Original question", 1)
                .unwrap();
        let projection = reduce_events(session_id, records.iter()).unwrap();
        let opening_id = format!("message:{initial_turn}:user");
        let hashed_id = |character: &str| format!("evt_v1_message:sha256:{}", character.repeat(64));
        let user = |id: String, content: &str| ModelMessageV1 {
            message_id: id,
            role: ModelMessageRoleV1::User,
            content: content.into(),
            tool_calls: Vec::new(),
            tool_call_id: None,
            reasoning_content: None,
        };
        let prompt = user(
            hashed_id("a"),
            "# Instructions for this Agent\n\n<INSTRUCTIONS>\nUse the old persona.\n</INSTRUCTIONS>",
        );
        let agents_quote = user(
            hashed_id("b"),
            "# AGENTS.md instructions for /old\n\n<INSTRUCTIONS>\nQuoted project text.\n</INSTRUCTIONS>",
        );
        let catalog = user(
            hashed_id("c"),
            "<available_skills>\n  <instructions>Use a skill when its description matches the task.</instructions>\n</available_skills>",
        );
        let skill_digest = "d".repeat(64);
        let system = "# Harness\n\nOld system rules.";

        for (name, legacy, provisional_output, rejected_call, durable_tail) in [
            ("answer-now", &prompt, false, false, false),
            ("partial output", &catalog, true, false, false),
            ("truncated tool call", &catalog, true, true, false),
            ("admitted input", &catalog, false, false, true),
        ] {
            let expected_id = legacy.message_id.clone();
            let mut messages = Vec::new();
            let opening = user(opening_id.clone(), "Original question");
            if !durable_tail {
                messages.push(opening.clone());
            }
            messages.extend([agents_quote.clone(), legacy.clone()]);
            if provisional_output {
                let tool_calls = rejected_call
                    .then(|| ModelToolCallV1 {
                        id: "rejected-read".into(),
                        name: "read".into(),
                        args_json: "{}".into(),
                    })
                    .into_iter()
                    .collect();
                messages.push(ModelMessageV1 {
                    message_id: hashed_id("e"),
                    role: ModelMessageRoleV1::Assistant,
                    content: "Unfinished output".into(),
                    tool_calls,
                    tool_call_id: None,
                    reasoning_content: None,
                });
                if rejected_call {
                    messages.push(ModelMessageV1 {
                        message_id: hashed_id("f"),
                        role: ModelMessageRoleV1::Tool,
                        content: "The provider truncated this unexecuted tool call.".into(),
                        tool_calls: Vec::new(),
                        tool_call_id: Some("rejected-read".into()),
                        reasoning_content: None,
                    });
                }
            }
            messages.push(if durable_tail {
                opening
            } else {
                user(hashed_id("1"), "Continue or give the answer now.")
            });

            let has_catalog = legacy.message_id == catalog.message_id;
            let instruction_hash = (!has_catalog).then(|| stable_text_hash(&legacy.content));
            let key = build_provider_prompt_cache_key(
                Some(system),
                &[],
                has_catalog.then_some(skill_digest.as_str()),
                None,
                instruction_hash.as_deref(),
                true,
            )
            .unwrap();
            let mut observations = vec![ModelObservationV1::SystemPrompt {
                content: system.into(),
            }];
            observations.extend(
                messages
                    .into_iter()
                    .map(|message| ModelObservationV1::ContextMessage { message }),
            );
            let mut record = SessionLogRecord {
                schema_version: SESSION_EVENT_SCHEMA_VERSION.into(),
                event_version: SESSION_EVENT_VERSION,
                event_type: SessionRecordType::ModelRequestStarted,
                event_id: format!("evt_v1_fork_event:sha256:{}", "4".repeat(64)),
                session_id: session_id.into(),
                turn_id: Some(
                    if durable_tail {
                        initial_turn
                    } else {
                        "retry-turn"
                    }
                    .into(),
                ),
                agent_run_id: Some(run.into()),
                created_at_ms: 2,
                payload: json!({
                    "purpose": "main",
                    "loopIndex": 1,
                    "promptCacheKey": key,
                    "contextTokenBreakdown": { "skillsTokens": u32::from(has_catalog) },
                    "agentComposition": { "skillCatalogDigest": format!("sha256:{skill_digest}") },
                    "observations": observations,
                }),
            };

            let mut facts = ModelControlFacts::default();
            facts.apply(&record, Some(&projection)).unwrap();
            assert_eq!(
                facts.replaced_fork_prompt_context,
                HashSet::from([expected_id]),
                "{name}"
            );

            record.payload["promptCacheKey"] = json!("another request's key");
            let mut unverified = ModelControlFacts::default();
            unverified.apply(&record, Some(&projection)).unwrap();
            assert!(unverified.replaced_fork_prompt_context.is_empty(), "{name}");
        }
    }
}
