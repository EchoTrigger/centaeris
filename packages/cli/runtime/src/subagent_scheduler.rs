use crate::agent_runs;
use crate::agent_runtime;
use crate::http_transport::ReqwestJsonHttpTransport;
use crate::mcp;
use crate::message_log;
use crate::runtime_config;
use crate::runtime_rpc_transport::{EventWriter, RuntimeServerClientHub, SessionWritePermit};
use crate::sessions;
use centaeris_core::model::{
    AnthropicMessagesModelClient, OpenAiCompatibleModelClient, OpenAiResponsesModelClient, WireApi,
};
use centaeris_core::runtime::contracts::current_timestamp_ms;
use centaeris_core::runtime::subagent::{
    load_subagent_work_packet_async, run_due_subagent_jobs_with_worker_pool_async,
    subagent_work_packet_runtime_binding, AsyncSubagentWorkerRunner, RunDueSubagentJobsRequest,
    SubagentWorkPacketRuntimeBindingV1, SubagentWorkerPoolPolicy, SubagentWorkerRunFuture,
    SubagentWorkerRunOutcome, SubagentWorkerRunRequest, SUBAGENT_RUN_JOB_KIND,
};
use centaeris_core::runtime::{
    build_subagent_scheduler_runtime_event, AgentRuntimeConfig, AgentRuntimeSubagentRunnerConfig,
    ModelClientSubagentRunner, QueryLifecycleSubagentObserver, ToolSafePoint,
    ToolSafePointCommitPort, TurnUpdate,
};
use centaeris_core::session::reliability::{
    ClaimDueRuntimeJobsRequest, FailRuntimeJobRequest, ListRuntimeJobsRequest,
    RuntimeJobFailureDisposition, RuntimeJobRecord, RuntimeJobStatus,
};
use centaeris_core::session::store::{job::JobStoreError, AsyncJobStorePort, RuntimeStoreActor};
use std::collections::{HashMap, HashSet};
use std::path::PathBuf;
use std::sync::Arc;

const DEFAULT_SUBAGENT_SCHEDULER_LEASE_MS: u64 = 120_000;
const DEFAULT_SUBAGENT_MAX_PARALLELISM: usize = 3;
const SUBAGENT_QUEUE_SCAN_LIMIT: usize = 64;
const BACKGROUND_WORKER_IDLE_MS: u64 = 250;
pub(crate) type ShutdownJobs = tokio::sync::Mutex<HashSet<String>>;

pub(crate) async fn run_background_worker(
    event_writer: EventWriter,
    clients: Arc<RuntimeServerClientHub>,
    shutdown_jobs: Arc<ShutdownJobs>,
) {
    loop {
        if clients.is_draining() {
            return;
        }
        #[cfg(feature = "native-job-store")]
        if let Err(error) = crate::subagent_delivery::reconcile_terminal_jobs(&event_writer).await {
            eprintln!("centaeris terminal Job delivery recovery failed: {error}");
        }
        match next_queued_parent_session_for_owner(&event_writer).await {
            Ok(Some(session_id)) => {
                if clients.is_draining() {
                    return;
                }
                let _session_writer = match event_writer.pin_session(&session_id) {
                    Ok(Some(permit)) => permit,
                    Ok(None) => continue,
                    Err(error) => {
                        eprintln!("centaeris Agent background worker ownership failed: {error}");
                        continue;
                    }
                };
                match run_parent_batch(session_id.as_str(), event_writer.clone(), &shutdown_jobs)
                    .await
                {
                    Ok(()) => continue,
                    Err(error) => eprintln!("centaeris Agent background worker failed: {error}"),
                }
            }
            Ok(None) => {}
            Err(error) => eprintln!("centaeris Agent background worker scan failed: {error}"),
        }
        tokio::time::sleep(std::time::Duration::from_millis(BACKGROUND_WORKER_IDLE_MS)).await;
    }
}

pub(crate) async fn stop_pending_jobs(shutdown_jobs: &ShutdownJobs) -> Result<(), String> {
    stop_pending_jobs_in_scope(shutdown_jobs, None).await
}

pub(crate) async fn stop_pending_jobs_for_owner(
    shutdown_jobs: &ShutdownJobs,
    writer: &EventWriter,
) -> Result<(), String> {
    let Some(sessions) = writer.owned_sessions()? else {
        return stop_pending_jobs(shutdown_jobs).await;
    };
    for session in sessions {
        let Some(_session_writer) = writer.pin_session(&session)? else {
            continue;
        };
        stop_pending_jobs_in_scope(shutdown_jobs, Some(&session)).await?;
    }
    Ok(())
}

async fn stop_pending_jobs_in_scope(
    shutdown_jobs: &ShutdownJobs,
    session_id: Option<&str>,
) -> Result<(), String> {
    let store = agent_runtime::agent_runtime_job_store()?;
    loop {
        let jobs = store
            .list_runtime_jobs(ListRuntimeJobsRequest {
                statuses: vec![
                    RuntimeJobStatus::Queued,
                    RuntimeJobStatus::Leased,
                    RuntimeJobStatus::Running,
                ],
                session_id: session_id.map(str::to_owned),
                limit: SUBAGENT_QUEUE_SCAN_LIMIT,
                ..Default::default()
            })
            .await
            .map_err(|error| error.diagnostic_message())?;
        if jobs.is_empty() {
            return Ok(());
        }
        for job in jobs {
            let mut stopped = shutdown_jobs.lock().await;
            #[cfg(feature = "native-job-store")]
            let did_stop = if job.job_kind == SUBAGENT_RUN_JOB_KIND {
                let native = agent_runtime::native_job_store_handle()?;
                let result = native
                    .cancel_for_service_shutdown(stop_request(&job, "runtime_server_shutdown"))
                    .await;
                resolve_stop_result(store.as_ref(), &job, result).await?
                    || native
                        .was_service_stopped(&job.job_id)
                        .await
                        .map_err(|error| error.diagnostic_message())?
            } else {
                stop_job(store.as_ref(), &job, "runtime_server_shutdown").await?
            };
            #[cfg(not(feature = "native-job-store"))]
            let did_stop = stop_job(store.as_ref(), &job, "runtime_server_shutdown").await?;
            if did_stop {
                stopped.insert(job.job_id.clone());
                if job.status == RuntimeJobStatus::Queued {
                    let job_id = job.job_id.clone();
                    tokio::task::spawn_blocking(move || {
                        if let Some(run) = message_log::project_agent_run(&job_id)? {
                            agent_runtime::stop_agent_run_after_tool_closure(
                                &run,
                                "shutdown",
                                "runtime_server_shutdown",
                            )?;
                        }
                        Ok::<(), String>(())
                    })
                    .await
                    .map_err(|error| error.to_string())??;
                }
            }
        }
    }
}

