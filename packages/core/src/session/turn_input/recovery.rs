use crate::session::state::SessionStateSnapshot;
use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, BTreeSet, HashSet};

const INPUT_RECOVERY_KEY: &str = "turnInputRecovery";

#[derive(Default, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct InputRecovery {
    committed_by_run: BTreeMap<String, BTreeSet<String>>,
    prepared_by_turn: BTreeMap<String, PreparedInputBatch>,
}

#[derive(Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct PreparedInputBatch {
    agent_run_id: String,
    pub(crate) input_ids: Vec<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub(crate) restored_user_context: Option<PreparedUserContext>,
}

#[derive(Clone, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct PreparedUserContext {
    pub(crate) message_id: String,
    pub(crate) authorization_digest: String,
}

fn load(session: &SessionStateSnapshot) -> Result<InputRecovery, String> {
    match session.metadata.get(INPUT_RECOVERY_KEY) {
        Some(raw) => serde_json::from_str(raw)
            .map_err(|error| format!("decode turn input recovery failed: {error}")),
        None => Ok(InputRecovery::default()),
    }
}

fn save(session: &mut SessionStateSnapshot, recovery: &InputRecovery) -> Result<(), String> {
    session.metadata.insert(
        INPUT_RECOVERY_KEY.into(),
        serde_json::to_string(recovery)
            .map_err(|error| format!("encode turn input recovery failed: {error}"))?,
    );
    Ok(())
}

pub(crate) fn committed_ids(
    session: &SessionStateSnapshot,
    agent_run_id: &str,
) -> Result<HashSet<String>, String> {
    Ok(load(session)?
        .committed_by_run
        .remove(agent_run_id)
        .unwrap_or_default()
        .into_iter()
        .collect())
}

pub(crate) fn prepared_ids(
    session: &SessionStateSnapshot,
    agent_run_id: &str,
    turn_id: &str,
) -> Result<Option<Vec<String>>, String> {
    Ok(prepared_batch(session, agent_run_id, turn_id)?.map(|prepared| prepared.input_ids))
}

pub(crate) fn prepared_batch(
    session: &SessionStateSnapshot,
    agent_run_id: &str,
    turn_id: &str,
) -> Result<Option<PreparedInputBatch>, String> {
    let Some(prepared) = load(session)?.prepared_by_turn.remove(turn_id) else {
        return Ok(None);
    };
    if prepared.agent_run_id != agent_run_id {
        return Err("turn_input_prepared_owner_mismatch".into());
    }
    Ok(Some(prepared))
}

pub(in crate::session) fn bind_restored_user_context(
    session: &mut SessionStateSnapshot,
    agent_run_id: &str,
    turn_id: &str,
    context: PreparedUserContext,
) -> Result<(), String> {
    let mut recovery = load(session)?;
    let Some(batch) = recovery
        .prepared_by_turn
        .get_mut(turn_id)
        .filter(|batch| batch.agent_run_id == agent_run_id && batch.input_ids.is_empty())
    else {
        return Ok(());
    };
    if let Some(previous) = &batch.restored_user_context {
        if previous != &context {
            return Err("prepared_user_context_identity_conflict".into());
        }
        return Ok(());
    }
    batch.restored_user_context = Some(context);
    save(session, &recovery)
}

pub(crate) fn current_prepared_turn(
    session: &SessionStateSnapshot,
    agent_run_id: &str,
) -> Result<Option<String>, String> {
    let recovery = load(session)?;
    let mut turns = recovery
        .prepared_by_turn
        .iter()
        .filter(|(_, prepared)| prepared.agent_run_id == agent_run_id);
    let current = turns.next().map(|(turn, _)| turn.clone());
    if turns.next().is_some() {
        return Err("turn_input_prepared_context_conflict".into());
    }
    Ok(current)
}

/// Preparation membership is operational state, not a Read fact. The already
/// persisted current message retains the immutable batch body.
pub(crate) fn freeze_prepared(
    session: &mut SessionStateSnapshot,
    agent_run_id: &str,
    turn_id: &str,
    input_ids: &[String],
) -> Result<(), String> {
    if !input_ids.is_empty() {
        crate::runtime::validate_input_uptake_ids(input_ids)?;
    }
    let mut recovery = load(session)?;
    if let Some(existing) = recovery.prepared_by_turn.get(turn_id) {
        if existing.agent_run_id != agent_run_id || existing.input_ids != input_ids {
            return Err("turn_input_prepared_identity_conflict".into());
        }
    } else {
        recovery.prepared_by_turn.insert(
            turn_id.into(),
            PreparedInputBatch {
                agent_run_id: agent_run_id.into(),
                input_ids: input_ids.to_vec(),
                restored_user_context: None,
            },
        );
    }
    // Only the current request's membership can constrain recovery. Older
    // committed batches may no longer have messages after compaction.
    recovery
        .prepared_by_turn
        .retain(|turn, prepared| prepared.agent_run_id != agent_run_id || turn == turn_id);
    save(session, &recovery)
}

/// Called only after a successful main safe-point commit or while reducing
/// confirmed committed main records. Claim/materialization/ACK never call this.
pub(crate) fn record_committed(
    session: &mut SessionStateSnapshot,
    agent_run_id: &str,
    input_ids: &[String],
) -> Result<(), String> {
    if input_ids.is_empty() {
        return Ok(());
    }
    crate::runtime::validate_input_uptake_ids(input_ids)?;
    let mut recovery = load(session)?;
    recovery
        .committed_by_run
        .entry(agent_run_id.into())
        .or_default()
        .extend(input_ids.iter().cloned());
    save(session, &recovery)
}

/// Retire only after every original tool result passed its durable safe point.
pub(crate) fn retire_prepared(
    session: &mut SessionStateSnapshot,
    run: &str,
    turn: &str,
    expected_ids: &[String],
) -> Result<(), String> {
    let mut recovery = load(session)?;
    let prepared = recovery
        .prepared_by_turn
        .get(turn)
        .ok_or("prepared_tool_recovery_membership_missing")?;
    if prepared.agent_run_id != run || prepared.input_ids != expected_ids {
        return Err("prepared_tool_recovery_membership_changed".into());
    }
    recovery.prepared_by_turn.remove(turn);
    save(session, &recovery)
}
