use crate::http_transport::ReqwestJsonHttpTransport;
use crate::process_profile::{ProcessProfile, ProfileTransport};
use crate::runtime_config;
use crate::runtime_rpc_transport::EventWriter;
use crate::runtime_server::{
    ActiveAgentRun, AgentRunLease, LiveTextJournal, LiveTextJournalKey, LiveTextOperation,
};
use crate::sqlite_store::SqliteRuntimeStore;
use crate::{
    agent_runs, mcp, message_log, operation_receipts, sessions, skills, user_data_layout,
    workspaces,
};
pub use centaeris_agent::{
    AgentAnswerNowResponse, AgentContextCompactResponse, AgentInputResponse,
    AgentSupplementResponse,
};
use centaeris_core::execution::NetworkPolicy;
use centaeris_core::execution::{
    ExecutionCancellationProbe, ExecutionHostBinding, ExecutionHostMode,
};
use centaeris_core::model::prepared_prompt::{
    ModelMessageRoleV1, ModelMessageV1, PreparedPromptV1,
};
use centaeris_core::model::prompt::PromptCompactionScopeV1;
use centaeris_core::model::{
    AnthropicMessagesModelClient, AuthSpec, CapabilityProfile, JsonHttpFuture, JsonHttpRequest,
    JsonHttpResponse, JsonHttpTransport, ModelClient, ModelClientError, ModelProviderInfo,
    ModelProviderKind, ModelProviderRegistry, ModelSessionConfig, OpenAiCompatibleModelClient,
    OpenAiResponsesModelClient, WireApi, DEFAULT_MODEL_MAX_RETRIES,
    DEFAULT_MODEL_RESPONSE_HEADERS_TIMEOUT_MS, DEFAULT_MODEL_RETRY_BACKOFF_MS,
};
use centaeris_core::runtime::contracts::{
    current_timestamp_ms, new_turn_id, AgentRunInterventionV1, RuntimeAgentRunIdentityV1,
    RuntimeAwaitJobCheckpointV1,
};
use centaeris_core::runtime::event::RuntimeEventProjection;
use centaeris_core::runtime::projection::{
    headless_transcript_lines_from_stream_items, project_turn_update, HeadlessTranscriptLine,
};
use centaeris_core::runtime::subagent::{
    cancel_inheriting_subagent_jobs_async, cancel_subagent_run_job_async,
    load_subagent_work_packet_async, subagent_work_packet_runtime_binding,
    CancelSubagentRunJobRequest, SubagentWorkPacketRuntimeBindingV1,
};
use centaeris_core::runtime::{
    build_subagent_scheduler_runtime_event, completed_turn_projection_from_result,
    persist_answer_now_requested_fact,
    persist_subagent_result_projection_from_scheduler_events_async, AgentRunRequest,
    AgentRunResumeIntent, AgentRunStop, AgentRuntime, AgentRuntimeConfig,
    AnswerNowEnqueueDisposition, ModelRequestPurposeV1, QueryLifecycleHookRuntime,
    ToolConcurrencyCoordinator, ToolSafePoint, TurnCommitReceipt, TurnControl, TurnUpdate,
};
use centaeris_core::session::manager::SessionManager;
use centaeris_core::session::reliability::ParentRunSubagentScope;
use centaeris_core::session::store::RuntimeStoreActor;
use centaeris_core::tool::layer::{FileMutationCommitPort, FileMutationCommitRequest, ToolLayer};
use centaeris_core::tool::{DynamicToolRegistry, ModelToolChoice};
use serde::{Deserialize, Serialize};
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::collections::{HashMap, HashSet};
use std::fmt::{Display, Formatter};
use std::ops::ControlFlow;
use std::panic::AssertUnwindSafe;
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicU64, Ordering};
use std::sync::{Arc, Mutex, OnceLock, Weak};
use std::time::Instant;

static AGENT_RUN_COUNTER: AtomicU64 = AtomicU64::new(1);
static AGENT_RUNTIME_STORE_ACTOR: OnceLock<Mutex<Option<AgentRuntimeStoreActorState>>> =
    OnceLock::new();
static RUNTIME_STORE_ADMISSION: OnceLock<Mutex<HashMap<PathBuf, Weak<tokio::sync::Semaphore>>>> =
    OnceLock::new();
#[cfg(feature = "native-job-store")]
static AGENT_RUNTIME_JOB_STORE: OnceLock<
    Mutex<Option<(PathBuf, centaeris_runtime_sqlite::job_store::SqliteJobStore)>>,
> = OnceLock::new();
static SESSION_PROMPT_OPERATION_LOCK: OnceLock<Mutex<()>> = OnceLock::new();
const SESSION_PROMPT_METHOD: &str = "session/prompt";

pub(crate) fn lock_prompt_admission() -> Result<std::sync::MutexGuard<'static, ()>, String> {
    SESSION_PROMPT_OPERATION_LOCK
        .get_or_init(|| Mutex::new(()))
        .lock()
        .map_err(|_| "session prompt operation lock poisoned".to_string())
}
const RUNTIME_JOB_WAIT_POLL_MS: u64 = 500;
// Preserve the original Actor's 128 queued + one executing accepted work,
// shared by snapshot Actor and native Job operations for this database.
const RUNTIME_STORE_ACCEPTED_WORK_LIMIT: usize = 129;
const LIVE_TEXT_FLUSH_INTERVAL_MS: u64 = 75;

#[derive(Clone)]
struct AgentRuntimeStoreActorState {
    db_path: PathBuf,
    actor: RuntimeStoreActor,
    #[cfg(feature = "native-job-store")]
    admission: Arc<tokio::sync::Semaphore>,
}

pub(crate) type LocalJobStore = Arc<dyn centaeris_core::session::store::AsyncJobStorePort>;

pub(crate) fn agent_runtime_job_store() -> Result<LocalJobStore, String> {
    #[cfg(feature = "native-job-store")]
    {
        Ok(Arc::new(native_job_store_handle()?))
    }
    #[cfg(not(feature = "native-job-store"))]
    {
        Ok(Arc::new(agent_runtime_store_actor()?))
    }
}

#[cfg(feature = "native-job-store")]
pub(crate) fn native_job_store_handle(
) -> Result<centaeris_runtime_sqlite::job_store::SqliteJobStore, String> {
    let path = agent_runtime_store_db_path();
    let actor_state = agent_runtime_store_actor_state()?;
    let cache = AGENT_RUNTIME_JOB_STORE.get_or_init(|| Mutex::new(None));
    let mut cache = cache
        .lock()
        .map_err(|_| "local Job store owner lock poisoned")?;
    if let Some((current, jobs)) = cache.as_ref() {
        if current == &path {
            return Ok(jobs.clone());
        }
    }
    let snapshots = SqliteRuntimeStore::new(&path)?;
    let jobs = snapshots
        .job_store_with_admission(RUNTIME_STORE_ACCEPTED_WORK_LIMIT, actor_state.admission)
        .map_err(|error| error.diagnostic_message())?;
    *cache = Some((path, jobs.clone()));
    Ok(jobs)
}

#[cfg(feature = "native-job-store")]
pub(crate) async fn close_storage_owners() -> Result<(), String> {
    let path = agent_runtime_store_db_path();
    let jobs = AGENT_RUNTIME_JOB_STORE
        .get()
        .map(|cache| {
            cache
                .lock()
                .map_err(|_| "local Job store owner lock poisoned")
                .map(|owner| {
                    owner
                        .as_ref()
                        .filter(|(p, _)| p == &path)
                        .map(|(_, jobs)| jobs.clone())
                })
        })
        .transpose()?
        .flatten();
    let snapshots = AGENT_RUNTIME_STORE_ACTOR
        .get()
        .map(|cache| {
            cache
                .lock()
                .map_err(|_| "runtime store actor owner lock poisoned")
                .map(|owner| {
                    owner
                        .as_ref()
                        .filter(|state| state.db_path == path)
                        .map(|state| state.actor.clone())
                })
        })
        .transpose()?
        .flatten();
    // Starting both standard close mechanisms does not depend on one caller
    // remaining alive. Their actual-work owners report completion independently.
    let (native, old) = futures::join!(
        async {
            match jobs {
                Some(jobs) => jobs.close().await,
                None => Ok(()),
            }
        },
        async {
            match snapshots {
                Some(actor) => actor.close().await.map_err(|error| error.to_string()),
                None => Ok(()),
            }
        }
    );
    native.and(old)
}

struct ActiveAgentRunRegistration {
    event_writer: EventWriter,
    agent_run_lease: AgentRunLease,
    _read_state: message_log::read_state::ActiveReadState,
}

impl Drop for ActiveAgentRunRegistration {
    fn drop(&mut self) {
        if let Err(error) = self
            .event_writer
            .finish_agent_run(self.agent_run_lease.lease_id.as_str())
        {
            eprintln!("centaeris electron active agent run lease finish failed: {error}");
        }
    }
}

struct LiveTextAccumulator {
    reasoning: Option<serde_json::Value>,
    revision: u64,
    key: LiveTextJournalKey,
    journal_root: PathBuf,
    journal: Option<LiveTextJournal>,
    pending_operations: Vec<LiveTextOperation>,
    content: String,
    last_flush: Option<Instant>,
}

impl LiveTextAccumulator {
    fn new(session_id: String, turn_id: String, agent_run_id: String) -> Self {
        Self {
            reasoning: None,
            revision: 0,
            key: LiveTextJournalKey {
                session_id,
                turn_id,
                agent_run_id,
            },
            journal_root: user_data_layout::runtime_live_text_journal_dir_path(),
            journal: None,
            pending_operations: Vec::new(),
            content: String::new(),
            last_flush: None,
        }
    }

    fn push(&mut self, payload: serde_json::Value) -> Result<Vec<serde_json::Value>, String> {
        let operation = live_text_operation_from_payload(&payload)?;
        match operation {
            LiveTextOperation::Revision { .. } => {
                return Err("revision is owned by the live accumulator".to_string())
            }
            LiveTextOperation::Reasoning { text } => {
                let value: serde_json::Value =
                    serde_json::from_str(&text).map_err(|error| error.to_string())?;
                self.reasoning = (!value.is_null()).then_some(value);
                self.pending_operations
                    .push(LiveTextOperation::Reasoning { text });
            }
            LiveTextOperation::Append { text } => {
                self.content.push_str(text.as_str());
                if let Some(LiveTextOperation::Append { text: pending }) =
                    self.pending_operations.last_mut()
                {
                    pending.push_str(text.as_str());
                } else {
                    self.pending_operations
                        .push(LiveTextOperation::Append { text });
                }
            }
            LiveTextOperation::Replace { text } => {
                self.content = text.clone();
                self.pending_operations.clear();
                self.pending_operations
                    .push(LiveTextOperation::Replace { text });
                self.pending_operations.push(LiveTextOperation::Reasoning {
                    text: serde_json::to_string(&self.reasoning)
                        .map_err(|error| error.to_string())?,
                });
            }
        }
        if self.last_flush.is_none_or(|last_flush| {
            last_flush.elapsed().as_millis() >= LIVE_TEXT_FLUSH_INTERVAL_MS as u128
        }) {
            return self.flush();
        }
        Ok(Vec::new())
    }

    fn begin_model_request(
        &mut self,
        turn_id: &str,
        initial_content: &str,
    ) -> Result<Vec<serde_json::Value>, String> {
        let turn_id = required_string(turn_id, "turnId")?;
        if self.key.turn_id == turn_id {
            if self.content != initial_content {
                return Err("duplicate model request start changed initialContent".to_string());
            }
            return Ok(Vec::new());
        }
        let payloads = self.flush()?;
        let key = LiveTextJournalKey {
            turn_id,
            ..self.key.clone()
        };
        if initial_content.is_empty() {
            self.seal()?;
        } else {
            let revision = self
                .revision
                .checked_add(1)
                .ok_or_else(|| "live revision exhausted".to_string())?;
            if let Some(journal) = &mut self.journal {
                journal.rollover(&key.turn_id, initial_content, revision)?;
            } else {
                self.journal = Some(LiveTextJournal::create_seeded(
                    &self.journal_root,
                    key.clone(),
                    initial_content,
                    revision,
                )?);
            }
            self.revision = revision;
        }
        self.key = key;
        self.reasoning = None;
        self.content = initial_content.to_string();
        self.last_flush = None;
        Ok(payloads)
    }

    fn flush(&mut self) -> Result<Vec<serde_json::Value>, String> {
        if self.pending_operations.is_empty() {
            return Ok(Vec::new());
        }
        if self.journal.is_none() {
            self.journal = Some(LiveTextJournal::create(
                self.journal_root.as_path(),
                self.key.clone(),
            )?);
        }
        self.revision = self
            .revision
            .checked_add(1)
            .ok_or_else(|| "live revision exhausted".to_string())?;
        self.pending_operations.push(LiveTextOperation::Revision {
            text: self.revision.to_string(),
        });
        self.journal
            .as_mut()
            .expect("live text journal is initialized")
            .append(self.pending_operations.as_slice())?;
        self.pending_operations.clear();
        self.last_flush = Some(Instant::now());
        Ok(vec![
            centaeris_core::runtime::projection::project_live_model_snapshot(
                self.key.session_id.clone(),
                self.key.turn_id.clone(),
                self.revision,
                self.content.clone(),
                self.reasoning.clone(),
            )?,
        ])
    }

    fn content(&self) -> &str {
        self.content.as_str()
    }

    fn turn_id(&self) -> &str {
        self.key.turn_id.as_str()
    }

    fn seal(&mut self) -> Result<(), String> {
        if let Some(journal) = self.journal.take() {
            journal.seal()?;
        }
        Ok(())
    }
}

fn is_live_text_payload(payload: &serde_json::Value) -> bool {
    matches!(
        payload
            .get("event")
            .and_then(|event| event.get("type"))
            .and_then(serde_json::Value::as_str),
        Some("ModelTextDelta" | "ModelTextReplace")
    ) || payload
        .get("event")
        .is_some_and(|event| event["type"] == "Reasoning" && event["status"] == "streaming")
}

fn live_text_operation_from_payload(
    payload: &serde_json::Value,
) -> Result<LiveTextOperation, String> {
    let event = payload
        .get("event")
        .ok_or_else(|| "live text payload is missing event".to_string())?;
    let event_type = event
        .get("type")
        .and_then(serde_json::Value::as_str)
        .ok_or_else(|| "live text payload is missing event.type".to_string())?;
    let body = event
        .get("payload")
        .ok_or_else(|| "live text payload is missing event.payload".to_string())?;
    match event_type {
        "Reasoning" => Ok(LiveTextOperation::Reasoning { text: serde_json::to_string(&serde_json::json!({"blockId":body["blockId"],"requestId":body["requestId"],"text":body["text"]})).map_err(|error| error.to_string())? }),
        "ModelTextDelta" => Ok(LiveTextOperation::Append {
            text: body
                .get("delta")
                .and_then(serde_json::Value::as_str)
                .ok_or_else(|| "ModelTextDelta is missing payload.delta".to_string())?
                .to_string(),
        }),
        "ModelTextReplace" => Ok(LiveTextOperation::Replace {
            text: body
                .get("content")
                .and_then(serde_json::Value::as_str)
                .ok_or_else(|| "ModelTextReplace is missing payload.content".to_string())?
                .to_string(),
        }),
        other => Err(format!("unsupported live text event type: {other}")),
    }
}

fn active_agent_run_for_cancel(
    event_writer: &EventWriter,
    request: &agent_runs::AgentRunCancelRequest,
) -> Result<Option<ActiveAgentRun>, String> {
    if let Some(agent_run_id) = request
        .agent_run_id
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
    {
        return event_writer.active_agent_run(agent_run_id);
    }
    let Some(session_id) = request
        .session_id
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
    else {
        return Ok(None);
    };
    event_writer.active_agent_run_for_session(session_id)
}

fn request_active_agent_run_cancellation(
    active: &ActiveAgentRun,
    request: agent_runs::AgentRunCancelRequest,
    reason: &str,
) -> Result<agent_runs::AgentRunCancelResponse, String> {
    active.close_with_cancellation(reason, || agent_runs::request_cancel(request))
}

pub(crate) fn cancel_agent_run(
    event_writer: EventWriter,
    request: agent_runs::AgentRunCancelRequest,
) -> Result<agent_runs::AgentRunCancelResponse, String> {
    cancel_agent_run_with_children(event_writer, request, true)
}

fn cancel_agent_run_with_children(
    event_writer: EventWriter,
    request: agent_runs::AgentRunCancelRequest,
    cancel_children: bool,
) -> Result<agent_runs::AgentRunCancelResponse, String> {
    let active = active_agent_run_for_cancel(&event_writer, &request)?;
    let reason = request
        .reason
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .unwrap_or("user_cancelled")
        .to_string();
    let terminal_was_committed = active.is_none();
    let response = if let Some(active) = active {
        request_active_agent_run_cancellation(&active, request, reason.as_str())?
    } else {
        cancel_agent_run_after_tool_closure(request)?
    };
    if response.cancel_accepted {
        let agent_run = response
            .agent_run
            .as_ref()
            .ok_or_else(|| "accepted AgentRun cancellation has no Run identity".to_string())?;
        if terminal_was_committed {
            emit_agent_run_terminal_payload(&event_writer, agent_run)?;
        }
        if cancel_children {
            schedule_child_job_cancellation(
                event_writer,
                agent_run.session_id.clone(),
                agent_run.agent_run_id.clone(),
                reason,
            )?;
        }
    }
    Ok(response)
}

#[cfg(feature = "native-job-store")]
pub(crate) fn cancel_session_execution_for_deletion(
    event_writer: &EventWriter,
    session: &str,
) -> Result<(), String> {
    cancel_agent_run_with_children(
        event_writer.clone(),
        agent_runs::AgentRunCancelRequest {
            agent_run_id: None,
            session_id: Some(session.into()),
            reason: Some("session_deleted".into()),
        },
        false,
    )
    .map(|_| ())
}

fn cancel_agent_run_after_tool_closure(
    request: agent_runs::AgentRunCancelRequest,
) -> Result<agent_runs::AgentRunCancelResponse, String> {
    let agent_run = match request.agent_run_id.as_deref() {
        Some(agent_run_id) => message_log::project_agent_run(agent_run_id)?,
        None => {
            let session_id = request
                .session_id
                .as_deref()
                .map(str::trim)
                .filter(|value| !value.is_empty());
            let mut matches = crate::session_catalog::runs(session_id, None, true)?
                .into_iter()
                .filter(|run| {
                    session_id.is_some_and(|value| run.session_id == value)
                        && matches!(run.status.as_str(), "running" | "stalled")
                });
            let first = matches.next();
            if matches.next().is_some() {
                return Err("active AgentRun is ambiguous for Session cancellation".to_string());
            }
            first
        }
    };
    if let Some(agent_run) =
        agent_run.filter(|run| matches!(run.status.as_str(), "running" | "stalled"))
    {
        close_incomplete_tool_calls(&agent_run)?;
    }
    agent_runs::cancel(request)
}

fn close_incomplete_tool_calls(agent_run: &message_log::ProjectedAgentRun) -> Result<(), String> {
    close_interrupted_question(agent_run)?;
    let incomplete = message_log::project_incomplete_tool_calls(
        agent_run.session_id.as_str(),
        agent_run.agent_run_id.as_str(),
    )?;
    if incomplete.is_empty() {
        return Ok(());
    }
    let store = agent_runtime_store_actor()?;
    for pending in incomplete {
        let result = AgentRuntime::<RuntimeStoreActor>::recover_incomplete_session_tool_call(
            &store,
            agent_run.session_id.as_str(),
            pending.turn_id.as_str(),
            agent_run.agent_run_id.as_str(),
            &pending.call,
            pending.recorded_at_ms,
        )?;
        message_log::append_tool_result(
            agent_run.session_id.as_str(),
            pending.turn_id.as_str(),
            agent_run.agent_run_id.as_str(),
            &pending.call,
            &result,
        )?;
    }
    Ok(())
}

// A crashed client cannot resume its input channel. Commit the original question and
// its terminal receipt before consuming the wait so restart can replay either step.
fn close_interrupted_question(agent_run: &message_log::ProjectedAgentRun) -> Result<(), String> {
    use centaeris_core::runtime::question::{
        load_question_response, terminal_question_consumption, terminal_question_records,
        QuestionCheckpoint,
    };
    use centaeris_core::session::store::{RuntimeStore, RuntimeStoreTransactionPort};
    // Startup can reconcile interrupted Runs before the Tokio actor is available.
    let path = agent_runtime_store_db_path();
    if !path.try_exists().map_err(|e| e.to_string())? {
        return Ok(());
    }
    let store = SqliteRuntimeStore::new(&path)?;
    let session_id = &agent_run.session_id;
    let run_id = &agent_run.agent_run_id;
    let Some(checkpoint) = RuntimeStore::load_question_checkpoint(&store, session_id, run_id)
        .map_err(|error| error.to_string())?
    else {
        return Ok(());
    };
    let cwd = agent_run
        .cwd
        .as_deref()
        .ok_or("missing question owner cwd")?;
    let digest = native_agent_run_identity(run_id, session_id, std::path::Path::new(cwd))?
        .authorization_digest;
    let wait = QuestionCheckpoint::for_owner(&checkpoint, session_id, run_id, &digest)?;
    let response = load_question_response(&store, session_id, &wait)?;
    let at_ms = response
        .as_ref()
        .map(|(_, at)| *at)
        .unwrap_or_else(current_timestamp_ms);
    let reply = response.as_ref().map(|(value, _)| value);
    let records =
        terminal_question_records(&checkpoint, session_id, run_id, &digest, at_ms, reply)?;
    let consume =
        terminal_question_consumption(&checkpoint, session_id, run_id, &digest, at_ms, reply)?;
    message_log::append_interrupted_question(session_id, records)?;
    RuntimeStoreTransactionPort::consume_wait_checkpoint(&store, consume)
}

pub(crate) fn stop_agent_run_after_tool_closure(
    agent_run: &message_log::ProjectedAgentRun,
    reason_type: &str,
    reason: &str,
) -> Result<agent_runs::AgentRunSummary, String> {
    let current = message_log::project_agent_run(&agent_run.agent_run_id)?
        .ok_or_else(|| format!("AgentRun not found: {}", agent_run.agent_run_id))?;
    if !matches!(current.status.as_str(), "running" | "stalled") {
        return Ok(agent_runs::into_summary(&current));
    }
    close_incomplete_tool_calls(&current)?;
    let updated = message_log::append_agent_run_terminal(
        &current.session_id,
        &current.turn_id,
        &current.agent_run_id,
        reason_type,
        Some(reason),
        current_timestamp_ms(),
    )?;
    Ok(agent_runs::into_summary(&updated))
}

fn recover_incomplete_tool_calls_before_new_turn(session_id: &str) -> Result<(), String> {
    for agent_run in message_log::verified_session_agent_runs(session_id)?
        .into_iter()
        .filter(|agent_run| {
            agent_run.session_id == session_id
                && matches!(agent_run.status.as_str(), "running" | "stalled")
        })
    {
        if message_log::project_incomplete_tool_calls(session_id, agent_run.agent_run_id.as_str())?
            .is_empty()
        {
            continue;
        }
        close_incomplete_tool_calls(&agent_run)?;
        let _ = agent_runs::fail_agent_run(
            agent_run.agent_run_id.as_str(),
            session_id,
            agent_run.turn_id.as_str(),
            "Recovered incomplete ToolCall before new user turn",
        )?;
    }
    Ok(())
}

pub(crate) fn close_incomplete_tool_calls_for_agent_run(
    session_id: &str,
    agent_run_id: &str,
) -> Result<(), String> {
    let agent_run = message_log::project_agent_run(agent_run_id)?
        .ok_or_else(|| format!("AgentRun not found: {agent_run_id}"))?;
    if agent_run.session_id != session_id {
        return Err(format!("AgentRun sessionId mismatch: {agent_run_id}"));
    }
    close_incomplete_tool_calls(&agent_run)
}

fn schedule_child_job_cancellation(
    event_writer: EventWriter,
    session_id: String,
    agent_run_id: String,
    reason: String,
) -> Result<(), String> {
    let binding = sessions::agent_runtime_binding(session_id.as_str())?;
    let store = agent_runtime_job_store()?;
    let snapshots = agent_runtime_store_actor()?;
    #[cfg(feature = "native-job-store")]
    let _work = event_writer.begin_background_work(
        binding
            .as_ref()
            .map(|(parent, _)| parent.as_str())
            .unwrap_or(&session_id),
    )?;
    tokio::runtime::Handle::try_current()
        .map_err(|error| format!("Agent cancellation requires Tokio runtime: {error}"))?
        .spawn(async move {
            #[cfg(feature = "native-job-store")]
            let _work = _work;
            let cancellation = async {
                let (parent_session_id, events) =
                    if let Some((parent_session_id, _origin_job_id)) = binding {
                        let event = cancel_subagent_run_job_async(
                            store.as_ref(),
                            CancelSubagentRunJobRequest {
                                job_id: agent_run_id,
                                reason,
                                cancelled_at_ms: current_timestamp_ms(),
                            },
                        )
                        .await
                        .map_err(|error| error.diagnostic_message())?;
                        (parent_session_id, vec![event])
                    } else {
                        let events = cancel_inheriting_subagent_jobs_async(
                            store.as_ref(),
                            ParentRunSubagentScope {
                                session_id: session_id.clone(),
                                agent_run_id,
                            },
                            current_timestamp_ms(),
                        )
                        .await
                        .map_err(|error| error.diagnostic_message())?;
                        (session_id, events)
                    };
                persist_subagent_result_projection_from_scheduler_events_async(
                    &snapshots,
                    store.as_ref(),
                    parent_session_id.as_str(),
                    events.as_slice(),
                )
                .await
                .map_err(|error| error.diagnostic_message())?;
                for event in events {
                    let job = store
                        .get_runtime_job(event.job_id.as_str())
                        .await
                        .map_err(|error| error.diagnostic_message())?
                        .ok_or_else(|| {
                            format!("cancelled Agent runtime job missing: {}", event.job_id)
                        })?;
                    let packet = load_subagent_work_packet_async(store.as_ref(), &job)
                        .await
                        .map_err(|error| error.diagnostic_message())?;
                    let binding = subagent_work_packet_runtime_binding(&packet, &job)?;
                    let bridge = build_subagent_scheduler_runtime_event(
                        parent_session_id.as_str(),
                        event.parent_turn_id.as_str(),
                        &event,
                    );
                    emit_background_turn_update_blocking(
                        &event_writer,
                        binding.parent_agent_run_id.as_str(),
                        parent_session_id.as_str(),
                        TurnUpdate::RuntimeEvent { event: bridge },
                    )?;
                }
                Ok::<(), String>(())
            }
            .await;
            if let Err(error) = cancellation {
                eprintln!("centaeris Agent cancellation failed: {error}");
            }
        });
    Ok(())
}

struct ElectronFileMutationCommitPort {
    session_id: String,
    turn_id: String,
    agent_run_id: String,
}

pub(crate) fn file_mutation_commit_port(
    session_id: &str,
    turn_id: &str,
    agent_run_id: &str,
) -> Arc<dyn FileMutationCommitPort + Send + Sync> {
    Arc::new(ElectronFileMutationCommitPort {
        session_id: session_id.to_string(),
        turn_id: turn_id.to_string(),
        agent_run_id: agent_run_id.to_string(),
    })
}