pub(crate) async fn stop_job<S: AsyncJobStorePort + ?Sized>(
    store: &S,
    job: &RuntimeJobRecord,
    reason: &str,
) -> Result<bool, String> {
    let result = store.cancel_runtime_job(stop_request(job, reason)).await;
    resolve_stop_result(store, job, result).await
}

fn stop_request(
    job: &RuntimeJobRecord,
    reason: &str,
) -> centaeris_core::session::reliability::CancelRuntimeJobRequest {
    centaeris_core::session::reliability::CancelRuntimeJobRequest {
        expected_lease_owner: None,
        job_id: job.job_id.clone(),
        reason: reason.into(),
        cancelled_at_ms: current_timestamp_ms(),
        expected_status: Some(job.status.clone()),
    }
}

async fn resolve_stop_result<S: AsyncJobStorePort + ?Sized>(
    store: &S,
    job: &RuntimeJobRecord,
    result: Result<(), centaeris_core::session::store::job::JobStoreError>,
) -> Result<bool, String> {
    match result {
        Ok(()) => Ok(true),
        Err(error) => {
            if error.requires_settlement() {
                if let Err(settle) = store.settle_job_operations().await {
                    return Err(error
                        .with_message(settle.diagnostic_message())
                        .diagnostic_message());
                }
            }
            if store
                .get_runtime_job(&job.job_id)
                .await
                .map_err(|error| error.diagnostic_message())?
                .is_some_and(|current| current.status.is_terminal() || current.status != job.status)
            {
                Ok(false)
            } else {
                Err(error.diagnostic_message())
            }
        }
    }
}

/// Startup reconciles job admission with authoritative Session terminals before
/// reclaiming expired leases. Stopped child work is never made runnable again.
pub(crate) async fn reconcile_stopped_jobs() -> Result<(), String> {
    reconcile_stopped_jobs_in_scope(None).await
}

pub(crate) async fn reconcile_stopped_jobs_for_session(session_id: &str) -> Result<(), String> {
    reconcile_stopped_jobs_in_scope(Some(session_id)).await
}

async fn reconcile_stopped_jobs_in_scope(session_id: Option<&str>) -> Result<(), String> {
    let store = agent_runtime::agent_runtime_job_store()?;
    let mut offset = 0;
    loop {
        let jobs = store
            .list_runtime_jobs(ListRuntimeJobsRequest {
                statuses: vec![
                    RuntimeJobStatus::Queued,
                    RuntimeJobStatus::Leased,
                    RuntimeJobStatus::Running,
                ],
                session_id: session_id.map(str::to_owned),
                limit: SUBAGENT_QUEUE_SCAN_LIMIT,
                offset,
                ..Default::default()
            })
            .await
            .map_err(|error| error.diagnostic_message())?;
        if jobs.is_empty() {
            return Ok(());
        }
        for job in jobs {
            if message_log::project_agent_run(&job.job_id)?
                .is_some_and(|run| !matches!(run.status.as_str(), "running" | "stalled"))
            {
                stop_job(store.as_ref(), &job, "runtime_server_recovered_interrupted").await?;
            } else {
                offset += 1;
            }
        }
    }
}

async fn next_queued_parent_session_for_owner(
    writer: &EventWriter,
) -> Result<Option<String>, String> {
    let sessions = writer.owned_sessions()?;
    if sessions.as_ref().is_some_and(Vec::is_empty) {
        return Ok(None);
    }
    let store = agent_runtime::agent_runtime_job_store()?;
    reclaim_expired_leases(store.as_ref()).await?;
    let Some(sessions) = sessions else {
        return next_queued_parent_session_in_scope(writer, store.as_ref(), None).await;
    };
    let mut errors = Vec::new();
    for session in sessions {
        let Some(_session_writer) = writer.pin_session(&session)? else {
            continue;
        };
        match next_queued_parent_session_in_scope(writer, store.as_ref(), Some(&session)).await {
            Ok(Some(parent)) => return Ok(Some(parent)),
            Ok(None) => {}
            Err(error) => errors.push(error),
        }
    }
    if errors.is_empty() {
        Ok(None)
    } else {
        Err(errors.join("; "))
    }
}

#[cfg(test)]
async fn next_queued_parent_session() -> Result<Option<String>, String> {
    let writer = Arc::new(RuntimeServerClientHub::default()).broadcaster();
    next_queued_parent_session_for_owner(&writer).await
}

async fn reclaim_expired_leases(store: &dyn AsyncJobStorePort) -> Result<(), String> {
    // Lease expiry is a JobStore transaction shared by all workers. A live
    // lease cannot be reclaimed, and session ownership still gates admission.
    store
        .reclaim_expired_runtime_job_leases(current_timestamp_ms())
        .await
        .map(|_| ())
        .map_err(|error| error.diagnostic_message())
}

async fn next_queued_parent_session_in_scope(
    writer: &EventWriter,
    store: &dyn AsyncJobStorePort,
    session_id: Option<&str>,
) -> Result<Option<String>, String> {
    let mut offset = 0;
    let mut errors = Vec::new();
    loop {
        let jobs = store
            .list_runtime_jobs(ListRuntimeJobsRequest {
                statuses: vec![RuntimeJobStatus::Queued],
                job_kind: Some(SUBAGENT_RUN_JOB_KIND.to_string()),
                session_id: session_id.map(str::to_owned),
                branch_id: None,
                limit: SUBAGENT_QUEUE_SCAN_LIMIT,
                offset,
            })
            .await
            .map_err(|error| error.diagnostic_message())?;
        if jobs.is_empty() {
            break;
        }
        for job in jobs {
            let parent_session_id = job
                .session_id
                .as_deref()
                .map(str::trim)
                .filter(|value| !value.is_empty())
                .ok_or_else(|| format!("Agent runtime job session missing: {}", job.job_id))?;
            let binding =
                match load_subagent_work_packet_async(store, &job)
                    .await
                    .and_then(|packet| {
                        subagent_work_packet_runtime_binding(&packet, &job).map_err(Into::into)
                    }) {
                    Ok(binding) => binding,
                    Err(JobStoreError::Rejected(reason)) => {
                        reject_invalid_work_packet(store, &job, reason).await?;
                        offset += usize::from(queued_job_is_retained(store, &job.job_id).await?);
                        continue;
                    }
                    Err(error) => return Err(error.diagnostic_message()),
                };
            if sessions::listed_session(parent_session_id)?.is_none() {
                stop_job(store, &job, "session_deleted").await?;
                offset += usize::from(queued_job_is_retained(store, &job.job_id).await?);
                continue;
            }
            if let Some(parent_run) = message_log::project_agent_run(&binding.parent_agent_run_id)?
                .filter(|run| {
                    run.session_id == parent_session_id
                        && run.turn_id == binding.parent_turn_id
                        && matches!(run.status.as_str(), "cancelled" | "stopped")
                })
            {
                stop_job(
                    store,
                    &job,
                    parent_run.error.as_deref().unwrap_or("parent_cancelled"),
                )
                .await?;
                offset += usize::from(queued_job_is_retained(store, &job.job_id).await?);
                continue;
            }
            let ready = async {
                let Some(admission) = ChildTaskAdmission::acquire(
                    writer,
                    parent_session_id,
                    &binding.child_session_id,
                )?
                else {
                    return Ok(false);
                };
                if !admission
                    .materialize_if_current(store, &job, &binding, |status| {
                        *status == RuntimeJobStatus::Queued
                    })
                    .await?
                {
                    return Ok(false);
                }
                agent_session_is_ready(&job, &binding)
            }
            .await;
            if let Err(error) = &ready {
                errors.push(format!(
                    "Agent creation recovery failed: jobId={} error={error}",
                    job.job_id
                ));
            }
            if ready.unwrap_or(false) {
                if !errors.is_empty() {
                    eprintln!(
                        "centaeris Agent creation recovery deferred: {}",
                        errors.join("; ")
                    );
                }
                return Ok(Some(parent_session_id.to_string()));
            }
            offset += usize::from(queued_job_is_retained(store, &job.job_id).await?);
        }
    }
    if errors.is_empty() {
        Ok(None)
    } else {
        Err(errors.join("; "))
    }
}

/// Pins the Session family and, on the native host, participates in deletion's
/// background-work drain before any child Session reads or writes.
pub(crate) struct ChildTaskAdmission {
    _session_writer: SessionWritePermit,
    #[cfg(feature = "native-job-store")]
    _parent_work: tokio_util::task::task_tracker::TaskTrackerToken,
    #[cfg(feature = "native-job-store")]
    _child_work: tokio_util::task::task_tracker::TaskTrackerToken,
    parent: String,
    child: String,
}

impl ChildTaskAdmission {
    pub(crate) fn acquire(
        writer: &EventWriter,
        parent: &str,
        child: &str,
    ) -> Result<Option<Self>, String> {
        let Some(session_writer) = writer.pin_session(parent)? else {
            return Ok(None);
        };
        Ok(Some(Self {
            _session_writer: session_writer,
            #[cfg(feature = "native-job-store")]
            _parent_work: writer.begin_background_work(parent)?,
            #[cfg(feature = "native-job-store")]
            _child_work: writer.begin_background_work(child)?,
            parent: parent.into(),
            child: child.into(),
        }))
    }

    #[cfg(feature = "native-job-store")]
    pub(crate) fn into_session_writer(self) -> SessionWritePermit {
        self._session_writer
    }

    pub(crate) async fn materialize_if_current(
        &self,
        store: &dyn AsyncJobStorePort,
        observed: &RuntimeJobRecord,
        binding: &SubagentWorkPacketRuntimeBindingV1,
        eligible: impl FnOnce(&RuntimeJobStatus) -> bool,
    ) -> Result<bool, String> {
        let Some(job) = store
            .get_runtime_job(&observed.job_id)
            .await
            .map_err(|error| error.diagnostic_message())?
        else {
            return Ok(false);
        };
        if job.session_id.as_deref() != Some(self.parent.as_str())
            || job.job_kind != SUBAGENT_RUN_JOB_KIND
            || job.payload_ref != observed.payload_ref
            || job.branch_id.as_deref() != Some(binding.parent_turn_id.as_str())
            || self.child != binding.child_session_id
        {
            return Err(format!("Agent child task binding changed: {}", job.job_id));
        }
        if !eligible(&job.status) || sessions::listed_session(&self.parent)?.is_none() {
            return Ok(false);
        }
        let Some(origin_job_id) = self.active_origin_job_id(store, &job).await? else {
            return Ok(false);
        };
        let cwd = sessions::cwd_for_session_id(&self.parent)?;
        agent_runtime::materialize_agent_session_blocking(
            &self.parent,
            binding,
            &job.job_id,
            &origin_job_id,
            &cwd,
            job.created_at_ms,
        )?;
        Ok(true)
    }

    async fn active_origin_job_id(
        &self,
        store: &dyn AsyncJobStorePort,
        job: &RuntimeJobRecord,
    ) -> Result<Option<String>, String> {
        let packet_ref = job
            .payload_ref
            .as_deref()
            .ok_or("Agent WorkPacket missing")?;
        // The WorkPacket loader also accepts inline packets with no stored origin.
        if serde_json::from_str::<serde_json::Value>(packet_ref).is_ok() {
            return Ok(Some(job.job_id.clone()));
        }
        let packet = store
            .load_external_context_object(packet_ref)
            .await
            .map_err(|error| error.diagnostic_message())?
            .ok_or("Agent WorkPacket missing during materialization")?;
        if packet.source_tool_name == "followup_task" {
            let origin_ref = packet.metadata["originWorkPacketRef"]
                .as_str()
                .ok_or("Follow-up task origin WorkPacket reference missing")?;
            let origin = store
                .load_external_context_object(origin_ref)
                .await
                .map_err(|error| error.diagnostic_message())?
                .ok_or("Agent origin WorkPacket missing during materialization")?;
            if !origin.metadata["agentRetiredAtMs"].is_null() {
                return Ok(None);
            }
            let origin_id = origin.metadata["runtimeJobId"]
                .as_str()
                .ok_or("Agent origin WorkPacket has no runtimeJobId")?;
            return Ok(Some(origin_id.to_owned()));
        }
        Ok(packet.metadata["agentRetiredAtMs"]
            .is_null()
            .then_some(job.job_id.clone()))
    }
}