impl FileMutationCommitPort for ElectronFileMutationCommitPort {
    fn commit_file_mutation(&self, request: FileMutationCommitRequest) -> Result<(), String> {
        let tool_name = request.tool_name.clone();
        let tool_call_id = request.tool_call_id.clone();
        let file_fact = serde_json::json!({
                "schema": "file_mutation_pre_apply_fact_v1",
                "toolName": tool_name,
                "toolCallId": tool_call_id,
                "operation": request.operation,
                "path": request.path,
                "targetPath": request.target_path,
                "previousFileHash": request.previous_file_hash,
                "readSnapshotHash": request.read_snapshot_hash,
                "fileHash": request.file_hash,
                "bytesWritten": request.bytes_written,
                "addedLines": request.added_lines,
                "removedLines": request.removed_lines,
                "sessionId": request.session_id,
                "executionOwner": request.execution_owner,
        });
        append_file_mutation_pre_apply_fact_blocking(
            self.agent_run_id.clone(),
            self.session_id.clone(),
            self.turn_id.clone(),
            file_fact,
        )
        .map_err(|error| format!("file mutation commit append failed: {error}"))?;
        Ok(())
    }
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
#[serde(deny_unknown_fields)]
pub(crate) struct TranscriptProjectionRequest {
    pub(crate) stream_items: Vec<serde_json::Value>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
#[serde(deny_unknown_fields)]
pub struct AgentInputRequest {
    pub operation_id: operation_receipts::OperationId,
    pub session_id: Option<String>,
    pub message: String,
    pub tail_policy: Option<String>,
    pub rewrite_target_message_id: Option<String>,
    pub rewrite_expected_tail_message_id: Option<String>,
    pub auto_continue_after_resume_wait: Option<bool>,
    #[serde(default)]
    pub attachments: Vec<crate::local_attachments::LocalImageInputRequest>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
#[serde(deny_unknown_fields)]
pub(crate) struct AgentSupplementRequest {
    pub(crate) session_id: String,
    pub(crate) agent_run_id: String,
    pub(crate) message: String,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase")]
#[serde(deny_unknown_fields)]
pub(crate) struct AgentQuestionAnswerRequest {
    pub(crate) session_id: Option<String>,
    pub(crate) question_id: String,
    pub(crate) answers: Option<Vec<String>>,
    pub(crate) answer_text: Option<String>,
    pub(crate) auto_continue_after_resume_wait: Option<bool>,
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct AgentContextCompactRequest {
    pub(crate) session_id: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct TranscriptProjectionResponse {
    pub(crate) lines: Vec<HeadlessTranscriptLine>,
}

pub(crate) fn project_session_events_to_transcript(
    request: TranscriptProjectionRequest,
) -> TranscriptProjectionResponse {
    TranscriptProjectionResponse {
        lines: headless_transcript_lines_from_stream_items(request.stream_items.as_slice()),
    }
}

#[derive(Debug)]
pub(crate) struct AgentInputCommandError {
    code: &'static str,
    message: String,
}

impl AgentInputCommandError {
    pub(crate) fn code(&self) -> &'static str {
        self.code
    }

    pub(crate) fn message(&self) -> &str {
        self.message.as_str()
    }

    fn failed(message: impl Into<String>) -> Self {
        Self {
            code: "session_prompt_failed",
            message: message.into(),
        }
    }

    fn conflict(operation_id: &str) -> Self {
        Self {
            code: "operation_id_conflict",
            message: format!(
                "operationId was already used for a different {SESSION_PROMPT_METHOD} request: {operation_id}"
            ),
        }
    }
}

impl Display for AgentInputCommandError {
    fn fmt(&self, formatter: &mut Formatter<'_>) -> std::fmt::Result {
        formatter.write_str(self.message.as_str())
    }
}

impl std::error::Error for AgentInputCommandError {}

impl From<String> for AgentInputCommandError {
    fn from(message: String) -> Self {
        Self::failed(message)
    }
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct CanonicalAgentInputRequest<'a> {
    session_id: &'a str,
    message: &'a str,
    tail_policy: &'a str,
    rewrite_target_message_id: Option<&'a str>,
    rewrite_expected_tail_message_id: Option<&'a str>,
    auto_continue_after_resume_wait: Option<bool>,
    attachments: Vec<CanonicalLocalImageInputRequest<'a>>,
    #[serde(skip_serializing_if = "Option::is_none")]
    scheduled_model: Option<&'a crate::schedules::ModelSelection>,
}

#[derive(Serialize)]
#[serde(rename_all = "camelCase")]
struct CanonicalLocalImageInputRequest<'a> {
    placeholder: &'a str,
    local_path: &'a str,
}

pub(crate) fn input(
    event_writer: EventWriter,
    request: AgentInputRequest,
) -> Result<AgentInputResponse, AgentInputCommandError> {
    input_with_origin(event_writer, request, None, true)
}

pub(crate) fn input_from_process_completion(
    event_writer: EventWriter,
    request: AgentInputRequest,
) -> Result<AgentInputResponse, AgentInputCommandError> {
    input_with_origin(event_writer, request, None, false)
}

pub(crate) fn input_with_model(
    event_writer: EventWriter,
    request: AgentInputRequest,
    scheduled_model: Option<crate::schedules::ModelSelection>,
) -> Result<AgentInputResponse, AgentInputCommandError> {
    input_with_origin(event_writer, request, scheduled_model, false)
}

fn input_with_origin(
    event_writer: EventWriter,
    request: AgentInputRequest,
    scheduled_model: Option<crate::schedules::ModelSelection>,
    external_user_prompt: bool,
) -> Result<AgentInputResponse, AgentInputCommandError> {
    let session_id = normalize_session_id(request.session_id.as_deref());
    let _session_writer = event_writer.require_session_writer(&session_id)?;
    let message = required_string(request.message.as_str(), "message")?;
    let rewrite_last_user_input = rewrite_last_user_input_from_request(&request)?;
    if rewrite_last_user_input.is_some() && !request.attachments.is_empty() {
        return Err(AgentInputCommandError::failed(
            "rewriteLastUser does not support input images",
        ));
    }
    let tail_policy = if rewrite_last_user_input.is_some() {
        "rewriteLastUser"
    } else {
        "append"
    };
    let canonical = CanonicalAgentInputRequest {
        scheduled_model: scheduled_model.as_ref(),
        session_id: session_id.as_str(),
        message: message.as_str(),
        tail_policy,
        rewrite_target_message_id: rewrite_last_user_input
            .as_ref()
            .map(|rewrite| rewrite.target_chat_message_id.as_str()),
        rewrite_expected_tail_message_id: rewrite_last_user_input
            .as_ref()
            .map(|rewrite| rewrite.expected_tail_chat_message_id.as_str()),
        auto_continue_after_resume_wait: request.auto_continue_after_resume_wait,
        attachments: request
            .attachments
            .iter()
            .map(|attachment| CanonicalLocalImageInputRequest {
                placeholder: attachment.placeholder.as_str(),
                local_path: attachment.local_path.as_str(),
            })
            .collect(),
    };
    let request_digest = operation_receipts::request_digest(&canonical)?;
    let expected_response = AgentInputResponse {
        session_id: session_id.clone(),
        agent_run_id: operation_receipts::deterministic_identity(
            "agent-run-",
            SESSION_PROMPT_METHOD,
            request.operation_id.as_str(),
        ),
        turn_id: operation_receipts::deterministic_identity(
            "turn-",
            SESSION_PROMPT_METHOD,
            request.operation_id.as_str(),
        ),
        stream_items: Vec::new(),
    };
    let _guard = lock_prompt_admission()?;
    let _receipt_lock = crate::local_host::lock_profile_file("prompt-receipts", false)?;
    if let Some(receipt) =
        operation_receipts::read(SESSION_PROMPT_METHOD, request.operation_id.as_str())?
    {
        if receipt.request_digest != request_digest {
            return Err(AgentInputCommandError::conflict(
                request.operation_id.as_str(),
            ));
        }
        let response =
            serde_json::from_value::<AgentInputResponse>(receipt.result).map_err(|error| {
                AgentInputCommandError::failed(format!(
                    "decode persisted session/prompt result failed: {error}"
                ))
            })?;
        if response != expected_response {
            return Err(AgentInputCommandError::failed(
                "persisted session/prompt result identity mismatch",
            ));
        }
        if message_log::project_agent_run(response.agent_run_id.as_str())?.is_some() {
            return Ok(response);
        }
        return start_agent_input_from_receipt(
            event_writer,
            request,
            response,
            message,
            rewrite_last_user_input,
            scheduled_model,
        );
    }
    let response = expected_response;
    operation_receipts::write_prompt(
        request.operation_id.as_str(),
        request_digest,
        serde_json::to_value(&response).map_err(|error| {
            AgentInputCommandError::failed(format!(
                "serialize session/prompt receipt result failed: {error}"
            ))
        })?,
        external_user_prompt,
    )?;
    start_agent_input_from_receipt(
        event_writer,
        request,
        response,
        message,
        rewrite_last_user_input,
        scheduled_model,
    )
}

fn start_agent_input_from_receipt(
    event_writer: EventWriter,
    request: AgentInputRequest,
    response: AgentInputResponse,
    message: String,
    rewrite_last_user_input: Option<RewriteLastUserInput>,
    scheduled_model: Option<crate::schedules::ModelSelection>,
) -> Result<AgentInputResponse, AgentInputCommandError> {
    let agent_run = start_agent_run(StartAgentRunRequest {
        scheduled_model,
        event_writer,
        session_id: response.session_id.clone(),
        message,
        rewrite_last_user_input,
        auto_continue_after_resume_wait: request.auto_continue_after_resume_wait,
        resume_from_turn_id: None,
        attachments: request.attachments,
        requested_agent_run_id: Some(response.agent_run_id.clone()),
        requested_turn_id: Some(response.turn_id.clone()),
    })?;
    if agent_run.agent_run_id != response.agent_run_id || agent_run.turn_id != response.turn_id {
        return Err(AgentInputCommandError::failed(
            "session/prompt started with identities that differ from its durable receipt",
        ));
    }
    Ok(response)
}

pub(crate) async fn compact_context(
    event_writer: EventWriter,
    request: AgentContextCompactRequest,
) -> Result<AgentContextCompactResponse, String> {
    let session_id = required_string(request.session_id.as_str(), "sessionId")?;
    let (agent_run_id, source_sequence, source_generation) = {
        let _guard = lock_prompt_admission()?;
        if event_writer
            .active_agent_run_for_session(session_id.as_str())?
            .is_some()
        {
            return Err("cannot compact context while an AgentRun is active".to_string());
        }
        let agent_runs = message_log::project_session_agent_runs(session_id.as_str())?;
        let agent_run_id = agent_runs
            .iter()
            .max_by_key(|run| run.updated_at_ms)
            .map(|run| run.agent_run_id.clone())
            .ok_or_else(|| "context compaction requires an existing AgentRun".to_string())?;
        let (recovery, sequence, generation) =
            message_log::restore_runtime_recovery_with_sequence(session_id.as_str())?;
        let committed = SessionManager::new(agent_runtime_store_actor()?)
            .save_recovered_session_owned(recovery.snapshot, recovery.retired_message_ids)?;
        require_runtime_snapshot_checkpoint(
            session_id.as_str(),
            &committed,
            sequence,
            &generation,
        )?;
        (agent_run_id, sequence, generation)
    };
    let expected_sequence = Mutex::new(source_sequence);
    let turn_id = new_turn_id();
    let runtime_config = runtime_config::get(runtime_config::AgentRuntimeConfigGetRequest {})?;
    let agent_runtime = resolve_agent_runtime(session_id.as_str())?;
    let store = agent_runtime_store_actor()?;
    let identity = native_agent_run_identity(
        agent_run_id.as_str(),
        session_id.as_str(),
        agent_runtime.cwd.as_path(),
    )?;
    let engine_config = agent_runtime_config(&runtime_config, None)?;
    let runtime = build_agent_runtime(AgentRuntimeBuildRequest {
        store,
        session_id: session_id.clone(),
        tool_concurrency: event_writer
            .tool_concurrency_for_session(&session_id, engine_config.tool_parallelism)?,
        cwd: agent_runtime.cwd,
        execution_owner: identity.agent_run_id,
        bash_path: runtime_config.bash_path.as_deref().map(PathBuf::from),
        runtime_config: engine_config,
        native_plugin_activation: None,
        execution_cancellation_probe: None,
        file_mutation_commit_port: None,
    })?;
    let mut tool_safe_point = |safe_point: ToolSafePoint| match safe_point {
        ToolSafePoint::ModelRequestStarted(started) => {
            let mut sequence = expected_sequence
                .lock()
                .map_err(|_| "context compaction sequence lock poisoned".to_string())?;
            message_log::append_model_request_started_if_sequence(
                agent_run_id.as_str(),
                &started,
                current_timestamp_ms(),
                &mut sequence,
            )
        }
        _ => Err("manual context compaction emitted an unsupported safe point".to_string()),
    };
    let mut event_sink = |event: RuntimeEventProjection| {
        run_message_log_blocking("persist manual context compaction", || {
            let mut sequence = expected_sequence
                .lock()
                .map_err(|_| "context compaction sequence lock poisoned".to_string())?;
            message_log::append_runtime_event_fact_if_sequence(
                &event,
                agent_run_id.as_str(),
                &mut sequence,
            )
        })
    };
    let compacted = run_manual_context_compaction(
        &event_writer,
        &runtime,
        &runtime_config,
        session_id.as_str(),
        turn_id.as_str(),
        &mut tool_safe_point,
        &mut event_sink,
    )
    .await?;
    let committed = SessionManager::new(agent_runtime_store_actor()?)
        .load_session(session_id.as_str())?
        .ok_or("compacted runtime state is missing")?;
    require_runtime_snapshot_checkpoint(
        session_id.as_str(),
        &committed,
        *expected_sequence
            .lock()
            .map_err(|_| "context compaction sequence lock poisoned")?,
        &source_generation,
    )?;
    Ok(AgentContextCompactResponse {
        session_id,
        compacted,
    })
}

fn rewrite_last_user_input_from_request(
    request: &AgentInputRequest,
) -> Result<Option<RewriteLastUserInput>, String> {
    let Some(policy) = request
        .tail_policy
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
    else {
        return Ok(None);
    };
    match policy {
        "append" => Ok(None),
        "rewriteLastUser" => Ok(Some(RewriteLastUserInput {
            target_chat_message_id: required_string(
                request
                    .rewrite_target_message_id
                    .as_deref()
                    .unwrap_or_default(),
                "rewriteTargetMessageId",
            )?,
            expected_tail_chat_message_id: required_string(
                request
                    .rewrite_expected_tail_message_id
                    .as_deref()
                    .unwrap_or_default(),
                "rewriteExpectedTailMessageId",
            )?,
        })),
        other => Err(format!("unsupported tailPolicy: {other}")),
    }
}

pub(crate) fn supplement(
    event_writer: EventWriter,
    request: AgentSupplementRequest,
) -> Result<AgentSupplementResponse, String> {
    enqueue_supplement(&event_writer, request)
}

fn enqueue_supplement(
    event_writer: &EventWriter,
    request: AgentSupplementRequest,
) -> Result<AgentSupplementResponse, String> {
    let agent_run_id = required_string(request.agent_run_id.as_str(), "agentRunId")?;
    let session_id = required_string(request.session_id.as_str(), "sessionId")?;
    let message = required_string(request.message.as_str(), "message")?;
    let active = event_writer
        .active_agent_run(agent_run_id.as_str())?
        .ok_or_else(|| {
            format!(
            "turn supplement rejected: active agent run not found for agentRunId={agent_run_id}"
        )
        })?;
    if session_id != active.lease.session_id {
        return Err(format!(
            "turn supplement sessionId mismatch: expected={} actual={session_id}",
            active.lease.session_id
        ));
    }
    let queued_count = active.control.enqueue_supplement_with(message, || Ok(()))?;
    Ok(AgentSupplementResponse {
        accepted: true,
        session_id: active.lease.session_id,
        agent_run_id,
        queued_count,
    })
}

pub(crate) fn answer_now(
    event_writer: EventWriter,
    intervention: AgentRunInterventionV1,
) -> Result<AgentAnswerNowResponse, String> {
    intervention.validate()?;
    let actor_id = event_writer
        .registration()
        .map_err(|error| error.to_string())?
        .viewer_id;
    let agent_run_id = required_string(intervention.agent_run_id.as_str(), "agentRunId")?;
    let active = event_writer
        .active_agent_run(agent_run_id.as_str())?
        .ok_or_else(|| "agentRunNotActive".to_string())?;
    let store = agent_runtime_store_actor()?;
    let mut requested_event = None;
    let disposition = active
        .control
        .enqueue_answer_now_with(intervention.clone(), || {
            requested_event = Some(persist_answer_now_requested_fact(
                &store,
                active.lease.session_id.as_str(),
                active.turn_id.as_str(),
                &intervention,
                &actor_id,
            )?);
            Ok(())
        })?;
    if disposition == AnswerNowEnqueueDisposition::AlreadyConverging {
        requested_event = match persist_answer_now_requested_fact(
            &store,
            active.lease.session_id.as_str(),
            active.turn_id.as_str(),
            &intervention,
            &actor_id,
        ) {
            Ok(event) => Some(event),
            Err(error) if error == "alreadyConverging" => None,
            Err(error) => return Err(error),
        };
    }
    let _ = requested_event;
    let (accepted, disposition) = match disposition {
        AnswerNowEnqueueDisposition::Accepted => (true, "accepted"),
        AnswerNowEnqueueDisposition::AlreadyConverging => (false, "alreadyConverging"),
    };
    Ok(AgentAnswerNowResponse {
        accepted,
        disposition,
        session_id: active.lease.session_id,
        agent_run_id,
        intervention_id: intervention.intervention_id,
    })
}

pub(crate) async fn question_answer_async(
    event_writer: EventWriter,
    request: AgentQuestionAnswerRequest,
) -> Result<AgentInputResponse, String> {
    let session_id = normalize_session_id(request.session_id.as_deref());
    let question_id = required_string(request.question_id.as_str(), "questionId")?;
    let active = event_writer
        .active_agent_run_for_session(&session_id)?
        .ok_or("question is no longer active")?;
    let _writer = event_writer.require_session_writer(&session_id)?;
    let answer = question_answer_text(
        request.answers.as_deref().unwrap_or_default(),
        request.answer_text.as_deref(),
    )?;
    active
        .answer_question(
            &question_id,
            answer,
            request.auto_continue_after_resume_wait,
        )
        .await?;
    Ok(AgentInputResponse {
        session_id,
        agent_run_id: active.lease.agent_run_id,
        turn_id: active.turn_id,
        stream_items: Vec::new(),
    })
}

struct StartAgentRunRequest {
    scheduled_model: Option<crate::schedules::ModelSelection>,
    event_writer: EventWriter,
    session_id: String,
    message: String,
    rewrite_last_user_input: Option<RewriteLastUserInput>,
    auto_continue_after_resume_wait: Option<bool>,
    resume_from_turn_id: Option<String>,
    attachments: Vec<crate::local_attachments::LocalImageInputRequest>,
    requested_agent_run_id: Option<String>,
    requested_turn_id: Option<String>,
}

#[derive(Clone, Debug)]
struct RewriteLastUserInput {
    target_chat_message_id: String,
    expected_tail_chat_message_id: String,
}

struct StartedAgentRun {
    agent_run_id: String,
    turn_id: String,
}

#[derive(Clone, Debug, PartialEq, Eq)]
struct ResolvedAgentRuntime {
    cwd: PathBuf,
}

fn resolve_agent_runtime(session_id: &str) -> Result<ResolvedAgentRuntime, String> {
    let normalized_session_id = session_id.trim();
    if normalized_session_id.is_empty() {
        return Err(String::from("sessionId is required"));
    }
    let binding = sessions::runtime_binding_for_session_id(normalized_session_id)?;
    resolve_agent_runtime_from_binding(&binding)
}

fn resolve_agent_runtime_from_binding(
    binding: &sessions::AgentRuntimeBinding,
) -> Result<ResolvedAgentRuntime, String> {
    let cwd = workspaces::normalize_workspace_root_text(binding.cwd.as_str())
        .ok_or_else(|| format!("working directory is not a directory: {}", binding.cwd))?;
    Ok(ResolvedAgentRuntime {
        cwd: PathBuf::from(cwd),
    })
}

fn start_agent_run(mut request: StartAgentRunRequest) -> Result<StartedAgentRun, String> {
    let session_writer = request
        .event_writer
        .require_session_writer(&request.session_id)?;
    let agent_runtime = resolve_agent_runtime(request.session_id.as_str())?;
    let started_at_ms = current_timestamp_ms();
    let turn_id = request
        .requested_turn_id
        .clone()
        .unwrap_or_else(new_turn_id);
    let started_turn_id = turn_id.clone();
    let agent_run_id = request.requested_agent_run_id.clone().unwrap_or_else(|| {
        let sequence = AGENT_RUN_COUNTER.fetch_add(1, Ordering::Relaxed);
        format!(
            "agent-run-{started_at_ms}-{}-{sequence}",
            std::process::id()
        )
    });
    let started_agent_run_id = agent_run_id.clone();
    let handle = tokio::runtime::Handle::try_current()
        .map_err(|error| format!("session/prompt requires Tokio runtime: {error}"))?;
    let supplement_event_writer = request.event_writer.clone();
    let supplement_session_id = request.session_id.clone();
    let supplement_agent_run_id = agent_run_id.clone();
    let turn_control =
        TurnControl::new_with_supplement_materializer(Arc::new(move |turn_id, supplements| {
            let payloads = run_message_log_blocking("persist consumed turn supplements", || {
                message_log::append_turn_supplements(
                    supplement_session_id.as_str(),
                    turn_id,
                    supplement_agent_run_id.as_str(),
                    supplements,
                )
            })?;
            emit_annotated_agent_run_payloads(
                &supplement_event_writer,
                supplement_agent_run_id.as_str(),
                supplement_session_id.as_str(),
                payloads,
            )?;
            Ok(())
        }));
    let read_state = message_log::retain_active_read_state(request.session_id.as_str())?;
    let agent_run_lease = request.event_writer.start_agent_run(
        request.session_id.as_str(),
        agent_run_id.as_str(),
        turn_id.as_str(),
        turn_control.clone(),
    )?;
    let active_agent_run_registration = ActiveAgentRunRegistration {
        event_writer: request.event_writer.clone(),
        agent_run_lease,
        _read_state: read_state,
    };
    request.event_writer = request.event_writer.for_agent_run(
        active_agent_run_registration
            .agent_run_lease
            .lease_id
            .as_str(),
    )?;
    recover_incomplete_tool_calls_before_new_turn(request.session_id.as_str())?;
    restore_runtime_snapshot_from_session(request.session_id.as_str())?;
    let mut runtime_config = runtime_config::get(runtime_config::AgentRuntimeConfigGetRequest {})
        .map_err(|error| {
        persist_agent_turn_setup_error(
            request.session_id.as_str(),
            turn_id.as_str(),
            agent_run_id.as_str(),
            error,
        )
    })?;
    if let Some(selection) = &request.scheduled_model {
        selection.apply(&mut runtime_config)?;
    }
    if !request.attachments.is_empty() {
        ensure_selected_model_supports_vision(&runtime_config)?;
    }
    let attachments = crate::local_attachments::import_local_images(
        &request.attachments,
        request.message.as_str(),
    )?;
    persist_agent_run_started(
        &request,
        turn_id.as_str(),
        agent_run_id.as_str(),
        started_at_ms,
        attachments,
    )?;
    restore_runtime_snapshot_from_session(request.session_id.as_str())?;
    if request.rewrite_last_user_input.is_some() {
        agent_runs::start_agent_run(
            agent_run_id.as_str(),
            request.session_id.as_str(),
            turn_id.as_str(),
        )
        .map_err(|error| {
            persist_agent_turn_setup_error(
                request.session_id.as_str(),
                turn_id.as_str(),
                agent_run_id.as_str(),
                error,
            )
        })?;
    }
    handle.spawn(async move {
        let _session_writer = session_writer;
        let _active_agent_run_registration = active_agent_run_registration;
        let event_writer_for_error = request.event_writer.clone();
        let session_id_for_error = request.session_id.clone();
        let agent_run_id_for_error = agent_run_id.clone();
        let turn_id_for_error = turn_id.clone();
        let result = run_session_agent_run(
            request,
            agent_run_id.clone(),
            turn_id.clone(),
            runtime_config,
            agent_runtime,
            turn_control.clone(),
        )
        .await;
        if let Err(error) = result {
            let _ = emit_agent_run_payload_blocking(
                &event_writer_for_error,
                agent_run_id_for_error.as_str(),
                session_id_for_error.as_str(),
                turn_id_for_error.as_str(),
                runtime_error_stream_payload(
                    session_id_for_error.as_str(),
                    turn_id_for_error.as_str(),
                    error.as_str(),
                    "session_prompt_agent_run_failed",
                    false,
                ),
            );
            let _ = run_message_log_blocking("persist failed agent run", || {
                close_incomplete_tool_calls_for_agent_run(
                    session_id_for_error.as_str(),
                    agent_run_id_for_error.as_str(),
                )?;
                persist_agent_run_failed(
                    session_id_for_error.as_str(),
                    turn_id_for_error.as_str(),
                    agent_run_id_for_error.as_str(),
                    error.as_str(),
                )?;
                let _ = agent_runs::fail_agent_run(
                    agent_run_id_for_error.as_str(),
                    session_id_for_error.as_str(),
                    turn_id_for_error.as_str(),
                    error.as_str(),
                )?;
                Ok(())
            });
            eprintln!("centaeris electron session/prompt agent run failed: {error}");
        }
    });
    Ok(StartedAgentRun {
        agent_run_id: started_agent_run_id,
        turn_id: started_turn_id,
    })
}

fn restore_runtime_snapshot_from_session(session_id: &str) -> Result<(), String> {
    let manager = SessionManager::new(agent_runtime_store_actor()?);
    if let Some(snapshot) = manager.load_session(session_id)? {
        if let Some((snapshot, sequence, changed, generation)) =
            message_log::advance_verified_runtime_snapshot(session_id, snapshot)?
        {
            if changed {
                let committed = manager.save_session_owned(snapshot)?;
                require_runtime_snapshot_checkpoint(session_id, &committed, sequence, &generation)?;
            }
            return Ok(());
        }
    }
    let (recovery, sequence, generation) =
        message_log::restore_runtime_recovery_with_sequence(session_id)?;
    let committed =
        manager.save_recovered_session_owned(recovery.snapshot, recovery.retired_message_ids)?;
    require_runtime_snapshot_checkpoint(session_id, &committed, sequence, &generation)
}

fn require_runtime_snapshot_checkpoint(
    session_id: &str,
    snapshot: &centaeris_core::session::state::SessionStateSnapshot,
    sequence: usize,
    generation: &str,
) -> Result<(), String> {
    if message_log::bind_runtime_snapshot_checkpoint(
        session_id,
        snapshot,
        Some(sequence),
        generation,
    )? {
        Ok(())
    } else {
        Err("Session source changed during runtime reconstruction".into())
    }
}

fn persist_agent_run_started(
    request: &StartAgentRunRequest,
    turn_id: &str,
    agent_run_id: &str,
    started_at_ms: i64,
    attachments: Vec<Value>,
) -> Result<(), String> {
    if let Some(rewrite) = &request.rewrite_last_user_input {
        let result =
            message_log::rewrite_last_user_input(message_log::RewriteLastUserInputRequest {
                session_id: request.session_id.as_str(),
                target_chat_message_id: rewrite.target_chat_message_id.as_str(),
                expected_tail_chat_message_id: rewrite.expected_tail_chat_message_id.as_str(),
                new_turn_id: turn_id,
                new_agent_run_id: agent_run_id,
                new_content: request.message.as_str(),
                reason: "rewrite_last_user_input",
                at_ms: started_at_ms,
            })?;
        if result.tombstoned_count == 0 {
            return Err(String::from("rewrite did not tombstone any tail records"));
        }
    } else {
        message_log::append_agent_run_started_with_attachments(
            request.session_id.as_str(),
            turn_id,
            agent_run_id,
            request.message.as_str(),
            attachments,
            started_at_ms,
        )?;
    }
    sessions::record_session_activity(
        request.session_id.as_str(),
        Some(request.message.as_str()),
        Some(request.message.as_str()),
        started_at_ms,
    )
}

fn persist_agent_run_completed(
    session_id: &str,
    final_turn_id: &str,
    agent_run_id: &str,
    final_answer: Option<&str>,
    stop: &AgentRunStop,
) -> Result<(), String> {
    let final_answer = match final_answer {
        Some(final_answer) => final_answer,
        None if *stop == AgentRunStop::Finalized => {
            return Err(String::from(
                "finalized agent turn is missing the final assistant event",
            ));
        }
        None => "",
    };
    let completed_at_ms = current_timestamp_ms();
    let assistant = message_log::project_agent_run_assistant(session_id, agent_run_id)?
        .filter(|message| message.turn_id == final_turn_id)
        .ok_or_else(|| format!("committed final assistant message is missing: {final_turn_id}"))?;
    if assistant.id != format!("message:{final_turn_id}:assistant")
        || assistant.content != final_answer
        || assistant.status.as_deref() != Some("done")
    {
        return Err(format!(
            "committed final assistant message mismatch: {final_turn_id}"
        ));
    }
    sessions::record_session_activity(session_id, None, Some(final_answer), completed_at_ms)
}

fn persist_agent_run_failed(
    session_id: &str,
    turn_id: &str,
    agent_run_id: &str,
    error: &str,
) -> Result<(), String> {
    let failed_at_ms = current_timestamp_ms();
    let preview = match message_log::project_agent_run_assistant(session_id, agent_run_id)? {
        Some(committed) if matches!(committed.status.as_deref(), Some("done" | "error")) => {
            committed.content
        }
        Some(committed) => {
            return Err(format!(
                "committed assistant message has unsupported status: {:?}",
                committed.status
            ));
        }
        None => {
            message_log::append_assistant_message(
                session_id,
                turn_id,
                Some(agent_run_id),
                error,
                "error",
                failed_at_ms,
            )?
            .content
        }
    };
    sessions::record_session_activity(session_id, None, Some(preview.as_str()), failed_at_ms)
}

fn persist_agent_checkpoint_refs(
    session_id: &str,
    agent_run_id: &str,
    turn_receipts: &[TurnCommitReceipt],
) -> Result<(), String> {
    for receipt in turn_receipts {
        let Some(checkpoint) = receipt.checkpoint_ref.as_ref() else {
            continue;
        };
        if checkpoint.session_id != session_id {
            return Err(format!(
                "checkpoint sessionId mismatch: expected {session_id}, got {}",
                checkpoint.session_id
            ));
        }
        message_log::append_committed_checkpoint_ref(checkpoint, agent_run_id)?;
    }
    Ok(())
}

fn persist_agent_turn_setup_error(
    session_id: &str,
    turn_id: &str,
    agent_run_id: &str,
    error: String,
) -> String {
    if let Err(close_error) = close_incomplete_tool_calls_for_agent_run(session_id, agent_run_id) {
        return format!(
            "{error}; additionally failed to close incomplete tool calls: {close_error}"
        );
    }
    if let Err(message_error) =
        persist_agent_run_failed(session_id, turn_id, agent_run_id, error.as_str())
    {
        return format!(
            "{error}; additionally failed to persist assistant error message: {message_error}"
        );
    }
    match agent_runs::fail_agent_run(agent_run_id, session_id, turn_id, error.as_str()) {
        Ok(_) => error,
        Err(lifecycle_error) => format!(
            "{error}; additionally failed to persist failed agent run lifecycle: {lifecycle_error}"
        ),
    }
}

// Keep the service owner explicit alongside the existing query-loop callbacks.
#[allow(clippy::too_many_arguments)]
async fn run_agent_query_loop(
    event_writer: &EventWriter,
    runtime: &AgentRuntime<RuntimeStoreActor>,
    runtime_config: &runtime_config::AgentRuntimeConfigResponse,
    request: AgentRunRequest,
    stream_sink: &mut (dyn FnMut(TurnUpdate) + Send),
    cancellation_probe: &(dyn Fn() -> Result<Option<String>, String> + Sync),
    turn_control: &TurnControl,
    tool_safe_point: &mut (dyn FnMut(ToolSafePoint) -> Result<(), String> + Send),
) -> Result<centaeris_core::runtime::AgentRunResult, String> {
    let (mut model_config, mut registry) = model_session_config_and_registry(runtime_config)?;
    let profile = ProcessProfile::from_env()?;
    profile.configure_model(&mut model_config, &mut registry)?;
    let config_store = SingleModelSessionConfigStore {
        session_id: request.session_id.clone(),
        config: model_config.clone(),
    };
    let transport = ProfileTransport::new(
        ReqwestJsonHttpTransport::for_session(
            &request.session_id,
            &model_config.provider_id,
            || event_writer.model_http_client(),
        )?,
        profile,
    );
    let settings = registry.resolve_session_config(&model_config)?;
    match model_config_wire_api(&registry, &model_config)? {
        WireApi::AnthropicMessages => {
            let client = crate::model_client::LocalModelClient::new(
                AnthropicMessagesModelClient::new(registry, transport),
                &settings,
                Some(cancellation_probe),
            );
            runtime
                .process_turn_loop_online_with_model_client_stream_controlled_and_tool_safe_point_async(
                    request,
                    &client,
                    &config_store,
                    stream_sink,
                    cancellation_probe,
                    turn_control,
                    tool_safe_point,
                )
                .await
        }
        WireApi::OpenAiResponses => {
            let client = crate::model_client::LocalModelClient::new(
                OpenAiResponsesModelClient::new(registry, transport),
                &settings,
                Some(cancellation_probe),
            );
            let response = runtime
                .process_turn_loop_online_with_model_client_stream_controlled_and_tool_safe_point_async(
                    request,
                    &client,
                    &config_store,
                    stream_sink,
                    cancellation_probe,
                    turn_control,
                    tool_safe_point,
                )
                .await;
            response
        }
        WireApi::OpenAiChatCompletions => {
            let client = crate::model_client::LocalModelClient::new(
                OpenAiCompatibleModelClient::new(registry, transport),
                &settings,
                Some(cancellation_probe),
            );
            let response = runtime
                .process_turn_loop_online_with_model_client_stream_controlled_and_tool_safe_point_async(
                    request,
                    &client,
                    &config_store,
                    stream_sink,
                    cancellation_probe,
                    turn_control,
                    tool_safe_point,
                )
                .await;
            response
        }
        unsupported => Err(format!(
            "model wire API {:?} is not supported by the Local Runtime Host",
            unsupported
        )),
    }
}

async fn run_manual_context_compaction(
    event_writer: &EventWriter,
    runtime: &AgentRuntime<RuntimeStoreActor>,
    runtime_config: &runtime_config::AgentRuntimeConfigResponse,
    session_id: &str,
    turn_id: &str,
    tool_safe_point: &mut (dyn FnMut(ToolSafePoint) -> Result<(), String> + Send),
    event_sink: &mut (dyn FnMut(RuntimeEventProjection) -> Result<(), String> + Send),
) -> Result<bool, String> {
    let (model_config, registry) = model_session_config_and_registry(runtime_config)?;
    let config_store = SingleModelSessionConfigStore {
        session_id: session_id.to_string(),
        config: model_config.clone(),
    };
    let transport =
        ReqwestJsonHttpTransport::for_session(session_id, &model_config.provider_id, || {
            event_writer.model_http_client()
        })?;
    let settings = registry.resolve_session_config(&model_config)?;
    match model_config_wire_api(&registry, &model_config)? {
        WireApi::AnthropicMessages => {
            let client = crate::model_client::LocalModelClient::new(
                AnthropicMessagesModelClient::new(registry, transport),
                &settings,
                None,
            );
            runtime
                .compact_session_online_with_model_client_and_event_sink_async(
                    session_id,
                    turn_id,
                    &client,
                    &config_store,
                    tool_safe_point,
                    event_sink,
                )
                .await
        }
        WireApi::OpenAiResponses => {
            let client = crate::model_client::LocalModelClient::new(
                OpenAiResponsesModelClient::new(registry, transport),
                &settings,
                None,
            );
            runtime
                .compact_session_online_with_model_client_and_event_sink_async(
                    session_id,
                    turn_id,
                    &client,
                    &config_store,
                    tool_safe_point,
                    event_sink,
                )
                .await
        }
        WireApi::OpenAiChatCompletions => {
            let client = crate::model_client::LocalModelClient::new(
                OpenAiCompatibleModelClient::new(registry, transport),
                &settings,
                None,
            );
            runtime
                .compact_session_online_with_model_client_and_event_sink_async(
                    session_id,
                    turn_id,
                    &client,
                    &config_store,
                    tool_safe_point,
                    event_sink,
                )
                .await
        }
        unsupported => Err(format!(
            "model wire API {:?} is not supported by the Local Runtime Host",
            unsupported
        )),
    }
}

pub(crate) struct AgentRuntimeBuildRequest {
    pub(crate) store: RuntimeStoreActor,
    pub(crate) session_id: String,
    pub(crate) tool_concurrency: ToolConcurrencyCoordinator,
    pub(crate) cwd: PathBuf,
    pub(crate) execution_owner: String,
    pub(crate) bash_path: Option<PathBuf>,
    pub(crate) runtime_config: AgentRuntimeConfig,
    pub(crate) native_plugin_activation: Option<mcp::NativePluginActivation>,
    pub(crate) execution_cancellation_probe: Option<Arc<ExecutionCancellationProbe>>,
    pub(crate) file_mutation_commit_port: Option<Arc<dyn FileMutationCommitPort + Send + Sync>>,
}

pub(crate) fn build_agent_runtime(
    request: AgentRuntimeBuildRequest,
) -> Result<AgentRuntime<RuntimeStoreActor>, String> {
    let AgentRuntimeBuildRequest {
        store,
        session_id,
        tool_concurrency,
        cwd,
        execution_owner,
        bash_path,
        runtime_config,
        native_plugin_activation,
        execution_cancellation_probe,
        file_mutation_commit_port,
    } = request;
    if session_id.trim().is_empty() {
        return Err("sessionId is required".to_string());
    }
    if execution_owner.trim().is_empty() {
        return Err("executionOwner is required".to_string());
    }
    let (
        dynamic_tool_registry,
        providers,
        plugin_skill_sources,
        command_environment,
        lifecycle_hooks,
        execution_readonly_roots,
    ) = native_plugin_activation
        .map(|activation| {
            (
                activation.dynamic_tool_registry,
                activation.providers,
                activation.skill_sources,
                activation.command_environment,
                activation.lifecycle_hooks,
                activation.execution_readonly_roots,
            )
        })
        .unwrap_or_else(|| {
            (
                Arc::new(DynamicToolRegistry::empty()),
                Vec::new(),
                Vec::new(),
                HashMap::new(),
                QueryLifecycleHookRuntime::empty(),
                Vec::new(),
            )
        });
    let mut process_registry = (*dynamic_tool_registry).clone();
    for contract in crate::process_agent::contracts() {
        process_registry.register(contract)?;
    }
    let dynamic_tool_registry = Arc::new(process_registry);
    let process_provider = Arc::new(crate::process_agent::Provider {
        session_id: session_id.clone(),
        agent_run_id: execution_owner.clone(),
    });
    use crate::local_execution_host::LocalExecutionHostRunner;
    // Libtest does not dispatch the Windows execution helper entry point.
    #[cfg(all(test, windows))]
    let runner = match std::env::var_os("CENTAERIS_TEST_EXECUTION_HELPER") {
        Some(executable) => LocalExecutionHostRunner::new_with_runtime_executable(
            bash_path,
            PathBuf::from(executable),
        ),
        None => LocalExecutionHostRunner::new(bash_path),
    };
    #[cfg(not(all(test, windows)))]
    let runner = LocalExecutionHostRunner::new(bash_path);
    let local_runner = Arc::new(
        runner
            .and_then(|runner| runner.with_environment_overrides(command_environment))
            .map_err(|error| error.internal_debug_message())?,
    );
    let process_profile = ProcessProfile::from_env()?;
    process_profile.validate_workspace(&cwd)?;
    let mut skill_catalog_config = if process_profile.is_single() {
        centaeris_core::extension::skills::SkillCatalogLoadConfig {
            cwd: Some(cwd.clone()),
            ..Default::default()
        }
    } else {
        skills::skill_catalog_config_for_workspace_root(cwd.as_path())?
    };
    skill_catalog_config
        .sources_config
        .sources
        .extend(plugin_skill_sources);
    let mut execution_readonly_roots = execution_readonly_roots;
    for source in &skill_catalog_config.sources_config.sources {
        let path = PathBuf::from(&source.path);
        if source.enabled
            && path.is_dir()
            && !path.starts_with(&cwd)
            && source
                .workspace_root
                .as_ref()
                .is_none_or(|root| Path::new(root) == cwd)
            && !execution_readonly_roots.contains(&path)
        {
            execution_readonly_roots.push(path);
        }
    }
    let execution_host_binding = Arc::new(ExecutionHostBinding::new(
        ExecutionHostMode::Local,
        local_runner,
        cwd.clone(),
        crate::local_execution_policy::for_workspace(cwd.as_path(), &execution_readonly_roots),
    )?);
    let mut tool_layer = ToolLayer::try_new_with_skill_catalog_config_dynamic_tool_registry_and_execution_host_binding(
            skill_catalog_config,
            dynamic_tool_registry,
            execution_host_binding,
        )?
        .with_network_policy(NetworkPolicy::PublicInternet)
        .with_session_id(session_id)
        .with_execution_owner(execution_owner)
        .with_resource_claim_store(Arc::new(store.clone()));
    for provider in providers {
        tool_layer.register_dynamic_tool_provider(provider)?;
    }
    tool_layer.register_dynamic_tool_provider(process_provider)?;
    if let Some(cancellation_probe) = execution_cancellation_probe {
        tool_layer = tool_layer.with_execution_cancellation_probe(cancellation_probe);
    }
    if let Some(port) = file_mutation_commit_port {
        tool_layer = tool_layer.with_file_mutation_commit_port(port);
    }
    Ok(AgentRuntime::new(
        agent_runtime_job_store()?,
        store,
        tool_layer,
        runtime_config,
        tool_concurrency,
    )
    .with_lifecycle_hooks(lifecycle_hooks)
    .with_model_input_image_resolver(Arc::new(
        crate::local_attachments::LocalModelInputImageResolver,
    )))
}

pub(crate) fn native_agent_run_identity(
    agent_run_id: &str,
    session_id: &str,
    cwd: &std::path::Path,
) -> Result<RuntimeAgentRunIdentityV1, String> {
    let preimage = serde_json::to_vec(&serde_json::json!({
        "schema": "native_agent_run_authorization.v1",
        "agentRunId": agent_run_id,
        "sessionId": session_id,
        "cwd": cwd.to_string_lossy(),
    }))
    .map_err(|error| format!("serialize native AgentRun authorization failed: {error}"))?;
    let identity = RuntimeAgentRunIdentityV1 {
        agent_run_id: agent_run_id.to_string(),
        execution_id: format!(
            "execution:{:x}",
            Sha256::digest(format!("native_agent_run_execution_v1:{agent_run_id}").as_bytes())
        ),
        authorization_digest: format!("sha256:{:x}", Sha256::digest(preimage)),
    };
    identity.validate()?;
    Ok(identity)
}

pub(crate) fn persist_agent_tool_safe_point(
    event_writer: &EventWriter,
    session_id: &str,
    agent_run_id: &str,
    safe_point: ToolSafePoint,
) -> Result<(), String> {
    match safe_point {
        ToolSafePoint::ReasoningCompleted {
            session_id: source_session_id,
            turn_id,
            request_id,
            text,
            status,
        } => {
            if source_session_id != session_id {
                return Err("reasoning safe point Session identity mismatch".to_string());
            }
            let payloads = run_message_log_blocking("persist reasoning block", || {
                message_log::append_reasoning_block(
                    session_id,
                    &turn_id,
                    agent_run_id,
                    &request_id,
                    &text,
                    &status,
                )
            })?;
            emit_annotated_agent_run_payloads(event_writer, agent_run_id, session_id, payloads)
                .map(|_| ())
        }
        ToolSafePoint::ModelRequestStarted(started) => {
            let compaction_update =
                (started.purpose() == ModelRequestPurposeV1::Compaction).then(|| {
                    TurnUpdate::ModelRequestStart {
                        session_id: started.session_id().to_string(),
                        turn_id: started.turn_id().to_string(),
                        purpose: started.purpose(),
                        context_token_estimate: started.context_token_estimate(),
                        message: None,
                        process_state:
                            centaeris_core::runtime::contracts::RuntimeProcessState::Compressing,
                        elapsed_ms: 0,
                        initial_content: String::new(),
                    }
                });
            run_message_log_blocking("persist model request start", || {
                message_log::append_model_request_started(
                    agent_run_id,
                    &started,
                    centaeris_core::runtime::contracts::current_timestamp_ms(),
                )
            })?;
            if let Some(update) = compaction_update {
                emit_background_turn_update_blocking(
                    event_writer,
                    agent_run_id,
                    session_id,
                    update,
                )?;
            }
            Ok(())
        }
        ToolSafePoint::ProviderUsage {
            turn_id,
            context_overflow_request_id,
            usage,
            recorded_at_ms,
        } => run_message_log_blocking("persist provider usage", || {
            if let Some(request_id) = context_overflow_request_id {
                return message_log::append_context_overflow_usage(
                    session_id,
                    turn_id.as_str(),
                    agent_run_id,
                    &request_id,
                    &usage,
                    recorded_at_ms,
                );
            }
            message_log::append_provider_usage(
                session_id,
                turn_id.as_str(),
                agent_run_id,
                &usage,
                recorded_at_ms,
            )
        }),
        ToolSafePoint::DurableToolCall {
            session_id: source_session_id,
            turn_id: source_turn_id,
            agent_run_id: source_agent_run_id,
            call,
            provider_id,
            tool_contract_digest,
            recorded_at_ms,
        } => {
            if source_session_id != session_id || source_agent_run_id != agent_run_id {
                return Err("tool safe point AgentRun identity mismatch".to_string());
            }
            let payloads = run_message_log_blocking("persist canonical tool call intent", || {
                message_log::append_tool_call(
                    source_session_id.as_str(),
                    source_turn_id.as_str(),
                    source_agent_run_id.as_str(),
                    &call,
                    provider_id.as_str(),
                    tool_contract_digest.as_str(),
                    recorded_at_ms,
                )
            })?;
            emit_annotated_agent_run_payloads(
                event_writer,
                source_agent_run_id.as_str(),
                source_session_id.as_str(),
                payloads,
            )?;
            Ok(())
        }
        ToolSafePoint::DurableReceipt {
            session_id: source_session_id,
            turn_id: source_turn_id,
            agent_run_id: source_agent_run_id,
            call,
            result,
        } => {
            if source_session_id != session_id || source_agent_run_id != agent_run_id {
                return Err("tool safe point AgentRun identity mismatch".to_string());
            }
            let payloads = run_message_log_blocking("persist canonical tool result", || {
                message_log::append_tool_result(
                    source_session_id.as_str(),
                    source_turn_id.as_str(),
                    source_agent_run_id.as_str(),
                    &call,
                    &result,
                )
            })?;
            emit_annotated_agent_run_payloads(
                event_writer,
                source_agent_run_id.as_str(),
                source_session_id.as_str(),
                payloads,
            )?;
            Ok(())
        }
        ToolSafePoint::ModelOutputReady | ToolSafePoint::CompletedTurn(_) => Ok(()),
    }
}

#[derive(Debug, Clone, PartialEq, Eq)]
enum RuntimeJobWaitWake {
    JobsTerminal,
    AnswerNow,
    Cancelled,
}

fn runtime_job_wait_checkpoint(
    response: &centaeris_core::runtime::AgentRunResult,
) -> Result<(String, RuntimeAwaitJobCheckpointV1), String> {
    let step = response
        .last_turn
        .as_ref()
        .and_then(|step| step.checkpoint.as_ref())
        .into_iter()
        .find(|checkpoint| checkpoint.done_reason.as_deref() == Some("runtime_job"))
        .ok_or_else(|| "runtime_job_wait response missing runtime_job checkpoint".to_string())?;
    let checkpoint =
        serde_json::from_str::<RuntimeAwaitJobCheckpointV1>(step.payload_json.as_str())
            .map_err(|error| format!("decode runtime job wait checkpoint failed: {error}"))?;
    checkpoint.validate()?;
    Ok((step.turn_id.clone(), checkpoint))
}

fn resume_execute_agent_run_request(
    session_id: &str,
    agent_run_identity: &RuntimeAgentRunIdentityV1,
    wait_turn_id: &str,
    initial_turn_id: String,
    resume_intent: AgentRunResumeIntent,
    auto_continue_after_resume_wait: Option<bool>,
) -> AgentRunRequest {
    AgentRunRequest {
        session_id: session_id.to_string(),
        agent_run_identity: Some(agent_run_identity.clone()),
        initial_turn_id,
        initial_input: centaeris_core::runtime::AgentRunInitialInput::UserMessage(
            resume_intent.into_user_message(),
        ),
        runtime_scope: PromptCompactionScopeV1::main(),
        resume_from_turn_id: Some(wait_turn_id.to_string()),
        auto_continue_after_resume_wait,
    }
}

async fn wait_for_runtime_jobs_or_control(
    event_writer: &EventWriter,
    store: &RuntimeStoreActor,
    agent_run_id: &str,
    session_id: &str,
    agent_run_identity: &RuntimeAgentRunIdentityV1,
    checkpoint: &RuntimeAwaitJobCheckpointV1,
    turn_control: &TurnControl,
) -> Result<RuntimeJobWaitWake, String> {
    if checkpoint.agent_run_id != agent_run_identity.agent_run_id
        || checkpoint.authorization_digest != agent_run_identity.authorization_digest
    {
        return Err("runtime job wait AgentRun identity mismatch".to_string());
    }
    loop {
        if event_writer
            .agent_run_cancellation_reason(agent_run_id)?
            .is_some()
        {
            return Ok(RuntimeJobWaitWake::Cancelled);
        }
        if turn_control.is_answer_now_requested()? {
            return Ok(RuntimeJobWaitWake::AnswerNow);
        }
        let mut all_terminal = true;
        for wait in &checkpoint.waits {
            let job = store
                .get_runtime_job(wait.job_id.as_str())
                .await?
                .ok_or_else(|| format!("runtime_job_wait_job_missing: jobId={}", wait.job_id))?;
            if job.session_id.as_deref() != Some(session_id) || job.job_kind != wait.job_kind {
                return Err(format!(
                    "runtime_job_wait_job_identity_mismatch: jobId={}",
                    wait.job_id
                ));
            }
            all_terminal &= job.status.is_terminal();
        }
        if all_terminal {
            return Ok(RuntimeJobWaitWake::JobsTerminal);
        }
        tokio::select! {
            answer_now = turn_control.wait_for_answer_now_or_close() => {
                return Ok(if answer_now? {
                    RuntimeJobWaitWake::AnswerNow
                } else {
                    RuntimeJobWaitWake::Cancelled
                });
            }
            _ = tokio::time::sleep(std::time::Duration::from_millis(RUNTIME_JOB_WAIT_POLL_MS)) => {}
        }
    }
}

async fn wait_for_question_input_or_control(
    event_writer: &EventWriter,
    store: &RuntimeStoreActor,
    identity: &RuntimeAgentRunIdentityV1,
    step: &centaeris_core::runtime::TurnStepResult,
    turn_control: &TurnControl,
) -> Result<(AgentRunResumeIntent, Option<bool>), String> {
    use centaeris_core::runtime::question::QuestionCheckpoint;
    let checkpoint = step
        .checkpoint
        .as_ref()
        .ok_or("missing question checkpoint")?;
    let active = event_writer
        .active_agent_run(&identity.agent_run_id)?
        .ok_or("question run is no longer active")?;
    let wait = QuestionCheckpoint::for_owner(
        checkpoint,
        &active.lease.session_id,
        &identity.agent_run_id,
        &identity.authorization_digest,
    )?;
    let mut event = step
        .runtime_events
        .iter()
        .find(|event| event.event_type == "QuestionRequired")
        .cloned()
        .ok_or("missing question event")?;
    // A model may reuse its call ID. Bind the visible prompt to this specific continuation.
    let receiver = active.register_question(&wait.continuation_id)?;
    event.payload = serde_json::json!({
        "questionRequest": {
            "id": wait.continuation_id,
            "question": wait.question.question,
            "options": wait.question.options,
        }
    });
    emit_background_turn_update_blocking(
        event_writer,
        &wait.agent_run_id,
        &checkpoint.session_id,
        TurnUpdate::RuntimeEvent { event },
    )?;
    // Resume from the durable response or cancellation, without injecting a user message.
    let resume = AgentRunResumeIntent::QuestionAnswered(String::new());
    let reply = tokio::select! {
        biased;
        control = turn_control.wait_for_answer_now_or_close() => {
            return Ok((if control? { AgentRunResumeIntent::AnswerNow } else { resume }, None));
        }
        reply = receiver => reply.map_err(|_| "question closed")?,
    };
    let saved = store
        .append_event(question_answer_event(
            &checkpoint.session_id,
            &wait,
            reply.answer,
        )?)
        .await
        .map_err(|error| error.to_string());
    let _ = reply.receipt.send(saved.clone());
    saved?;
    Ok((resume, reply.auto_continue_after_resume_wait))
}

fn question_answer_event(
    session_id: &str,
    wait: &centaeris_core::runtime::question::QuestionCheckpoint,
    answer: String,
) -> Result<centaeris_core::runtime::contracts::RuntimeEvent, String> {
    use centaeris_core::runtime::contracts::{EventVisibility, RuntimeEvent};
    use centaeris_core::runtime::question::{QuestionResponse, RESPONSE_SCHEMA};
    let response = QuestionResponse {
        schema: RESPONSE_SCHEMA.into(),
        agent_run_id: wait.agent_run_id.clone(),
        authorization_digest: wait.authorization_digest.clone(),
        continuation_id: wait.continuation_id.clone(),
        question_id: wait.question_id.clone(),
        operation_id: new_turn_id(),
        action: "answer".into(),
        answer: Some(answer),
    };
    response.validate_binding(wait)?;
    Ok(RuntimeEvent {
        event_id: response.event_id(),
        session_id: session_id.to_string(),
        task_id: Some(wait.turn_id.clone()),
        event_type: RESPONSE_SCHEMA.into(),
        at_ms: current_timestamp_ms(),
        visibility: EventVisibility::Internal,
        payload_json: serde_json::to_string(&response).map_err(|e| e.to_string())?,
    })
}

async fn run_session_agent_run(
    request: StartAgentRunRequest,
    agent_run_id: String,
    turn_id: String,
    runtime_config: runtime_config::AgentRuntimeConfigResponse,
    agent_runtime: ResolvedAgentRuntime,
    turn_control: TurnControl,
) -> Result<(), String> {
    let generation_started = tokio::time::Instant::now();
    let StartAgentRunRequest {
        event_writer,
        session_id,
        message,
        auto_continue_after_resume_wait,
        resume_from_turn_id,
        ..
    } = request;
    let store = agent_runtime_store_actor()?;
    let cancellation_agent_run_id = agent_run_id.clone();
    let cancellation_event_writer = event_writer.clone();
    let execution_cancellation_probe: Arc<ExecutionCancellationProbe> = Arc::new(move || {
        cancellation_event_writer.agent_run_cancellation_reason(cancellation_agent_run_id.as_str())
    });
    let agent_run_identity = native_agent_run_identity(
        agent_run_id.as_str(),
        session_id.as_str(),
        &agent_runtime.cwd,
    )?;
    let profile = ProcessProfile::from_env()?;
    let auto_continue_after_resume_wait = if profile.is_single() {
        Some(false)
    } else {
        auto_continue_after_resume_wait
    };
    let mut engine_config = agent_runtime_config(&runtime_config, auto_continue_after_resume_wait)?;
    if event_writer.interactive_questions {
        engine_config.question_input =
            centaeris_core::runtime::question::QuestionInputCapability::PersistentResponses;
    }
    let native_plugin_activation = if profile.is_single() {
        None
    } else {
        Some(mcp::connect_enabled_plugins().await?)
    };
    engine_config.plugin_activation_digest = native_plugin_activation
        .as_ref()
        .map(|activation| activation.digest.clone());
    let runtime = build_agent_runtime(AgentRuntimeBuildRequest {
        store: store.clone(),
        session_id: session_id.clone(),
        tool_concurrency: event_writer
            .tool_concurrency_for_session(&session_id, engine_config.tool_parallelism)?,
        cwd: agent_runtime.cwd.clone(),
        execution_owner: agent_run_identity.agent_run_id.clone(),
        bash_path: runtime_config.bash_path.as_deref().map(PathBuf::from),
        runtime_config: engine_config,
        native_plugin_activation,
        execution_cancellation_probe: Some(execution_cancellation_probe),
        file_mutation_commit_port: Some(file_mutation_commit_port(
            session_id.as_str(),
            turn_id.as_str(),
            agent_run_id.as_str(),
        )),
    })?;
    let mut request = AgentRunRequest {
        session_id: session_id.clone(),
        agent_run_identity: Some(agent_run_identity.clone()),
        initial_turn_id: turn_id.clone(),
        initial_input: centaeris_core::runtime::AgentRunInitialInput::UserMessage(message),
        runtime_scope: PromptCompactionScopeV1::main(),
        resume_from_turn_id,
        auto_continue_after_resume_wait,
    };
    let source_generation = message_log::runtime_source_generation(session_id.as_str())?;
    let mut final_answer = None::<String>;
    let mut completed_projection = None;
    let mut streamed_runtime_error = false;
    let mut live_text =
        LiveTextAccumulator::new(session_id.clone(), turn_id.clone(), agent_run_id.clone());
    let loop_future = async {
        loop {
            let mut stream_persistence_error = None::<String>;
            let cancellation_probe = || {
                event_writer
                    .agent_run_cancellation_reason(agent_run_id.as_str())
                    .map(|reason| reason.map(|_| "agent_run_cancel_requested".to_string()))
            };
            let response = {
                let mut tool_safe_point = |safe_point: ToolSafePoint| {
                    persist_agent_tool_safe_point(
                        &event_writer,
                        session_id.as_str(),
                        agent_run_id.as_str(),
                        safe_point,
                    )
                };
                let mut stream_sink = |event: TurnUpdate| {
                    if stream_persistence_error.is_some() {
                        return;
                    }
                    // Publish from the verified checkpoint after the answer channel is ready.
                    if matches!(&event, TurnUpdate::RuntimeEvent { event } if event.event_type == "QuestionRequired")
                    {
                        return;
                    }
                    if matches!(event, TurnUpdate::RuntimeError { .. }) {
                        streamed_runtime_error = true;
                    }
                    if let TurnUpdate::ModelRequestStart {
                        turn_id,
                        initial_content,
                        ..
                    } = &event
                    {
                        let live_payloads = match live_text
                            .begin_model_request(turn_id, initial_content.as_str())
                        {
                            Ok(payloads) => payloads,
                            Err(error) => {
                                stream_persistence_error = Some(error);
                                return;
                            }
                        };
                        if let Err(error) = emit_live_text_payloads(
                            &event_writer,
                            agent_run_id.as_str(),
                            session_id.as_str(),
                            live_payloads,
                        ) {
                            stream_persistence_error = Some(error);
                            return;
                        }
                    }
                    if matches!(event, TurnUpdate::ModelDone { .. }) {
                        let live_payloads = match live_text.flush() {
                            Ok(payloads) => payloads,
                            Err(error) => {
                                stream_persistence_error = Some(error);
                                return;
                            }
                        };
                        if let Err(error) = emit_live_text_payloads(
                            &event_writer,
                            agent_run_id.as_str(),
                            session_id.as_str(),
                            live_payloads,
                        ) {
                            stream_persistence_error = Some(error);
                            return;
                        }
                    }
                    if let Err(error) = materialize_spawned_agent_session_blocking(
                        &event_writer,
                        session_id.as_str(),
                        &event,
                    ) {
                        stream_persistence_error = Some(error);
                        return;
                    }
                    let committed_payload = match &event {
                        TurnUpdate::RuntimeEvent { event } => {
                            run_message_log_blocking("persist canonical runtime event fact", || {
                                message_log::append_runtime_event_fact(event, agent_run_id.as_str())
                            })
                        }
                        _ => Ok(None),
                    };
                    let payload = match committed_payload {
                        Ok(Some(payload)) => payload,
                        Ok(None) => match project_turn_update(event) {
                            Ok(Some(payload)) => payload,
                            Ok(None) => return,
                            Err(error) => {
                                stream_persistence_error = Some(error);
                                return;
                            }
                        },
                        Err(error) => {
                            stream_persistence_error = Some(error);
                            return;
                        }
                    };
                    if let Some(content) = final_answer_from_stream_payload(&payload) {
                        final_answer = Some(content);
                    }
                    if is_live_text_payload(&payload) {
                        let live_payloads = match live_text.push(payload) {
                            Ok(payloads) => payloads,
                            Err(error) => {
                                stream_persistence_error = Some(error);
                                return;
                            }
                        };
                        if let Err(error) = emit_live_text_payloads(
                            &event_writer,
                            agent_run_id.as_str(),
                            session_id.as_str(),
                            live_payloads,
                        ) {
                            stream_persistence_error = Some(error);
                        }
                        return;
                    }
                    let live_payloads = match live_text.flush() {
                        Ok(payloads) => payloads,
                        Err(error) => {
                            stream_persistence_error = Some(error);
                            return;
                        }
                    };
                    if let Err(error) = emit_live_text_payloads(
                        &event_writer,
                        agent_run_id.as_str(),
                        session_id.as_str(),
                        live_payloads,
                    ) {
                        stream_persistence_error = Some(error);
                        return;
                    }
                    if let Err(error) = emit_annotated_agent_run_payloads(
                        &event_writer,
                        agent_run_id.as_str(),
                        session_id.as_str(),
                        vec![payload],
                    ) {
                        stream_persistence_error = Some(error);
                    }
                };
                run_agent_query_loop(
                    &event_writer,
                    &runtime,
                    &runtime_config,
                    request,
                    &mut stream_sink,
                    &cancellation_probe,
                    &turn_control,
                    &mut tool_safe_point,
                )
                .await?
            };
            let live_payloads = live_text.flush()?;
            emit_live_text_payloads(
                &event_writer,
                agent_run_id.as_str(),
                session_id.as_str(),
                live_payloads,
            )?;
            if let Some(error) = stream_persistence_error {
                return Err(format!("persist stream item failed: {error}"));
            }
            persist_agent_checkpoint_refs(
                session_id.as_str(),
                agent_run_id.as_str(),
                response.turn_receipts.as_slice(),
            )?;

            match &response.stop {
                AgentRunStop::Finalized | AgentRunStop::TerminalTool => {
                    let committed = response
                        .last_turn
                        .as_ref()
                        .ok_or("completed AgentRun has no canonical runtime state")?;
                    // A successful loop receipt follows all durable source callbacks.
                    message_log::bind_runtime_snapshot_checkpoint(
                        session_id.as_str(),
                        &committed.session_snapshot,
                        None,
                        &source_generation,
                    )?;
                    completed_projection = Some(completed_turn_projection_from_result(
                        session_id.as_str(),
                        &agent_run_identity,
                        &response,
                    )?);
                    return Ok(response.stop.clone());
                }
                AgentRunStop::Cancelled(reason) => {
                    return Ok(AgentRunStop::Cancelled(reason.clone()));
                }
                AgentRunStop::RuntimeJobWait => {
                    let (wait_turn_id, wait_checkpoint) = runtime_job_wait_checkpoint(&response)?;
                    match wait_for_runtime_jobs_or_control(
                        &event_writer,
                        &store,
                        agent_run_id.as_str(),
                        session_id.as_str(),
                        &agent_run_identity,
                        &wait_checkpoint,
                        &turn_control,
                    )
                    .await?
                    {
                        RuntimeJobWaitWake::Cancelled => {
                            return Ok(AgentRunStop::Cancelled("agent_run_cancelled".to_string()));
                        }
                        RuntimeJobWaitWake::JobsTerminal => {
                            request = resume_execute_agent_run_request(
                                session_id.as_str(),
                                &agent_run_identity,
                                wait_turn_id.as_str(),
                                new_turn_id(),
                                AgentRunResumeIntent::RuntimeJobsTerminal,
                                auto_continue_after_resume_wait,
                            );
                        }
                        RuntimeJobWaitWake::AnswerNow => {
                            request = resume_execute_agent_run_request(
                                session_id.as_str(),
                                &agent_run_identity,
                                wait_turn_id.as_str(),
                                new_turn_id(),
                                AgentRunResumeIntent::AnswerNow,
                                auto_continue_after_resume_wait,
                            );
                        }
                    }
                }
                AgentRunStop::QuestionWait => {
                    let step = response.last_turn.as_ref().ok_or("missing question turn")?;
                    let (resume_intent, auto_continue) = wait_for_question_input_or_control(
                        &event_writer,
                        &store,
                        &agent_run_identity,
                        step,
                        &turn_control,
                    )
                    .await?;
                    request = resume_execute_agent_run_request(
                        session_id.as_str(),
                        &agent_run_identity,
                        &step.turn_id,
                        new_turn_id(),
                        resume_intent,
                        auto_continue.or(auto_continue_after_resume_wait),
                    );
                }
            }
        }
    };
    let loop_result: Result<AgentRunStop, String> =
        profile.run_from(generation_started, loop_future).await;
    let live_payloads = live_text.flush()?;
    emit_live_text_payloads(
        &event_writer,
        agent_run_id.as_str(),
        session_id.as_str(),
        live_payloads,
    )?;
    match loop_result {
        Ok(AgentRunStop::Cancelled(_)) => {
            persist_interrupted_live_text(
                &mut live_text,
                session_id.as_str(),
                agent_run_id.as_str(),
            )?;
            let reason = event_writer
                .agent_run_cancellation_reason(agent_run_id.as_str())?
                .unwrap_or_else(|| "user_interrupt".to_string());
            let shutdown = event_writer
                .active_agent_run(agent_run_id.as_str())?
                .map(|active| active.cancellation_reason_type())
                .transpose()?
                .flatten()
                == Some("shutdown");
            let terminal = if shutdown {
                let current = message_log::project_agent_run(&agent_run_id)?
                    .ok_or_else(|| "shutdown AgentRun is missing".to_string())?;
                stop_agent_run_after_tool_closure(&current, "shutdown", &reason)?
            } else {
                let cancelled =
                    cancel_agent_run_after_tool_closure(agent_runs::AgentRunCancelRequest {
                        agent_run_id: Some(agent_run_id.clone()),
                        session_id: Some(session_id.clone()),
                        reason: Some(reason),
                    })?;
                cancelled
                    .agent_run
                    .ok_or_else(|| "cancelled AgentRun terminal summary is missing".to_string())?
            };
            emit_agent_run_terminal_payload(&event_writer, &terminal)?;
            Ok(())
        }
        Ok(stop @ (AgentRunStop::Finalized | AgentRunStop::TerminalTool)) => {
            let completed_projection = completed_projection.as_ref().ok_or_else(|| {
                "completed agent turn is missing the Core completion projection".to_string()
            })?;
            persist_agent_run_completed(
                session_id.as_str(),
                completed_projection.final_turn_id.as_str(),
                agent_run_id.as_str(),
                final_answer.as_deref(),
                &stop,
            )?;
            let _ = agent_runs::finish_agent_run(
                agent_run_id.as_str(),
                session_id.as_str(),
                turn_id.as_str(),
            )?
            .map(|agent_run| emit_agent_run_terminal_payload(&event_writer, &agent_run))
            .transpose()?;
            live_text.seal()?;
            Ok(())
        }
        Ok(stop) => Err(format!("unexpected unresolved AgentRun stop: {stop:?}")),
        Err(error) => {
            if !streamed_runtime_error {
                let _ = emit_agent_run_payload_blocking(
                    &event_writer,
                    agent_run_id.as_str(),
                    session_id.as_str(),
                    turn_id.as_str(),
                    runtime_error_stream_payload(
                        session_id.as_str(),
                        turn_id.as_str(),
                        error.as_str(),
                        "session_prompt_loop_failed",
                        session_prompt_loop_failure_retryable(error.as_str()),
                    ),
                )?;
            }
            close_incomplete_tool_calls_for_agent_run(session_id.as_str(), agent_run_id.as_str())?;
            if !live_text.content().is_empty() {
                persist_interrupted_live_text(
                    &mut live_text,
                    session_id.as_str(),
                    agent_run_id.as_str(),
                )?;
            } else if centaeris_core::runtime::terminal_provider_reason(&error).is_none() {
                persist_agent_run_failed(
                    session_id.as_str(),
                    turn_id.as_str(),
                    agent_run_id.as_str(),
                    error.as_str(),
                )?;
            }
            let _ = agent_runs::fail_agent_run(
                agent_run_id.as_str(),
                session_id.as_str(),
                turn_id.as_str(),
                error,
            )?
            .map(|agent_run| emit_agent_run_terminal_payload(&event_writer, &agent_run))
            .transpose()?;
            Ok(())
        }
    }
}

pub(crate) fn configured_agent_prompt() -> Result<String, String> {
    match std::env::var("CENTAERIS_AGENT_PROMPT") {
        Ok(raw) => centaeris_core::model::prompt::system::normalize_agent_instructions(&raw)
            .map_err(|_| "CENTAERIS_AGENT_PROMPT is invalid".to_string()),
        Err(std::env::VarError::NotPresent) => Ok(String::new()),
        Err(std::env::VarError::NotUnicode(_)) => {
            Err("CENTAERIS_AGENT_PROMPT must be Unicode".into())
        }
    }
}

fn agent_runtime_config(
    runtime_config: &runtime_config::AgentRuntimeConfigResponse,
    auto_continue_after_resume_wait: Option<bool>,
) -> Result<AgentRuntimeConfig, String> {
    let profile = ProcessProfile::from_env()?;
    let mut config = AgentRuntimeConfig::default();
    if !profile.is_single() {
        config.agent_instructions = configured_agent_prompt()?;
    }
    config.host_prompt = match std::env::var("CENTAERIS_HOST_PROMPT") {
        Ok(raw) => Some(centaeris_core::runtime::HostPrompt::from_json(&raw)?),
        Err(std::env::VarError::NotPresent) => None,
        Err(std::env::VarError::NotUnicode(_)) => {
            return Err("CENTAERIS_HOST_PROMPT must be valid UTF-8".into())
        }
    };
    config.auto_continue_after_resume_wait =
        auto_continue_after_resume_wait.unwrap_or(runtime_config.auto_continue_after_resume_wait);
    config.model_context_tokens = runtime_config
        .model_context_tokens
        .unwrap_or(config.model_context_tokens);
    config.model_max_output_tokens = runtime_config
        .model_max_output_tokens
        .unwrap_or(config.model_max_output_tokens);
    (config.model_context_tokens, config.model_max_output_tokens) =
        crate::model_budget::from_env(config.model_context_tokens, config.model_max_output_tokens)?;
    config.tool_parallelism = runtime_config
        .tool_parallelism
        .unwrap_or(config.tool_parallelism);
    config.allowed_tools = match std::env::var("CENTAERIS_ALLOWED_TOOLS") {
        Ok(raw) => process_allowed_tools(Some(raw.as_str()))?,
        Err(std::env::VarError::NotPresent) => None,
        Err(std::env::VarError::NotUnicode(_)) => {
            return Err("CENTAERIS_ALLOWED_TOOLS must be Unicode".into());
        }
    };
    profile.configure_engine(&mut config);
    Ok(config)
}

// An explicit process policy narrows this host's tools; Core owns projection
// and execution enforcement. Absence keeps the ordinary CLI tool catalogue.
fn process_allowed_tools(raw: Option<&str>) -> Result<Option<Vec<String>>, String> {
    let Some(raw) = raw else {
        return Ok(None);
    };
    let tools: Vec<String> = serde_json::from_str(raw)
        .map_err(|error| format!("CENTAERIS_ALLOWED_TOOLS must be a JSON string array: {error}"))?;
    if tools.len() > 64 {
        return Err("CENTAERIS_ALLOWED_TOOLS exceeds the Core tool limit".into());
    }
    let mut seen = std::collections::HashSet::new();
    for name in &tools {
        if !name.as_bytes().first().is_some_and(u8::is_ascii_lowercase)
            || !name
                .bytes()
                .all(|byte| byte.is_ascii_lowercase() || byte.is_ascii_digit() || byte == b'_')
        {
            return Err(format!(
                "CENTAERIS_ALLOWED_TOOLS requires lower_snake_case names: {name}"
            ));
        }
        if !seen.insert(name) {
            return Err(format!(
                "CENTAERIS_ALLOWED_TOOLS contains duplicate tool: {name}"
            ));
        }
    }
    Ok(Some(tools))
}

#[cfg(test)]
mod process_tool_policy_tests {
    use super::process_allowed_tools;