async fn queued_job_is_retained<S: AsyncJobStorePort + ?Sized>(
    store: &S,
    job_id: &str,
) -> Result<bool, String> {
    Ok(store
        .get_runtime_job(job_id)
        .await
        .map_err(|error| error.diagnostic_message())?
        .is_some_and(|job| job.status == RuntimeJobStatus::Queued))
}

/// Invalid payloads are Job failures, not global scan failures. Acquire the
/// ordinary fenced lease before failing one record; a concurrent owner wins.
async fn reject_invalid_work_packet<S: AsyncJobStorePort + ?Sized>(
    store: &S,
    job: &RuntimeJobRecord,
    reason: String,
) -> Result<(), String> {
    let now_ms = current_timestamp_ms();
    let Some(claimed) = store
        .claim_due_runtime_jobs(ClaimDueRuntimeJobsRequest {
            now_ms,
            worker_id: format!("local-work-packet-validator-{}", std::process::id()),
            job_id: Some(job.job_id.clone()),
            job_kind: Some(SUBAGENT_RUN_JOB_KIND.into()),
            session_id: job.session_id.clone(),
            limit: 1,
            lease_ms: DEFAULT_SUBAGENT_SCHEDULER_LEASE_MS,
        })
        .await
        .map_err(|error| error.diagnostic_message())?
        .pop()
    else {
        return Ok(());
    };
    let lease_owner = claimed.lease_owner.ok_or_else(|| {
        format!(
            "invalid WorkPacket claim missing lease owner: {}",
            job.job_id
        )
    })?;
    if let Err(error) = store
        .fail_runtime_job(FailRuntimeJobRequest {
            job_id: job.job_id.clone(),
            lease_owner: lease_owner.clone(),
            failed_at_ms: current_timestamp_ms(),
            last_error: reason,
            next_run_at_ms: None,
            disposition: RuntimeJobFailureDisposition::Failed,
        })
        .await
    {
        if error.requires_settlement() {
            store.settle_job_operations().await.map_err(|settlement| {
                format!(
                    "{}; settlement failed: {settlement}",
                    error.diagnostic_message()
                )
            })?;
        }
        let current = store
            .get_runtime_job(&job.job_id)
            .await
            .map_err(|error| error.diagnostic_message())?;
        if !current.is_some_and(|current| {
            current.status.is_terminal()
                || current.lease_owner.as_deref() != Some(lease_owner.as_str())
        }) {
            return Err(error.diagnostic_message());
        }
    }
    Ok(())
}

async fn run_parent_batch(
    session_id: &str,
    event_writer: EventWriter,
    shutdown_jobs: &ShutdownJobs,
) -> Result<(), String> {
    #[cfg(feature = "native-job-store")]
    let _work = event_writer.begin_background_work(session_id)?;
    #[cfg(feature = "native-job-store")]
    let _ = shutdown_jobs;
    let started_at_ms = current_timestamp_ms();
    let cwd = PathBuf::from(sessions::cwd_for_session_id(session_id)?);
    let worker_id = format!("electron-agent-worker-{}", std::process::id());
    let store = agent_runtime::agent_runtime_job_store()?;
    let snapshots = agent_runtime::agent_runtime_store_actor()?;
    let queued_jobs =
        queued_subagent_jobs(store.as_ref(), session_id, DEFAULT_SUBAGENT_MAX_PARALLELISM).await?;
    if queued_jobs.is_empty() {
        return Ok(());
    }
    let mut bindings = HashMap::new();
    #[cfg(feature = "native-job-store")]
    let mut child_work = Vec::new();
    for job in queued_jobs {
        let packet = load_subagent_work_packet_async(store.as_ref(), &job)
            .await
            .map_err(|error| error.diagnostic_message())?;
        let binding = subagent_work_packet_runtime_binding(&packet, &job)?;
        if !agent_session_is_ready(&job, &binding)? {
            break;
        }
        #[cfg(feature = "native-job-store")]
        child_work.push(event_writer.begin_background_work(&binding.child_session_id)?);
        bindings.insert(job.job_id.clone(), binding);
    }
    if bindings.is_empty() {
        return Ok(());
    }
    let runtime_config = runtime_config::get(runtime_config::AgentRuntimeConfigGetRequest {})?;
    let engine_config = subagent_engine_config(&runtime_config, None)?;
    let observer_runtime =
        agent_runtime::build_agent_runtime(agent_runtime::AgentRuntimeBuildRequest {
            store: snapshots.clone(),
            session_id: session_id.to_string(),
            tool_concurrency: event_writer
                .tool_concurrency_for_session(session_id, engine_config.tool_parallelism)?,
            cwd: cwd.clone(),
            execution_owner: worker_id.clone(),
            bash_path: runtime_config.bash_path.as_deref().map(PathBuf::from),
            runtime_config: engine_config,
            native_plugin_activation: None,
            execution_cancellation_probe: None,
            file_mutation_commit_port: None,
        })?;
    let observer = QueryLifecycleSubagentObserver::new(&observer_runtime);
    let runner = ElectronSubagentRunner {
        store: snapshots.clone(),
        parent_session_id: session_id.to_string(),
        cwd,
        event_writer: event_writer.clone(),
    };
    let run_request = RunDueSubagentJobsRequest {
        now_ms: started_at_ms,
        worker_id: worker_id.clone(),
        session_id: Some(session_id.to_string()),
        limit: bindings.len(),
        lease_ms: DEFAULT_SUBAGENT_SCHEDULER_LEASE_MS,
        started_at_ms,
        finished_at_ms: current_timestamp_ms(),
    };
    let execution = run_due_subagent_jobs_with_worker_pool_async(
        store.as_ref(),
        &runner,
        &observer,
        run_request,
        SubagentWorkerPoolPolicy {
            max_parallelism: DEFAULT_SUBAGENT_MAX_PARALLELISM,
        },
    )
    .await;
    #[cfg(feature = "native-job-store")]
    let progress = match &execution {
        Ok(result) => emit_parent_subagent_updates(
            &event_writer,
            session_id,
            &bindings,
            &result
                .events
                .iter()
                .filter(|event| !event.status.is_terminal())
                .cloned()
                .collect::<Vec<_>>(),
        ),
        Err(_) => Ok(()),
    };
    #[cfg(feature = "native-job-store")]
    let recovered = crate::subagent_delivery::reconcile_terminal_jobs(&event_writer).await;
    let result = execution.map_err(|error| error.diagnostic_message())?;
    #[cfg(feature = "native-job-store")]
    {
        progress?;
        recovered?;
        let _ = result;
        Ok(())
    }
    #[cfg(not(feature = "native-job-store"))]
    {
        let _projected = centaeris_core::runtime::persist_subagent_result_projection_from_scheduler_events_async(
        &snapshots,
        store.as_ref(),
        session_id,
        result.events.as_slice(),
    )
    .await
    .map_err(|error| error.diagnostic_message())?;
        for item in &result.results {
            let binding = bindings.get(item.job_id.as_str()).ok_or_else(|| {
                format!(
                    "Agent runtime binding missing after execution: {}",
                    item.job_id
                )
            })?;
            persist_agent_session_terminal_projection(
                store.as_ref(),
                &event_writer,
                item.job_id.as_str(),
                binding.child_session_id.as_str(),
                binding.child_turn_id.as_str(),
                shutdown_jobs,
            )
            .await?;
        }
        emit_parent_subagent_updates(
            &event_writer,
            session_id,
            &bindings,
            result.events.as_slice(),
        )
    }
}

pub(crate) async fn persist_agent_session_terminal_projection<S: AsyncJobStorePort + ?Sized>(
    store: &S,
    event_writer: &EventWriter,
    runtime_job_id: &str,
    child_session_id: &str,
    child_turn_id: &str,
    shutdown_jobs: &ShutdownJobs,
) -> Result<(), String> {
    let job = store
        .get_runtime_job(runtime_job_id)
        .await
        .map_err(|error| error.diagnostic_message())?
        .ok_or_else(|| format!("Agent runtime job missing: {runtime_job_id}"))?;
    if message_log::project_agent_run(runtime_job_id)?
        .is_some_and(|run| !matches!(run.status.as_str(), "running" | "stalled"))
    {
        return Ok(());
    }
    #[cfg(feature = "native-job-store")]
    let service_stopped = agent_runtime::native_job_store_handle()?
        .was_service_stopped(runtime_job_id)
        .await
        .map_err(|error| error.diagnostic_message())?;
    #[cfg(not(feature = "native-job-store"))]
    let service_stopped = false;
    let (status, content) = match job.status {
        RuntimeJobStatus::Succeeded => {
            let result_ref = job
                .output_refs
                .first()
                .ok_or_else(|| format!("Agent resultRef missing after success: {}", job.job_id))?;
            let object = store
                .load_external_context_object(result_ref.as_str())
                .await
                .map_err(|error| error.diagnostic_message())?
                .ok_or_else(|| format!("Agent result object missing: {result_ref}"))?;
            ("succeeded", object.content)
        }
        RuntimeJobStatus::Failed | RuntimeJobStatus::DeadLettered => (
            "failed",
            job.last_error
                .clone()
                .unwrap_or_else(|| "Agent failed without an error message.".to_string()),
        ),
        RuntimeJobStatus::Cancelled => (
            if service_stopped || shutdown_jobs.lock().await.contains(&job.job_id) {
                "shutdown"
            } else {
                "cancelled"
            },
            job.last_error
                .clone()
                .unwrap_or_else(|| "Agent was cancelled.".to_string()),
        ),
        _ => return Ok(()),
    };
    let at_ms = job.updated_at_ms.max(current_timestamp_ms());
    agent_runtime::close_incomplete_tool_calls_for_agent_run(
        child_session_id,
        job.job_id.as_str(),
    )?;
    message_log::append_assistant_message(
        child_session_id,
        child_turn_id,
        Some(job.job_id.as_str()),
        content.as_str(),
        if status == "succeeded" {
            "done"
        } else {
            "error"
        },
        at_ms,
    )?;
    #[cfg(feature = "native-job-store")]
    crate::subagent_delivery::checkpoint(
        crate::subagent_delivery::DeliveryPoint::BeforeChildTerminal,
        &job.job_id,
    );
    let task = message_log::append_agent_run_terminal(
        child_session_id,
        child_turn_id,
        job.job_id.as_str(),
        status,
        job.last_error.as_deref(),
        at_ms,
    )?;
    agent_runtime::emit_agent_run_terminal_payload(event_writer, &agent_runs::into_summary(&task))
}

fn emit_parent_subagent_updates(
    event_writer: &EventWriter,
    session_id: &str,
    bindings: &HashMap<String, SubagentWorkPacketRuntimeBindingV1>,
    events: &[centaeris_core::runtime::subagent::SubagentSchedulerEvent],
) -> Result<(), String> {
    for scheduler_event in events {
        let binding = bindings
            .get(scheduler_event.job_id.as_str())
            .ok_or_else(|| {
                format!(
                    "Agent runtime binding missing while emitting event: {}",
                    scheduler_event.job_id
                )
            })?;
        let turn_id = scheduler_event.parent_turn_id.as_str();
        let bridge = build_subagent_scheduler_runtime_event(session_id, turn_id, scheduler_event);
        agent_runtime::emit_background_turn_update_blocking(
            event_writer,
            binding.parent_agent_run_id.as_str(),
            session_id,
            TurnUpdate::RuntimeEvent { event: bridge },
        )?;
    }
    Ok(())
}

async fn queued_subagent_jobs<S: AsyncJobStorePort + ?Sized>(
    store: &S,
    session_id: &str,
    limit: usize,
) -> Result<Vec<RuntimeJobRecord>, String> {
    let jobs = store
        .list_runtime_jobs(ListRuntimeJobsRequest {
            statuses: vec![RuntimeJobStatus::Queued],
            job_kind: Some(SUBAGENT_RUN_JOB_KIND.to_string()),
            session_id: Some(session_id.to_string()),
            branch_id: None,
            limit,
            offset: 0,
        })
        .await
        .map_err(|error| error.diagnostic_message())?;
    Ok(jobs)
}