    #[test]
    fn explicit_process_tool_policy_preserves_default_or_exact_subset() {
        assert_eq!(process_allowed_tools(None).unwrap(), None);
        assert_eq!(process_allowed_tools(Some("[]")).unwrap(), Some(vec![]));
        assert_eq!(
            process_allowed_tools(Some(r#"["list_sources","search_records","read_record"]"#))
                .unwrap(),
            Some(vec![
                "list_sources".into(),
                "search_records".into(),
                "read_record".into()
            ])
        );
    }

    #[test]
    fn process_tool_policy_rejects_ambiguous_or_invalid_configuration() {
        for raw in [
            "null",
            "read,bash",
            r#"["read","read"]"#,
            r#"["Read"]"#,
            r#"[" read"]"#,
            r#"["read-record"]"#,
            r#"[1]"#,
        ] {
            assert!(process_allowed_tools(Some(raw)).is_err(), "accepted {raw}");
        }
    }
}

fn final_answer_from_stream_payload(payload: &serde_json::Value) -> Option<String> {
    let event = payload.get("event")?;
    let event_type = event.get("type")?.as_str()?;
    if event_type != "Final" {
        return None;
    }
    event
        .get("payload")?
        .get("content")?
        .as_str()
        .map(ToString::to_string)
}

fn emit_live_text_payloads(
    event_writer: &EventWriter,
    agent_run_id: &str,
    session_id: &str,
    payloads: Vec<serde_json::Value>,
) -> Result<(), String> {
    for payload in payloads {
        event_writer
            .emit(
                "session/update",
                serde_json::json!({
                    "sessionId": session_id,
                    "agentRunId": agent_run_id,
                    "payload": payload,
                }),
            )
            .map_err(|error| format!("live text stream emit failed: {error}"))?;
    }
    Ok(())
}

fn persist_interrupted_live_text(
    live_text: &mut LiveTextAccumulator,
    session_id: &str,
    agent_run_id: &str,
) -> Result<(), String> {
    if let Some(committed) = message_log::project_agent_run_assistant(session_id, agent_run_id)? {
        if !matches!(committed.status.as_deref(), Some("done" | "error")) {
            return Err(format!(
                "committed assistant message has unsupported status: {:?}",
                committed.status
            ));
        }
        sessions::record_session_activity(
            session_id,
            None,
            Some(committed.content.as_str()),
            current_timestamp_ms(),
        )?;
        return live_text.seal();
    }
    if !live_text.content().is_empty() {
        let interrupted_at_ms = current_timestamp_ms();
        let _ = message_log::append_assistant_message(
            session_id,
            live_text.turn_id(),
            Some(agent_run_id),
            live_text.content(),
            "error",
            interrupted_at_ms,
        )?;
        sessions::record_session_activity(
            session_id,
            None,
            Some(live_text.content()),
            interrupted_at_ms,
        )?;
    }
    live_text.seal()
}

pub(crate) fn recover_unsealed_live_text_journals() -> Result<(), String> {
    recover_live_text(None)
}

pub(crate) fn recover_live_text_for_sessions(sessions: &HashSet<String>) -> Result<(), String> {
    recover_live_text(Some(sessions))
}

fn recover_live_text(sessions: Option<&HashSet<String>>) -> Result<(), String> {
    let (recovered_journals, diagnostics) = LiveTextJournal::recover_isolated(
        user_data_layout::runtime_live_text_journal_dir_path().as_path(),
    )?;
    for diagnostic in diagnostics {
        eprintln!(
            "live_text_journal_isolated: code={} path={} agentRunId={} error={}",
            diagnostic.code,
            diagnostic.path,
            diagnostic.agent_run_id.as_deref().unwrap_or("unknown"),
            diagnostic.message
        );
    }
    for recovered in recovered_journals {
        if sessions.is_some_and(|ids| !ids.contains(&recovered.key.session_id)) {
            continue;
        }
        let agent_run_id = recovered.key.agent_run_id.clone();
        let recovery = (|| {
            let agent_run = message_log::project_agent_run(recovered.key.agent_run_id.as_str())?
                .ok_or_else(|| {
                    format!(
                        "live text journal agent run is missing: {}",
                        recovered.key.agent_run_id
                    )
                })?;
            if agent_run.session_id != recovered.key.session_id {
                return Err(format!(
                    "live text journal agent run identity mismatch: agentRunId={}",
                    recovered.key.agent_run_id
                ));
            }
            let assistant = message_log::project_agent_run_assistant(
                agent_run.session_id.as_str(),
                agent_run.agent_run_id.as_str(),
            )?;
            let agent_run_is_active = match agent_run.status.as_str() {
                "running" | "stalled" => true,
                "cancelled" | "succeeded" | "failed" | "stopped" => false,
                status => {
                    return Err(format!(
                        "live text journal agent run has unsupported status {status}: {}",
                        agent_run.agent_run_id
                    ));
                }
            };

            if agent_run_is_active {
                if let Some(reasoning) = &recovered.reasoning {
                    let mut state = message_log::agent_run_session_state(
                        &agent_run.session_id,
                        &agent_run.agent_run_id,
                    )?;
                    if let Some(record) = state.recover_reasoning_snapshot(
                        &recovered.key.turn_id,
                        reasoning,
                        current_timestamp_ms(),
                    )? {
                        message_log::append_agent_run_records(&agent_run.session_id, vec![record])?;
                    }
                }
            }
            match assistant
                .as_ref()
                .and_then(|message| message.status.as_deref())
            {
                Some("done") => {
                    if agent_run_is_active {
                        stop_agent_run_after_tool_closure(
                            &agent_run,
                            "stopped",
                            "runtime_server_recovered_interrupted",
                        )?;
                    }
                }
                None if assistant.is_none() => {
                    if !agent_run_is_active {
                        return Err(format!(
                        "live text journal assistant message is missing for terminal AgentRun: {}",
                        agent_run.turn_id
                    ));
                    }
                    if !recovered.content.is_empty() {
                        let interrupted_at_ms = current_timestamp_ms();
                        let _ = message_log::append_assistant_message(
                            agent_run.session_id.as_str(),
                            recovered.key.turn_id.as_str(),
                            Some(agent_run.agent_run_id.as_str()),
                            recovered.content.as_str(),
                            "error",
                            interrupted_at_ms,
                        )?;
                        sessions::record_session_activity(
                            agent_run.session_id.as_str(),
                            None,
                            Some(recovered.content.as_str()),
                            interrupted_at_ms,
                        )?;
                    }
                    stop_agent_run_after_tool_closure(
                        &agent_run,
                        "stopped",
                        "runtime_server_recovered_interrupted",
                    )?;
                }
                Some("error") => {
                    if agent_run_is_active {
                        stop_agent_run_after_tool_closure(
                            &agent_run,
                            "stopped",
                            "runtime_server_recovered_interrupted",
                        )?;
                    }
                }
                Some(status) => {
                    return Err(format!(
                        "live text journal assistant has unsupported status {status}: {}",
                        agent_run.turn_id
                    ));
                }
                None => {
                    return Err(format!(
                        "live text journal assistant has no status: {}",
                        agent_run.turn_id
                    ));
                }
            }
            recovered.seal()?;
            Ok::<(), String>(())
        })();
        if let Err(error) = recovery {
            eprintln!(
                "live_text_journal_isolated: code=live_text_recovery_failed agentRunId={agent_run_id} error={}",
                error.chars().take(1024).collect::<String>()
            );
        }
    }
    let runs = if let Some(sessions) = sessions {
        let mut runs = Vec::new();
        for session_id in sessions {
            runs.extend(crate::session_catalog::runs(Some(session_id), None, true)?);
        }
        runs
    } else {
        crate::session_catalog::runs(None, None, true)?
    };
    for agent_run in runs
        .into_iter()
        .filter(|agent_run| matches!(agent_run.status.as_str(), "running" | "stalled"))
    {
        let assistant = message_log::project_agent_run_assistant(
            agent_run.session_id.as_str(),
            agent_run.agent_run_id.as_str(),
        )?;
        match assistant
            .as_ref()
            .and_then(|message| message.status.as_deref())
        {
            Some("done" | "error") => {
                stop_agent_run_after_tool_closure(
                    &agent_run,
                    "stopped",
                    "runtime_server_recovered_interrupted",
                )?;
            }
            None if assistant.is_none() => {
                stop_agent_run_after_tool_closure(
                    &agent_run,
                    "stopped",
                    "runtime_server_recovered_interrupted",
                )?;
            }
            Some(status) => {
                return Err(format!(
                    "active agent run assistant has unsupported status {status}: {}",
                    agent_run.turn_id
                ));
            }
            None => {
                return Err(format!(
                    "active agent run assistant has no status: {}",
                    agent_run.turn_id
                ));
            }
        }
    }
    Ok(())
}

fn session_prompt_loop_failure_retryable(message: &str) -> bool {
    let Some(metadata) = message.strip_prefix("model_client_error(kind=") else {
        return false;
    };
    let Some((_, retryable_and_message)) = metadata.split_once(",retryable=") else {
        return false;
    };
    retryable_and_message
        .split_once("): ")
        .map(|(retryable, _)| retryable == "true")
        .unwrap_or(false)
}

fn question_answer_text(answers: &[String], answer_text: Option<&str>) -> Result<String, String> {
    let answer = answers
        .iter()
        .map(String::as_str)
        .chain(answer_text)
        .map(str::trim)
        .filter(|s| !s.is_empty())
        .collect::<Vec<_>>()
        .join("\n");
    if answer.is_empty() || answer.len() > 65_536 {
        return Err("invalid question answer length".into());
    }
    Ok(answer)
}

fn runtime_error_stream_payload(
    session_id: &str,
    turn_id: &str,
    message: &str,
    reason: &str,
    retryable: bool,
) -> serde_json::Value {
    project_turn_update(TurnUpdate::RuntimeError {
        session_id: session_id.to_string(),
        turn_id: turn_id.to_string(),
        message: message.to_string(),
        reason: reason.to_string(),
        retryable,
        process_state:
            centaeris_core::runtime::contracts::RuntimeProcessState::from_provider_error_reason(
                reason,
            ),
    })
    .expect("Core runtime error projection must be valid")
    .expect("runtime error must produce a live projection")
}

fn run_message_log_blocking<T>(
    label: &str,
    operation: impl FnOnce() -> Result<T, String>,
) -> Result<T, String> {
    tokio::runtime::Handle::try_current()
        .map_err(|error| format!("{label} requires Tokio runtime: {error}"))?;
    std::panic::catch_unwind(AssertUnwindSafe(|| tokio::task::block_in_place(operation)))
        .map_err(|_| format!("{label} panicked inside Tokio blocking boundary"))?
}

fn materialize_spawned_agent_session_blocking(
    writer: &EventWriter,
    parent_session_id: &str,
    update: &TurnUpdate,
) -> Result<(), String> {
    let TurnUpdate::RuntimeEvent { event } = update else {
        return Ok(());
    };
    let Some(readiness) = centaeris_core::runtime::event::subagent_session_readiness(event)? else {
        return Ok(());
    };
    if readiness.parent_session_id != parent_session_id {
        return Err(format!(
            "SubagentSpawned sessionId mismatch: expected={parent_session_id} actual={}",
            readiness.parent_session_id
        ));
    }
    run_message_log_blocking("admit spawned Agent session", || {
        tokio::runtime::Handle::current().block_on(async {
            use centaeris_core::session::reliability::RuntimeJobStatus;

            let Some(admission) = crate::subagent_scheduler::ChildTaskAdmission::acquire(
                writer,
                parent_session_id,
                &readiness.child_session_id,
            )?
            else {
                return Ok(());
            };
            let store = agent_runtime_job_store()?;
            let Some(job) = store
                .get_runtime_job(&readiness.runtime_job_id)
                .await
                .map_err(|error| error.diagnostic_message())?
            else {
                return Ok(());
            };
            // The scanner already materialized a running job. Terminal jobs
            // belong to outbox delivery, which checks the current receipt.
            if job.status != RuntimeJobStatus::Queued {
                return Ok(());
            }
            let packet = load_subagent_work_packet_async(store.as_ref(), &job)
                .await
                .map_err(|error| error.diagnostic_message())?;
            let binding = subagent_work_packet_runtime_binding(&packet, &job)?;
            if binding.child_session_id != readiness.child_session_id
                || binding.child_turn_id != readiness.child_turn_id
                || binding.parent_turn_id != readiness.parent_turn_id
            {
                return Err(format!(
                    "SubagentSpawned Job binding mismatch: {}",
                    readiness.runtime_job_id
                ));
            }
            admission
                .materialize_if_current(store.as_ref(), &job, &binding, |status| {
                    *status == RuntimeJobStatus::Queued
                })
                .await?;
            Ok(())
        })
    })
}

pub(crate) fn materialize_agent_session_blocking(
    parent_session_id: &str,
    binding: &SubagentWorkPacketRuntimeBindingV1,
    runtime_job_id: &str,
    origin_job_id: &str,
    cwd: &str,
    at_ms: i64,
) -> Result<(), String> {
    let child_session_id = binding.child_session_id.as_str();
    let child_turn_id = binding.child_turn_id.as_str();
    let title = binding.description.as_str();
    run_message_log_blocking("materialize spawned Agent session", || {
        if let Some((parent, origin_job)) = sessions::find_agent_runtime_binding(child_session_id)?
        {
            if parent != parent_session_id || origin_job != origin_job_id {
                return Err(format!("Agent session origin mismatch: {child_session_id}"));
            }
        } else {
            sessions::ensure_agent_session(
                child_session_id,
                parent_session_id,
                origin_job_id,
                title,
                cwd,
                at_ms,
            )?;
        }
        if let Some(agent_run) = message_log::project_agent_run(runtime_job_id)? {
            if agent_run.session_id == child_session_id && agent_run.turn_id == child_turn_id {
                return Ok(());
            }
            return Err(format!(
                "AgentRun session mismatch: jobId={runtime_job_id} expected={child_session_id} actual={}",
                agent_run.session_id
            ));
        }
        message_log::append_agent_turn_queued(
            child_session_id,
            child_turn_id,
            runtime_job_id,
            title,
            at_ms,
        )
    })
}

fn append_file_mutation_pre_apply_fact_blocking(
    agent_run_id: String,
    session_id: String,
    turn_id: String,
    file_fact: serde_json::Value,
) -> Result<(), String> {
    run_message_log_blocking("append file mutation pre-apply fact", move || {
        message_log::append_file_mutation_pre_apply_fact(
            session_id.as_str(),
            turn_id.as_str(),
            agent_run_id.as_str(),
            file_fact,
        )
    })
}

fn emit_agent_run_payload_blocking(
    event_writer: &EventWriter,
    agent_run_id: &str,
    session_id: &str,
    _turn_id: &str,
    payload: serde_json::Value,
) -> Result<serde_json::Value, String> {
    emit_annotated_agent_run_payloads(event_writer, agent_run_id, session_id, vec![payload])
}

pub(crate) fn emit_background_turn_update_blocking(
    event_writer: &EventWriter,
    runtime_job_id: &str,
    child_session_id: &str,
    event: TurnUpdate,
) -> Result<(), String> {
    let Some(payload) = project_turn_update(event)? else {
        return Ok(());
    };
    let turn_id = payload
        .get("event")
        .and_then(|event| event.get("turnId"))
        .and_then(Value::as_str)
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .unwrap_or(runtime_job_id)
        .to_string();
    emit_agent_run_payload_blocking(
        event_writer,
        runtime_job_id,
        child_session_id,
        turn_id.as_str(),
        payload,
    )?;
    Ok(())
}

fn emit_annotated_agent_run_payloads(
    event_writer: &EventWriter,
    agent_run_id: &str,
    session_id: &str,
    annotated_payloads: Vec<serde_json::Value>,
) -> Result<serde_json::Value, String> {
    let projected_payload = annotated_payloads
        .iter()
        .rev()
        .find(|payload| {
            matches!(
                payload.get("type").and_then(serde_json::Value::as_str),
                Some("runtime_event" | "session_event")
            )
        })
        .cloned()
        .ok_or_else(|| {
            format!("stream projection returned no event for agentRunId={agent_run_id}")
        })?;
    for annotated in annotated_payloads {
        event_writer
            .emit(
                "session/update",
                serde_json::json!({
                    "sessionId": session_id,
                    "agentRunId": agent_run_id,
                    "payload": annotated,
                }),
            )
            .map_err(|error| error.to_string())?;
    }
    Ok(projected_payload)
}

pub(crate) fn emit_agent_run_terminal_payload(
    event_writer: &EventWriter,
    agent_run: &agent_runs::AgentRunSummary,
) -> Result<(), String> {
    let payload =
        message_log::terminal_agent_run_stream_projection(agent_run.agent_run_id.as_str())?;
    event_writer
        .emit(
            "session/update",
            serde_json::json!({
                "sessionId": agent_run.session_id.as_str(),
                "agentRunId": agent_run.agent_run_id.as_str(),
                "payload": payload,
            }),
        )
        .map_err(|error| format!("agent run terminal stream emit failed: {error}"))
}

pub(crate) fn model_session_config_and_registry(
    runtime_config: &runtime_config::AgentRuntimeConfigResponse,
) -> Result<(ModelSessionConfig, ModelProviderRegistry), String> {
    let provider_id = runtime_config
        .model_provider_id
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| "global model is not configured; configure a model in Settings".to_string())?
        .to_string();
    let model = runtime_config
        .model
        .as_deref()
        .map(str::trim)
        .filter(|value| !value.is_empty())
        .ok_or_else(|| "global model is not configured; configure a model in Settings".to_string())?
        .to_string();
    model_session_config_and_registry_for(runtime_config, provider_id.as_str(), model.as_str())
}

fn ensure_selected_model_supports_vision(
    runtime_config: &runtime_config::AgentRuntimeConfigResponse,
) -> Result<(), String> {
    let provider_id = runtime_config.model_provider_id.as_deref().ok_or_else(|| {
        "global model is not configured; configure a model in Settings".to_string()
    })?;
    let model = runtime_config.model.as_deref().ok_or_else(|| {
        "global model is not configured; configure a model in Settings".to_string()
    })?;
    let item = runtime_config
        .model_providers
        .iter()
        .flat_map(|provider| provider.models.iter())
        .find(|item| item.provider_id == provider_id && item.model == model)
        .ok_or_else(|| "selected model is unavailable".to_string())?;
    if !item.supports_vision {
        return Err(format!(
            "selected model does not support image input: providerId={provider_id} model={model}"
        ));
    }
    Ok(())
}

pub(crate) fn model_session_config_and_registry_for(
    runtime_config: &runtime_config::AgentRuntimeConfigResponse,
    provider_id: &str,
    model: &str,
) -> Result<(ModelSessionConfig, ModelProviderRegistry), String> {
    let provider_id = provider_id.trim().to_string();
    let model = model.trim().to_string();
    if provider_id.is_empty() || model.is_empty() {
        return Err("providerId and model are required".to_string());
    }
    let model_api_key = runtime_config::model_api_key_for_provider(provider_id.as_str())?;
    let mut registry = ModelProviderRegistry::new();
    let selected_catalog_item = runtime_config
        .model_providers
        .iter()
        .flat_map(|provider| provider.models.iter())
        .find(|item| item.provider_id == provider_id && item.model == model)
        .ok_or_else(|| {
            format!(
                "selected model provider is not configured or model is unavailable: providerId={provider_id} model={model}"
            )
        })?;
    if let Some(diagnostic) = selected_catalog_item.diagnostic.as_deref() {
        return Err(diagnostic.to_string());
    }
    let mut provider = if selected_catalog_item.built_in {
        registry
            .get(provider_id.as_str())
            .cloned()
            .ok_or_else(|| format!("unknown model provider: {provider_id}"))?
    } else {
        let api = selected_catalog_item.model_api.ok_or_else(|| {
            format!("custom model API is missing: providerId={provider_id} model={model}")
        })?;
        custom_model_provider_info(
            provider_id.as_str(),
            api,
            model_api_key.clone(),
            selected_catalog_item.supports_vision,
        )
    };
    if selected_catalog_item.built_in {
        if let Some(api) = selected_catalog_item.model_api {
            provider.wire_api = model_wire_api_to_wire_api(api);
        }
    }
    if provider.auth != AuthSpec::None && model_api_key.is_none() {
        return Err(format!(
            "model provider {} requires API key; configure it in Settings or set the provider-specific API key environment variable",
            provider_id
        ));
    }
    if model_api_key.is_some() && selected_catalog_item.built_in {
        let mut provider_override = provider.clone();
        provider_override.auth =
            auth_spec_with_model_api_key(&provider.auth, model_api_key.clone().expect("checked"));
        registry.insert_user_defined(provider_override);
    } else if !selected_catalog_item.built_in {
        registry.insert_user_defined(provider.clone());
    }
    let max_output_tokens = selected_catalog_item
        .model_max_output_tokens
        .ok_or_else(|| {
            format!(
                "custom model maxOutputTokens is missing: providerId={provider_id} model={model}"
            )
        })?;
    let context_capacity = selected_catalog_item.model_context_tokens.ok_or_else(|| {
        format!("model context capacity is missing: providerId={provider_id} model={model}")
    })?;
    let (_, max_output_tokens) =
        crate::model_budget::from_env(context_capacity, max_output_tokens)?;
    let config = ModelSessionConfig {
        provider_kind: provider.provider_kind.clone(),
        provider_id: provider_id.clone(),
        model: model.clone(),
        api_base: selected_catalog_item.model_api_base.clone(),
        timeout_ms: DEFAULT_MODEL_RESPONSE_HEADERS_TIMEOUT_MS,
        max_retries: DEFAULT_MODEL_MAX_RETRIES,
        retry_backoff_ms: DEFAULT_MODEL_RETRY_BACKOFF_MS,
        max_output_tokens: Some(max_output_tokens),
        thinking_mode: if runtime_config.model_provider_id.as_deref() == Some(provider_id.as_str())
            && runtime_config.model.as_deref() == Some(model.as_str())
        {
            runtime_config.model_thinking_mode.clone()
        } else {
            selected_catalog_item.model_thinking_mode.clone()
        },
        metadata: HashMap::new(),
    };
    Ok((config, registry))
}

#[derive(Debug, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
pub(crate) struct ModelTestRequest {
    provider_id: String,
    model: String,
}

#[derive(Debug, Serialize)]
#[serde(rename_all = "camelCase")]
pub(crate) struct ModelTestResponse {
    pub(crate) http_status: Option<u16>,
    pub(crate) latency_ms: u64,
    pub(crate) output_preview: Option<String>,
    pub(crate) error_keyword: Option<String>,
}

pub(crate) async fn test_model(
    event_writer: &EventWriter,
    request: ModelTestRequest,
) -> Result<ModelTestResponse, String> {
    let started_at = Instant::now();
    let runtime_config = runtime_config::get(runtime_config::AgentRuntimeConfigGetRequest {})?;
    let available_model = runtime_config
        .model_providers
        .iter()
        .flat_map(|provider| provider.models.iter())
        .find(|item| {
            item.provider_id == request.provider_id.trim() && item.model == request.model.trim()
        });
    if available_model.is_none() {
        return Ok(ModelTestResponse {
            http_status: None,
            latency_ms: elapsed_ms(started_at),
            output_preview: None,
            error_keyword: Some("model_not_available".to_string()),
        });
    }
    let (mut config, registry) = match model_session_config_and_registry_for(
        &runtime_config,
        request.provider_id.as_str(),
        request.model.as_str(),
    ) {
        Ok(value) => value,
        Err(error) => {
            return Ok(ModelTestResponse {
                http_status: None,
                latency_ms: elapsed_ms(started_at),
                output_preview: None,
                error_keyword: Some(model_test_keyword(error.as_str())),
            });
        }
    };
    config.timeout_ms = 15_000;
    config.max_retries = 0;
    config.max_output_tokens = Some(32);
    let prompt = PreparedPromptV1::new(
        None,
        vec![ModelMessageV1 {
            message_id: "model-test-user".to_string(),
            role: ModelMessageRoleV1::User,
            content: "Reply with a short connectivity confirmation.".to_string(),
            tool_calls: Vec::new(),
            tool_call_id: None,
            reasoning_content: None,
        }],
        Vec::new(),
        ModelToolChoice::None,
        32,
    )?;
    let request = centaeris_core::model::ModelClientRequest {
        session_id: "model-test".to_string(),
        turn_id: "model-test".to_string(),
        loop_index: 0,
        provider_prompt_cache_key: None,
        provider_prompt_cache_retention: None,
        system_prompt_manifest_json: None,
        compression_stats_json: None,
        context_token_estimate: 32,
        prepared_prompt: prompt,
        session_config: config.clone(),
    };
    let transport = ModelTestTransport::new(ReqwestJsonHttpTransport::for_session(
        &request.session_id,
        &config.provider_id,
        || event_writer.model_http_client(),
    )?);
    let http_status = transport.http_status.clone();
    let result = match model_config_wire_api(&registry, &config)? {
        WireApi::AnthropicMessages => {
            AnthropicMessagesModelClient::new(registry, transport)
                .generate(&request)
                .await
        }
        WireApi::OpenAiResponses => {
            OpenAiResponsesModelClient::new(registry, transport)
                .generate(&request)
                .await
        }
        WireApi::OpenAiChatCompletions => {
            OpenAiCompatibleModelClient::new(registry, transport)
                .generate(&request)
                .await
        }
        unsupported => {
            return Err(format!(
                "model test does not support wire API {unsupported:?}"
            ))
        }
    };
    let http_status = http_status.lock().ok().and_then(|status| *status);
    match result {
        Ok(response) => Ok(ModelTestResponse {
            http_status,
            latency_ms: elapsed_ms(started_at),
            output_preview: Some(model_test_preview(
                response.generate_result.content.as_str(),
            )),
            error_keyword: None,
        }),
        Err(error) => Ok(ModelTestResponse {
            http_status,
            latency_ms: elapsed_ms(started_at),
            output_preview: None,
            error_keyword: Some(model_test_error_keyword(&error)),
        }),
    }
}

struct ModelTestTransport {
    inner: ReqwestJsonHttpTransport,
    http_status: Arc<Mutex<Option<u16>>>,
}

impl ModelTestTransport {
    fn new(inner: ReqwestJsonHttpTransport) -> Self {
        Self {
            inner,
            http_status: Arc::new(Mutex::new(None)),
        }
    }