fn agent_session_is_ready(
    job: &RuntimeJobRecord,
    binding: &SubagentWorkPacketRuntimeBindingV1,
) -> Result<bool, String> {
    let Some((parent_session_id, _origin_job_id)) =
        sessions::find_agent_runtime_binding(binding.child_session_id.as_str())?
    else {
        return Ok(false);
    };
    if Some(parent_session_id.as_str()) != job.session_id.as_deref() {
        return Err(format!(
            "Agent session binding mismatch: sessionId={} runtimeJobId={}",
            binding.child_session_id, job.job_id
        ));
    }
    Ok(
        message_log::project_agent_run(&job.job_id)?.is_some_and(|task| {
            task.session_id == binding.child_session_id
                && task.turn_id == binding.child_turn_id
                && matches!(task.status.as_str(), "queued" | "running")
        }),
    )
}

struct ElectronSubagentRunner {
    store: RuntimeStoreActor,
    parent_session_id: String,
    cwd: PathBuf,
    event_writer: EventWriter,
}

impl AsyncSubagentWorkerRunner for ElectronSubagentRunner {
    fn run_async<'a>(&'a self, req: SubagentWorkerRunRequest) -> SubagentWorkerRunFuture<'a> {
        Box::pin(async move {
            match self.run(req).await {
                Ok(outcome) => outcome,
                Err(error) => SubagentWorkerRunOutcome::Failed { error, retry: None },
            }
        })
    }
}

impl ElectronSubagentRunner {
    async fn run(&self, req: SubagentWorkerRunRequest) -> Result<SubagentWorkerRunOutcome, String> {
        let binding = subagent_work_packet_runtime_binding(&req.work_packet, &req.job)?;
        if req.job.session_id.as_deref() != Some(self.parent_session_id.as_str()) {
            return Err(format!(
                "Agent runtime job parent mismatch: jobId={} expected={}",
                req.job.job_id, self.parent_session_id
            ));
        }
        if !agent_session_is_ready(&req.job, &binding)? {
            return Err(format!(
                "Agent child session binding mismatch: {}",
                binding.child_session_id
            ));
        }
        message_log::append_agent_turn_running(
            binding.child_session_id.as_str(),
            req.job.job_id.as_str(),
        )?;

        let runtime_config = runtime_config::get(runtime_config::AgentRuntimeConfigGetRequest {})?;
        let auto_continue_after_resume_wait = runtime_config.auto_continue_after_resume_wait;
        let agent_run_identity = agent_runtime::native_agent_run_identity(
            req.job.job_id.as_str(),
            binding.child_session_id.as_str(),
            self.cwd.as_path(),
        )?;
        let native_plugin_activation = mcp::connect_enabled_plugins().await?;
        let mut engine_config =
            subagent_engine_config(&runtime_config, Some(binding.allowed_tools.clone()))?;
        engine_config.plugin_activation_digest = Some(native_plugin_activation.digest.clone());
        let runtime =
            agent_runtime::build_agent_runtime(agent_runtime::AgentRuntimeBuildRequest {
                store: self.store.clone(),
                session_id: binding.child_session_id.clone(),
                tool_concurrency: self.event_writer.tool_concurrency_for_session(
                    &self.parent_session_id,
                    engine_config.tool_parallelism,
                )?,
                cwd: self.cwd.clone(),
                execution_owner: req.job.job_id.clone(),
                bash_path: runtime_config.bash_path.as_deref().map(PathBuf::from),
                runtime_config: engine_config,
                native_plugin_activation: Some(native_plugin_activation),
                execution_cancellation_probe: None,
                file_mutation_commit_port: Some(agent_runtime::file_mutation_commit_port(
                    binding.child_session_id.as_str(),
                    binding.child_turn_id.as_str(),
                    req.job.job_id.as_str(),
                )),
            })?;
        runtime.prepare_subagent_tool_contracts(&binding).await?;
        let (model_config, registry) =
            agent_runtime::model_session_config_and_registry(&runtime_config)?;
        let settings = registry.resolve_session_config(&model_config)?;
        let wire_api = agent_runtime::model_config_wire_api(&registry, &model_config)?;
        let config_store = agent_runtime::SingleModelSessionConfigStore {
            session_id: binding.child_session_id.clone(),
            config: model_config,
        };
        let runner_config = AgentRuntimeSubagentRunnerConfig {
            auto_continue_after_resume_wait: Some(auto_continue_after_resume_wait),
            agent_run_identity: Some(agent_run_identity),
        };
        let transport = ReqwestJsonHttpTransport::for_session(
            &binding.child_session_id,
            &config_store.config.provider_id,
            || self.event_writer.model_http_client(),
        )?;
        let stream_sink = {
            let event_writer = self.event_writer.clone();
            let runtime_job_id = req.job.job_id.clone();
            let child_session_id = binding.child_session_id.clone();
            Arc::new(move |event| {
                if let Err(error) = agent_runtime::emit_background_turn_update_blocking(
                    &event_writer,
                    runtime_job_id.as_str(),
                    child_session_id.as_str(),
                    event,
                ) {
                    eprintln!("centaeris Agent stream emit failed: {error}");
                }
            }) as Arc<dyn Fn(TurnUpdate) + Send + Sync>
        };
        let tool_safe_point = {
            let event_writer = self.event_writer.clone();
            let agent_run_id = req.job.job_id.clone();
            let child_session_id = binding.child_session_id.clone();
            Arc::new(move |safe_point: ToolSafePoint| {
                agent_runtime::persist_agent_tool_safe_point(
                    &event_writer,
                    child_session_id.as_str(),
                    agent_run_id.as_str(),
                    safe_point,
                )
            }) as ToolSafePointCommitPort
        };
        let outcome = match wire_api {
            WireApi::AnthropicMessages => {
                let client = crate::model_client::LocalModelClient::new(
                    AnthropicMessagesModelClient::new(registry, transport),
                    &settings,
                    None,
                );
                let runner =
                    ModelClientSubagentRunner::new(&runtime, &client, &config_store, runner_config)
                        .with_stream_sink(stream_sink)
                        .with_tool_safe_point(tool_safe_point);
                runner.run_async(req).await
            }
            WireApi::OpenAiResponses => {
                let client = crate::model_client::LocalModelClient::new(
                    OpenAiResponsesModelClient::new(registry, transport),
                    &settings,
                    None,
                );
                let runner =
                    ModelClientSubagentRunner::new(&runtime, &client, &config_store, runner_config)
                        .with_stream_sink(stream_sink)
                        .with_tool_safe_point(tool_safe_point);
                runner.run_async(req).await
            }
            WireApi::OpenAiChatCompletions => {
                let client = crate::model_client::LocalModelClient::new(
                    OpenAiCompatibleModelClient::new(registry, transport),
                    &settings,
                    None,
                );
                let runner =
                    ModelClientSubagentRunner::new(&runtime, &client, &config_store, runner_config)
                        .with_stream_sink(stream_sink)
                        .with_tool_safe_point(tool_safe_point);
                runner.run_async(req).await
            }
            unsupported => {
                return Err(format!(
                    "model wire API {:?} is not supported by Electron subagent scheduler",
                    unsupported
                ));
            }
        };
        Ok(outcome)
    }
}

fn subagent_engine_config(
    runtime_config: &runtime_config::AgentRuntimeConfigResponse,
    allowed_tools: Option<Vec<String>>,
) -> Result<AgentRuntimeConfig, String> {
    let mut engine_config = AgentRuntimeConfig {
        agent_instructions: agent_runtime::configured_agent_prompt()?,
        ..AgentRuntimeConfig::default()
    };
    engine_config.auto_continue_after_resume_wait = runtime_config.auto_continue_after_resume_wait;
    engine_config.model_context_tokens = runtime_config
        .model_context_tokens
        .unwrap_or(engine_config.model_context_tokens);
    engine_config.model_max_output_tokens = runtime_config
        .model_max_output_tokens
        .unwrap_or(engine_config.model_max_output_tokens);
    (
        engine_config.model_context_tokens,
        engine_config.model_max_output_tokens,
    ) = crate::model_budget::from_env(
        engine_config.model_context_tokens,
        engine_config.model_max_output_tokens,
    )?;
    engine_config.tool_parallelism = runtime_config
        .tool_parallelism
        .unwrap_or(engine_config.tool_parallelism);
    engine_config.allowed_tools = allowed_tools;
    Ok(engine_config)
}

#[cfg(test)]
pub(crate) mod queue_tests;

#[cfg(all(test, feature = "native-job-store"))]
mod job_chain_tests;

#[cfg(all(test, feature = "native-job-store"))]
mod creation_tests;

#[cfg(test)]
mod tests {
    use super::*;
    use centaeris_core::session::reliability::{
        CancelRuntimeJobRequest, ScheduleRuntimeJobRequest,
    };