    fn record(&self, response: &Result<JsonHttpResponse, centaeris_core::model::TransportError>) {
        if let Ok(response) = response {
            if let Ok(mut status) = self.http_status.lock() {
                *status = Some(response.status_code);
            }
        }
    }
}

impl JsonHttpTransport for ModelTestTransport {
    fn execute_json<'a>(&'a self, request: &'a JsonHttpRequest) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            let response = self.inner.execute_json(request).await;
            self.record(&response);
            response
        })
    }

    fn execute_sse<'a>(
        &'a self,
        request: &'a JsonHttpRequest,
        on_data: &'a mut (dyn FnMut(String) -> ControlFlow<()> + Send),
    ) -> JsonHttpFuture<'a> {
        Box::pin(async move {
            let response = self.inner.execute_sse(request, on_data).await;
            self.record(&response);
            response
        })
    }
}

fn elapsed_ms(started_at: Instant) -> u64 {
    started_at
        .elapsed()
        .as_millis()
        .try_into()
        .unwrap_or(u64::MAX)
}

fn model_test_preview(value: &str) -> String {
    model_test_keyword(value)
}

fn model_test_error_keyword(error: &ModelClientError) -> String {
    error
        .provider_code
        .as_deref()
        .filter(|value| !value.trim().is_empty())
        .map(model_test_keyword)
        .unwrap_or_else(|| model_test_keyword(error.message.as_str()))
}