    #[cfg(feature = "native-job-store")]
    #[test]
    fn service_shutdown_cancels_sessionless_provider_poll_job() {
        let _guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|e| e.into_inner());
        let _profile = super::queue_tests::Profile::new();
        let runtime = tokio::runtime::Runtime::new().unwrap();
        runtime.block_on(async {
            assert!(sessions::list(sessions::SessionListRequest {})
                .unwrap()
                .is_empty());
            let raw = agent_runtime::agent_runtime_store_actor().unwrap();
            raw.schedule_runtime_job(ScheduleRuntimeJobRequest {
                job: RuntimeJobRecord {
                    job_id: "global-provider-poll".into(),
                    job_kind:
                        centaeris_core::model::provider_polling::PROVIDER_POLL_RUNTIME_JOB_KIND
                            .into(),
                    status: RuntimeJobStatus::Queued,
                    run_at_ms: 1,
                    lease_owner: None,
                    lease_expires_at_ms: None,
                    heartbeat_at_ms: None,
                    retry_count: 0,
                    max_retries: 1,
                    backoff_policy: Default::default(),
                    idempotency_key: "global-provider-poll".into(),
                    session_id: None,
                    branch_id: None,
                    checkpoint_id: None,
                    payload_ref: None,
                    output_refs: vec![],
                    last_error: None,
                    created_at_ms: 1,
                    updated_at_ms: 1,
                },
            })
            .await
            .unwrap();
            let stopped = stop_pending_jobs(&ShutdownJobs::default()).await;
            let row = raw
                .get_runtime_job("global-provider-poll")
                .await
                .unwrap()
                .unwrap();
            assert_eq!(
                row.status,
                RuntimeJobStatus::Cancelled,
                "stop result: {stopped:?}"
            );
            assert!(stopped.is_ok(), "{stopped:?}");
            assert!(row.session_id.is_none());
            assert_eq!(row.last_error.as_deref(), Some("runtime_server_shutdown"));
            assert!(sessions::list(sessions::SessionListRequest {})
                .unwrap()
                .is_empty());
            let native = agent_runtime::native_job_store_handle().unwrap();
            assert!(!native.was_service_stopped(&row.job_id).await.unwrap());
            assert_eq!(
                native
                    .pending_terminal_deliveries(10, Some(row.job_kind))
                    .await
                    .unwrap()
                    .len(),
                1
            );
            agent_runtime::close_storage_owners().await.unwrap();
        });
    }

    #[test]
    fn subagent_prompt_preparation_uses_process_scoped_prompt_and_budgets() {
        let _guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        let root =
            std::env::temp_dir().join(format!("centaeris-subagent-budget-{}", std::process::id()));
        let previous = [
            (
                "CENTAERIS_DESKTOP_DATA_DIR",
                root.to_string_lossy().to_string(),
            ),
            (
                "CENTAERIS_MODEL_CONTEXT_BUDGET_TOKENS",
                "500000".to_string(),
            ),
            ("CENTAERIS_MODEL_OUTPUT_BUDGET_TOKENS", "64000".to_string()),
            ("CENTAERIS_AGENT_PROMPT", "Use primary sources.".to_string()),
        ]
        .into_iter()
        .map(|(name, value)| {
            let previous = std::env::var_os(name);
            std::env::set_var(name, value);
            (name, previous)
        })
        .collect::<Vec<_>>();
        let result = (|| -> Result<AgentRuntimeConfig, String> {
            let mut config = runtime_config::get(runtime_config::AgentRuntimeConfigGetRequest {})?;
            config.model_context_tokens = Some(1_000_000);
            config.model_max_output_tokens = Some(384_000);
            subagent_engine_config(&config, Some(vec!["process_start".to_string()]))
        })();
        for (name, value) in previous {
            match value {
                Some(value) => std::env::set_var(name, value),
                None => std::env::remove_var(name),
            }
        }
        let _ = std::fs::remove_dir_all(&root);
        let engine = result.unwrap();
        assert_eq!(engine.agent_instructions, "Use primary sources.");
        assert_eq!(engine.model_context_tokens, 500_000);
        assert_eq!(engine.model_max_output_tokens, 64_000);
    }

    #[test]
    fn service_stop_and_restart_reconciliation_do_not_reclaim_stopped_jobs_or_spoof_user_cause() {
        let _guard = message_log::test_env_mutex()
            .lock()
            .unwrap_or_else(|error| error.into_inner());
        let root = std::env::temp_dir().join(format!(
            "centaeris-shutdown-jobs-{}-{}",
            std::process::id(),
            current_timestamp_ms()
        ));
        std::fs::create_dir_all(root.join("workspace")).unwrap();
        let previous = [
            ("CENTAERIS_DESKTOP_DATA_DIR", root.clone()),
            ("CENTAERIS_MESSAGE_LOG_SESSIONS_DIR", root.join("sessions")),
            (
                "CENTAERIS_AGENT_RUNTIME_DB_PATH",
                root.join("runtime-state.sqlite3"),
            ),
        ]
        .into_iter()
        .map(|(name, value)| {
            let previous = std::env::var_os(name);
            std::env::set_var(name, value);
            (name, previous)
        })
        .collect::<Vec<_>>();
        let runtime = tokio::runtime::Builder::new_multi_thread()
            .worker_threads(2)
            .enable_all()
            .build()
            .unwrap();
        let result = runtime.block_on(async {
            let session = sessions::create(sessions::SessionCreateRequest {
                title: Some("shutdown jobs".to_string()),
                cwd: root.join("workspace").to_string_lossy().to_string(),
            })?;
            let store = agent_runtime::agent_runtime_store_actor()?;
            let hub = Arc::new(RuntimeServerClientHub::default());
            let shutdown_jobs = ShutdownJobs::default();
            for (name, status) in [
                ("queued", RuntimeJobStatus::Queued),
                ("leased", RuntimeJobStatus::Leased),
                ("running", RuntimeJobStatus::Running),
                ("user", RuntimeJobStatus::Queued),
                ("service", RuntimeJobStatus::Queued),
                ("service-queued", RuntimeJobStatus::Queued),
            ] {
                let id = format!("job-{name}");
                message_log::append_agent_run_started(&session.id, &id, &id, "test", 1)?;
                let leased = matches!(status, RuntimeJobStatus::Leased | RuntimeJobStatus::Running);
                store
                    .schedule_runtime_job(ScheduleRuntimeJobRequest {
                        job: RuntimeJobRecord {
                            job_id: id.clone(),
                            job_kind: SUBAGENT_RUN_JOB_KIND.to_string(),
                            status,
                            run_at_ms: 1,
                            lease_owner: leased.then(|| "expired-owner".to_string()),
                            lease_expires_at_ms: leased.then_some(2),
                            heartbeat_at_ms: leased.then_some(1),
                            retry_count: 0,
                            max_retries: 1,
                            backoff_policy: Default::default(),
                            idempotency_key: id.clone(),
                            session_id: Some(session.id.clone()),
                            branch_id: Some(id.clone()),
                            checkpoint_id: None,
                            payload_ref: None,
                            output_refs: vec![],
                            last_error: None,
                            created_at_ms: 1,
                            updated_at_ms: 1,
                        },
                    })
                    .await?;
                if matches!(name, "queued" | "leased" | "running") {
                    message_log::append_agent_run_terminal(
                        &session.id,
                        &id,
                        &id,
                        "stopped",
                        Some("runtime_server_recovered_interrupted"),
                        3,
                    )?;
                }
            }
            store
                .cancel_runtime_job(CancelRuntimeJobRequest {
                    job_id: "job-user".to_string(),
                    expected_lease_owner: None,
                    expected_status: None,
                    reason: "runtime_server_shutdown".to_string(),
                    cancelled_at_ms: 3,
                })
                .await?;
            reconcile_stopped_jobs().await?;
            reconcile_stopped_jobs().await?;
            assert_eq!(
                store
                    .reclaim_expired_runtime_job_leases(current_timestamp_ms())
                    .await?,
                0
            );
            for name in ["queued", "leased", "running"] {
                let job = store
                    .get_runtime_job(&format!("job-{name}"))
                    .await?
                    .unwrap();
                assert_eq!(job.status, RuntimeJobStatus::Cancelled);
                assert_eq!(
                    job.last_error.as_deref(),
                    Some("runtime_server_recovered_interrupted")
                );
            }
            let stale = store.get_runtime_job("job-service").await?.unwrap();
            store
                .claim_due_runtime_jobs(
                    centaeris_core::session::reliability::ClaimDueRuntimeJobsRequest {
                        now_ms: current_timestamp_ms(),
                        worker_id: "competing-worker".to_string(),
                        job_id: Some("job-service".to_string()),
                        job_kind: None,
                        session_id: None,
                        limit: 1,
                        lease_ms: 60_000,
                    },
                )
                .await?;
            assert!(
                !stop_job(&store, &stale, "runtime_server_shutdown").await?,
                "stale queued snapshot must not claim cancellation of an active owner"
            );
            assert_eq!(
                store.get_runtime_job("job-service").await?.unwrap().status,
                RuntimeJobStatus::Leased
            );
            assert_eq!(
                message_log::project_agent_run("job-service")?
                    .unwrap()
                    .status,
                "running"
            );
            stop_pending_jobs(&shutdown_jobs).await?;
            for (id, expected) in [
                ("job-user", "cancelled"),
                ("job-service", "shutdown"),
                ("job-service-queued", "shutdown"),
            ] {
                persist_agent_session_terminal_projection(
                    &store,
                    &hub.broadcaster(),
                    id,
                    &session.id,
                    id,
                    &shutdown_jobs,
                )
                .await?;
                let path =
                    crate::user_data_layout::find_session_log_file_path(&session.id)?.unwrap();
                let document = message_log::read_session_document(&path)?;
                let terminal = document
                    .records
                    .iter()
                    .rev()
                    .find(|record| record.agent_run_id.as_deref() == Some(id))
                    .unwrap();
                assert_eq!(terminal.payload["reasonType"], expected);
            }
            assert_eq!(
                store
                    .reclaim_expired_runtime_job_leases(current_timestamp_ms())
                    .await?,
                0
            );
            Ok::<(), String>(())
        });
        for (name, value) in previous {
            match value {
                Some(value) => std::env::set_var(name, value),
                None => std::env::remove_var(name),
            }
        }
        let _ = std::fs::remove_dir_all(root);
        result.expect("job reconciliation and shutdown causes");
    }
}