fn model_test_keyword(value: &str) -> String {
    let value = value.split_whitespace().collect::<Vec<_>>().join(" ");
    if value.chars().count() <= 96 {
        return value;
    }
    format!("{}...", value.chars().take(93).collect::<String>())
}

fn custom_model_provider_info(
    provider_id: &str,
    api: runtime_config::CustomModelProviderApi,
    api_key: Option<String>,
    supports_vision: bool,
) -> ModelProviderInfo {
    let (provider_kind, wire_api, auth, http_headers) = match api {
        runtime_config::CustomModelProviderApi::OpenAiCompletions => (
            ModelProviderKind::Custom,
            WireApi::OpenAiChatCompletions,
            api_key
                .as_deref()
                .map(|key| AuthSpec::StaticHeader {
                    header_name: "authorization".to_string(),
                    value: format!("Bearer {}", key.trim()),
                })
                .unwrap_or(AuthSpec::None),
            HashMap::new(),
        ),
        runtime_config::CustomModelProviderApi::OpenAiResponses => (
            ModelProviderKind::Custom,
            WireApi::OpenAiResponses,
            api_key
                .as_deref()
                .map(|key| AuthSpec::StaticHeader {
                    header_name: "authorization".to_string(),
                    value: format!("Bearer {}", key.trim()),
                })
                .unwrap_or(AuthSpec::None),
            HashMap::new(),
        ),
        runtime_config::CustomModelProviderApi::AnthropicMessages => (
            ModelProviderKind::Custom,
            WireApi::AnthropicMessages,
            api_key
                .as_deref()
                .map(|key| AuthSpec::StaticHeader {
                    header_name: "x-api-key".to_string(),
                    value: key.trim().to_string(),
                })
                .unwrap_or(AuthSpec::None),
            HashMap::from([("anthropic-version".to_string(), "2023-06-01".to_string())]),
        ),
    };
    ModelProviderInfo {
        provider_key: provider_id.to_string(),
        name: provider_id.to_string(),
        provider_kind,
        base_url: None,
        wire_api,
        auth,
        http_headers,
        env_http_headers: HashMap::new(),
        default_timeout_ms: Some(DEFAULT_MODEL_RESPONSE_HEADERS_TIMEOUT_MS),
        default_max_retries: Some(DEFAULT_MODEL_MAX_RETRIES),
        default_retry_backoff_ms: Some(DEFAULT_MODEL_RETRY_BACKOFF_MS),
        capability_profile: CapabilityProfile {
            supports_streaming: true,
            supports_tool_calls: true,
            supports_vision,
            ..CapabilityProfile::default()
        },
        metadata: HashMap::new(),
    }
}

fn model_wire_api_to_wire_api(api: runtime_config::CustomModelProviderApi) -> WireApi {
    match api {
        runtime_config::CustomModelProviderApi::OpenAiCompletions => WireApi::OpenAiChatCompletions,
        runtime_config::CustomModelProviderApi::OpenAiResponses => WireApi::OpenAiResponses,
        runtime_config::CustomModelProviderApi::AnthropicMessages => WireApi::AnthropicMessages,
    }
}

fn auth_spec_with_model_api_key(source: &AuthSpec, model_api_key: String) -> AuthSpec {
    match source {
        AuthSpec::ApiKeyEnv {
            header_name,
            prefix,
            ..
        } => AuthSpec::StaticHeader {
            header_name: header_name.clone(),
            value: apply_auth_prefix(model_api_key.as_str(), prefix.as_deref()),
        },
        AuthSpec::BearerEnv { .. } | AuthSpec::None => AuthSpec::StaticHeader {
            header_name: "authorization".to_string(),
            value: format!("Bearer {}", model_api_key.trim()),
        },
        AuthSpec::StaticHeader { header_name, .. } => AuthSpec::StaticHeader {
            header_name: header_name.clone(),
            value: model_api_key.trim().to_string(),
        },
        AuthSpec::CommandToken {
            header_name,
            prefix,
            ..
        } => AuthSpec::StaticHeader {
            header_name: header_name.clone(),
            value: apply_auth_prefix(model_api_key.as_str(), prefix.as_deref()),
        },
    }
}

fn apply_auth_prefix(value: &str, prefix: Option<&str>) -> String {
    match prefix {
        Some(prefix_value) if !prefix_value.trim().is_empty() => {
            format!("{} {}", prefix_value.trim(), value.trim())
        }
        _ => value.trim().to_string(),
    }
}

pub(crate) fn model_config_wire_api(
    registry: &ModelProviderRegistry,
    config: &ModelSessionConfig,
) -> Result<WireApi, String> {
    Ok(registry
        .get(config.provider_id.as_str())
        .ok_or_else(|| format!("unknown model provider: {}", config.provider_id))?
        .wire_api
        .clone())
}

pub(crate) struct SingleModelSessionConfigStore {
    pub(crate) session_id: String,
    pub(crate) config: ModelSessionConfig,
}

impl centaeris_core::model::ModelSessionConfigStore for SingleModelSessionConfigStore {
    fn get_session_config(&self, session_id: &str) -> Result<Option<ModelSessionConfig>, String> {
        if session_id == self.session_id {
            return Ok(Some(self.config.clone()));
        }
        Ok(Some(self.config.clone()))
    }
}

fn normalize_session_id(raw: Option<&str>) -> String {
    raw.map(str::trim)
        .filter(|value| !value.is_empty())
        .map(ToString::to_string)
        .unwrap_or_else(|| "chat-default".to_string())
}

pub(crate) fn agent_runtime_store_db_path() -> PathBuf {
    if let Some(path_raw) = std::env::var_os("CENTAERIS_AGENT_RUNTIME_DB_PATH") {
        return PathBuf::from(path_raw);
    }
    user_data_layout::runtime_store_db_path()
}

pub(crate) fn agent_runtime_store_actor() -> Result<RuntimeStoreActor, String> {
    Ok(agent_runtime_store_actor_state()?.actor)
}

fn agent_runtime_store_actor_state() -> Result<AgentRuntimeStoreActorState, String> {
    let db_path = agent_runtime_store_db_path();
    let actor_state = AGENT_RUNTIME_STORE_ACTOR.get_or_init(|| Mutex::new(None));
    let mut guard = actor_state
        .lock()
        .map_err(|_| "agent runtime store actor lock poisoned".to_string())?;
    if let Some(state) = guard.as_ref() {
        if state.db_path == db_path {
            return Ok(state.clone());
        }
    }

    let store = SqliteRuntimeStore::new(db_path.as_path())?;
    crate::source_reconstruction::migrate_external_facts(db_path.as_path())?;
    let admission = runtime_store_admission(
        RUNTIME_STORE_ADMISSION.get_or_init(|| Mutex::new(HashMap::new())),
        &db_path,
    )?;
    let actor = RuntimeStoreActor::start_with_admission(store, admission.clone())
        .map_err(|error| error.to_string())?;
    let state = AgentRuntimeStoreActorState {
        db_path,
        actor,
        #[cfg(feature = "native-job-store")]
        admission,
    };
    *guard = Some(state.clone());
    Ok(state)
}

fn runtime_store_admission(
    budgets: &Mutex<HashMap<PathBuf, Weak<tokio::sync::Semaphore>>>,
    db_path: &Path,
) -> Result<Arc<tokio::sync::Semaphore>, String> {
    // Assembly has already opened this database. Relative paths and aliases
    // must not create an additional accepted-work budget for the same file.
    let key = std::fs::canonicalize(db_path)
        .map_err(|error| format!("canonicalize runtime store admission path failed: {error}"))?;
    let mut budgets = budgets
        .lock()
        .map_err(|_| "runtime store admission registry lock poisoned")?;
    if let Some(admission) = budgets.get(&key).and_then(Weak::upgrade) {
        return Ok(admission);
    }
    budgets.retain(|_, budget| budget.strong_count() != 0);
    let admission = Arc::new(tokio::sync::Semaphore::new(
        RUNTIME_STORE_ACCEPTED_WORK_LIMIT,
    ));
    budgets.insert(key, Arc::downgrade(&admission));
    Ok(admission)
}

fn required_string(raw: &str, field_name: &str) -> Result<String, String> {
    let value = raw.trim();
    if value.is_empty() {
        return Err(format!("{field_name} is required"));
    }
    Ok(value.to_string())
}

#[cfg(test)]
mod tests {
    use super::*;
    use centaeris_core::model::ToolCallEnvelope;
    use centaeris_core::session::store::AgentRuntimeSnapshotStorePort;
    use std::collections::HashMap;
    use std::fs;
    use std::time::Duration;

    #[test]
    fn shared_admission_registry_reuses_live_database_budget_across_paths_and_switches() {
        let cwd = std::env::current_dir().unwrap();
        let relative =
            PathBuf::from("target").join(format!("admission-registry-{}", new_turn_id()));
        let directory = cwd.join(&relative);
        fs::create_dir_all(&directory).unwrap();
        let a = directory.join("a.db");
        let b = directory.join("b.db");
        fs::write(&a, []).unwrap();
        fs::write(&b, []).unwrap();
        let registry = Mutex::new(HashMap::new());
        let first = runtime_store_admission(&registry, &a).unwrap();
        let other = runtime_store_admission(&registry, &b).unwrap();
        let returned = runtime_store_admission(&registry, &relative.join("a.db")).unwrap();
        let alias = runtime_store_admission(&registry, &directory.join(".").join("a.db")).unwrap();
        assert!(Arc::ptr_eq(&first, &returned));
        assert!(Arc::ptr_eq(&first, &alias));
        assert!(!Arc::ptr_eq(&first, &other));
        let held = first
            .clone()
            .try_acquire_many_owned(RUNTIME_STORE_ACCEPTED_WORK_LIMIT as u32)
            .unwrap();
        assert_eq!(returned.available_permits(), 0);
        assert_eq!(alias.available_permits(), 0);
        assert_eq!(other.available_permits(), RUNTIME_STORE_ACCEPTED_WORK_LIMIT);
        drop(held);
        drop(first);
        drop(returned);
        drop(alias);
        // A dead budget has no accepted work and can be reconstructed.
        let fresh = runtime_store_admission(&registry, &a).unwrap();
        assert_eq!(fresh.available_permits(), RUNTIME_STORE_ACCEPTED_WORK_LIMIT);
        fs::remove_dir_all(&directory).unwrap();
    }

    fn prompt_request(operation_id: &str, session_id: &str, message: &str) -> AgentInputRequest {
        serde_json::from_value(serde_json::json!({
            "operationId": operation_id,
            "sessionId": session_id,
            "message": message,
        }))
        .expect("session/prompt request")
    }

    fn prompt_event_writer(
        viewer_id: &str,
    ) -> (
        Arc<crate::runtime_rpc_transport::RuntimeServerClientHub>,
        EventWriter,
        tokio::sync::mpsc::Receiver<crate::runtime_rpc_transport::OutboundFrame>,
    ) {
        let clients = Arc::new(crate::runtime_rpc_transport::RuntimeServerClientHub::default());
        let (event_writer, outbound) = clients
            .connect()
            .expect("connect prompt client")
            .expect("runtime server accepts prompt client");
        event_writer
            .register_client(crate::runtime_server::RuntimeClientKind::Desktop, viewer_id)
            .expect("register prompt client");
        (clients, event_writer, outbound)
    }

    async fn stop_prompt_agent_run(event_writer: &EventWriter, response: &AgentInputResponse) {
        let _ = cancel_agent_run(
            event_writer.clone(),
            agent_runs::AgentRunCancelRequest {
                agent_run_id: Some(response.agent_run_id.clone()),
                session_id: Some(response.session_id.clone()),
                reason: Some("test_cleanup".to_string()),
            },
        );
        for _ in 0..200 {
            if event_writer
                .active_agent_run(response.agent_run_id.as_str())
                .expect("inspect active prompt AgentRun")
                .is_none()
            {
                return;
            }
            tokio::time::sleep(Duration::from_millis(10)).await;
        }
        panic!("prompt AgentRun did not stop during test cleanup");
    }

    struct PromptTestEnvironment {
        root: PathBuf,
        workspace: PathBuf,
        previous_data_dir: Option<std::ffi::OsString>,
        previous_log_dir: Option<std::ffi::OsString>,
        previous_db_path: Option<std::ffi::OsString>,
        previous_agent_prompt: Option<std::ffi::OsString>,
    }

    impl PromptTestEnvironment {
        fn new(name: &str) -> Self {
            let root = unique_test_dir(name);
            let workspace = root.join("workspace");
            fs::create_dir_all(workspace.as_path()).expect("create workspace");
            let previous_data_dir = std::env::var_os("CENTAERIS_DESKTOP_DATA_DIR");
            let previous_log_dir = std::env::var_os("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR");
            let previous_db_path = std::env::var_os("CENTAERIS_AGENT_RUNTIME_DB_PATH");
            let previous_agent_prompt = std::env::var_os("CENTAERIS_AGENT_PROMPT");
            std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", &root);
            std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", root.join("sessions"));
            std::env::set_var(
                "CENTAERIS_AGENT_RUNTIME_DB_PATH",
                root.join("runtime-state.sqlite3"),
            );
            Self {
                root,
                workspace,
                previous_data_dir,
                previous_log_dir,
                previous_db_path,
                previous_agent_prompt,
            }
        }

        fn create_session(&self, title: &str) -> Result<sessions::SessionItemResponse, String> {
            sessions::create(sessions::SessionCreateRequest {
                title: Some(title.to_string()),
                cwd: self.workspace.to_string_lossy().to_string(),
            })
        }
    }

    impl Drop for PromptTestEnvironment {
        fn drop(&mut self) {
            match self.previous_data_dir.take() {
                Some(value) => std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", value),
                None => std::env::remove_var("CENTAERIS_DESKTOP_DATA_DIR"),
            }
            match self.previous_log_dir.take() {
                Some(value) => std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", value),
                None => std::env::remove_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR"),
            }
            match self.previous_db_path.take() {
                Some(value) => std::env::set_var("CENTAERIS_AGENT_RUNTIME_DB_PATH", value),
                None => std::env::remove_var("CENTAERIS_AGENT_RUNTIME_DB_PATH"),
            }
            match self.previous_agent_prompt.take() {
                Some(value) => std::env::set_var("CENTAERIS_AGENT_PROMPT", value),
                None => std::env::remove_var("CENTAERIS_AGENT_PROMPT"),
            }
            fs::remove_dir_all(self.root.as_path()).ok();
        }
    }

    #[test]
    fn agent_sdk_preserves_rpc_receipts_subscription_and_cancellation() {
        use crate::handlers::{handle_request, RuntimeHostState};
        use crate::protocol::HostCommandRequest;
        use crate::session_api::{connect_native, LocalSessionApi, SessionPrompt};
        use tokio::io::{AsyncReadExt, AsyncWriteExt};

        let guard = message_log::test_env_mutex()
            .lock()
            .expect("test environment lock");
        let environment = PromptTestEnvironment::new("local-session-api");
        let runtime = tokio::runtime::Runtime::new().expect("local Session runtime");
        let result = runtime.block_on(async {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
            let address = listener.local_addr()?;
            let (requested, request_received) = tokio::sync::oneshot::channel();
            let model = tokio::spawn(async move {
                let (mut stream, _) = listener.accept().await.expect("fixture connection");
                let mut request = Vec::new();
                let mut buffer = [0; 4096];
                while !request.windows(4).any(|bytes| bytes == b"\r\n\r\n") {
                    let count = stream.read(&mut buffer).await.expect("fixture request");
                    assert!(count > 0, "model request ended before its headers");
                    request.extend_from_slice(&buffer[..count]);
                }
                let response = concat!(
                    "HTTP/1.1 200 OK\r\n",
                    "Content-Type: text/event-stream\r\n",
                    "Connection: close\r\n\r\n",
                    "data: {\"id\":\"fixture\",\"choices\":[{\"index\":0,",
                    "\"delta\":{\"role\":\"assistant\",\"content\":\"fixture output\"},",
                    "\"finish_reason\":null}]}\n\n",
                );
                stream
                    .write_all(response.as_bytes())
                    .await
                    .expect("fixture response");
                let _ = requested.send(());
                // Keep the response open so cancel must interrupt an active request.
                std::future::pending::<()>().await;
            });
            let outcome = async {
                runtime_config::set(serde_json::from_value(serde_json::json!({
                    "customModelProviders": [{
                        "providerId": "custom.session-api",
                        "name": "Local fixture",
                        "baseUrl": format!("http://{address}/v1"),
                        "api": "openai-completions",
                        "models": [{
                            "model": "fixture-model",
                            "contextTokens": "32k",
                            "maxOutputTokens": "4k",
                            "supportsVision": false
                        }]
                    }]
                }))?)?;
                runtime_config::set(serde_json::from_value(serde_json::json!({
                    "modelProviderId": "custom.session-api",
                    "modelApiKey": "synthetic-fixture-key",
                }))?)?;
                runtime_config::set(serde_json::from_value(serde_json::json!({
                    "modelProviderId": "custom.session-api",
                    "model": "fixture-model",
                }))?)?;
                let (clients, writer, _outbound) = prompt_event_writer("session-api-owner");
                let mut native = connect_native(&clients, "native-api-owner")?;
                let mut host = RuntimeHostState::default();
                let create = serde_json::json!({
                    "operationId": "session-api-create",
                    "title": "Session API",
                    "cwd": environment.workspace.to_string_lossy(),
                });
                let session = native
                    .create_session(serde_json::from_value(create.clone())?)
                    .await?;
                let replay = handle_request(
                    &mut host,
                    HostCommandRequest {
                        command: "session/new".into(),
                        payload: serde_json::json!({"request": create}),
                    },
                    writer.clone(),
                )?;
                assert_eq!(
                    replay["id"],
                    session.id(),
                    "RPC must recover the API's Session"
                );
                let prompt = serde_json::json!({
                    "operationId": "session-api-prompt",
                    "sessionId": session.id(),
                    "message": "hello",
                });
                let response = session
                    .send(SessionPrompt::new(
                        "session-api-prompt".try_into()?,
                        "hello".to_string(),
                    ))
                    .await?;
                let replay: AgentInputResponse = serde_json::from_value(handle_request(
                    &mut host,
                    HostCommandRequest {
                        command: "session/prompt".into(),
                        payload: serde_json::json!({"request": prompt.clone()}),
                    },
                    writer.clone(),
                )?)?;
                assert_eq!(
                    replay, response,
                    "RPC replay must preserve the SDK's Run and Turn"
                );
                tokio::time::timeout(Duration::from_secs(20), request_received).await??;

                let other_session = native
                    .create_session(serde_json::from_value(serde_json::json!({
                        "operationId": "session-api-other-create",
                        "title": "Other Session",
                        "cwd": environment.workspace.to_string_lossy(),
                    }))?)
                    .await?;
                let wrong_subscription = other_session
                    .subscribe(Some(&response.agent_run_id))
                    .await
                    .unwrap_err();
                assert_eq!(wrong_subscription.code(), "invalid_request");
                let wrong_cancellation = other_session
                    .cancel(
                        &response.agent_run_id,
                        Some("test_wrong_session".to_string()),
                    )
                    .await
                    .unwrap_err();
                assert_eq!(wrong_cancellation.code(), "invalid_request");

                let subscription = session.subscribe(Some(&response.agent_run_id)).await?;
                assert_eq!(subscription.viewer_id, "native-api-owner");
                assert_eq!(
                    subscription
                        .agent_run
                        .expect("native attached Run")
                        .agent_run_id,
                    response.agent_run_id
                );

                let (subscriber, mut updates) = clients.connect()?.expect("subscriber connection");
                subscriber.register_client(
                    crate::runtime_server::RuntimeClientKind::Tui,
                    "session-api-observer",
                )?;
                let subscription = LocalSessionApi::new(subscriber.clone()).subscribe(
                    agent_runs::AgentRunAttachRequest {
                        agent_run_id: Some(response.agent_run_id.clone()),
                        session_id: Some(session.id().to_owned()),
                        viewer_id: Some("session-api-observer".into()),
                    },
                )?;
                assert_eq!(subscription.viewer_id, "session-api-observer");
                assert_eq!(
                    subscription.agent_run.expect("attached Run").agent_run_id,
                    response.agent_run_id
                );
                let cancelled = session
                    .cancel(&response.agent_run_id, Some("user_cancelled".to_string()))
                    .await?;
                assert!(cancelled.cancel_accepted);
                tokio::time::timeout(Duration::from_secs(10), async {
                    while writer.active_agent_run(&response.agent_run_id)?.is_some() {
                        tokio::time::sleep(Duration::from_millis(10)).await;
                    }
                    Ok::<(), String>(())
                })
                .await??;
                let notification = tokio::time::timeout(Duration::from_secs(5), updates.recv())
                    .await?
                    .ok_or("subscription closed before delivering a Session event")?;
                let notification: Value = serde_json::from_str(&notification)?;
                assert_eq!(notification["method"], "session/update");
                assert_eq!(notification["params"]["sessionId"], session.id());
                let event = native.next_event().await.expect("native Session event");
                assert_eq!(event.method, "session/update");
                assert_eq!(event.params["sessionId"], session.id());
                assert_eq!(
                    native.wait_for_run(&response.agent_run_id).await?.status,
                    "cancelled"
                );
                let run =
                    message_log::project_agent_run(&response.agent_run_id)?.expect("durable Run");
                assert_eq!(run.status, "cancelled");
                assert_eq!(
                    message_log::project_agent_runs_for_session(session.id())?.len(),
                    1
                );
                let reopened = native.open_session(session.id()).await?;
                assert_eq!(reopened.load().await?.id, session.id());
                drop(native);
                let disconnected = session.load().await.unwrap_err();
                assert_eq!(disconnected.code(), "transport_error");
                clients.disconnect(&subscriber)?;
                clients.disconnect(&writer)?;
                Ok::<(), Box<dyn std::error::Error>>(())
            }
            .await;
            model.abort();
            let _ = model.await;
            outcome
        });
        drop(runtime);
        drop(environment);
        drop(guard);
        result.expect("Agent SDK and RPC behavioral equivalence");
    }

    #[test]
    fn successful_agent_run_retains_verified_source_checkpoint_for_the_next_admission() {
        use tokio::io::{AsyncReadExt, AsyncWriteExt};

        let guard = message_log::test_env_mutex()
            .lock()
            .expect("test environment lock");
        let environment = PromptTestEnvironment::new("warm-source-checkpoint");
        std::env::remove_var("CENTAERIS_AGENT_PROMPT");
        let runtime = tokio::runtime::Runtime::new().expect("prompt test runtime");
        let result = runtime.block_on(async {
            let listener = tokio::net::TcpListener::bind("127.0.0.1:0").await?;
            let address = listener.local_addr()?;
            let (requests, mut captured_requests) = tokio::sync::mpsc::channel(2);
            let model = tokio::spawn(async move {
                for _ in 0..2 {
                    let (mut stream, _) = listener.accept().await.expect("fixture connection");
                    let mut request = Vec::new();
                    let mut buffer = [0; 4096];
                    let header_end = loop {
                        if let Some(offset) = request.windows(4).position(|bytes| bytes == b"\r\n\r\n") {
                            break offset + 4;
                        }
                        let count = stream.read(&mut buffer).await.expect("fixture request headers");
                        assert!(count > 0, "request ended before headers");
                        request.extend_from_slice(&buffer[..count]);
                    };
                    let headers = String::from_utf8_lossy(&request[..header_end]);
                    let length = headers.lines().find_map(|line| {
                        let (name, value) = line.split_once(':')?;
                        name.eq_ignore_ascii_case("content-length").then(|| value.trim().parse::<usize>().expect("fixture content length"))
                    }).expect("model JSON request content length");
                    while request.len() < header_end + length {
                        let count = stream.read(&mut buffer).await.expect("fixture request body");
                        assert!(count > 0, "request ended before body");
                        request.extend_from_slice(&buffer[..count]);
                    }
                    let body: serde_json::Value = serde_json::from_slice(&request[header_end..header_end + length])
                        .expect("model request JSON");
                    requests.send(body).await.expect("capture model request");
                    let body = concat!(
                        "data: {\"id\":\"fixture\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"verified final\"},\"finish_reason\":null}]}\n\n",
                        "data: {\"id\":\"fixture\",\"choices\":[{\"index\":0,\"delta\":{},\"finish_reason\":\"stop\"}]}\n\n",
                        "data: [DONE]\n\n",
                    );
                    let response = format!("HTTP/1.1 200 OK\r\nContent-Type: text/event-stream\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}", body.len());
                    stream.write_all(response.as_bytes()).await.expect("fixture response");
                    stream.shutdown().await.expect("fixture response shutdown");
                }
            });
            let outcome = async {
                runtime_config::set(serde_json::from_value(serde_json::json!({
                    "customModelProviders": [{"providerId":"custom.warm-source", "name":"Local fixture",
                        "baseUrl":format!("http://{address}/v1"), "api":"openai-completions",
                        "models":[{"model":"fixture-model", "contextTokens":"200k", "maxOutputTokens":"32k", "supportsVision":false}]}]
                }))?)?;
                runtime_config::set(serde_json::from_value(serde_json::json!({
                    "modelProviderId":"custom.warm-source", "modelApiKey":"synthetic-fixture-key"
                }))?)?;
                runtime_config::set(serde_json::from_value(serde_json::json!({
                    "modelProviderId":"custom.warm-source", "model":"fixture-model"
                }))?)?;
                let session = environment.create_session("warm source checkpoint")?;
                let (_clients, writer, _outbound) = prompt_event_writer("warm-source-viewer");
                let default_prompt = "Help the user accomplish their objective using the available tools.";
                let custom_prompt = "Use primary sources.\nReport conflicting evidence.";
                for index in 0..2 {
                    if index == 1 {
                        std::env::set_var("CENTAERIS_AGENT_PROMPT", "\r\nUse primary sources.\r\nReport conflicting evidence.\r\n");
                        message_log::TEST_DOCUMENT_READS.with(|reads| reads.borrow_mut().clear());
                    }
                    let response = input(writer.clone(), prompt_request(
                        &format!("warm-source-{index}"), &session.id, "continue the verified task",
                    )).map_err(|error| error.to_string())?;
                    if index == 1 {
                        assert!(message_log::TEST_DOCUMENT_READS.with(|reads| reads.borrow().is_empty()),
                            "the next admission must reuse the successful loop's source proof");
                    }
                    tokio::time::timeout(Duration::from_secs(20), async {
                        while writer.active_agent_run(&response.agent_run_id)?.is_some() {
                            tokio::time::sleep(Duration::from_millis(10)).await;
                        }
                        Ok::<(), String>(())
                    }).await??;
                    let completed = message_log::project_agent_run(&response.agent_run_id)?.ok_or("completed Run missing")?;
                    assert_eq!(completed.status, "succeeded");
                    let request = captured_requests.recv().await.ok_or("model request was not captured")?;
                    let messages = request["messages"].as_array().ok_or("model messages missing")?;
                    let system = messages.first().filter(|message| message["role"] == "system")
                        .and_then(|message| message["content"].as_str()).ok_or("system prompt missing")?;
                    assert!(system.starts_with("# Harness\n\nYou are running inside Centaeris"));
                    if index == 0 {
                        assert!(system.contains(default_prompt));
                    } else {
                        assert_eq!(system.matches(custom_prompt).count(), 1);
                        assert!(messages.iter().all(|message| {
                            !message["content"].as_str().is_some_and(|text| text.contains(default_prompt))
                        }));
                        assert!(messages.iter().any(|message| {
                            message["role"] == "assistant" && message["content"] == "verified final"
                        }));
                    }
                }
                Ok::<(), Box<dyn std::error::Error>>(())
            }.await;
            model.abort();
            let _ = model.await;
            outcome
        });
        drop(runtime);
        drop(environment);
        drop(guard);
        result.expect("successful loop warm source checkpoint");
    }

    #[test]
    fn session_prompt_loop_preserves_model_retryability_metadata() {
        assert!(session_prompt_loop_failure_retryable(
            "model_client_error(kind=provider_response_interrupted,retryable=true): read SSE chunk failed"
        ));
        assert!(!session_prompt_loop_failure_retryable(
            "model_client_error(kind=invalid_request,retryable=false): bad request"
        ));
        assert!(!session_prompt_loop_failure_retryable(
            "session store failed before model request"
        ));
    }

    #[test]
    fn live_text_recovery_request_starts_from_the_preserved_prefix() {
        let root = tempfile::tempdir().expect("create live text test root");
        let mut live_text = LiveTextAccumulator::new(
            "session_1".to_string(),
            "turn_1".to_string(),
            "run_1".to_string(),
        );
        live_text.journal_root = root.path().to_path_buf();

        let payloads = live_text
            .begin_model_request("turn_1:2", "partial")
            .expect("recovery request");

        assert!(payloads.is_empty());
        assert_eq!(live_text.content(), "partial");
        let retained = LiveTextJournal::read_snapshot(root.path(), "run_1")
            .expect("read seeded journal")
            .expect("retained prefix is committed at request start");
        assert_eq!(retained.key.turn_id, "turn_1:2");
        assert_eq!(retained.revision, 1);
        assert_eq!(retained.content, "partial");
    }

    #[test]
    fn live_text_rollover_publishes_retained_prefix_at_request_start() {
        let _guard = message_log::test_env_mutex()
            .lock()
            .expect("test environment lock");
        let _environment = PromptTestEnvironment::new("live-text-rollover");
        let mut accumulator =
            LiveTextAccumulator::new("session_1".into(), "turn_1".into(), "run_1".into());
        let first = accumulator
            .push(serde_json::json!({
                "event": {"type": "ModelTextDelta", "payload": {"delta": "旧🦀"}}
            }))
            .expect("publish first snapshot");
        assert_eq!(first.len(), 1);

        let rollover = accumulator
            .begin_model_request("turn_2", "保留🦀")
            .expect("roll over journal");
        assert!(rollover.is_empty());
        let retained = LiveTextJournal::read_snapshot(&accumulator.journal_root, "run_1")
            .expect("read rolled-over journal")
            .expect("rollover keeps the journal visible");
        assert_eq!(retained.key.turn_id, "turn_2");
        assert_eq!(retained.revision, 2);
        assert_eq!(retained.content, "保留🦀");

        assert!(accumulator
            .begin_model_request("turn_3", "")
            .expect("start an empty turn")
            .is_empty());
        assert!(
            LiveTextJournal::read_snapshot(&accumulator.journal_root, "run_1")
                .expect("check empty turn journal")
                .is_none()
        );
        let response = agent_runs::live_snapshot(agent_runs::AgentRunLiveSnapshotRequest {
            agent_run_id: "run_1".to_string(),
        })
        .expect("read empty turn via live snapshot RPC");
        assert!(response.live_snapshot.is_none());

        let next = accumulator
            .push(serde_json::json!({
                "event": {"type": "ModelTextDelta", "payload": {"delta": "新 turn"}}
            }))
            .expect("publish next turn's first snapshot");
        assert_eq!(next.len(), 1);
        assert_eq!(next[0]["event"]["payload"]["revision"], 3);
        assert_eq!(next[0]["event"]["payload"]["text"], "新 turn");
    }

    #[test]
    fn live_text_journal_only_prefix_preserves_first_visible_flush() {
        let root = tempfile::tempdir().expect("create live text test root");
        let mut accumulator =
            LiveTextAccumulator::new("session_1".into(), "turn_1".into(), "run_1".into());
        accumulator.journal_root = root.path().to_path_buf();
        assert!(accumulator
            .begin_model_request("turn_2", "前缀🦀")
            .expect("start recovery request")
            .is_empty());
        assert!(accumulator
            .flush()
            .expect("flush after retained prefix")
            .is_empty());

        let first = accumulator
            .push(serde_json::json!({
                "event": {"type": "ModelTextDelta", "payload": {"delta": "续写"}}
            }))
            .expect("publish first visible snapshot");
        assert_eq!(first.len(), 1);
        assert_eq!(first[0]["event"]["payload"]["revision"], 2);
        assert_eq!(first[0]["event"]["payload"]["text"], "前缀🦀续写");

        // Keep subsequent updates in the same batch without a wall-clock race.
        accumulator.last_flush = Some(Instant::now() + std::time::Duration::from_secs(60));
        let reasoning = serde_json::json!({
            "blockId": "reasoning:request_1",
            "requestId": "request_1",
            "text": "推理🧠"
        });
        for event in [
            serde_json::json!({"type": "ModelTextDelta", "payload": {"delta": "丢弃"}}),
            serde_json::json!({"type": "Reasoning", "status": "streaming", "payload": reasoning}),
            serde_json::json!({"type": "ModelTextReplace", "payload": {"content": "更正🍊"}}),
            serde_json::json!({"type": "ModelTextDelta", "payload": {"delta": "续"}}),
            serde_json::json!({"type": "ModelTextDelta", "payload": {"delta": "é"}}),
        ] {
            assert!(accumulator
                .push(serde_json::json!({"event": event}))
                .expect("buffer live update")
                .is_empty());
        }
        let second = accumulator.flush().expect("publish one buffered snapshot");
        assert_eq!(second.len(), 1);
        assert_eq!(
            second[0]["event"]["payload"],
            serde_json::json!({"revision": 3, "text": "更正🍊续é", "reasoning": reasoning})
        );
        let persisted = LiveTextJournal::read_snapshot(root.path(), "run_1")
            .expect("read committed journal")
            .expect("journal remains visible");
        assert_eq!(persisted.revision, 3);
        assert_eq!(persisted.content, "更正🍊续é");
        assert_eq!(persisted.reasoning, Some(reasoning));
        assert!(accumulator.flush().expect("flush empty batch").is_empty());
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn cancellation_closes_open_tool_call_before_agent_run_terminal() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let root = unique_test_dir("cancel-open-tool-call");
        let workspace = root.join("workspace");
        fs::create_dir_all(workspace.as_path()).expect("create workspace");
        let previous_data_dir = std::env::var_os("CENTAERIS_DESKTOP_DATA_DIR");
        let previous_log_dir = std::env::var_os("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR");
        let previous_db_path = std::env::var_os("CENTAERIS_AGENT_RUNTIME_DB_PATH");
        std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", &root);
        std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", root.join("sessions"));
        std::env::set_var(
            "CENTAERIS_AGENT_RUNTIME_DB_PATH",
            root.join("runtime-state.sqlite3"),
        );
        let result = (|| {
            let session = sessions::create(sessions::SessionCreateRequest {
                title: Some("cancel open tool call".to_string()),
                cwd: workspace.to_string_lossy().to_string(),
            })?;
            let agent_run_id = "agent-run-cancel-open-tool";
            let turn_id = "turn-cancel-open-tool";
            message_log::append_agent_run_started(
                session.id.as_str(),
                turn_id,
                agent_run_id,
                "run a tool",
                1,
            )?;
            let call = ToolCallEnvelope {
                id: "call-cancel-open-tool".to_string(),
                name: "bash".to_string(),
                args_json: serde_json::json!({"command": "echo banana"}).to_string(),
            };
            message_log::append_tool_call(
                session.id.as_str(),
                turn_id,
                agent_run_id,
                &call,
                "provider.test",
                format!("sha256:{}", "a".repeat(64)).as_str(),
                2,
            )?;
            let terminal_error = message_log::append_agent_run_terminal(
                session.id.as_str(),
                turn_id,
                agent_run_id,
                "failed",
                Some("banana"),
                3,
            )
            .expect_err("open ToolCall must block AgentRun terminal");
            if !terminal_error.contains("requires every ToolCall to be closed") {
                return Err(format!("unexpected terminal error: {terminal_error}"));
            }

            let cancelled =
                cancel_agent_run_after_tool_closure(agent_runs::AgentRunCancelRequest {
                    agent_run_id: Some(agent_run_id.to_string()),
                    session_id: Some(session.id.clone()),
                    reason: Some("host_owner_exited".to_string()),
                })?;
            if !cancelled.cancel_accepted {
                return Err("expected AgentRun cancellation".to_string());
            }
            if !message_log::project_incomplete_tool_calls(session.id.as_str(), agent_run_id)?
                .is_empty()
            {
                return Err("cancelled AgentRun retained an open ToolCall".to_string());
            }
            let session_path =
                crate::user_data_layout::find_session_log_file_path(session.id.as_str())?
                    .ok_or_else(|| "cancelled Session log is missing".to_string())?;
            let document = message_log::read_session_document(session_path.as_path())?;
            let tool_result_index = document
                .records
                .iter()
                .position(|record| {
                    record.event_type == centaeris_core::session::SessionRecordType::ToolResult
                        && record.payload.get("callId").and_then(Value::as_str)
                            == Some(call.id.as_str())
                        && record.payload.get("toolName").and_then(Value::as_str)
                            == Some(call.name.as_str())
                })
                .ok_or_else(|| "matching error ToolResult is missing".to_string())?;
            let terminal_index = document
                .records
                .iter()
                .position(|record| {
                    record.event_type
                        == centaeris_core::session::SessionRecordType::AgentRunInterrupted
                })
                .ok_or_else(|| "AgentRunInterrupted is missing".to_string())?;
            if tool_result_index >= terminal_index {
                return Err("AgentRun terminated before its ToolCall was closed".to_string());
            }
            restore_runtime_snapshot_from_session(session.id.as_str())?;
            let restored = SessionManager::new(agent_runtime_store_actor()?)
                .load_or_create_session(session.id.as_str())?;
            if !restored.messages.iter().any(|message| {
                restored
                    .model_semantics
                    .get(message.message_id.as_str())
                    .is_some_and(|semantics| {
                        matches!(
                            semantics,
                            centaeris_core::session::state::ModelMessageSemanticsV1::ToolResult {
                                tool_call_id,
                                ..
                            } if tool_call_id == call.id.as_str()
                        )
                    })
            }) {
                return Err(
                    "SQLite runtime snapshot was not rebuilt from Session facts".to_string()
                );
            }
            Ok::<(), String>(())
        })();
        match previous_data_dir {
            Some(value) => std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", value),
            None => std::env::remove_var("CENTAERIS_DESKTOP_DATA_DIR"),
        }
        match previous_log_dir {
            Some(value) => std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", value),
            None => std::env::remove_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR"),
        }
        match previous_db_path {
            Some(value) => std::env::set_var("CENTAERIS_AGENT_RUNTIME_DB_PATH", value),
            None => std::env::remove_var("CENTAERIS_AGENT_RUNTIME_DB_PATH"),
        }
        fs::remove_dir_all(root).ok();
        drop(guard);
        result.expect("ToolResult before terminal");
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn new_turn_preflight_closes_incomplete_tool_call_once_and_continues() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let root = unique_test_dir("new-turn-tool-recovery");
        let workspace = root.join("workspace");
        fs::create_dir_all(workspace.as_path()).expect("create workspace");
        let previous_data_dir = std::env::var_os("CENTAERIS_DESKTOP_DATA_DIR");
        let previous_log_dir = std::env::var_os("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR");
        let previous_db_path = std::env::var_os("CENTAERIS_AGENT_RUNTIME_DB_PATH");
        std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", &root);
        std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", root.join("sessions"));
        std::env::set_var(
            "CENTAERIS_AGENT_RUNTIME_DB_PATH",
            root.join("runtime-state.sqlite3"),
        );
        let result = (|| {
            let session = sessions::create(sessions::SessionCreateRequest {
                title: Some("recover before new turn".to_string()),
                cwd: workspace.to_string_lossy().to_string(),
            })?;
            let old_agent_run_id = "agent-run-recover-old";
            let old_turn_id = "turn-recover-old";
            message_log::append_agent_run_started(
                session.id.as_str(),
                old_turn_id,
                old_agent_run_id,
                "run a tool",
                1,
            )?;
            let call = ToolCallEnvelope {
                id: "call-recover-old".to_string(),
                name: "bash".to_string(),
                args_json: serde_json::json!({"command": "echo banana"}).to_string(),
            };
            message_log::append_tool_call(
                session.id.as_str(),
                old_turn_id,
                old_agent_run_id,
                &call,
                "provider.test",
                format!("sha256:{}", "b".repeat(64)).as_str(),
                2,
            )?;

            recover_incomplete_tool_calls_before_new_turn(session.id.as_str())?;
            recover_incomplete_tool_calls_before_new_turn(session.id.as_str())?;
            let recovered = message_log::project_agent_run(old_agent_run_id)?
                .ok_or_else(|| "recovered AgentRun is missing".to_string())?;
            if recovered.status != "failed" {
                return Err(format!("recovered AgentRun status is {}", recovered.status));
            }
            message_log::append_agent_run_started(
                session.id.as_str(),
                "turn-recover-new",
                "agent-run-recover-new",
                "continue",
                3,
            )?;
            restore_runtime_snapshot_from_session(session.id.as_str())?;
            let session_path =
                crate::user_data_layout::find_session_log_file_path(session.id.as_str())?
                    .ok_or_else(|| "recovered Session log is missing".to_string())?;
            let document = message_log::read_session_document(session_path.as_path())?;
            let result_indices = document
                .records
                .iter()
                .enumerate()
                .filter(|record| {
                    record.1.event_type == centaeris_core::session::SessionRecordType::ToolResult
                        && record.1.payload.get("callId").and_then(Value::as_str)
                            == Some(call.id.as_str())
                })
                .map(|(index, _)| index)
                .collect::<Vec<_>>();
            if result_indices.len() != 1 {
                return Err(format!(
                    "recovery wrote {} ToolResults",
                    result_indices.len()
                ));
            }
            let result_index = result_indices[0];
            let terminal_index = document
                .records
                .iter()
                .position(|record| {
                    record.event_type == centaeris_core::session::SessionRecordType::AgentRunFailed
                        && record.agent_run_id.as_deref() == Some(old_agent_run_id)
                })
                .ok_or_else(|| "recovered AgentRun terminal is missing".to_string())?;
            let new_user_index = document
                .records
                .iter()
                .position(|record| {
                    record.event_type == centaeris_core::session::SessionRecordType::UserMessage
                        && record.agent_run_id.as_deref() == Some("agent-run-recover-new")
                })
                .ok_or_else(|| "new UserMessage is missing".to_string())?;
            if !(result_index < terminal_index && terminal_index < new_user_index) {
                return Err("recovery did not finish before the new UserMessage".to_string());
            }
            message_log::TEST_DOCUMENT_READS.with(|reads| reads.borrow_mut().clear());
            restore_runtime_snapshot_from_session(session.id.as_str())?;
            message_log::append_agent_run_started(
                session.id.as_str(),
                "turn-following",
                "agent-run-following",
                "next input",
                4,
            )?;
            restore_runtime_snapshot_from_session(session.id.as_str())?;
            assert!(
                message_log::TEST_DOCUMENT_READS.with(|reads| reads.borrow().is_empty()),
                "verified warm admission must not reread historical source bodies",
            );
            let manager = SessionManager::new(agent_runtime_store_actor()?);
            let mut current = manager.load_or_create_session(session.id.as_str())?;
            assert!(current
                .messages
                .iter()
                .any(|message| message.content == "next input"));
            current
                .metadata
                .insert("unbound-write".into(), "changed".into());
            manager.save_session(&current)?;
            restore_runtime_snapshot_from_session(session.id.as_str())?;
            assert!(
                message_log::TEST_DOCUMENT_READS.with(|reads| !reads.borrow().is_empty()),
                "an independently changed SQLite state must reconstruct authoritative source",
            );
            message_log::TEST_DOCUMENT_READS.with(|reads| reads.borrow_mut().clear());
            let generation = message_log::runtime_source_generation(session.id.as_str())?;
            let prior = manager.load_or_create_session(session.id.as_str())?;
            message_log::read_state::evict_all();
            assert!(
                !message_log::bind_runtime_snapshot_checkpoint(
                    session.id.as_str(),
                    &prior,
                    None,
                    &generation,
                )?,
                "a completed result must not overwrite a replaced validation lineage"
            );
            restore_runtime_snapshot_from_session(session.id.as_str())?;
            assert!(
                message_log::TEST_DOCUMENT_READS.with(|reads| !reads.borrow().is_empty()),
                "cache eviction must use explicit cold reconstruction",
            );
            message_log::append_agent_run_terminal(
                session.id.as_str(),
                "turn-following",
                "agent-run-following",
                "cancelled",
                Some("fixture_cancelled_before_execution"),
                5,
            )?;
            message_log::rewrite_last_user_input(message_log::RewriteLastUserInputRequest {
                session_id: session.id.as_str(),
                target_chat_message_id: "message:turn-following:user",
                expected_tail_chat_message_id: "message:turn-following:user",
                new_turn_id: "turn-rewritten",
                new_agent_run_id: "agent-run-rewritten",
                new_content: "replacement input",
                reason: "rewrite_last_user_input",
                at_ms: 6,
            })?;
            restore_runtime_snapshot_from_session(session.id.as_str())?;
            let requests = agent_runtime_store_actor()?.load_session_history_page(
                session.id.as_str(),
                None,
                256,
                centaeris_core::session::history::SessionHistorySelectionV1::OriginalUserRequests,
            )?;
            assert!(!requests
                .iter()
                .any(|record| record.entry.message.content == "next input"));
            assert!(requests
                .iter()
                .any(|record| record.entry.message.content == "replacement input"));
            Ok::<(), String>(())
        })();
        match previous_data_dir {
            Some(value) => std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", value),
            None => std::env::remove_var("CENTAERIS_DESKTOP_DATA_DIR"),
        }
        match previous_log_dir {
            Some(value) => std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", value),
            None => std::env::remove_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR"),
        }
        match previous_db_path {
            Some(value) => std::env::set_var("CENTAERIS_AGENT_RUNTIME_DB_PATH", value),
            None => std::env::remove_var("CENTAERIS_AGENT_RUNTIME_DB_PATH"),
        }
        fs::remove_dir_all(root).ok();
        drop(guard);
        result.expect("new turn recovery");
    }

    #[test]
    fn agent_run_completion_uses_the_core_final_turn_and_failure_keeps_a_sealed_final() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let root = unique_test_dir("agent-run-final-turn");
        let workspace = root.join("workspace");
        fs::create_dir_all(workspace.as_path()).expect("create workspace");
        let previous_data_dir = std::env::var_os("CENTAERIS_DESKTOP_DATA_DIR");
        let previous_log_dir = std::env::var_os("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR");
        std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", &root);
        std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", root.join("sessions"));
        let result = (|| {
            let session = sessions::create(sessions::SessionCreateRequest {
                title: Some("agent run final turn".to_string()),
                cwd: workspace.to_string_lossy().to_string(),
            })?;
            message_log::append_agent_run_started(
                session.id.as_str(),
                "turn-root",
                "agent-run-success",
                "start",
                1,
            )?;
            message_log::append_assistant_message(
                session.id.as_str(),
                "turn-root:2",
                Some("agent-run-success"),
                "final answer",
                "done",
                2,
            )?;
            persist_agent_run_completed(
                session.id.as_str(),
                "turn-root:2",
                "agent-run-success",
                Some("final answer"),
                &AgentRunStop::Finalized,
            )?;
            message_log::append_agent_run_terminal(
                session.id.as_str(),
                "turn-root",
                "agent-run-success",
                "succeeded",
                None,
                3,
            )?;

            message_log::append_agent_run_started(
                session.id.as_str(),
                "turn-failed",
                "agent-run-failed",
                "start",
                4,
            )?;
            message_log::append_assistant_message(
                session.id.as_str(),
                "turn-failed:2",
                Some("agent-run-failed"),
                "preserved final",
                "done",
                5,
            )?;
            let mut live_text = LiveTextAccumulator::new(
                session.id.clone(),
                "turn-failed:2".to_string(),
                "agent-run-failed".to_string(),
            );
            live_text.content.push_str("preserved final");
            persist_interrupted_live_text(&mut live_text, session.id.as_str(), "agent-run-failed")?;
            message_log::append_agent_run_terminal(
                session.id.as_str(),
                "turn-failed",
                "agent-run-failed",
                "failed",
                Some("late finalization failure"),
                6,
            )?;

            let messages = message_log::project_chat_messages(session.id.as_str())?;
            let failed = messages
                .iter()
                .filter(|message| message.agent_run_id.as_deref() == Some("agent-run-failed"))
                .collect::<Vec<_>>();
            if failed.len() != 2
                || failed[1].id != "message:turn-failed:2:assistant"
                || failed[1].content != "preserved final"
                || failed[1].status.as_deref() != Some("done")
            {
                return Err("late failure replaced or duplicated the sealed final".to_string());
            }
            Ok::<(), String>(())
        })();
        match previous_data_dir {
            Some(value) => std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", value),
            None => std::env::remove_var("CENTAERIS_DESKTOP_DATA_DIR"),
        }
        match previous_log_dir {
            Some(value) => std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", value),
            None => std::env::remove_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR"),
        }
        fs::remove_dir_all(root).ok();
        drop(guard);
        result.expect("AgentRun final identity");
    }

    #[cfg(feature = "native-job-store")]
    #[test]
    fn cancelling_root_run_only_cancels_its_inheriting_child_jobs_across_turns() {
        use crate::runtime_rpc_transport::RuntimeServerClientHub;
        use crate::subagent_scheduler::queue_tests::{object, packet, Profile};
        use centaeris_core::runtime::subagent::{build_subagent_run_job, SubagentRunJobRequest};
        use centaeris_core::session::reliability::RuntimeJobStatus;
        use centaeris_core::session::store::UpsertExternalContextAndScheduleJobRequest;

        let _guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let profile = Profile::new();
        let runtime = tokio::runtime::Runtime::new().expect("storage runtime");
        let result = runtime.block_on(async {
            let cwd = profile
                .root
                .join("workspace")
                .to_string_lossy()
                .into_owned();
            let parent = sessions::create(sessions::SessionCreateRequest {
                title: Some("parent".into()),
                cwd: cwd.clone(),
            })?;
            let writer = Arc::new(RuntimeServerClientHub::default()).broadcaster();
            let store = agent_runtime_job_store()?;
            message_log::append_agent_run_started(&parent.id, "turn-a", "run-a", "start", 1)?;
            message_log::append_assistant_message(
                &parent.id,
                "turn-a",
                Some("run-a"),
                "finished",
                "done",
                2,
            )?;
            agent_runs::finish_agent_run("run-a", &parent.id, "turn-a")?;
            message_log::append_agent_run_started(&parent.id, "turn-b-2", "run-b", "start", 2)?;

            let mut expected_statuses = Vec::new();
            for (name, parent_run, parent_turn, inherits, initial, expected) in [
                (
                    "child-a",
                    "run-a",
                    "turn-a",
                    true,
                    RuntimeJobStatus::Queued,
                    RuntimeJobStatus::Queued,
                ),
                (
                    "child-b-1",
                    "run-b",
                    "turn-b-1",
                    true,
                    RuntimeJobStatus::Queued,
                    RuntimeJobStatus::Cancelled,
                ),
                (
                    "child-b-2",
                    "run-b",
                    "turn-b-2",
                    true,
                    RuntimeJobStatus::Queued,
                    RuntimeJobStatus::Cancelled,
                ),
                (
                    "child-b-detached",
                    "run-b",
                    "turn-b-2",
                    false,
                    RuntimeJobStatus::Queued,
                    RuntimeJobStatus::Queued,
                ),
                (
                    "child-b-completed",
                    "run-b",
                    "turn-b-1",
                    true,
                    RuntimeJobStatus::Succeeded,
                    RuntimeJobStatus::Succeeded,
                ),
            ] {
                let packet_ref = format!("packet:{name}");
                let mut job = build_subagent_run_job(SubagentRunJobRequest {
                    session_id: parent.id.clone(),
                    parent_turn_id: parent_turn.into(),
                    tool_call_id: name.into(),
                    subagent_id: name.into(),
                    work_packet_ref: packet_ref.clone(),
                    checkpoint_id: None,
                    run_at_ms: 3,
                    created_at_ms: 3,
                    max_retries: 0,
                });
                job.status = initial;
                let mut content = packet(&parent.id, name, &job, &cwd);
                let run_context = &mut content["workPacket"]["run_context"];
                run_context["parentAgentRef"]["agentRunId"] = parent_run.into();
                run_context["parentTurnId"] = parent_turn.into();
                run_context["agentRef"]["agentId"] = name.into();
                run_context["cancelOnParentCancel"] = inherits.into();
                let mut work_packet = object(&packet_ref, content.to_string());
                work_packet.metadata = serde_json::json!({
                    "schema": "agent_tool_work_packet_v1",
                    "sessionId": parent.id,
                    "parentTurnId": parent_turn,
                    "childTurnId": "child-turn",
                    "toolCallId": name,
                    "childSessionId": name,
                    "subagentId": name,
                    "runtimeJobId": job.job_id,
                });
                expected_statuses.push((name, job.job_id.clone(), expected));
                store
                    .upsert_external_context_and_schedule_job(
                        UpsertExternalContextAndScheduleJobRequest {
                            object: work_packet,
                            job,
                        },
                    )
                    .await
                    .map_err(|error| error.diagnostic_message())?;
            }
            let response = cancel_agent_run(
                writer.clone(),
                agent_runs::AgentRunCancelRequest {
                    agent_run_id: Some("run-b".into()),
                    session_id: Some(parent.id.clone()),
                    reason: None,
                },
            )?;
            assert!(response.cancel_accepted);
            let sessions = [parent.id];
            let registration = writer.begin_session_deletion(&sessions)?;
            writer.wait_for_background_work(&sessions).await?;
            drop(registration);
            for (name, job_id, expected) in expected_statuses {
                let job = store
                    .get_runtime_job(&job_id)
                    .await
                    .map_err(|error| error.diagnostic_message())?
                    .expect("child runtime Job");
                if job.status != expected {
                    return Err(format!(
                        "{name}: expected {expected:?}, got {:?}",
                        job.status
                    ));
                }
            }
            Ok::<(), String>(())
        });
        runtime.block_on(close_storage_owners()).unwrap();
        result.expect("parent cancellation must follow exact Run lineage");
    }

    #[test]
    fn spawned_agent_session_is_durable_before_the_parent_tag_is_published() {
        use crate::runtime_rpc_transport::RuntimeServerClientHub;
        use crate::subagent_scheduler::queue_tests::{job, object, packet, Profile};
        use centaeris_core::session::store::{
            RuntimeStoreTransactionPort, UpsertExternalContextAndScheduleJobRequest,
        };

        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let runtime = tokio::runtime::Runtime::new().expect("storage runtime");
        let _runtime_context = runtime.enter();
        let profile = Profile::new();
        let writer = Arc::new(RuntimeServerClientHub::default()).broadcaster();
        let result = (|| {
            let cwd = profile
                .root
                .join("workspace")
                .to_string_lossy()
                .into_owned();
            let parent = sessions::create(sessions::SessionCreateRequest {
                title: Some("parent".to_string()),
                cwd: cwd.clone(),
            })?;
            let child_id = "session-agent-research";
            let job = job(&parent.id, "agent-research", 42);
            let job_id = job.job_id.clone();
            let packet = packet(&parent.id, child_id, &job, &cwd);
            RuntimeStoreTransactionPort::upsert_external_context_and_schedule_job(
                &agent_runtime_store_actor()?,
                UpsertExternalContextAndScheduleJobRequest {
                    object: object(job.payload_ref.as_deref().unwrap(), packet.to_string()),
                    job,
                },
            )?;
            let update = TurnUpdate::RuntimeEvent {
                event: serde_json::from_value(serde_json::json!({
                    "id": "evt-agent-spawned",
                    "version": "v1",
                    "type": "SubagentSpawned",
                    "at": 42,
                    "sessionId": parent.id.as_str(),
                    "turnId": "parent-turn",
                    "taskId": "agent-research",
                    "parentTaskId": "task-parent",
                    "status": "queued",
                    "payload": {
                        "subagentId": "agent-research",
                        "childSessionId": child_id,
                        "childTurnId": "child-turn",
                        "runtimeJobId": job_id,
                        "description": "research the issue"
                    },
                    "visibility": "user",
                    "meta": {},
                }))
                .expect("runtime event fixture"),
            };

            materialize_spawned_agent_session_blocking(&writer, &parent.id, &update)?;
            materialize_spawned_agent_session_blocking(&writer, &parent.id, &update)?;

            let child = sessions::get(sessions::SessionGetRequest {
                session_id: child_id.to_string(),
            })?;
            if child.parent_session_id.as_deref() != Some(parent.id.as_str())
                || child.runtime_job_id.as_deref() != Some(job_id.as_str())
            {
                return Err("child session binding mismatch".to_string());
            }
            let agent_runs = message_log::project_session_agent_runs(child_id)?;
            if agent_runs.len() != 1
                || agent_runs[0].status != "running"
                || agent_runs[0].turn_id != "child-turn"
                || message_log::project_chat_messages(child_id)?.len() != 1
            {
                return Err("child transcript was not materialized once".to_string());
            }
            message_log::append_agent_turn_running(child_id, &job_id)?;
            let running = message_log::project_session_agent_runs(child_id)?;
            if running[0].status != "running"
                || message_log::project_chat_messages(child_id)?.len() != 1
            {
                return Err("running transition duplicated the child transcript".to_string());
            }
            Ok::<(), String>(())
        })();
        runtime.block_on(close_storage_owners()).unwrap();
        drop(profile);
        drop(guard);
        result.expect("materialize spawned Agent session");
    }

    #[test]
    fn server_recovery_seals_live_text_as_error_and_stops_turn_without_user_cancellation() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let root = unique_test_dir("live-text-recovery");
        let workspace = root.join("workspace");
        fs::create_dir_all(workspace.as_path()).expect("create workspace");
        let previous_data_dir = std::env::var_os("CENTAERIS_DESKTOP_DATA_DIR");
        let previous_log_dir = std::env::var_os("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR");
        std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", &root);
        std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", root.join("sessions"));
        let result = (|| {
            let session = sessions::create(sessions::SessionCreateRequest {
                title: Some("live text recovery".to_string()),
                cwd: workspace.to_string_lossy().to_string(),
            })?;
            message_log::append_agent_run_started(
                session.id.as_str(),
                "turn-live-text",
                "agent-run-live-text",
                "start",
                1,
            )?;
            let mut journal = LiveTextJournal::create(
                user_data_layout::runtime_live_text_journal_dir_path().as_path(),
                LiveTextJournalKey {
                    session_id: session.id.clone(),
                    turn_id: "turn-live-text:2".to_string(),
                    agent_run_id: "agent-run-live-text".to_string(),
                },
            )?;
            journal.append(&[LiveTextOperation::Append {
                text: "partial output".to_string(),
            }])?;
            drop(journal);
            message_log::append_agent_run_started(
                session.id.as_str(),
                "turn-live-text-terminal",
                "agent-run-live-text-terminal",
                "start",
                2,
            )?;
            message_log::append_assistant_message(
                session.id.as_str(),
                "turn-live-text-terminal",
                Some("agent-run-live-text-terminal"),
                "already saved",
                "error",
                3,
            )?;
            let mut terminal_journal = LiveTextJournal::create(
                user_data_layout::runtime_live_text_journal_dir_path().as_path(),
                LiveTextJournalKey {
                    session_id: session.id.clone(),
                    turn_id: "turn-live-text-terminal".to_string(),
                    agent_run_id: "agent-run-live-text-terminal".to_string(),
                },
            )?;
            terminal_journal.append(&[LiveTextOperation::Append {
                text: "already saved".to_string(),
            }])?;
            drop(terminal_journal);
            message_log::append_agent_run_started(
                session.id.as_str(),
                "turn-zero-token",
                "agent-run-zero-token",
                "start",
                4,
            )?;
            message_log::append_agent_run_started(
                session.id.as_str(),
                "turn-message-done",
                "agent-run-message-done",
                "start",
                5,
            )?;
            message_log::append_assistant_message(
                session.id.as_str(),
                "turn-message-done",
                Some("agent-run-message-done"),
                "sealed message is not a Run terminal",
                "done",
                6,
            )?;
            for status in ["succeeded", "cancelled", "failed", "stopped"] {
                let run_id = format!("agent-run-committed-{status}");
                let turn_id = format!("turn-committed-{status}");
                message_log::append_agent_run_started(
                    session.id.as_str(),
                    &turn_id,
                    &run_id,
                    "start",
                    7,
                )?;
                message_log::append_assistant_message(
                    session.id.as_str(),
                    &turn_id,
                    Some(&run_id),
                    "sealed",
                    "done",
                    8,
                )?;
                message_log::append_agent_run_terminal(
                    session.id.as_str(),
                    &turn_id,
                    &run_id,
                    status,
                    Some("committed cause"),
                    9,
                )?;
            }

            fs::remove_dir_all(workspace.as_path()).expect("remove stale session cwd");

            recover_unsealed_live_text_journals()?;
            let once = message_log::project_agent_runs_for_session(session.id.as_str())?;
            for run in &once {
                if let Some(status) = run.agent_run_id.strip_prefix("agent-run-committed-") {
                    assert_eq!(
                        run.status, status,
                        "committed terminal must survive recovery"
                    );
                } else {
                    assert_eq!(
                        run.status, "stopped",
                        "uncommitted Run must not become success or cancellation"
                    );
                }
            }
            let path = user_data_layout::find_session_log_file_path(session.id.as_str())?
                .ok_or_else(|| "Session log missing".to_string())?;
            let before = message_log::read_session_document(&path)?.records.len();
            recover_unsealed_live_text_journals()?;
            let document = message_log::read_session_document(&path)?;
            assert_eq!(
                document.records.len(),
                before,
                "recovery must be idempotent"
            );
            for record in &document.records {
                if record.event_type
                    == centaeris_core::session::SessionRecordType::AgentRunInterrupted
                    && !record
                        .agent_run_id
                        .as_deref()
                        .is_some_and(|id| id.starts_with("agent-run-committed-"))
                {
                    assert_eq!(record.payload["reasonType"], "stopped");
                    assert_eq!(
                        record.payload["message"],
                        "runtime_server_recovered_interrupted"
                    );
                }
            }

            let assistant = message_log::project_chat_messages(session.id.as_str())?
                .into_iter()
                .find(|message| {
                    message.turn_id == "turn-live-text:2" && message.role == "assistant"
                })
                .ok_or_else(|| "recovered assistant is missing".to_string())?;
            if assistant.content != "partial output" || assistant.status.as_deref() != Some("error")
            {
                return Err(format!(
                    "unexpected recovered assistant: content={:?}, status={:?}",
                    assistant.content, assistant.status
                ));
            }
            let agent_run = message_log::project_agent_run("agent-run-live-text")?
                .ok_or_else(|| "recovered AgentRun is missing".to_string())?;
            if agent_run.status != "stopped" {
                return Err(format!(
                    "unexpected recovered AgentRun status: {}",
                    agent_run.status
                ));
            }
            let terminal_agent_run =
                message_log::project_agent_run("agent-run-live-text-terminal")?
                    .ok_or_else(|| "terminal recovered AgentRun is missing".to_string())?;
            if terminal_agent_run.status != "stopped" {
                return Err(format!(
                    "unexpected terminal recovered AgentRun status: {}",
                    terminal_agent_run.status
                ));
            }
            let zero_token_agent_run = message_log::project_agent_run("agent-run-zero-token")?
                .ok_or_else(|| "zero-token recovered AgentRun is missing".to_string())?;
            if zero_token_agent_run.status != "stopped" {
                return Err(format!(
                    "unexpected zero-token recovered AgentRun status: {}",
                    zero_token_agent_run.status
                ));
            }
            if !LiveTextJournal::recover(
                user_data_layout::runtime_live_text_journal_dir_path().as_path(),
            )?
            .is_empty()
            {
                return Err("recovered journal was not sealed".to_string());
            }
            Ok::<(), String>(())
        })();
        match previous_data_dir {
            Some(value) => std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", value),
            None => std::env::remove_var("CENTAERIS_DESKTOP_DATA_DIR"),
        }
        match previous_log_dir {
            Some(value) => std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", value),
            None => std::env::remove_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR"),
        }
        fs::remove_dir_all(root).ok();
        drop(guard);
        result.expect("recover live text");
    }

    #[test]
    fn active_cancel_request_does_not_commit_terminal_before_runtime_cleanup() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let root = unique_test_dir("active-cancel-order");
        let workspace = root.join("workspace");
        fs::create_dir_all(workspace.as_path()).expect("create workspace");
        let previous_data_dir = std::env::var_os("CENTAERIS_DESKTOP_DATA_DIR");
        let previous_log_dir = std::env::var_os("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR");
        std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", &root);
        std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", root.join("sessions"));
        let result = (|| {
            let session = sessions::create(sessions::SessionCreateRequest {
                title: Some("active cancel order".to_string()),
                cwd: workspace.to_string_lossy().to_string(),
            })?;
            let agent_run_id = "agent-run-active-cancel-order";
            let turn_id = "turn-active-cancel-order";
            message_log::append_agent_run_started(
                session.id.as_str(),
                turn_id,
                agent_run_id,
                "start",
                1,
            )?;
            let registry = crate::runtime_server::AgentRunRegistry::default();
            let lease = registry
                .start(
                    session.id.as_str(),
                    agent_run_id,
                    turn_id,
                    TurnControl::new(),
                )
                .map_err(|error| format!("start active AgentRun failed: {error:?}"))?;
            let active = registry
                .active(agent_run_id)?
                .ok_or_else(|| "active AgentRun missing".to_string())?;
            let response = request_active_agent_run_cancellation(
                &active,
                agent_runs::AgentRunCancelRequest {
                    agent_run_id: Some(agent_run_id.to_string()),
                    session_id: Some(session.id.clone()),
                    reason: Some("user_interrupt".to_string()),
                },
                "user_interrupt",
            )?;
            if !response.cancel_accepted
                || response.agent_run.as_ref().map(|run| run.status.as_str()) != Some("running")
            {
                return Err("Stop request must return the still-running AgentRun".to_string());
            }
            let wire = serde_json::to_value(&response).map_err(|error| error.to_string())?;
            assert_eq!(wire["cancelAccepted"], true);
            assert!(wire.get("cancelled").is_none());
            let projected = message_log::project_agent_run(agent_run_id)?
                .ok_or_else(|| "projected AgentRun missing".to_string())?;
            if projected.status != "running"
                || active.cancellation_reason()?.as_deref() != Some("user_interrupt")
            {
                return Err("Stop request committed terminal before cleanup".to_string());
            }
            // Acceptance races with final publication. The committed terminal
            // remains authoritative even when cancellation was requested first.
            message_log::append_assistant_message(
                &session.id,
                turn_id,
                Some(agent_run_id),
                "finished",
                "done",
                2,
            )?;
            message_log::append_agent_run_terminal(
                &session.id,
                turn_id,
                agent_run_id,
                "succeeded",
                None,
                3,
            )?;
            let cancel_after_completion =
                cancel_agent_run_after_tool_closure(agent_runs::AgentRunCancelRequest {
                    agent_run_id: Some(agent_run_id.to_string()),
                    session_id: Some(session.id.clone()),
                    reason: Some("user_interrupt".to_string()),
                })?;
            assert!(!cancel_after_completion.cancel_accepted);
            assert_eq!(
                cancel_after_completion.agent_run.unwrap().status,
                "succeeded"
            );
            let run_completed_first = "agent-run-completed-before-cancel";
            message_log::append_agent_run_started(
                &session.id,
                run_completed_first,
                run_completed_first,
                "start",
                4,
            )?;
            message_log::append_assistant_message(
                &session.id,
                run_completed_first,
                Some(run_completed_first),
                "finished",
                "done",
                5,
            )?;
            message_log::append_agent_run_terminal(
                &session.id,
                run_completed_first,
                run_completed_first,
                "succeeded",
                None,
                6,
            )?;
            let response = agent_runs::request_cancel(agent_runs::AgentRunCancelRequest {
                agent_run_id: Some(run_completed_first.to_string()),
                session_id: Some(session.id.clone()),
                reason: Some("user_interrupt".to_string()),
            })?;
            assert!(!response.cancel_accepted);
            assert_eq!(response.agent_run.unwrap().status, "succeeded");
            registry.finish(lease.lease_id.as_str())?;
            Ok::<(), String>(())
        })();
        match previous_data_dir {
            Some(value) => std::env::set_var("CENTAERIS_DESKTOP_DATA_DIR", value),
            None => std::env::remove_var("CENTAERIS_DESKTOP_DATA_DIR"),
        }
        match previous_log_dir {
            Some(value) => std::env::set_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", value),
            None => std::env::remove_var("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR"),
        }
        fs::remove_dir_all(root).ok();
        drop(guard);
        result.expect("request active AgentRun cancellation");
    }

    #[test]
    fn session_prompt_request_rejects_unknown_field() {
        let error = serde_json::from_value::<AgentInputRequest>(serde_json::json!({
            "operationId": "prompt-operation-strict",
            "sessionId": "chat-strict",
            "message": "hello",
            "unexpectedField": true
        }))
        .expect_err("unknown field must fail loudly");

        assert!(error.to_string().contains("unexpectedField"));
    }

    #[test]
    fn session_prompt_request_requires_operation_identity() {
        let error = serde_json::from_value::<AgentInputRequest>(serde_json::json!({
            "sessionId": "chat-strict",
            "message": "hello"
        }))
        .expect_err("operationId must be required");

        assert!(error.to_string().contains("operationId"));
    }

    #[test]
    fn session_prompt_operation_identity_uses_the_shared_bounded_opaque_contract() {
        for operation_id in [
            "".to_string(),
            " leading".to_string(),
            "path/segment".to_string(),
            "x".repeat(129),
        ] {
            let error = serde_json::from_value::<AgentInputRequest>(serde_json::json!({
                "operationId": operation_id,
                "sessionId": "chat-strict",
                "message": "hello"
            }))
            .expect_err("invalid operationId must fail loudly");
            assert!(error.to_string().contains("operationId"));
        }

        serde_json::from_value::<AgentInputRequest>(serde_json::json!({
            "operationId": "session-prompt:client_01.2",
            "sessionId": "chat-strict",
            "message": "hello"
        }))
        .expect("valid operationId");
    }

    #[test]
    fn concurrent_prompt_retries_commit_one_run_and_return_one_identity() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let environment = PromptTestEnvironment::new("prompt-concurrent-retries");
        let runtime = tokio::runtime::Runtime::new().unwrap();
        let result = runtime.block_on(async {
            let session = environment.create_session("concurrent retry")?;
            let (_clients, writer, _outbound) = prompt_event_writer("prompt-concurrent");
            let barrier = Arc::new(std::sync::Barrier::new(4));
            let mut attempts = Vec::new();
            for _ in 0..4 {
                let writer = writer.clone();
                let barrier = barrier.clone();
                let session_id = session.id.clone();
                attempts.push(tokio::task::spawn_blocking(move || {
                    barrier.wait();
                    input(
                        writer,
                        prompt_request("prompt-concurrent", &session_id, "hello"),
                    )
                    .map_err(|error| error.to_string())
                }));
            }
            let mut responses = Vec::new();
            for attempt in attempts {
                responses.push(attempt.await.map_err(|error| error.to_string())??);
            }
            stop_prompt_agent_run(&writer, &responses[0]).await;
            assert!(responses.iter().all(|response| response == &responses[0]));
            assert_eq!(
                message_log::project_agent_runs_for_session(&session.id)?.len(),
                1
            );
            assert_eq!(
                message_log::project_chat_messages(&session.id)?
                    .iter()
                    .filter(|message| message.role == "user")
                    .count(),
                1
            );
            Ok::<(), String>(())
        });
        drop(runtime);
        drop(environment);
        drop(guard);
        result.expect("concurrent prompt admission");
    }

    #[test]
    fn prompt_setup_failure_releases_session_for_the_next_request() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|p| p.into_inner());
        let environment = PromptTestEnvironment::new("prompt-setup-release");
        let runtime = tokio::runtime::Runtime::new().unwrap();
        let result = runtime.block_on(async {
            let session = environment.create_session("failed setup")?;
            let (_clients, writer, _outbound) = prompt_event_writer("prompt-setup-release");
            let invalid = serde_json::from_value(serde_json::json!({
                "operationId":"prompt-setup-failure", "sessionId":session.id, "message":"rewrite",
                "tailPolicy":"rewriteLastUser", "rewriteTargetMessageId":"missing", "rewriteExpectedTailMessageId":"missing"
            })).unwrap();
            assert!(input(writer.clone(), invalid).is_err());
            assert!(writer.active_agent_run_for_session(&session.id)?.is_none());
            let next = input(writer.clone(), prompt_request("prompt-after-setup-failure", &session.id, "next"))
                .map_err(|error| error.to_string())?;
            stop_prompt_agent_run(&writer, &next).await;
            assert!(writer.active_agent_run_for_session(&session.id)?.is_none());
            Ok::<(), String>(())
        });
        drop(runtime);
        drop(environment);
        drop(guard);
        result.expect("failed prompt setup releases ownership");
    }

    #[test]
    fn duplicate_prompt_operation_while_running_returns_the_original_response_once() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let environment = PromptTestEnvironment::new("prompt-operation-running");
        let runtime = tokio::runtime::Runtime::new().expect("prompt test runtime");
        let result = runtime.block_on(async {
            let session = environment.create_session("idempotent prompt")?;
            let (_clients, event_writer, _outbound) = prompt_event_writer("prompt-running-viewer");
            let first = input(
                event_writer.clone(),
                prompt_request("prompt-operation-running", session.id.as_str(), "hello"),
            )
            .map_err(|error| error.to_string())?;
            let duplicate = input(
                event_writer.clone(),
                serde_json::from_value(serde_json::json!({
                    "operationId": "prompt-operation-running",
                    "sessionId": format!(" {} ", session.id),
                    "message": " hello ",
                    "tailPolicy": "append"
                }))
                .expect("normalized duplicate prompt request"),
            );
            stop_prompt_agent_run(&event_writer, &first).await;
            let duplicate = duplicate.map_err(|error| error.to_string())?;
            if duplicate.agent_run_id != first.agent_run_id || duplicate.turn_id != first.turn_id {
                return Err("running duplicate did not return the original identities".to_string());
            }
            let messages = message_log::project_chat_messages(session.id.as_str())?;
            let user_messages = messages
                .iter()
                .filter(|message| message.role == "user")
                .collect::<Vec<_>>();
            let runs = message_log::project_agent_runs_for_session(session.id.as_str())?;
            if user_messages.len() != 1 || runs.len() != 1 {
                return Err(format!(
                    "running duplicate committed messages={} AgentRuns={}",
                    user_messages.len(),
                    runs.len()
                ));
            }
            Ok::<(), String>(())
        });
        drop(runtime);
        drop(environment);
        drop(guard);
        result.expect("running session/prompt replay");
    }

    #[test]
    fn completed_prompt_operation_replays_after_response_loss_and_runtime_reopen() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let environment = PromptTestEnvironment::new("prompt-operation-reopen");
        let runtime = tokio::runtime::Runtime::new().expect("prompt test runtime");
        let result = runtime.block_on(async {
            let session = environment.create_session("reopen prompt")?;
            let (first_clients, first_writer, first_outbound) =
                prompt_event_writer("prompt-first-viewer");
            let committed_before_response_loss = input(
                first_writer.clone(),
                prompt_request("prompt-operation-reopen", session.id.as_str(), "hello"),
            )
            .map_err(|error| error.to_string())?;
            stop_prompt_agent_run(&first_writer, &committed_before_response_loss).await;
            drop(first_writer);
            drop(first_outbound);
            drop(first_clients);

            let (_reopened_clients, reopened_writer, _reopened_outbound) =
                prompt_event_writer("prompt-reopened-viewer");
            let replayed = input(
                reopened_writer.clone(),
                prompt_request("prompt-operation-reopen", session.id.as_str(), "hello"),
            )
            .map_err(|error| error.to_string())?;
            if replayed.agent_run_id != committed_before_response_loss.agent_run_id
                || replayed.turn_id != committed_before_response_loss.turn_id
            {
                stop_prompt_agent_run(&reopened_writer, &replayed).await;
                return Err(
                    "reopened Runtime did not replay the original prompt receipt".to_string(),
                );
            }
            let messages = message_log::project_chat_messages(session.id.as_str())?;
            let runs = message_log::project_agent_runs_for_session(session.id.as_str())?;
            if messages
                .iter()
                .filter(|message| message.role == "user")
                .count()
                != 1
                || runs.len() != 1
            {
                return Err("reopened replay duplicated the prompt commit".to_string());
            }
            Ok::<(), String>(())
        });
        drop(runtime);
        drop(environment);
        drop(guard);
        result.expect("reopen session/prompt replay");
    }

    #[test]
    fn prompt_operation_recovers_when_the_receipt_committed_before_the_agent_run() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let environment = PromptTestEnvironment::new("prompt-operation-receipt-crash-window");
        let runtime = tokio::runtime::Runtime::new().expect("prompt test runtime");
        let result = runtime.block_on(async {
            let session = environment.create_session("receipt crash window")?;
            let operation_id = "prompt-operation-receipt-crash-window";
            let request_digest = operation_receipts::request_digest(&CanonicalAgentInputRequest {
                scheduled_model: None,
                session_id: session.id.as_str(),
                message: "hello",
                tail_policy: "append",
                rewrite_target_message_id: None,
                rewrite_expected_tail_message_id: None,
                auto_continue_after_resume_wait: None,
                attachments: Vec::new(),
            })?;
            let expected = AgentInputResponse {
                session_id: session.id.clone(),
                agent_run_id: operation_receipts::deterministic_identity(
                    "agent-run-",
                    SESSION_PROMPT_METHOD,
                    operation_id,
                ),
                turn_id: operation_receipts::deterministic_identity(
                    "turn-",
                    SESSION_PROMPT_METHOD,
                    operation_id,
                ),
                stream_items: Vec::new(),
            };
            operation_receipts::write(
                SESSION_PROMPT_METHOD,
                operation_id,
                request_digest,
                serde_json::to_value(&expected).map_err(|error| error.to_string())?,
            )?;

            let (_clients, event_writer, _outbound) =
                prompt_event_writer("prompt-receipt-crash-viewer");
            let recovered = input(
                event_writer.clone(),
                prompt_request(operation_id, session.id.as_str(), "hello"),
            )
            .map_err(|error| error.to_string())?;
            if recovered != expected {
                stop_prompt_agent_run(&event_writer, &recovered).await;
                return Err("receipt-only recovery changed prompt identities".to_string());
            }
            let messages = message_log::project_chat_messages(session.id.as_str())?;
            let runs = message_log::project_agent_runs_for_session(session.id.as_str())?;
            stop_prompt_agent_run(&event_writer, &recovered).await;
            if messages
                .iter()
                .filter(|message| message.role == "user")
                .count()
                != 1
                || runs.len() != 1
            {
                return Err("receipt-only recovery did not commit exactly one prompt".to_string());
            }
            Ok::<(), String>(())
        });
        drop(runtime);
        drop(environment);
        drop(guard);
        result.expect("receipt-only session/prompt recovery");
    }

    #[test]
    fn duplicate_prompt_operation_with_changed_payload_fails_as_a_conflict() {
        let guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner());
        let environment = PromptTestEnvironment::new("prompt-operation-conflict");
        let runtime = tokio::runtime::Runtime::new().expect("prompt test runtime");
        let result = runtime.block_on(async {
            let session = environment.create_session("conflicting prompt")?;
            let (_clients, event_writer, _outbound) = prompt_event_writer("prompt-conflict-viewer");
            let first = input(
                event_writer.clone(),
                prompt_request("prompt-operation-conflict", session.id.as_str(), "first"),
            )
            .map_err(|error| error.to_string())?;
            let conflict = input(
                event_writer.clone(),
                prompt_request("prompt-operation-conflict", session.id.as_str(), "changed"),
            );
            stop_prompt_agent_run(&event_writer, &first).await;
            let error = conflict.expect_err("changed payload must not reuse an operationId");
            if error.code() != "operation_id_conflict" {
                return Err(format!("conflict lacks stable classification: {error}"));
            }
            let messages = message_log::project_chat_messages(session.id.as_str())?;
            let runs = message_log::project_agent_runs_for_session(session.id.as_str())?;
            if messages
                .iter()
                .filter(|message| message.role == "user")
                .count()
                != 1
                || runs.len() != 1
            {
                return Err("conflicting operation mutated the original prompt".to_string());
            }
            Ok::<(), String>(())
        });
        drop(runtime);
        drop(environment);
        drop(guard);
        result.expect("conflicting session/prompt replay");
    }

    #[test]
    fn supplement_request_parses_protocol_fields() {
        let request = serde_json::from_value::<AgentSupplementRequest>(serde_json::json!({
            "sessionId": "chat-supplement",
            "agentRunId": "agent-run-supplement",
            "message": "change direction",
        }))
        .expect("supplement request");
        assert_eq!(request.session_id, "chat-supplement");
        assert_eq!(request.agent_run_id, "agent-run-supplement");
        assert_eq!(request.message, "change direction");
    }

    #[test]
    fn answer_now_request_is_the_exact_agent_run_intervention_contract() {
        let request = serde_json::from_value::<AgentRunInterventionV1>(serde_json::json!({
            "schema": "agent_run.intervention.v1",
            "interventionId": "intervention-1",
            "agentRunId": "agent-run-answer-now",
            "kind": "answer_now"
        }))
        .expect("answer-now intervention request");
        request.validate().expect("valid answer-now intervention");

        let error = serde_json::from_value::<AgentRunInterventionV1>(serde_json::json!({
            "schema": "agent_run.intervention.v1",
            "interventionId": "intervention-1",
            "agentRunId": "agent-run-answer-now",
            "kind": "answer_now",
            "sessionId": "host-owned-field"
        }))
        .expect_err("host wrapper fields must fail loudly");
        assert!(error.to_string().contains("sessionId"));
    }

    #[test]
    fn agent_response_serializes_session_agent_run_and_turn_ids() {
        let input = serde_json::to_value(AgentInputResponse {
            session_id: "chat-response".to_string(),
            agent_run_id: "agent-run-response".to_string(),
            turn_id: "turn-response".to_string(),
            stream_items: Vec::new(),
        })
        .expect("serialize agent input response");

        assert_eq!(input["sessionId"], "chat-response");
        assert_eq!(input["agentRunId"], "agent-run-response");
        assert_eq!(input["turnId"], "turn-response");
        assert!(input.get("SessionId").is_none());
        assert!(input.get("AgentRunId").is_none());

        let supplement = serde_json::to_value(AgentSupplementResponse {
            accepted: true,
            session_id: "chat-supplement".to_string(),
            agent_run_id: "agent-run-supplement".to_string(),
            queued_count: 1,
        })
        .expect("serialize agent supplement response");

        assert_eq!(supplement["accepted"], true);
        assert_eq!(supplement["sessionId"], "chat-supplement");
        assert_eq!(supplement["agentRunId"], "agent-run-supplement");
        assert_eq!(supplement["queuedCount"], 1);
        assert!(supplement.get("Accepted").is_none());
        assert!(supplement.get("QueuedCount").is_none());

        let answer_now = serde_json::to_value(AgentAnswerNowResponse {
            accepted: false,
            disposition: "alreadyConverging",
            session_id: "chat-answer-now".to_string(),
            agent_run_id: "agent-run-answer-now".to_string(),
            intervention_id: "intervention-1".to_string(),
        })
        .expect("serialize answer-now response");
        assert_eq!(answer_now["accepted"], false);
        assert_eq!(answer_now["disposition"], "alreadyConverging");
        assert_eq!(answer_now["interventionId"], "intervention-1");
    }

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn interrupted_question_is_closed_once_and_options_survive_recovery() -> Result<(), String>
    {
        recover_test_question(None)?;
        recover_test_question(Some("B"))
    }

    fn recover_test_question(answer: Option<&str>) -> Result<(), String> {
        use centaeris_core::runtime::contracts::{CheckpointKindV1, CheckpointRecord};
        use centaeris_core::runtime::question::QuestionCheckpoint;
        use centaeris_core::session::store::RuntimeStore;
        use centaeris_core::session::SessionRecordType;
        let _guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let profile = crate::subagent_scheduler::queue_tests::Profile::new();
        let cwd = profile.root.join("workspace").join(".");
        let session = sessions::create(sessions::SessionCreateRequest {
            title: None,
            cwd: cwd.to_string_lossy().to_string(),
        })?;
        let run_id = "run-wait";
        let turn_id = "turn-wait";
        message_log::append_agent_run_started(&session.id, turn_id, run_id, "Ask me", 1)?;
        let session_cwd = session.cwd.as_deref().ok_or("missing test session cwd")?;
        let identity = native_agent_run_identity(run_id, &session.id, Path::new(session_cwd))?;
        let generation = serde_json::from_value(serde_json::json!({
            "content":"",
            "usage":{},
            "toolCalls":[{
                "id":"question-1",
                "name":"request_user_input",
                "argsJson":r#"{"question":"Pick","options":["A","B"]}"#
            }]
        }))
        .map_err(|e| e.to_string())?;
        let wait = QuestionCheckpoint::new(&identity, turn_id, &generation)?;
        let checkpoint = CheckpointRecord {
            checkpoint_id: format!("checkpoint:{}", wait.continuation_id),
            kind: CheckpointKindV1::Wait,
            session_id: session.id.clone(),
            turn_id: turn_id.into(),
            status: "paused_question".into(),
            done_reason: Some("question".into()),
            updated_at_ms: 2,
            payload_json: serde_json::to_string(&wait).unwrap(),
        };
        let store = agent_runtime_store_actor()?;
        RuntimeStore::save_checkpoint(&store, checkpoint).map_err(|e| e.to_string())?;
        let summary = || {
            crate::runtime_ops::agent_state_get(crate::runtime_ops::AgentStateGetRequest {
                session_id: session.id.clone(),
                include_runtime_state: Some(true),
            })
        };
        assert_eq!(
            summary()?.pending_questions[0].question_id,
            wait.continuation_id
        );
        if let Some(answer) = answer {
            RuntimeStore::append_event(
                &store,
                question_answer_event(&session.id, &wait, answer.into())?,
            )
            .map_err(|e| e.to_string())?;
        }
        recover_unsealed_live_text_journals()?;
        recover_unsealed_live_text_journals()?;
        assert_eq!(summary()?.pending_question_count, 0);
        assert!(
            RuntimeStore::load_question_checkpoint(&store, &session.id, run_id)
                .unwrap()
                .is_none()
        );
        let path = crate::user_data_layout::find_session_log_file_path(&session.id)?.unwrap();
        let records = message_log::read_session_document(&path)?.records;
        let mut pair = records.iter().filter(|r| {
            matches!(
                r.event_type,
                SessionRecordType::ToolCall | SessionRecordType::ToolResult
            )
        });
        let call = pair.next().unwrap();
        let result = pair.next().unwrap();
        assert_eq!(
            call.payload["normalizedInput"]["options"],
            serde_json::json!(["A", "B"])
        );
        assert_eq!(call.payload["callId"], result.payload["callId"]);
        let content: serde_json::Value =
            serde_json::from_str(result.payload["modelContent"].as_str().unwrap()).unwrap();
        if let Some(answer) = answer {
            assert_eq!(content["action"], "answer");
            assert_eq!(content["answer"], answer);
        } else {
            assert_eq!(content["action"], "aborted");
        }
        assert!(pair.next().is_none());
        restore_runtime_snapshot_from_session(&session.id)?;
        Ok(())
    }

    #[test]
    fn question_answer_request_parses_protocol_fields() {
        let request = serde_json::from_value::<AgentQuestionAnswerRequest>(serde_json::json!({
            "sessionId": "chat-question",
            "questionId": "q-1",
            "answerText": "Use the release branch",
            "answers": [],
        }))
        .expect("question answer request");

        assert_eq!(request.question_id, "q-1");
        assert_eq!(
            request.answer_text.as_deref(),
            Some("Use the release branch")
        );
    }

    #[test]
    fn custom_anthropic_provider_uses_messages_wire_and_x_api_key() {
        let provider = custom_model_provider_info(
            "custom.anthropic",
            runtime_config::CustomModelProviderApi::AnthropicMessages,
            Some("test-key".to_string()),
            false,
        );

        assert_eq!(provider.provider_kind, ModelProviderKind::Custom);
        assert_eq!(provider.wire_api, WireApi::AnthropicMessages);
        assert_eq!(
            provider.http_headers.get("anthropic-version"),
            Some(&"2023-06-01".to_string())
        );
        assert_eq!(
            provider
                .resolve_auth_headers()
                .expect("auth headers")
                .get("x-api-key"),
            Some(&"test-key".to_string())
        );
    }

    #[test]
    fn custom_provider_without_key_omits_authentication() {
        let provider = custom_model_provider_info(
            "custom.local",
            runtime_config::CustomModelProviderApi::OpenAiCompletions,
            None,
            false,
        );

        assert_eq!(provider.auth, AuthSpec::None);
        assert!(provider
            .resolve_auth_headers()
            .expect("auth headers")
            .is_empty());
    }

    #[test]
    fn catalog_model_api_override_selects_its_wire_adapter() {
        assert_eq!(
            model_wire_api_to_wire_api(runtime_config::CustomModelProviderApi::OpenAiResponses),
            WireApi::OpenAiResponses
        );
        assert_eq!(
            model_wire_api_to_wire_api(runtime_config::CustomModelProviderApi::AnthropicMessages),
            WireApi::AnthropicMessages
        );
    }

    #[test]
    fn session_prompt_request_rejects_unknown_tail_policy() {
        let request = serde_json::from_value::<AgentInputRequest>(serde_json::json!({
            "operationId": "prompt-operation-tail-policy",
            "sessionId": "chat-tail-policy",
            "message": "hello",
            "tailPolicy": "banana"
        }))
        .expect("deserialize request");
        let error = rewrite_last_user_input_from_request(&request)
            .expect_err("unsupported tailPolicy must fail loudly");

        assert!(error.contains("unsupported tailPolicy"));
    }

    #[test]
    fn session_prompt_request_rejects_rewrite_tail_policy_without_ids() {
        let request = serde_json::from_value::<AgentInputRequest>(serde_json::json!({
            "operationId": "prompt-operation-rewrite-missing-ids",
            "sessionId": "chat-rewrite",
            "message": "hello",
            "tailPolicy": "rewriteLastUser"
        }))
        .expect("deserialize request");
        let error = rewrite_last_user_input_from_request(&request)
            .expect_err("rewriteLastUser requires explicit target ids");

        assert!(error.contains("rewriteTargetMessageId"));
    }

    #[test]
    fn session_prompt_request_accepts_rewrite_tail_policy_with_ids() {
        let request = serde_json::from_value::<AgentInputRequest>(serde_json::json!({
            "operationId": "prompt-operation-rewrite",
            "sessionId": "chat-rewrite",
            "message": "hello",
            "tailPolicy": "rewriteLastUser",
            "rewriteTargetMessageId": "msg:user:turn-1",
            "rewriteExpectedTailMessageId": "msg:assistant:turn-1"
        }))
        .expect("deserialize request");
        let rewrite = rewrite_last_user_input_from_request(&request)
            .expect("parse rewrite policy")
            .expect("rewrite policy");

        assert_eq!(rewrite.target_chat_message_id, "msg:user:turn-1");
        assert_eq!(
            rewrite.expected_tail_chat_message_id,
            "msg:assistant:turn-1"
        );
    }

    #[test]
    fn deepseek_default_model_provider_resolves_to_openai_compatible_wire_api() {
        let registry = ModelProviderRegistry::new();
        let config = ModelSessionConfig {
            provider_kind: centaeris_core::model::ModelProviderKind::DeepSeek,
            provider_id: "deepseek.default".to_string(),
            model: "deepseek-v4-pro".to_string(),
            api_base: None,
            timeout_ms: DEFAULT_MODEL_RESPONSE_HEADERS_TIMEOUT_MS,
            max_retries: DEFAULT_MODEL_MAX_RETRIES,
            retry_backoff_ms: DEFAULT_MODEL_RETRY_BACKOFF_MS,
            max_output_tokens: None,
            thinking_mode: None,
            metadata: HashMap::new(),
        };

        assert_eq!(
            model_config_wire_api(&registry, &config).expect("deepseek wire api"),
            WireApi::OpenAiChatCompletions
        );
    }

    #[test]
    fn agent_runtime_uses_session_metadata_cwd() {
        let root = unique_test_dir("working-directory");
        let binding = sessions::AgentRuntimeBinding {
            cwd: root.to_string_lossy().to_string(),
        };
        let runtime = resolve_agent_runtime_from_binding(&binding).expect("working directory");

        assert_eq!(
            runtime.cwd.to_string_lossy(),
            workspaces::normalize_workspace_root_text(root.to_string_lossy().as_ref())
                .expect("normalized working directory")
        );
    }

    #[test]
    fn model_test_summary_values_are_raw_and_bounded() {
        assert_eq!(model_test_keyword("invalid_api_key"), "invalid_api_key");
        assert_eq!(model_test_keyword("one\n two\tthree"), "one two three");
        assert_eq!(model_test_keyword(&"x".repeat(100)).chars().count(), 96);
    }

    fn unique_test_dir(name: &str) -> PathBuf {
        let path = std::env::temp_dir().join(format!(
            "centaeris-agent-runtime-{name}-{}-{}",
            std::process::id(),
            current_timestamp_ms()
        ));
        fs::create_dir_all(path.as_path()).expect("create test dir");
        path
    }
}
