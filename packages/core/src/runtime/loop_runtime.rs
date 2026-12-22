use super::driver::TurnControlInput;
use super::*;
use crate::session::reliability::SUBAGENT_CANCEL_REASON;
use std::time::Duration;

const CANCELLATION_POLL_INTERVAL_MS: u64 = 50;

enum GenerateStep<T> {
    Completed(T),
    Cancelled(String),
}

#[derive(serde::Deserialize, serde::Serialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct OutputLimitReceipt {
    message: String,
    usage: Option<Box<ProviderTokenUsageV1>>,
}

pub(super) struct WorkerJobCancellation<'a> {
    job_id: &'a str,
    jobs: &'a dyn crate::session::store::AsyncJobStorePort,
    storage_error: Mutex<Option<crate::session::store::job::JobStoreError>>,
    tool_cancellation: Arc<Mutex<Option<String>>>,
}

impl WorkerJobCancellation<'_> {
    fn signal_tool_cancellation(&self, reason: String) {
        *self
            .tool_cancellation
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner()) = Some(reason);
    }

    fn tool_probe(&self) -> Arc<crate::execution::ExecutionCancellationProbe> {
        let signal = self.tool_cancellation.clone();
        Arc::new(move || {
            Ok(signal
                .lock()
                .unwrap_or_else(|poisoned| poisoned.into_inner())
                .clone())
        })
    }
}

async fn poll_loop_cancellation_async(
    cancellation_probe: Option<&(dyn Fn() -> Result<Option<String>, String> + Sync)>,
    worker: Option<&WorkerJobCancellation<'_>>,
) -> Result<Option<String>, String> {
    let Some(worker) = worker else {
        return poll_loop_cancellation(cancellation_probe);
    };
    let observed: Result<_, crate::session::store::job::JobStoreError> = async {
        let job = worker
            .jobs
            .get_runtime_job(worker.job_id)
            .await?
            .ok_or_else(|| {
                crate::session::store::job::JobStoreError::not_executed(
                    crate::session::store::job::JobStoreOperation::Read,
                    "subagent Job disappeared during cancellation polling".into(),
                )
            })?;
        if let Some(reason) = cancelled_job_reason(&job) {
            return Ok(Some(reason));
        }
        Ok(worker
            .jobs
            .subagent_job_cancellation_requested(worker.job_id)
            .await?
            .then(|| SUBAGENT_CANCEL_REASON.to_owned()))
    }
    .await;
    let reason = observed.map_err(|error| {
        let message = error.diagnostic_message();
        worker
            .storage_error
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .get_or_insert(error);
        message
    })?;
    if reason.is_some() {
        return Ok(reason);
    }
    poll_loop_cancellation(cancellation_probe)
}

async fn wait_for_loop_cancellation(
    cancellation_probe: Option<&(dyn Fn() -> Result<Option<String>, String> + Sync)>,
    worker: Option<&WorkerJobCancellation<'_>>,
) -> Result<String, String> {
    if cancellation_probe.is_none() && worker.is_none() {
        return std::future::pending().await;
    }
    loop {
        tokio::time::sleep(Duration::from_millis(CANCELLATION_POLL_INTERVAL_MS)).await;
        if let Some(reason) = poll_loop_cancellation_async(cancellation_probe, worker).await? {
            return Ok(reason);
        }
    }
}

fn cancelled_job_reason(job: &RuntimeJobRecord) -> Option<String> {
    if job.status != RuntimeJobStatus::Cancelled {
        return None;
    }
    Some(
        job.last_error
            .as_deref()
            .map(str::trim)
            .filter(|value| !value.is_empty())
            .unwrap_or("subagent_cancelled")
            .to_string(),
    )
}

struct TurnControlCloseGuard {
    control: Option<TurnControl>,
}

#[derive(Debug, Clone)]
struct PendingAnswerNow {
    intervention: AgentRunInterventionV1,
    applied: bool,
}

#[derive(Debug, Clone, Deserialize)]
#[serde(rename_all = "camelCase", deny_unknown_fields)]
struct RuntimeWaitToolResultFactV1 {
    schema: String,
    continuation_id: String,
    result: ToolExecutionResult,
}

impl TurnControlCloseGuard {
    fn new(control: Option<&TurnControl>) -> Self {
        Self {
            control: control.cloned(),
        }
    }

    fn keep_open(&mut self) {
        self.control = None;
    }
}

impl Drop for TurnControlCloseGuard {
    fn drop(&mut self) {
        if let Some(control) = self.control.as_ref() {
            let _ = control.close_after_loop();
        }
    }
}

impl<
        S: RuntimeStore
            + ExternalContextStorePort
            + RuntimeJobStorePort
            + RuntimeStoreTransactionPort
            + AgentRuntimeSnapshotStorePort
            + Clone
            + Send
            + Sync
            + 'static,
    > AgentRuntime<S>
{
    pub async fn resume_turn_async(
        &self,
        session_id: &str,
        turn_id: &str,
    ) -> Result<TurnStepResult, String> {
        self.resume_turn_with_agent_run_identity_async(session_id, turn_id, None)
            .await
    }

    pub async fn resume_turn_with_agent_run_identity_async(
        &self,
        session_id: &str,
        turn_id: &str,
        agent_run_identity: Option<&RuntimeAgentRunIdentityV1>,
    ) -> Result<TurnStepResult, String> {
        self.resume_turn_with_agent_run_identity_and_tool_safe_point_async(
            session_id,
            turn_id,
            agent_run_identity,
            None,
        )
        .await
    }

    async fn resume_turn_with_agent_run_identity_and_tool_safe_point_async(
        &self,
        session_id: &str,
        turn_id: &str,
        agent_run_identity: Option<&RuntimeAgentRunIdentityV1>,
        tool_safe_point: Option<&ToolSafePointDispatcher<'_>>,
    ) -> Result<TurnStepResult, String> {
        let session = self.session_manager.load_or_create_session(session_id)?;
        let checkpoint = self
            .checkpoint_store
            .load_checkpoint_by_turn_async(session_id, turn_id)
            .await?;
        if let Some(checkpoint) = checkpoint {
            match checkpoint.done_reason.as_deref() {
                Some("runtime_job") => {
                    return self
                        .resume_runtime_job_wait_async(checkpoint, agent_run_identity)
                        .await;
                }
                Some("question") => {
                    return self.consume_question_wait_checkpoint(
                        checkpoint,
                        agent_run_identity,
                        session,
                        tool_safe_point,
                    );
                }
                Some(other) => return Err(format!("unsupported_runtime_wait_done_reason:{other}")),
                None => return Err("runtime checkpoint missing doneReason".to_string()),
            }
        }

        if let Some(pending) = pending_runtime_tool_batch(&session)? {
            if pending.turn_id == turn_id {
                return self.repair_consumed_runtime_job_wait(session, pending);
            }
        }
        Err("runtime wait checkpoint missing".to_string())
    }

    fn repair_consumed_runtime_job_wait(
        &self,
        mut session: SessionStateSnapshot,
        pending: PendingRuntimeToolBatchV1,
    ) -> Result<TurnStepResult, String> {
        pending.wait_checkpoint.validate()?;
        let turn_id = pending.turn_id.clone();
        let session_id = session.session_id.clone();
        let required_ids = pending
            .wait_checkpoint
            .waits
            .iter()
            .map(|wait| wait.tool_call_id.clone())
            .collect::<Vec<_>>();
        let generate_result =
            generate_result_from_persisted_tool_batch(&session, required_ids.as_slice())?;
        let changed = self.load_resolved_runtime_wait_change(
            session_id.as_str(),
            turn_id.as_str(),
            pending.wait_checkpoint.continuation_id.as_str(),
        )?;
        let mut result_by_id = HashMap::new();
        let mut offset = 0;
        const PAGE_SIZE: usize = 256;
        loop {
            let events = self
                .runtime_store
                .list_events(session_id.as_str(), PAGE_SIZE, offset)
                .map_err(|error| error.to_string())?;
            let count = events.len();
            for event in events.into_iter().filter(|event| {
                event.event_type == "runtime_wait_tool_result.v1"
                    && event.task_id.as_deref() == Some(turn_id.as_str())
            }) {
                let fact = serde_json::from_str::<RuntimeWaitToolResultFactV1>(
                    event.payload_json.as_str(),
                )
                .map_err(|error| format!("decode runtime wait tool result failed: {error}"))?;
                if fact.schema != "runtime_wait_tool_result.v1"
                    || fact.continuation_id != pending.wait_checkpoint.continuation_id
                    || event.event_id
                        != format!(
                            "runtime_wait_result:{}:{}",
                            fact.continuation_id, fact.result.tool_call_id
                        )
                    || result_by_id
                        .insert(fact.result.tool_call_id.clone(), fact.result)
                        .is_some()
                {
                    return Err("runtime wait tool result identity mismatch".to_string());
                }
            }
            if count < PAGE_SIZE {
                break;
            }
            offset += count;
        }
        let tool_results = generate_result
            .tool_calls
            .iter()
            .map(|call| {
                let result = result_by_id.remove(call.id.as_str()).ok_or_else(|| {
                    format!(
                        "runtime wait durable tool result missing: callId={}",
                        call.id
                    )
                })?;
                if result.tool_name != call.name {
                    return Err(format!(
                        "runtime wait durable tool result name mismatch: callId={}",
                        call.id
                    ));
                }
                Ok(result)
            })
            .collect::<Result<Vec<_>, String>>()?;
        if !result_by_id.is_empty() {
            return Err("runtime wait durable tool result contains unknown call".to_string());
        }
        let mut lifecycle_contexts = pending.lifecycle_hook_contexts;
        lifecycle_contexts.extend(self.run_waited_post_tool_use_hooks_exactly_once(
            session_id.as_str(),
            turn_id.as_str(),
            generate_result.tool_calls.as_slice(),
            tool_results.as_slice(),
            pending.wait_checkpoint.waits.as_slice(),
        )?);
        self.repair_tool_batch_transcript(&mut session, &generate_result, tool_results.as_slice())?;
        append_lifecycle_hook_context_messages(
            &self.message_handler,
            &mut session,
            lifecycle_contexts.iter().map(String::as_str),
        );
        let complete_turn =
            self.should_complete_turn_after_tool_success(&generate_result, &tool_results)?;
        if complete_turn {
            mark_terminal_tool_transcript_committed(&mut session, &generate_result)?;
        }
        session.metadata.remove(RUNTIME_PENDING_TOOL_BATCH_META_KEY);
        session = self.session_manager.save_session_owned(session)?;
        let tool_operations_json = project_tool_operations_json(&tool_results);
        Ok(TurnStepResult {
            current_assistant_reply: nonempty_current_assistant_reply(&generate_result.content),
            turn_id: turn_id.clone(),
            continuation: if complete_turn {
                QueryContinuation::CompleteTerminalTool
            } else {
                QueryContinuation::Continue
            },
            checkpoint: None,
            provider_tool_calls: generate_result.tool_calls,
            tool_use_summary: self
                .config
                .enable_tool_use_summary
                .then(|| build_tool_use_summary(&tool_results)),
            tool_operations_json,
            agent_run_resource_usage: pending.agent_run_resource_usage,
            runtime_events: vec![build_runtime_event_runtime_wait_changed(
                session_id.as_str(),
                turn_id.as_str(),
                &changed,
            )?],
            tool_results,
            session_snapshot: session,
        })
    }

    fn consume_question_wait_checkpoint(
        &self,
        checkpoint: CheckpointRecord,
        agent_run_identity: Option<&RuntimeAgentRunIdentityV1>,
        session: SessionStateSnapshot,
        tool_safe_point: Option<&ToolSafePointDispatcher<'_>>,
    ) -> Result<TurnStepResult, String> {
        self.finish_question_wait(
            checkpoint,
            agent_run_identity,
            session,
            None,
            tool_safe_point,
        )
    }

    fn restore_pending_runtime_job_wait_if_needed(
        &self,
        session: &SessionStateSnapshot,
        session_id: &str,
        turn_id: &str,
    ) -> Result<(), String> {
        let Some(pending) = pending_runtime_tool_batch(session)? else {
            return Ok(());
        };
        if pending.turn_id != turn_id {
            return Ok(());
        }
        pending.wait_checkpoint.validate()?;
        let current = self
            .runtime_store
            .load_checkpoint_by_turn(session_id, turn_id)
            .map_err(|error| error.to_string())?;
        let (checkpoint, event, _) = runtime_waiting_transition(
            session_id,
            turn_id,
            &pending.wait_checkpoint,
            pending.waiting_at_ms,
        )?;
        match current {
            Some(current) if current == checkpoint => Ok(()),
            Some(_) => Err("runtime_job_wait_checkpoint_identity_conflict".to_string()),
            None => self.runtime_store.save_wait_checkpoint(
                crate::session::store::SaveWaitCheckpointRequest { checkpoint, event },
            ),
        }
    }

    pub(super) async fn resume_runtime_job_wait_async(
        &self,
        checkpoint: CheckpointRecord,
        agent_run_identity: Option<&RuntimeAgentRunIdentityV1>,
    ) -> Result<TurnStepResult, String> {
        self.resolve_runtime_job_wait_async(checkpoint, agent_run_identity, None)
            .await
    }

    pub fn pending_runtime_job_wait_identity(
        &self,
        session_id: &str,
    ) -> Result<Option<(String, RuntimeAgentRunIdentityV1)>, String> {
        let session = self.session_manager.load_or_create_session(session_id)?;
        let Some(pending) = pending_runtime_tool_batch(&session)? else {
            return Ok(None);
        };
        pending.wait_checkpoint.validate()?;
        Ok(Some((
            pending.turn_id,
            RuntimeAgentRunIdentityV1 {
                agent_run_id: pending.wait_checkpoint.agent_run_id,
                execution_id: pending.wait_checkpoint.execution_id,
                authorization_digest: pending.wait_checkpoint.authorization_digest,
            },
        )))
    }

    pub async fn abandon_pending_runtime_job_wait_async(
        &self,
        session_id: &str,
        turn_id: &str,
        agent_run_identity: &RuntimeAgentRunIdentityV1,
        transition_reason: &str,
    ) -> Result<(), String> {
        self.resume_runtime_job_wait_abandoned_async(
            session_id,
            turn_id,
            Some(agent_run_identity),
            transition_reason,
        )
        .await?;
        Ok(())
    }

    async fn resume_runtime_job_wait_for_answer_now_async(
        &self,
        session_id: &str,
        turn_id: &str,
        agent_run_identity: Option<&RuntimeAgentRunIdentityV1>,
    ) -> Result<TurnStepResult, String> {
        self.resume_runtime_job_wait_abandoned_async(
            session_id,
            turn_id,
            agent_run_identity,
            "cancelled_by_answer_now",
        )
        .await
    }

    async fn resume_runtime_job_wait_abandoned_async(
        &self,
        session_id: &str,
        turn_id: &str,
        agent_run_identity: Option<&RuntimeAgentRunIdentityV1>,
        transition_reason: &str,
    ) -> Result<TurnStepResult, String> {
        let checkpoint = self
            .checkpoint_store
            .load_checkpoint_by_turn_async(session_id, turn_id)
            .await?
            .ok_or_else(|| "runtime wait checkpoint missing".to_string())?;
        if checkpoint.done_reason.as_deref() != Some("runtime_job") {
            return Err("runtime_wait_abandon_checkpoint_required".to_string());
        }
        self.resolve_runtime_job_wait_async(checkpoint, agent_run_identity, Some(transition_reason))
            .await
    }

    async fn resume_question_wait_for_answer_now_async(
        &self,
        session_id: &str,
        turn_id: &str,
        identity: Option<&RuntimeAgentRunIdentityV1>,
        tool_safe_point: Option<&ToolSafePointDispatcher<'_>>,
    ) -> Result<TurnStepResult, String> {
        self.resume_question_wait_abandoned_async(
            session_id,
            turn_id,
            identity,
            "question_cancelled_by_answer_now",
            tool_safe_point,
        )
        .await
    }

    async fn resume_question_wait_abandoned_async(
        &self,
        session_id: &str,
        turn_id: &str,
        identity: Option<&RuntimeAgentRunIdentityV1>,
        transition_reason: &str,
        tool_safe_point: Option<&ToolSafePointDispatcher<'_>>,
    ) -> Result<TurnStepResult, String> {
        let checkpoint = self
            .checkpoint_store
            .load_checkpoint_by_turn_async(session_id, turn_id)
            .await?
            .ok_or_else(|| "question wait checkpoint missing".to_string())?;
        if checkpoint.done_reason.as_deref() != Some("question") {
            return Err("answer_now_question_checkpoint_required".to_string());
        }
        let session = self.session_manager.load_or_create_session(session_id)?;
        self.finish_question_wait(
            checkpoint,
            identity,
            session,
            Some(transition_reason),
            tool_safe_point,
        )
    }

    async fn abandon_wait_for_agent_run_cancellation_async(
        &self,
        continuation: QueryContinuation,
        session_id: &str,
        turn_id: &str,
        agent_run_identity: Option<&RuntimeAgentRunIdentityV1>,
        tool_safe_point: Option<&ToolSafePointDispatcher<'_>>,
    ) -> Result<TurnStepResult, String> {
        match continuation {
            QueryContinuation::AwaitRuntimeJob => {
                self.resume_runtime_job_wait_abandoned_async(
                    session_id,
                    turn_id,
                    agent_run_identity,
                    "agent_run_cancelled",
                )
                .await
            }
            QueryContinuation::AwaitQuestion => {
                self.resume_question_wait_abandoned_async(
                    session_id,
                    turn_id,
                    agent_run_identity,
                    "agent_run_cancelled",
                    tool_safe_point,
                )
                .await
            }
            _ => Err("AgentRun cancellation requires a wait continuation".to_string()),
        }
    }

    async fn resolve_runtime_job_wait_async(
        &self,
        checkpoint: CheckpointRecord,
        agent_run_identity: Option<&RuntimeAgentRunIdentityV1>,
        abandon_transition_reason: Option<&str>,
    ) -> Result<TurnStepResult, String> {
        let wait_checkpoint =
            serde_json::from_str::<RuntimeAwaitJobCheckpointV1>(checkpoint.payload_json.as_str())
                .map_err(|error| format!("decode runtime wait checkpoint failed: {error}"))?;
        wait_checkpoint.validate()?;
        let agent_run_identity = agent_run_identity
            .ok_or_else(|| "runtime_job_wait_resume_requires_agent_run_identity".to_string())?;
        agent_run_identity.validate()?;
        if wait_checkpoint.agent_run_id != agent_run_identity.agent_run_id
            || wait_checkpoint.authorization_digest != agent_run_identity.authorization_digest
        {
            return Err("runtime_job_wait_resume_identity_mismatch".to_string());
        }

        let mut session = self
            .session_manager
            .load_or_create_session(checkpoint.session_id.as_str())?;
        let pending = pending_runtime_tool_batch(&session)?
            .ok_or_else(|| "runtime_job_wait_pending_tool_batch_missing".to_string())?;
        if pending.turn_id != checkpoint.turn_id || pending.wait_checkpoint != wait_checkpoint {
            return Err("runtime_job_wait_pending_tool_batch_identity_mismatch".to_string());
        }
        let waited_call_ids = wait_checkpoint
            .waits
            .iter()
            .map(|wait| wait.tool_call_id.clone())
            .collect::<Vec<_>>();
        let generate_result =
            generate_result_from_persisted_tool_batch(&session, waited_call_ids.as_slice())?;
        let calls_by_id = generate_result
            .tool_calls
            .iter()
            .map(|call| (call.id.as_str(), call))
            .collect::<HashMap<_, _>>();
        if calls_by_id.len() != generate_result.tool_calls.len() {
            return Err("runtime_job_wait_route_state_has_duplicate_tool_call_id".to_string());
        }

        let waited_call_id_set = waited_call_ids.iter().collect::<HashSet<_>>();
        let mut terminal_by_call_id = HashMap::new();
        for call in generate_result
            .tool_calls
            .iter()
            .filter(|call| !waited_call_id_set.contains(&call.id))
        {
            let recovered = self.recover_interrupted_tool_execution_result(
                checkpoint.session_id.as_str(),
                &crate::runtime::contracts::ToolCall {
                    tool_call_id: call.id.clone(),
                    tool_name: call.name.clone(),
                    args_json: call.args_json.clone(),
                },
            )?;
            let (_, _, result) = recovered.ok_or_else(|| {
                format!(
                    "runtime_job_wait_sibling_tool_receipt_missing: callId={}",
                    call.id
                )
            })?;
            terminal_by_call_id.insert(call.id.clone(), result);
        }
        let mut waiting = false;
        let mut abandoned_any = false;
        for wait in &wait_checkpoint.waits {
            let call = calls_by_id.get(wait.tool_call_id.as_str()).ok_or_else(|| {
                format!(
                    "runtime_job_wait_tool_call_missing: callId={}",
                    wait.tool_call_id
                )
            })?;
            if call.name != wait.source_tool_name {
                return Err(format!(
                    "runtime_job_wait_tool_identity_mismatch: callId={} expected={} actual={}",
                    wait.tool_call_id, wait.source_tool_name, call.name
                ));
            }
            let current_definition_digest = if wait.job_kind == SUBAGENT_RUN_JOB_KIND
                && wait.source_tool_name == "task_output"
            {
                let contract = crate::tool::historical_task_output_contract();
                let definition = crate::tool::ModelToolDefinition {
                    name: contract.name,
                    description: contract.summary,
                    input_schema: contract.input_schema,
                };
                let bytes = serde_json::to_vec(&definition).map_err(|error| {
                    format!("serialize historical tool definition failed: {error}")
                })?;
                use sha2::{Digest, Sha256};
                format!("sha256:{:x}", Sha256::digest(bytes))
            } else {
                self.projected_tool_definition_digest(&session, wait.source_tool_name.as_str())?
            };
            if current_definition_digest != wait.tool_definition_digest {
                return Err(format!(
                    "runtime_job_wait_tool_definition_digest_mismatch: callId={}",
                    wait.tool_call_id
                ));
            }
            let job = self
                .job_store
                .get_runtime_job(wait.job_id.as_str())
                .await
                .map_err(|error| error.diagnostic_message())?
                .ok_or_else(|| format!("runtime_job_wait_job_missing: jobId={}", wait.job_id))?;
            if job.job_kind != wait.job_kind
                || !runtime_job_session_scope_matches(
                    job.session_id.as_deref(),
                    checkpoint.session_id.as_str(),
                )
            {
                return Err(format!(
                    "runtime_job_wait_job_identity_mismatch: jobId={}",
                    wait.job_id
                ));
            }
            if !job.status.is_terminal() {
                if let Some(transition_reason) = abandon_transition_reason {
                    abandoned_any = true;
                    if terminal_by_call_id
                        .insert(
                            wait.tool_call_id.clone(),
                            runtime_job_abandoned_tool_result(wait, &job, transition_reason),
                        )
                        .is_some()
                    {
                        return Err(format!(
                            "runtime_job_wait_duplicate_abandoned_tool_result: callId={}",
                            wait.tool_call_id
                        ));
                    }
                } else {
                    waiting = true;
                }
                continue;
            }
            let result = self.runtime_job_terminal_tool_result(
                checkpoint.session_id.as_str(),
                checkpoint.turn_id.as_str(),
                wait,
                &job,
            )?;
            if terminal_by_call_id
                .insert(wait.tool_call_id.clone(), result)
                .is_some()
            {
                return Err(format!(
                    "runtime_job_wait_duplicate_terminal_tool_result: callId={}",
                    wait.tool_call_id
                ));
            }
        }
        if waiting {
            return Ok(TurnStepResult {
                current_assistant_reply: None,
                turn_id: checkpoint.turn_id.clone(),
                continuation: QueryContinuation::AwaitRuntimeJob,
                checkpoint: Some(checkpoint),
                provider_tool_calls: generate_result.tool_calls,
                tool_results: vec![],
                tool_use_summary: None,
                tool_operations_json: None,
                agent_run_resource_usage: pending.agent_run_resource_usage,
                runtime_events: Vec::new(),
                session_snapshot: session,
            });
        }

        if terminal_by_call_id.len() != generate_result.tool_calls.len() {
            return Err(format!(
                "runtime_job_wait_terminal_result_count_mismatch: calls={} results={}",
                generate_result.tool_calls.len(),
                terminal_by_call_id.len()
            ));
        }
        let tool_results = generate_result
            .tool_calls
            .iter()
            .map(|call| {
                terminal_by_call_id.remove(call.id.as_str()).ok_or_else(|| {
                    format!(
                        "runtime_job_wait_terminal_result_missing: callId={}",
                        call.id
                    )
                })
            })
            .collect::<Result<Vec<_>, _>>()?;
        let mut lifecycle_hook_contexts = pending.lifecycle_hook_contexts;
        lifecycle_hook_contexts.extend(self.run_waited_post_tool_use_hooks_exactly_once(
            checkpoint.session_id.as_str(),
            checkpoint.turn_id.as_str(),
            generate_result.tool_calls.as_slice(),
            tool_results.as_slice(),
            wait_checkpoint.waits.as_slice(),
        )?);
        let tool_operations_json = project_tool_operations_json(&tool_results);
        let tool_use_summary = self
            .config
            .enable_tool_use_summary
            .then(|| build_tool_use_summary(&tool_results));
        let complete_turn = self
            .should_complete_turn_after_tool_success(&generate_result, tool_results.as_slice())?;
        let at_ms = now_ms();
        let wait_status = if abandoned_any {
            RuntimeWaitStatusV1::Abandoned
        } else {
            RuntimeWaitStatusV1::Resumed
        };
        let wait_transition_reason = abandon_transition_reason
            .filter(|_| abandoned_any)
            .unwrap_or("runtime_jobs_terminal");
        let changed = RuntimeWaitChangedV1 {
            schema: crate::runtime::contracts::RUNTIME_WAIT_CHANGED_SCHEMA_V1.to_string(),
            continuation_id: wait_checkpoint.continuation_id.clone(),
            agent_run_id: wait_checkpoint.agent_run_id.clone(),
            status: wait_status,
            transition_reason: wait_transition_reason.to_string(),
            at_ms,
        };
        changed.validate()?;
        let resumed_event = RuntimeEvent {
            event_id: format!(
                "runtime_wait:{}:{}",
                wait_checkpoint.continuation_id,
                runtime_wait_status_name(wait_status)
            ),
            session_id: checkpoint.session_id.clone(),
            task_id: Some(checkpoint.turn_id.clone()),
            event_type: crate::runtime::contracts::RUNTIME_WAIT_CHANGED_SCHEMA_V1.to_string(),
            at_ms,
            visibility: EventVisibility::User,
            payload_json: serde_json::to_string(&changed)
                .map_err(|error| format!("serialize runtime wait resumed event failed: {error}"))?,
        };
        let mut durable_events = tool_results
            .iter()
            .map(|result| {
                Ok(RuntimeEvent {
                    event_id: format!(
                        "runtime_wait_result:{}:{}",
                        wait_checkpoint.continuation_id, result.tool_call_id
                    ),
                    session_id: checkpoint.session_id.clone(),
                    task_id: Some(checkpoint.turn_id.clone()),
                    event_type: "runtime_wait_tool_result.v1".to_string(),
                    at_ms,
                    visibility: EventVisibility::Internal,
                    payload_json: json!({
                        "schema": "runtime_wait_tool_result.v1",
                        "continuationId": wait_checkpoint.continuation_id,
                        "result": result,
                    })
                    .to_string(),
                })
            })
            .collect::<Result<Vec<_>, String>>()?;
        durable_events.push(resumed_event.clone());
        self.runtime_store.consume_wait_checkpoint(
            crate::session::store::ConsumeWaitCheckpointRequest {
                checkpoint: checkpoint.clone(),
                events: durable_events,
            },
        )?;

        self.repair_tool_batch_transcript(&mut session, &generate_result, tool_results.as_slice())?;
        append_lifecycle_hook_context_messages(
            &self.message_handler,
            &mut session,
            lifecycle_hook_contexts.iter().map(String::as_str),
        );
        if complete_turn {
            mark_terminal_tool_transcript_committed(&mut session, &generate_result)?;
        }
        session.metadata.remove(RUNTIME_PENDING_TOOL_BATCH_META_KEY);
        session = self.session_manager.save_session_owned(session)?;

        let mut runtime_events = Vec::new();
        runtime_events.push(build_runtime_event_runtime_wait_changed(
            checkpoint.session_id.as_str(),
            checkpoint.turn_id.as_str(),
            &changed,
        )?);
        let tool_result_events = build_runtime_event_tool_result_events(
            checkpoint.session_id.as_str(),
            checkpoint.turn_id.as_str(),
            tool_results.as_slice(),
            tool_operations_json.as_deref(),
        )?;
        runtime_events.extend(tool_result_events.clone());
        runtime_events.extend(
            build_runtime_event_subagent_tool_group_events_from_tool_results(
                checkpoint.session_id.as_str(),
                checkpoint.turn_id.as_str(),
                tool_results.as_slice(),
                tool_result_events.as_slice(),
            ),
        );
        Ok(TurnStepResult {
            current_assistant_reply: nonempty_current_assistant_reply(&generate_result.content),
            turn_id: checkpoint.turn_id.clone(),
            continuation: if complete_turn {
                QueryContinuation::CompleteTerminalTool
            } else {
                QueryContinuation::Continue
            },
            checkpoint: None,
            provider_tool_calls: generate_result.tool_calls,
            tool_results,
            tool_use_summary,
            tool_operations_json,
            agent_run_resource_usage: pending.agent_run_resource_usage,
            runtime_events,
            session_snapshot: session,
        })
    }

    fn load_resolved_runtime_wait_change(
        &self,
        session_id: &str,
        turn_id: &str,
        continuation_id: &str,
    ) -> Result<RuntimeWaitChangedV1, String> {
        const PAGE_SIZE: usize = 256;
        let mut offset = 0usize;
        let mut resolved = None;
        loop {
            let events = self
                .runtime_store
                .list_events(session_id, PAGE_SIZE, offset)
                .map_err(|error| error.to_string())?;
            let event_count = events.len();
            for event in events.into_iter().filter(|event| {
                event.event_type == crate::runtime::contracts::RUNTIME_WAIT_CHANGED_SCHEMA_V1
            }) {
                let change =
                    serde_json::from_str::<RuntimeWaitChangedV1>(event.payload_json.as_str())
                        .map_err(|error| format!("decode runtime wait event failed: {error}"))?;
                change.validate()?;
                let expected_event_id = format!(
                    "runtime_wait:{}:{}",
                    change.continuation_id,
                    runtime_wait_status_name(change.status)
                );
                if event.event_id != expected_event_id || event.session_id != session_id {
                    return Err("runtime wait event identity mismatch".to_string());
                }
                if change.continuation_id != continuation_id
                    || change.status == RuntimeWaitStatusV1::Waiting
                {
                    continue;
                }
                if event.task_id.as_deref() != Some(turn_id) || resolved.replace(change).is_some() {
                    return Err("resolved runtime wait event identity mismatch".to_string());
                }
            }
            if event_count < PAGE_SIZE {
                break;
            }
            offset = offset.saturating_add(PAGE_SIZE);
        }
        resolved.ok_or_else(|| "resolved runtime wait event is missing".to_string())
    }

    pub(super) fn runtime_job_terminal_tool_result(
        &self,
        session_id: &str,
        turn_id: &str,
        wait: &RuntimeJobWaitV1,
        job: &RuntimeJobRecord,
    ) -> Result<ToolExecutionResult, String> {
        let (status, content, details, facts, error, transition_reason) = match job.status {
            RuntimeJobStatus::Succeeded => {
                let objects = if job.job_kind == SUBAGENT_RUN_JOB_KIND {
                    self.load_subagent_runtime_job_result_objects(session_id, wait, job)?
                } else {
                    job.output_refs
                        .iter()
                        .map(|object_id| {
                        let link = self
                            .runtime_store
                            .load_external_context_object_link(
                                session_id,
                                object_id.as_str(),
                                turn_id,
                                wait.tool_call_id.as_str(),
                            )?
                            .ok_or_else(|| {
                                format!(
                                    "runtime_job_wait_output_ref_scope_mismatch: jobId={} objectId={object_id}",
                                    job.job_id
                                )
                            })?;
                        if link.source_tool_name != wait.source_tool_name {
                            return Err(format!(
                                "runtime_job_wait_output_ref_tool_mismatch: jobId={} objectId={object_id}",
                                job.job_id
                            ));
                        }
                        let object = self.runtime_store
                            .load_external_context_object(object_id.as_str())?
                            .ok_or_else(|| {
                                format!(
                                    "runtime_job_wait_output_ref_missing: jobId={} objectId={object_id}",
                                    job.job_id
                                )
                            })?;
                        if object.source_provider_id != link.source_provider_id
                            || object.source_tool_name != link.source_tool_name
                        {
                            return Err(format!(
                                "runtime_job_wait_output_ref_source_mismatch: jobId={} objectId={object_id}",
                                job.job_id
                            ));
                        }
                            Ok(object)
                        })
                        .collect::<Result<Vec<_>, String>>()?
                };
                let content = if objects.is_empty() {
                    "Background tool completed without model-visible output.".to_string()
                } else {
                    objects
                        .iter()
                        .map(|object| object.content.as_str())
                        .collect::<Vec<_>>()
                        .join("\n\n")
                };
                let facts = tool_execution_facts_from_external_objects(objects.as_slice())?;
                (
                    "ok",
                    content,
                    json!({
                        "schema": "runtime_job_tool_result.v1",
                        "jobId": job.job_id,
                        "jobKind": job.job_kind,
                        "outputRefs": job.output_refs,
                        "objectId": job.output_refs.first(),
                        "externalObjects": objects,
                    }),
                    facts,
                    None,
                    "runtime_job_succeeded",
                )
            }
            RuntimeJobStatus::Cancelled => (
                "cancelled",
                "The background tool operation was cancelled before completion.".to_string(),
                json!({
                    "schema": "runtime_job_tool_result.v1",
                    "jobId": job.job_id,
                    "jobKind": job.job_kind,
                    "status": "cancelled",
                }),
                Vec::new(),
                Some(
                    ToolErrorInfo::new(
                        ToolFailureKind::Cancelled,
                        "background tool operation was cancelled",
                        "Background tool operation cancelled",
                    )
                    .with_diagnostic(format!("runtime_job:{}", job.job_id)),
                ),
                "runtime_job_cancelled",
            ),
            RuntimeJobStatus::Failed | RuntimeJobStatus::DeadLettered => (
                "error",
                "The background tool operation failed and produced no result.".to_string(),
                json!({
                    "schema": "runtime_job_tool_result.v1",
                    "jobId": job.job_id,
                    "jobKind": job.job_kind,
                    "status": if job.status == RuntimeJobStatus::DeadLettered {
                        "dead_lettered"
                    } else {
                        "failed"
                    },
                }),
                Vec::new(),
                Some(
                    ToolErrorInfo::new(
                        ToolFailureKind::ProviderError,
                        "background tool operation failed",
                        "Background tool operation failed",
                    )
                    .with_diagnostic(format!("runtime_job:{}", job.job_id)),
                ),
                if job.status == RuntimeJobStatus::DeadLettered {
                    "runtime_job_dead_lettered"
                } else {
                    "runtime_job_failed"
                },
            ),
            RuntimeJobStatus::Queued | RuntimeJobStatus::Leased | RuntimeJobStatus::Running => {
                return Err(format!(
                    "runtime_job_wait_non_terminal_result_requested: jobId={}",
                    job.job_id
                ));
            }
        };
        Ok(ToolExecutionResult {
            tool_call_id: wait.tool_call_id.clone(),
            tool_name: wait.source_tool_name.clone(),
            status: status.to_string(),
            content,
            details,
            facts,
            error,
            started_at_ms: job.created_at_ms,
            completed_at_ms: job.updated_at_ms,
            latency_ms: job.updated_at_ms.saturating_sub(job.created_at_ms),
            parallel_group: None,
            transition_reason: Some(transition_reason.to_string()),
        })
    }

    fn load_subagent_runtime_job_result_objects(
        &self,
        session_id: &str,
        wait: &RuntimeJobWaitV1,
        job: &RuntimeJobRecord,
    ) -> Result<Vec<ExternalContextObject>, String> {
        if !matches!(wait.source_tool_name.as_str(), "wait_agent" | "task_output") {
            return Err(format!(
                "subagent_runtime_job_wait_tool_mismatch: jobId={} expected=task_output actual={}",
                job.job_id, wait.source_tool_name
            ));
        }
        let expected_result_ref =
            runtime_external_context_keys::subagent_result_ref(job.job_id.as_str());
        if job.output_refs.len() != 1 || job.output_refs[0] != expected_result_ref {
            return Err(format!(
                "subagent_runtime_job_output_ref_mismatch: jobId={} expected={} actual={:?}",
                job.job_id, expected_result_ref, job.output_refs
            ));
        }
        let object = self
            .runtime_store
            .load_external_context_object(expected_result_ref.as_str())?
            .ok_or_else(|| {
                format!(
                    "subagent_runtime_job_result_missing: jobId={} objectId={expected_result_ref}",
                    job.job_id
                )
            })?;
        if object.object_kind != "subagent_result"
            || object.source_provider_id != "centaeris.core"
            || object.source_tool_name != "agent"
        {
            return Err(format!(
                "subagent_runtime_job_result_source_mismatch: jobId={} objectId={expected_result_ref}",
                job.job_id
            ));
        }
        let work_packet = load_subagent_work_packet(&self.runtime_store, job)?;
        let binding = subagent_work_packet_runtime_binding(&work_packet, job)?;
        for (field, expected) in [
            ("schema", "subagent_result_v1"),
            ("runtimeJobId", job.job_id.as_str()),
            ("parentSessionId", session_id),
            ("parentTurnId", binding.parent_turn_id.as_str()),
            ("subagentId", binding.subagent_id.as_str()),
            ("childSessionId", binding.child_session_id.as_str()),
        ] {
            if object.metadata.get(field).and_then(Value::as_str) != Some(expected) {
                return Err(format!(
                    "subagent_runtime_job_result_{field}_mismatch: jobId={} objectId={expected_result_ref}",
                    job.job_id
                ));
            }
        }
        Ok(vec![object])
    }

    pub(super) fn repair_tool_batch_transcript(
        &self,
        session: &mut SessionStateSnapshot,
        generate_result: &GenerateResult,
        tool_results: &[ToolExecutionResult],
    ) -> Result<bool, String> {
        if generate_result.tool_calls.len() != tool_results.len() {
            return Err(format!(
                "tool batch transcript repair count mismatch: calls={} results={}",
                generate_result.tool_calls.len(),
                tool_results.len()
            ));
        }
        for (call, result) in generate_result.tool_calls.iter().zip(tool_results) {
            if call.id != result.tool_call_id || call.name != result.tool_name {
                return Err(format!(
                    "tool batch transcript repair identity mismatch: expectedCallId={} actualCallId={} expectedTool={} actualTool={}",
                    call.id, result.tool_call_id, call.name, result.tool_name
                ));
            }
        }
        let mut changed = ensure_model_assistant_semantics_message(
            &self.message_handler,
            session,
            generate_result,
        )?
        .is_some_and(|change| change.inserted);
        let assistant_index = session
            .messages
            .iter()
            .position(|message| {
                matches!(
                    session.model_semantics.get(message.message_id.as_str()),
                    Some(ModelMessageSemanticsV1::Assistant { tool_calls, .. })
                        if tool_calls.len() == generate_result.tool_calls.len()
                            && tool_calls.iter().zip(&generate_result.tool_calls).all(|(actual, expected)| actual.id == expected.id)
                )
            })
            .ok_or_else(|| "tool batch transcript assistant message missing".to_string())?;

        let mut first_missing = None;
        for (offset, result) in tool_results.iter().enumerate() {
            let indices = session
                .messages
                .iter()
                .enumerate()
                .filter_map(|(index, message)| {
                    matches!(
                        session.model_semantics.get(message.message_id.as_str()),
                        Some(ModelMessageSemanticsV1::ToolResult { tool_call_id, .. })
                            if tool_call_id == &result.tool_call_id
                    )
                    .then_some(index)
                })
                .collect::<Vec<_>>();
            match indices.as_slice() {
                [] => {
                    first_missing = Some(offset);
                    break;
                }
                [index] if *index == assistant_index + offset + 1 => {
                    let mut expected = SessionStateSnapshot::new(session.session_id.clone(), 0);
                    tool_context_writer::write_tool_results_to_context(
                        &self.message_handler,
                        &mut expected,
                        std::slice::from_ref(result),
                    )?;
                    let expected_message = &expected.messages[0];
                    let actual_message = &session.messages[*index];
                    if actual_message.role != expected_message.role
                        || actual_message.content != expected_message.content
                        || session.model_semantics_for(actual_message.message_id.as_str())?
                            != expected.model_semantics_for(expected_message.message_id.as_str())?
                    {
                        return Err(format!(
                            "tool batch transcript result conflict: callId={}",
                            result.tool_call_id
                        ));
                    }
                }
                [index] => {
                    return Err(format!(
                        "tool batch transcript result order mismatch: callId={} expectedIndex={} actualIndex={index}",
                        result.tool_call_id,
                        assistant_index + offset + 1
                    ));
                }
                _ => {
                    return Err(format!(
                        "tool batch transcript duplicate result: callId={} count={}",
                        result.tool_call_id,
                        indices.len()
                    ));
                }
            }
        }
        if let Some(first_missing) = first_missing {
            for later in &tool_results[first_missing + 1..] {
                if session.messages.iter().any(|message| {
                    matches!(
                        session.model_semantics.get(message.message_id.as_str()),
                        Some(ModelMessageSemanticsV1::ToolResult { tool_call_id, .. })
                            if tool_call_id == &later.tool_call_id
                    )
                }) {
                    return Err(format!(
                        "tool batch transcript has a result after a missing predecessor: callId={}",
                        later.tool_call_id
                    ));
                }
            }
            tool_context_writer::write_tool_results_to_context(
                &self.message_handler,
                session,
                &tool_results[first_missing..],
            )?;
            changed = true;
        }
        Ok(changed)
    }

    #[cfg(test)]
    pub(crate) async fn process_turn_loop_online_with_model_client_async<
        M: ModelClient,
        CfgStore: ModelSessionConfigStore,
    >(
        &self,
        req: AgentRunRequest,
        model_client: &M,
        session_config_store: &CfgStore,
    ) -> Result<AgentRunResult, String> {
        let driver = ModelClientGenerateDriver::new(model_client, session_config_store);
        self.process_turn_loop_with_async_driver_and_sink_cancellable(
            req, &driver, None, None, None, None, None,
        )
        .await
    }

    #[cfg(test)]
    pub(crate) async fn process_turn_loop_online_with_model_client_stream_cancellable_async<
        M: ModelClient,
        CfgStore: ModelSessionConfigStore,
    >(
        &self,
        req: AgentRunRequest,
        model_client: &M,
        session_config_store: &CfgStore,
        stream_sink: &mut (dyn FnMut(TurnUpdate) + Send),
        cancellation_probe: &(dyn Fn() -> Result<Option<String>, String> + Sync),
    ) -> Result<AgentRunResult, String> {
        let driver = ModelClientGenerateDriver::new(model_client, session_config_store);
        self.process_turn_loop_with_async_driver_and_sink_cancellable(
            req,
            &driver,
            Some(stream_sink),
            Some(cancellation_probe),
            None,
            None,
            None,
        )
        .await
    }

    pub async fn process_turn_loop_online_with_model_client_stream_cancellable_and_tool_safe_point_async<
        M: ModelClient,
        CfgStore: ModelSessionConfigStore,
    >(
        &self,
        req: AgentRunRequest,
        model_client: &M,
        session_config_store: &CfgStore,
        stream_sink: &mut (dyn FnMut(TurnUpdate) + Send),
        cancellation_probe: &(dyn Fn() -> Result<Option<String>, String> + Sync),
        tool_safe_point: &mut (dyn FnMut(ToolSafePoint) -> Result<(), String> + Send),
    ) -> Result<AgentRunResult, String> {
        let mut commit_with_compaction_ack = |point: ToolSafePoint| {
            let receipt = match &point {
                ToolSafePoint::ModelRequestStarted(started) => started.prompt_compaction.clone(),
                _ => None,
            };
            let observed_main_request_id = match &point {
                ToolSafePoint::ModelRequestStarted(started) => started.request_id(),
                _ => "",
            };
            let expected =
                self.compaction_ack_snapshot(receipt.as_deref(), observed_main_request_id)?;
            tool_safe_point(point)?;
            self.acknowledge_compaction_after_safe_point(receipt.as_deref(), expected.as_ref())
        };
        let tool_safe_point = ToolSafePointDispatcher {
            sink: Mutex::new(&mut commit_with_compaction_ack),
        };
        let composition_environment = self.agent_composition_environment()?;
        let source_run_id = req
            .agent_run_identity
            .as_ref()
            .map(|identity| identity.agent_run_id.clone());
        let driver = ModelClientGenerateDriver::new_with_tool_safe_point(
            model_client,
            session_config_store,
            &tool_safe_point,
            &composition_environment,
            source_run_id.as_deref(),
        );
        self.process_turn_loop_with_async_driver_and_sink_cancellable(
            req,
            &driver,
            Some(stream_sink),
            Some(cancellation_probe),
            None,
            Some(&tool_safe_point),
            None,
        )
        .await
    }

    pub async fn compact_session_online_with_model_client_and_tool_safe_point_async<
        M: ModelClient,
        CfgStore: ModelSessionConfigStore,
    >(
        &self,
        session_id: &str,
        turn_id: &str,
        model_client: &M,
        session_config_store: &CfgStore,
        tool_safe_point: &mut (dyn FnMut(ToolSafePoint) -> Result<(), String> + Send),
    ) -> Result<bool, String> {
        self.compact_session_online_with_model_client_and_event_sink_async(
            session_id,
            turn_id,
            model_client,
            session_config_store,
            tool_safe_point,
            &mut |_| Ok(()),
        )
        .await
    }

    /// Commits manual compaction context through the host before acknowledging it.
    pub async fn compact_session_online_with_model_client_and_event_sink_async<
        M: ModelClient,
        CfgStore: ModelSessionConfigStore,
    >(
        &self,
        session_id: &str,
        turn_id: &str,
        model_client: &M,
        session_config_store: &CfgStore,
        tool_safe_point: &mut (dyn FnMut(ToolSafePoint) -> Result<(), String> + Send),
        event_sink: &mut (dyn FnMut(RuntimeEventProjection) -> Result<(), String> + Send),
    ) -> Result<bool, String> {
        let tool_safe_point = ToolSafePointDispatcher {
            sink: Mutex::new(tool_safe_point),
        };
        let composition_environment = self.agent_composition_environment()?;
        let driver = ModelClientGenerateDriver::new_manual_with_tool_safe_point(
            model_client,
            session_config_store,
            &tool_safe_point,
            &composition_environment,
        );
        self.compact_session_with_async_driver(session_id, turn_id, &driver, event_sink)
            .await
    }

    #[cfg(test)]
    pub(crate) async fn process_turn_loop_online_with_model_client_stream_controlled_async<
        M: ModelClient,
        CfgStore: ModelSessionConfigStore,
    >(
        &self,
        req: AgentRunRequest,
        model_client: &M,
        session_config_store: &CfgStore,
        stream_sink: &mut (dyn FnMut(TurnUpdate) + Send),
        cancellation_probe: &(dyn Fn() -> Result<Option<String>, String> + Sync),
        turn_control: &TurnControl,
    ) -> Result<AgentRunResult, String> {
        let driver = ModelClientGenerateDriver::new(model_client, session_config_store);
        self.process_turn_loop_with_async_driver_and_sink_cancellable(
            req,
            &driver,
            Some(stream_sink),
            Some(cancellation_probe),
            Some(turn_control),
            None,
            None,
        )
        .await
    }

    #[expect(
        clippy::too_many_arguments,
        reason = "query loop boundary keeps clients and safe points explicit"
    )]
    pub async fn process_turn_loop_online_with_model_client_stream_controlled_and_tool_safe_point_async<
        M: ModelClient,
        CfgStore: ModelSessionConfigStore,
    >(
        &self,
        req: AgentRunRequest,
        model_client: &M,
        session_config_store: &CfgStore,
        stream_sink: &mut (dyn FnMut(TurnUpdate) + Send),
        cancellation_probe: &(dyn Fn() -> Result<Option<String>, String> + Sync),
        turn_control: &TurnControl,
        tool_safe_point: &mut (dyn FnMut(ToolSafePoint) -> Result<(), String> + Send),
    ) -> Result<AgentRunResult, String> {
        let recovery_run = req
            .agent_run_identity
            .as_ref()
            .map(|identity| identity.agent_run_id.clone());
        let mut commit_with_input_ack = |mut point: ToolSafePoint| {
            if let (Some(run), ToolSafePoint::ModelRequestStarted(started)) =
                (&recovery_run, &mut point)
            {
                if turn_control.uses_durable_inputs() {
                    let session = self
                        .session_manager
                        .load_or_create_session(&started.session_id)?;
                    let committed =
                        crate::session::turn_input::recovery::committed_ids(&session, run)?;
                    for observation in &mut started.observations {
                        if let ModelObservationV1::InputUptake { input_ids } = observation {
                            input_ids.retain(|id| !committed.contains(id));
                        }
                    }
                    started.observations.retain(|observation| !matches!(observation, ModelObservationV1::InputUptake { input_ids } if input_ids.is_empty()));
                }
            }
            let ids = match &point {
                ToolSafePoint::ModelRequestStarted(started) => started.input_ids().to_vec(),
                _ => vec![],
            };
            let committed_session = match &point {
                ToolSafePoint::ModelRequestStarted(started) => Some(started.session_id.clone()),
                _ => None,
            };
            let compaction_receipt = match &point {
                ToolSafePoint::ModelRequestStarted(started) => started.prompt_compaction.clone(),
                _ => None,
            };
            let observed_main_request_id = match &point {
                ToolSafePoint::ModelRequestStarted(started) => started.request_id(),
                _ => "",
            };
            let compaction_snapshot = self
                .compaction_ack_snapshot(compaction_receipt.as_deref(), observed_main_request_id)?;
            tool_safe_point(point)?;
            self.acknowledge_compaction_after_safe_point(
                compaction_receipt.as_deref(),
                compaction_snapshot.as_ref(),
            )?;
            if turn_control.uses_durable_inputs() && !ids.is_empty() {
                if let (Some(run), Some(session_id)) = (&recovery_run, committed_session) {
                    let mut session = self.session_manager.load_or_create_session(&session_id)?;
                    crate::session::turn_input::recovery::record_committed(
                        &mut session,
                        run,
                        &ids,
                    )?;
                    self.session_manager.save_session_owned(session)?;
                    turn_control.record_committed_input_ids(&ids)?;
                }
            }
            turn_control.acknowledge_inputs(&ids)
        };
        let tool_safe_point = ToolSafePointDispatcher {
            sink: Mutex::new(&mut commit_with_input_ack),
        };
        let composition_environment = self.agent_composition_environment()?;
        let driver = ModelClientGenerateDriver::new_with_tool_safe_point(
            model_client,
            session_config_store,
            &tool_safe_point,
            &composition_environment,
            recovery_run.as_deref(),
        );
        self.process_turn_loop_with_async_driver_and_sink_cancellable(
            req,
            &driver,
            Some(stream_sink),
            Some(cancellation_probe),
            Some(turn_control),
            Some(&tool_safe_point),
            None,
        )
        .await
    }

    pub async fn run_subagent_worker_with_model_client_async<
        M: ModelClient,
        CfgStore: ModelSessionConfigStore,
    >(
        &self,
        req: SubagentWorkerRunRequest,
        model_client: &M,
        session_config_store: &CfgStore,
        config: &AgentRuntimeSubagentRunnerConfig,
        stream_sink: Option<&mut (dyn FnMut(TurnUpdate) + Send)>,
        tool_safe_point: Option<&mut (dyn FnMut(ToolSafePoint) -> Result<(), String> + Send)>,
    ) -> SubagentWorkerRunOutcome {
        let request = match build_subagent_query_loop_request(&req, config) {
            Ok(request) => request,
            Err(error) => return SubagentWorkerRunOutcome::Failed { error, retry: None },
        };
        let worker_cancellation = WorkerJobCancellation {
            job_id: req.job.job_id.as_str(),
            jobs: self.job_store.as_ref(),
            storage_error: Mutex::new(None),
            tool_cancellation: Arc::new(Mutex::new(None)),
        };
        let cancellation_probe: Option<&(dyn Fn() -> Result<Option<String>, String> + Sync)> = self
            .tools_port
            .execution_cancellation_probe()
            .map(|probe| probe as _);
        let result = if let Some(tool_safe_point) = tool_safe_point {
            let mut commit_with_compaction_ack = |point: ToolSafePoint| {
                let receipt = match &point {
                    ToolSafePoint::ModelRequestStarted(started) => {
                        started.prompt_compaction.clone()
                    }
                    _ => None,
                };
                let observed_main_request_id = match &point {
                    ToolSafePoint::ModelRequestStarted(started) => started.request_id(),
                    _ => "",
                };
                let expected =
                    self.compaction_ack_snapshot(receipt.as_deref(), observed_main_request_id)?;
                tool_safe_point(point)?;
                self.acknowledge_compaction_after_safe_point(receipt.as_deref(), expected.as_ref())
            };
            let tool_safe_point = ToolSafePointDispatcher {
                sink: Mutex::new(&mut commit_with_compaction_ack),
            };
            let composition_environment = match self.agent_composition_environment() {
                Ok(environment) => environment,
                Err(error) => return SubagentWorkerRunOutcome::Failed { error, retry: None },
            };
            let source_run_id = request
                .agent_run_identity
                .as_ref()
                .map(|identity| identity.agent_run_id.clone());
            let driver = ModelClientGenerateDriver::new_with_tool_safe_point(
                model_client,
                session_config_store,
                &tool_safe_point,
                &composition_environment,
                source_run_id.as_deref(),
            );
            self.process_turn_loop_with_async_driver_and_sink_cancellable(
                request,
                &driver,
                stream_sink,
                cancellation_probe,
                None,
                Some(&tool_safe_point),
                Some(&worker_cancellation),
            )
            .await
        } else {
            let driver = ModelClientGenerateDriver::new(model_client, session_config_store);
            self.process_turn_loop_with_async_driver_and_sink_cancellable(
                request,
                &driver,
                stream_sink,
                cancellation_probe,
                None,
                None,
                Some(&worker_cancellation),
            )
            .await
        };
        let storage_error = worker_cancellation
            .storage_error
            .lock()
            .unwrap_or_else(|poisoned| poisoned.into_inner())
            .take();
        if let Some(error) = storage_error {
            return SubagentWorkerRunOutcome::StorageError { error };
        }
        match result {
            Ok(response) => subagent_worker_outcome_from_query_loop_response(response),
            Err(error) => SubagentWorkerRunOutcome::Failed { error, retry: None },
        }
    }

    async fn process_turn_request_with_stream_tracking_and_tool_safe_point_async(
        &self,
        turn_req: ProcessTurnRequest,
        stream_sink: &mut (dyn FnMut(TurnUpdate) + Send),
        streamed_session_event_ids: &mut HashSet<String>,
        tool_safe_point: Option<&ToolSafePointDispatcher<'_>>,
        execution_tools: Option<&ToolLayer>,
        pending_usage: Option<&super::prompt_usage::PendingOutputUsage>,
    ) -> Result<TurnStepResult, String> {
        let mut tracked_sink = |event: TurnUpdate| {
            track_streamed_runtime_event_id(&event, streamed_session_event_ids);
            stream_sink(event);
        };
        self.process_turn_with_stream_sink_and_tool_safe_point_async(
            turn_req,
            Some(&mut tracked_sink),
            tool_safe_point,
            execution_tools,
            pending_usage,
        )
        .await
    }

    pub(super) fn build_tool_batch_executor_async(
        &self,
        session_id: &str,
        execution_tools: &ToolLayer,
    ) -> ToolBatchExecutor {
        let scoped_tools = execution_tools.clone().with_session_id(session_id);
        let async_tools_port = scoped_tools.clone();
        let async_execute_tool = Arc::new(move |request: ToolInvocationRequest| {
            let tools_port = async_tools_port.clone();
            Box::pin(async move { tools_port.execute_async(request).await })
                as tool_batch_executor::AsyncToolExecutionFuture
        });

        ToolBatchExecutor::new_with_executors_and_coordinator(
            scoped_tools,
            self.tool_concurrency.clone(),
            async_execute_tool,
        )
    }

    pub fn persist_answer_now_requested(
        &self,
        session_id: &str,
        display_turn_id: &str,
        intervention: &AgentRunInterventionV1,
        actor_id: &str,
    ) -> Result<RuntimeEventProjection, String> {
        persist_answer_now_requested_fact(
            &self.runtime_store,
            session_id,
            display_turn_id,
            intervention,
            actor_id,
        )
    }

    fn list_agent_run_intervention_changes(
        &self,
        session_id: &str,
    ) -> Result<Vec<AgentRunInterventionChangedV1>, String> {
        list_agent_run_intervention_changes(&self.runtime_store, session_id)
    }

    fn pending_answer_now_from_changes(
        &self,
        changes: &[AgentRunInterventionChangedV1],
        agent_run_id: &str,
    ) -> Result<Option<PendingAnswerNow>, String> {
        pending_answer_now_from_changes(changes, agent_run_id)
    }

    fn persist_agent_run_intervention_change(
        &self,
        session_id: &str,
        turn_id: &str,
        change: &AgentRunInterventionChangedV1,
        _display_turn_id: &str,
    ) -> Result<Vec<RuntimeEventProjection>, String> {
        change.validate()?;
        let changes = self.list_agent_run_intervention_changes(session_id)?;
        let matching = changes
            .iter()
            .filter(|existing| existing.intervention_id == change.intervention_id)
            .collect::<Vec<_>>();
        if matching.iter().any(|existing| {
            existing.agent_run_id != change.agent_run_id || existing.kind != change.kind
        }) {
            return Err("agent_run_intervention_idempotency_conflict".to_string());
        }
        let has_requested = matching
            .iter()
            .any(|existing| existing.status == AgentRunInterventionStatusV1::Requested);
        let has_terminal_transition = matching.iter().any(|existing| {
            matches!(
                existing.status,
                AgentRunInterventionStatusV1::Applied
                    | AgentRunInterventionStatusV1::SatisfiedByFinal
            )
        });
        if !has_requested {
            return Err("agent_run_intervention_invalid_state_transition".to_string());
        }
        let requested_event = load_agent_run_intervention_projection(
            &self.runtime_store,
            session_id,
            change.intervention_id.as_str(),
            AgentRunInterventionStatusV1::Requested,
        )?;
        if let Some(existing) = matching
            .iter()
            .find(|existing| existing.status == change.status)
        {
            let current_event = load_agent_run_intervention_projection(
                &self.runtime_store,
                session_id,
                change.intervention_id.as_str(),
                existing.status,
            )?;
            return Ok(vec![requested_event, current_event]);
        }
        if has_terminal_transition {
            return Err("agent_run_intervention_invalid_state_transition".to_string());
        }
        let event = runtime_event_for_agent_run_intervention(session_id, turn_id, change)?;
        self.runtime_store
            .append_event_idempotent(event)
            .map_err(|error| error.to_string())?;
        let current_event =
            build_runtime_event_agent_run_intervention_changed(session_id, turn_id, change)?;
        Ok(vec![requested_event, current_event])
    }

    #[expect(
        clippy::too_many_arguments,
        reason = "query loop keeps optional Worker cancellation capability private and explicit"
    )]
    pub(super) async fn process_turn_loop_with_async_driver_and_sink_cancellable<
        D: AsyncGenerateDriver,
    >(
        &self,
        req: AgentRunRequest,
        driver: &D,
        mut stream_sink: Option<&mut (dyn FnMut(TurnUpdate) + Send)>,
        cancellation_probe: Option<&(dyn Fn() -> Result<Option<String>, String> + Sync)>,
        turn_control: Option<&TurnControl>,
        tool_safe_point: Option<&ToolSafePointDispatcher<'_>>,
        worker_cancellation: Option<&WorkerJobCancellation<'_>>,
    ) -> Result<AgentRunResult, String> {
        let AgentRunRequest {
            session_id,
            initial_turn_id,
            initial_input,
            agent_run_identity,
            runtime_scope,
            resume_from_turn_id,
            auto_continue_after_resume_wait,
        } = req;
        if let Some(control) = turn_control {
            control.validate_runtime_owner(&session_id, agent_run_identity.as_ref())?;
        }
        let _active_agent_run_guard = self.acquire_active_agent_run(session_id.as_str())?;
        let mut turn_control_close_guard = TurnControlCloseGuard::new(turn_control);

        let mut responses = RunResultCollector::default();
        let mut next_turn_id = initial_turn_id.clone();
        let mut next_turn_supplements = Vec::new();
        let mut next_host_events = Vec::new();
        let mut pending_answer_now = agent_run_identity
            .as_ref()
            .map(|identity| {
                self.list_agent_run_intervention_changes(session_id.as_str())
                    .and_then(|changes| {
                        self.pending_answer_now_from_changes(
                            changes.as_slice(),
                            identity.agent_run_id.as_str(),
                        )
                    })
            })
            .transpose()?
            .flatten();
        let root_user_message = match &initial_input {
            AgentRunInitialInput::UserMessage(message) => message.clone(),
            AgentRunInitialInput::UserInput {
                input_id,
                message,
                attachments,
            } => {
                crate::session::supplement::validate_turn_supplement_id(input_id)
                    .map_err(|e| e.to_string())?;
                crate::session::turn_input::attachments::validate_user_input(message, attachments)?;
                message.clone()
            }
            AgentRunInitialInput::HostEvent(input) => {
                input.validate(&session_id)?;
                String::new()
            }
        };
        let mut agent_run_resource_usage = AgentRunResourceUsageV1::default();
        let auto_continue_after_resume_wait =
            auto_continue_after_resume_wait.unwrap_or(self.config.auto_continue_after_resume_wait);

        let initial_cancellation_reason =
            poll_loop_cancellation_async(cancellation_probe, worker_cancellation).await?;

        let mut resume_session = self
            .session_manager
            .load_or_create_session(session_id.as_str())?;
        let output_limit_key = stream_sink.is_none().then(|| {
            let owner = agent_run_identity
                .as_ref()
                .map(|identity| (&identity.agent_run_id, &identity.authorization_digest));
            format!(
                "{}:{}",
                runtime_metadata_keys::OUTPUT_LIMIT_RECEIPT,
                serde_json::json!([initial_turn_id, owner])
            )
        });
        if let Some(receipt) = output_limit_key
            .as_ref()
            .and_then(|key| resume_session.metadata.get(key))
        {
            let receipt: OutputLimitReceipt = serde_json::from_str(receipt)
                .map_err(|error| format!("invalid saved output limit receipt: {error}"))?;
            return Err(receipt.message);
        }
        let mut context_overflow_recovery_used =
            agent_run_identity.as_ref().is_some_and(|identity| {
                resume_session
                    .metadata
                    .get(runtime_metadata_keys::CONTEXT_OVERFLOW_RUN_ID)
                    == Some(&identity.agent_run_id)
            });
        let pending_runtime_wait_turn_id =
            pending_runtime_tool_batch(&resume_session)?.map(|pending| pending.turn_id);

        let pending_question_turn_id = if let Some(identity) =
            agent_run_identity.as_ref().filter(|_| {
                self.config.question_input == question::QuestionInputCapability::PersistentResponses
            }) {
            self.runtime_store
                .load_question_checkpoint(&session_id, &identity.agent_run_id)
                .map_err(|error| error.to_string())?
                .map(|checkpoint| {
                    question::QuestionCheckpoint::for_owner(
                        &checkpoint,
                        &session_id,
                        &identity.agent_run_id,
                        &identity.authorization_digest,
                    )?;
                    Ok::<_, String>(checkpoint.turn_id)
                })
                .transpose()?
        } else {
            None
        };

        let mut recovered_prepared_tools = false;
        if self.config.question_input == question::QuestionInputCapability::PersistentResponses
            && pending_question_turn_id.is_none()
            && pending_runtime_wait_turn_id.is_none()
        {
            if let Some(identity) = agent_run_identity.as_ref() {
                if let Some(restored) =
                    self.repair_closed_question_wait(identity, resume_session.clone())?
                {
                    resume_session = restored.session_snapshot.clone();
                    responses.push(restored);
                    next_turn_id = new_turn_id();
                    recovered_prepared_tools = true;
                }
            }
        }
        if !recovered_prepared_tools
            && initial_cancellation_reason.is_none()
            && resume_from_turn_id.is_none()
            && pending_runtime_wait_turn_id.is_none()
            && pending_question_turn_id.is_none()
        {
            if let Some(identity) = agent_run_identity.as_ref() {
                if turn_control.is_some_and(TurnControl::uses_durable_inputs) {
                    recovered_prepared_tools = self
                        .recover_prepared_tool_phase(
                            &session_id,
                            identity,
                            &initial_input,
                            tool_safe_point,
                        )
                        .await?;
                } else if let (Some(worker), Some(sink)) = (worker_cancellation, tool_safe_point) {
                    if identity.agent_run_id != worker.job_id {
                        return Err("subagent_tool_recovery_job_mismatch".into());
                    }
                    let tools = self
                        .tools_port
                        .clone()
                        .with_additional_execution_cancellation_probe(worker.tool_probe());
                    let recovery = self.recover_tool_phase(
                        &session_id,
                        identity,
                        &initial_input,
                        Some(sink),
                        Some(&tools),
                    );
                    tokio::pin!(recovery);
                    recovered_prepared_tools = tokio::select! {
                        result = &mut recovery => result?,
                        reason = wait_for_loop_cancellation(cancellation_probe, Some(worker)) => {
                            worker.signal_tool_cancellation(reason.as_ref().cloned()
                                .unwrap_or_else(|_| "subagent_cancellation_observation_failed".into()));
                            // A running command must confirm shutdown. Keep independent
                            // host, storage and receipt failures visible to the worker.
                            if let Err(error) = recovery.await {
                                if reason.as_ref().ok() != Some(&error) {
                                    return Err(error);
                                }
                            }
                            return Ok(AgentRunResult::new(responses, AgentRunStop::Cancelled(reason?)));
                        }
                    };
                    if recovered_prepared_tools {
                        next_turn_id = new_turn_id();
                    }
                }
                if recovered_prepared_tools {
                    resume_session = self.session_manager.load_or_create_session(&session_id)?;
                }
            }
        }

        let host_input_already_accepted =
            if let AgentRunInitialInput::HostEvent(input) = &initial_input {
                let known_input = resume_session
                    .messages
                    .iter()
                    .find(|message| message.message_id == input.message_id)
                    .map(|message| {
                        crate::session::host_event_input::host_event_origin(&session_id, message)
                    })
                    .transpose()?
                    .flatten();
                if let Some(existing) = &known_input {
                    if existing != input {
                        return Err("host_event_input_identity_conflict".to_string());
                    }
                }
                if known_input.is_some() {
                    let message = resume_session
                        .messages
                        .iter()
                        .find(|message| message.message_id == input.message_id)
                        .expect("known HostEvent message was found above");
                    if crate::session::host_event_input::owning_run(message)
                        != agent_run_identity
                            .as_ref()
                            .map(|identity| identity.agent_run_id.as_str())
                    {
                        return Err("host_event_input_cannot_resume_unrelated_wait".to_string());
                    }
                }
                if let Some(pending) = pending_runtime_tool_batch(&resume_session)? {
                    if known_input.is_none()
                        || agent_run_identity.as_ref().is_none_or(|identity| {
                            identity.agent_run_id != pending.wait_checkpoint.agent_run_id
                                || identity.authorization_digest
                                    != pending.wait_checkpoint.authorization_digest
                        })
                    {
                        return Err("host_event_input_cannot_resume_unrelated_wait".to_string());
                    }
                }
                known_input.is_some()
            } else {
                true
            };

        let effective_resume_turn_id = if let Some(resume_turn_id) = resume_from_turn_id {
            Some(resume_turn_id)
        } else if pending_runtime_wait_turn_id.is_some() {
            pending_runtime_wait_turn_id
        } else if pending_question_turn_id.is_some() {
            pending_question_turn_id
        } else {
            self.checkpoint_store
                .load_checkpoint_by_turn_async(session_id.as_str(), initial_turn_id.as_str())
                .await?
                .filter(|checkpoint| checkpoint.done_reason.as_deref() == Some("runtime_job"))
                .map(|checkpoint| checkpoint.turn_id)
        };

        if effective_resume_turn_id.is_some() && !host_input_already_accepted {
            return Err("host_event_input_cannot_resume_unrelated_wait".to_string());
        }

        if let Some(resume_turn_id) = effective_resume_turn_id.as_deref() {
            self.restore_pending_runtime_job_wait_if_needed(
                &resume_session,
                session_id.as_str(),
                resume_turn_id,
            )?;
            let resume_done_reason = self
                .checkpoint_store
                .load_checkpoint_by_turn_async(session_id.as_str(), resume_turn_id)
                .await?
                .and_then(|checkpoint| checkpoint.done_reason);
            if let Some(reason) = initial_cancellation_reason.as_deref() {
                if reason == "agent_run_cancel_requested" {
                    let continuation = match resume_done_reason.as_deref() {
                        Some("runtime_job") => Some(QueryContinuation::AwaitRuntimeJob),
                        Some("question") => Some(QueryContinuation::AwaitQuestion),
                        _ => None,
                    };
                    if let Some(continuation) = continuation {
                        let resumed = self
                            .abandon_wait_for_agent_run_cancellation_async(
                                continuation,
                                session_id.as_str(),
                                resume_turn_id,
                                agent_run_identity.as_ref(),
                                tool_safe_point,
                            )
                            .await?;
                        if !resumed.tool_results.is_empty() {
                            if let Some(sink) = tool_safe_point {
                                sink.commit(ToolSafePoint::CompletedTurn(Box::new(
                                    resumed.clone(),
                                )))?;
                            }
                        }
                        if let Some(sink) = stream_sink.as_deref_mut() {
                            emit_runtime_events_to_stream(resumed.runtime_events.as_slice(), sink);
                        }
                        responses.push(resumed);
                    }
                }
                return Ok(AgentRunResult::new(
                    responses,
                    AgentRunStop::Cancelled(reason.to_string()),
                ));
            }
            let resumed = match (pending_answer_now.is_some(), resume_done_reason.as_deref()) {
                (true, Some("runtime_job")) => {
                    self.resume_runtime_job_wait_for_answer_now_async(
                        session_id.as_str(),
                        resume_turn_id,
                        agent_run_identity.as_ref(),
                    )
                    .await?
                }
                (true, Some("question")) => {
                    self.resume_question_wait_for_answer_now_async(
                        session_id.as_str(),
                        resume_turn_id,
                        agent_run_identity.as_ref(),
                        tool_safe_point,
                    )
                    .await?
                }
                _ => {
                    self.resume_turn_with_agent_run_identity_and_tool_safe_point_async(
                        session_id.as_str(),
                        resume_turn_id,
                        agent_run_identity.as_ref(),
                        tool_safe_point,
                    )
                    .await?
                }
            };
            let resumed_continuation = resumed.continuation;
            let stop = continuation_run_stop(resumed_continuation);
            if !resumed.tool_results.is_empty() {
                if let Some(sink) = tool_safe_point {
                    sink.commit(ToolSafePoint::CompletedTurn(Box::new(resumed.clone())))?;
                }
            }
            if let Some(sink) = stream_sink.as_deref_mut() {
                emit_runtime_events_to_stream(resumed.runtime_events.as_slice(), sink);
            }
            agent_run_resource_usage = resumed.agent_run_resource_usage.clone();
            responses.push(resumed);
            next_turn_id = new_turn_id();
            if let Some(stop) = stop {
                if should_auto_continue_after_resume_wait(
                    auto_continue_after_resume_wait,
                    resumed_continuation,
                ) {
                    // Recovery strategy is explicitly configured to continue after wait states.
                } else if resumed_continuation == QueryContinuation::CompleteTerminalTool {
                    if let Some(control) = turn_control {
                        collect_turn_control_inputs(
                            control.take_pending_or_close(next_turn_id.as_str())?,
                            &mut next_turn_supplements,
                            &mut next_host_events,
                            &mut pending_answer_now,
                        )?;
                    }
                    if next_turn_supplements.is_empty()
                        && next_host_events.is_empty()
                        && pending_answer_now.is_none()
                    {
                        return Ok(AgentRunResult::new(responses, stop));
                    }
                } else {
                    if matches!(
                        resumed_continuation,
                        QueryContinuation::AwaitQuestion | QueryContinuation::AwaitRuntimeJob
                    ) {
                        turn_control_close_guard.keep_open();
                    }
                    return Ok(AgentRunResult::new(responses, stop));
                }
            }
        }

        if let Some(reason) = initial_cancellation_reason {
            return Ok(AgentRunResult::new(
                responses,
                AgentRunStop::Cancelled(reason),
            ));
        }

        let mut pending_internal_events: Vec<RuntimeEventProjection> = vec![];
        let mut streamed_session_event_ids: HashSet<String> = HashSet::new();
        let mut loop_index = responses.len();
        loop {
            if let Some(reason) =
                poll_loop_cancellation_async(cancellation_probe, worker_cancellation).await?
            {
                return Ok(AgentRunResult::new(
                    responses,
                    AgentRunStop::Cancelled(reason),
                ));
            }

            if responses.is_empty() && loop_index == 0 {
                if let (Some(control), Some(identity)) = (turn_control, agent_run_identity.as_ref())
                {
                    if control.uses_durable_inputs() {
                        let session = self.session_manager.load_or_create_session(&session_id)?;
                        if let Some(current) =
                            crate::session::turn_input::recovery::current_prepared_turn(
                                &session,
                                &identity.agent_run_id,
                            )?
                        {
                            next_turn_id = current;
                        }
                    }
                }
            }
            let turn_id = next_turn_id.clone();
            let mut prepared_batch = None;
            let mut recovery_session = None;
            if let (Some(control), Some(identity)) = (turn_control, agent_run_identity.as_ref()) {
                if control.uses_durable_inputs() {
                    let session = self.session_manager.load_or_create_session(&session_id)?;
                    prepared_batch = crate::session::turn_input::recovery::prepared_batch(
                        &session,
                        &identity.agent_run_id,
                        &turn_id,
                    )?;
                    control.configure_input_recovery(
                        crate::session::turn_input::recovery::committed_ids(
                            &session,
                            &identity.agent_run_id,
                        )?,
                        prepared_batch
                            .as_ref()
                            .map(|batch| (turn_id.clone(), batch.input_ids.clone())),
                    )?;
                    recovery_session = Some(session);
                }
            }
            if let Some(control) = turn_control {
                collect_turn_control_inputs(
                    control.take_pending(turn_id.as_str())?,
                    &mut next_turn_supplements,
                    &mut next_host_events,
                    &mut pending_answer_now,
                )?;
            }
            let mut applied_intervention_events = None;
            let mut input_ids = Vec::new();
            let mut input = if recovered_prepared_tools {
                recovered_prepared_tools = false;
                TurnInput::ToolContinuation {
                    objective: root_user_message.clone(),
                }
            } else if responses.is_empty() && loop_index == 0 {
                if let Some(id) = initial_input.input_id() {
                    input_ids.push(id.to_owned());
                    exclude_initial_queue_input(
                        &initial_input,
                        &mut next_turn_supplements,
                        &mut next_host_events,
                    )?;
                }
                if let (Some(session), Some(batch), Some(identity)) = (
                    &recovery_session,
                    &prepared_batch,
                    agent_run_identity.as_ref(),
                ) {
                    if let Some(context) = &batch.restored_user_context {
                        if !batch.input_ids.is_empty()
                            || context.authorization_digest != identity.authorization_digest
                        {
                            return Err("prepared_user_context_authorization_mismatch".into());
                        }
                        TurnInput::RestoredUserContext {
                            objective: root_user_message.clone(),
                            message_id: context.message_id.clone(),
                        }
                    } else {
                        restore_prepared_input(
                            session,
                            &turn_id,
                            &initial_input,
                            &batch.input_ids,
                            &mut next_turn_supplements,
                        )?
                    }
                } else {
                    let mut input = initial_input.turn_input();
                    merge_user_input_batch(&mut input, &mut next_turn_supplements, &mut input_ids);
                    input
                }
            } else if let Some(pending) = pending_answer_now.take() {
                let boundary_response = responses
                    .last()
                    .ok_or_else(|| "answer_now_safe_boundary_response_missing".to_string())?;
                if !pending.applied {
                    let change = agent_run_intervention_change(
                        &pending.intervention,
                        AgentRunInterventionStatusV1::Applied,
                        answer_now_safe_boundary(responses.last().ok_or_else(|| {
                            "answer_now_safe_boundary_response_missing".to_string()
                        })?),
                    );
                    let events = self.persist_agent_run_intervention_change(
                        session_id.as_str(),
                        boundary_response.turn_id.as_str(),
                        &change,
                        turn_id.as_str(),
                    )?;
                    if let Some(sink) = stream_sink.as_deref_mut() {
                        emit_runtime_events_to_stream(events.as_slice(), sink);
                        for event in &events {
                            track_streamed_runtime_event_id(
                                &TurnUpdate::RuntimeEvent {
                                    event: event.clone(),
                                },
                                &mut streamed_session_event_ids,
                            );
                        }
                    }
                    applied_intervention_events = Some(events);
                }
                TurnInput::answer_now(
                    pending.intervention,
                    std::mem::take(&mut next_turn_supplements),
                )
            } else if !next_turn_supplements.is_empty() {
                TurnInput::turn_supplement(std::mem::take(&mut next_turn_supplements))
            } else if let Some(input) = next_host_events.first() {
                TurnInput::HostEvent(input.clone())
            } else {
                TurnInput::ToolContinuation {
                    objective: root_user_message.clone(),
                }
            };
            if input_ids.is_empty() {
                input_ids.extend_from_slice(input.supplement_ids());
            }
            let mut intake = |input: &mut TurnInput| {
                if let Some(control) = turn_control {
                    collect_turn_control_inputs(
                        control.take_pending(turn_id.as_str())?,
                        &mut next_turn_supplements,
                        &mut next_host_events,
                        &mut pending_answer_now,
                    )?;
                    if responses.is_empty() && loop_index == 0 {
                        exclude_initial_queue_input(
                            &initial_input,
                            &mut next_turn_supplements,
                            &mut next_host_events,
                        )?;
                    }
                    if let TurnInput::HostEvent(initial_host) = input {
                        if !next_turn_supplements.is_empty() {
                            self.materialize_active_host_inputs(
                                &session_id,
                                agent_run_identity.as_ref(),
                                &mut vec![initial_host.clone()],
                                &mut Vec::new(),
                            )?;
                            *input = TurnInput::ToolContinuation {
                                objective: root_user_message.clone(),
                            };
                        }
                    }
                    merge_user_input_batch(input, &mut next_turn_supplements, &mut input_ids);
                    self.materialize_active_host_inputs(
                        &session_id,
                        agent_run_identity.as_ref(),
                        &mut next_host_events,
                        &mut input_ids,
                    )?;
                }
                if let (Some(control), Some(identity)) = (turn_control, agent_run_identity.as_ref())
                {
                    if control.uses_durable_inputs() {
                        if let Some(prepared) = &prepared_batch {
                            input_ids = prepared.input_ids.clone();
                        }
                        return Ok(Some(super::generate_request::PreparedRequestInputs {
                            agent_run_id: identity.agent_run_id.clone(),
                            input_ids: input_ids.clone(),
                        }));
                    }
                }
                Ok(None)
            };
            let mut generate_req = self
                .build_generate_driver_request_with_async_driver_and_runtime_scope(
                    session_id.as_str(),
                    turn_id.as_str(),
                    &mut input,
                    loop_index as u32,
                    runtime_scope.clone(),
                    Some(&mut agent_run_resource_usage),
                    tool_safe_point,
                    driver,
                    if turn_control.is_some() {
                        Some(&mut intake)
                    } else {
                        None
                    },
                )
                .await?;
            if !input_ids.is_empty() {
                generate_req
                    .observations
                    .push(ModelObservationV1::InputUptake { input_ids });
            }
            if let (TurnInput::HostEvent(input), Some(identity)) = (&input, &agent_run_identity) {
                let mut session = self.session_manager.load_or_create_session(&session_id)?;
                let message = session
                    .messages
                    .iter_mut()
                    .find(|message| message.message_id == input.message_id)
                    .ok_or("host_event_input_message_missing")?;
                crate::session::host_event_input::bind_owning_run(message, &identity.agent_run_id);
                refresh_session_context_window(&mut session);
                self.session_manager.save_session_owned(session)?;
            }
            let (
                turn_req_result,
                context_token_estimate,
                execution_tools,
                request_tool_names,
                prompt_usage_basis,
            ) = loop {
                let context_token_estimate = generate_req.context_token_estimate;
                let execution_tools = generate_req.execution_tools.clone();
                let request_tool_names = generate_req
                    .prepared_prompt
                    .tool_definitions
                    .iter()
                    .map(|definition| definition.name.clone())
                    .collect::<HashSet<_>>();
                let prompt_usage_basis = generate_req.prompt_usage_basis.clone();
                let prepared_turn = PreparedTurnGeneration::new(
                    session_id.clone(),
                    turn_id.clone(),
                    input.clone(),
                    agent_run_identity.clone(),
                    generate_req,
                );
                let generate_step = if let Some(sink) = stream_sink.as_deref_mut() {
                    tokio::select! {
                        result = drive_prepared_turn_with_sink_async(driver, prepared_turn, sink) => {
                            GenerateStep::Completed(result)
                        }
                        reason = wait_for_loop_cancellation(cancellation_probe, worker_cancellation) => {
                            GenerateStep::Cancelled(reason?)
                        }
                    }
                } else {
                    tokio::select! {
                        result = drive_prepared_turn_async(driver, prepared_turn) => {
                            GenerateStep::Completed(result)
                        }
                        reason = wait_for_loop_cancellation(cancellation_probe, worker_cancellation) => {
                            GenerateStep::Cancelled(reason?)
                        }
                    }
                };
                let turn_req_result = match generate_step {
                    GenerateStep::Completed(result) => result,
                    GenerateStep::Cancelled(reason) => {
                        if let Some(sink) = stream_sink.as_deref_mut() {
                            sink(TurnUpdate::ModelDone {
                                session_id: session_id.clone(),
                                turn_id: turn_id.clone(),
                                finish_reason: Some("user_cancelled".to_string()),
                                process_state: RuntimeProcessState::Waiting,
                            });
                        }
                        return Ok(AgentRunResult::new(
                            responses,
                            AgentRunStop::Cancelled(reason),
                        ));
                    }
                };
                if let Err(error) = &turn_req_result {
                    agent_run_resource_usage
                        .record_provider_attempts(context_token_estimate, error.provider_attempts);
                    if let Some(usage) = error.usage.as_deref() {
                        agent_run_resource_usage.record_failed_provider_usage(usage);
                    }
                    if error.is_context_overflow() {
                        if let (Some(sink), Some(request_id)) =
                            (tool_safe_point, error.model_request_id.as_ref())
                        {
                            sink.commit(ToolSafePoint::ProviderUsage {
                                turn_id: turn_id.clone(),
                                context_overflow_request_id: Some(request_id.clone()),
                                usage: error.usage.as_deref().cloned().unwrap_or_default(),
                                recorded_at_ms: crate::runtime::contracts::current_timestamp_ms(),
                            })?;
                        }
                        let recovery = if context_overflow_recovery_used {
                            Err("model_context_overflow_repeated".to_string())
                        } else {
                            context_overflow_recovery_used = true;
                            if let Some(identity) = agent_run_identity.as_ref() {
                                let mut session =
                                    self.session_manager.load_or_create_session(&session_id)?;
                                session.metadata.insert(
                                    runtime_metadata_keys::CONTEXT_OVERFLOW_RUN_ID.into(),
                                    identity.agent_run_id.clone(),
                                );
                                self.session_manager.save_session_owned(session)?;
                            }
                            if let Some(sink) = stream_sink.as_deref_mut() {
                                sink(TurnUpdate::Status {
                                    session_id: session_id.clone(),
                                    turn_id: turn_id.clone(),
                                    message: None,
                                    process_state: RuntimeProcessState::Recovering,
                                });
                            }
                            self.build_generate_driver_request_with_compaction_mode(
                                &session_id,
                                &turn_id,
                                &mut input,
                                loop_index as u32,
                                runtime_scope.clone(),
                                Some(&mut agent_run_resource_usage),
                                tool_safe_point,
                                driver,
                                None,
                                super::generate_request::GenerateCompactionMode::ContextOverflow,
                            )
                            .await
                            .and_then(|rebuilt| {
                                if rebuilt.context_token_estimate >= context_token_estimate
                                    || error.model_prompt.as_deref().is_none_or(|original| {
                                        !model_context_changed(original, &rebuilt.prepared_prompt)
                                    })
                                {
                                    Err("model_context_overflow_compaction_did_not_change_context"
                                        .into())
                                } else {
                                    Ok(rebuilt)
                                }
                            })
                        };
                        generate_req = match recovery {
                            Ok(request) => request,
                            Err(reason) => {
                                let message = format!("{}; {reason}", error.message);
                                if let Some(sink) = stream_sink.as_deref_mut() {
                                    sink(TurnUpdate::RuntimeError {
                                        session_id: session_id.clone(),
                                        turn_id: turn_id.clone(),
                                        message: message.clone(),
                                        reason: "context_length_exceeded".into(),
                                        retryable: false,
                                        process_state: RuntimeProcessState::Waiting,
                                    });
                                }
                                return Err(message);
                            }
                        };
                        // The first attempt already durably observed its input membership.
                        // Recovery changes context, not input admission or queue ownership.
                        continue;
                    }
                }
                break (
                    turn_req_result,
                    context_token_estimate,
                    execution_tools,
                    request_tool_names,
                    prompt_usage_basis,
                );
            };
            let mut turn_req = match turn_req_result {
                Ok(turn_req) => turn_req,
                Err(mut error) => {
                    if let Some(key) = output_limit_key
                        .as_ref()
                        .filter(|_| error.is_output_token_limit())
                    {
                        // A worker may lose its lease before recording job failure. Store
                        // the model terminal and its visible text in the same session write.
                        let mut session =
                            self.session_manager.load_or_create_session(&session_id)?;
                        let now = crate::runtime::contracts::current_timestamp_ms();
                        if !error.partial_content.is_empty() {
                            let message_id = format!("message:{turn_id}:assistant");
                            session.messages.push(ChatMessage {
                                message_id: message_id.clone(),
                                role: MessageRole::Assistant,
                                content: std::mem::take(&mut error.partial_content),
                                created_at_ms: now,
                                metadata: JsonMap::new(),
                            });
                            session
                                .model_semantics
                                .insert(message_id, ModelMessageSemanticsV1::Plain);
                        }
                        let receipt = OutputLimitReceipt {
                            message: error.message.clone(),
                            usage: error.usage.clone(),
                        };
                        session.metadata.insert(
                            key.clone(),
                            serde_json::to_string(&receipt)
                                .map_err(|error| format!("encode output limit receipt: {error}"))?,
                        );
                        session.updated_at_ms = now;
                        refresh_session_context_window(&mut session);
                        self.session_manager.save_session_owned(session)?;
                    }
                    if let (Some(sink), Some(usage)) = (tool_safe_point, error.usage.as_deref()) {
                        if usage.has_values() {
                            sink.commit(ToolSafePoint::ProviderUsage {
                                turn_id: turn_id.clone(),
                                context_overflow_request_id: None,
                                usage: usage.clone(),
                                recorded_at_ms: crate::runtime::contracts::current_timestamp_ms(),
                            })?;
                        }
                    }
                    return Err(error.into());
                }
            };
            let pending_usage = prompt_usage_basis
                .map(|basis| basis.pending_output(&turn_req.generate_result))
                .transpose()?;
            for call in &turn_req.generate_result.tool_calls {
                if !request_tool_names.contains(&call.name) {
                    return Err(format!(
                        "tool call is not permitted by the model request catalog: {}",
                        call.name
                    ));
                }
            }
            let convergence_intervention = turn_req.input.answer_now_intervention().cloned();
            loop_index = loop_index.saturating_add(1);
            next_turn_id = new_turn_id();
            let provider_attempts = turn_req.agent_run_resource_usage.provider_attempts;
            if provider_attempts == 0 {
                return Err("provider attempt accounting mismatch: used=0".to_string());
            }
            agent_run_resource_usage.record_completed_provider_round(
                &turn_req.generate_result,
                context_token_estimate,
                provider_attempts,
            );
            let provider_usage = provider_token_usage(&turn_req.generate_result)?;
            turn_req.agent_run_resource_usage = agent_run_resource_usage.clone();
            if let Some(sink) = tool_safe_point {
                sink.commit(ToolSafePoint::ProviderUsage {
                    turn_id: turn_id.clone(),
                    context_overflow_request_id: None,
                    usage: provider_usage,
                    recorded_at_ms: crate::runtime::contracts::current_timestamp_ms(),
                })?;
            }
            if let Some(reason) =
                poll_loop_cancellation_async(cancellation_probe, worker_cancellation).await?
            {
                return Ok(AgentRunResult::new(
                    responses,
                    AgentRunStop::Cancelled(reason),
                ));
            }

            let mut satisfied_by_final = None;
            if turn_req.generate_result.tool_calls.is_empty() {
                if let Some(control) = turn_control {
                    collect_turn_control_inputs(
                        control.take_pending_or_close(next_turn_id.as_str())?,
                        &mut next_turn_supplements,
                        &mut next_host_events,
                        &mut pending_answer_now,
                    )?;
                }
                if pending_answer_now.is_some() && next_turn_supplements.is_empty() {
                    satisfied_by_final = pending_answer_now
                        .take()
                        .map(|pending| pending.intervention);
                } else if !next_turn_supplements.is_empty() || pending_answer_now.is_some() {
                    if let Some(sink) = stream_sink.as_deref_mut() {
                        sink(TurnUpdate::ReplaceContent {
                            session_id: session_id.clone(),
                            turn_id: turn_id.clone(),
                            content: String::new(),
                        });
                    }
                    continue;
                }
            }

            let (mut response, tool_interrupt) = {
                let watch_tool =
                    worker_cancellation.filter(|_| !turn_req.generate_result.tool_calls.is_empty());
                let execution_tools = if let Some(worker) = watch_tool {
                    execution_tools
                        .with_additional_execution_cancellation_probe(worker.tool_probe())
                } else {
                    execution_tools
                };
                let execute = async {
                    if let Some(sink) = stream_sink.as_deref_mut() {
                        self.process_turn_request_with_stream_tracking_and_tool_safe_point_async(
                            turn_req,
                            sink,
                            &mut streamed_session_event_ids,
                            tool_safe_point,
                            Some(&execution_tools),
                            pending_usage.as_ref(),
                        )
                        .await
                    } else {
                        self.process_turn_with_stream_sink_and_tool_safe_point_async(
                            turn_req,
                            None,
                            tool_safe_point,
                            Some(&execution_tools),
                            pending_usage.as_ref(),
                        )
                        .await
                    }
                };
                tokio::pin!(execute);
                if let Some(worker) = watch_tool {
                    tokio::select! {
                        result = &mut execute => (result?, None),
                        reason = wait_for_loop_cancellation(cancellation_probe, Some(worker)) => {
                            worker.signal_tool_cancellation(
                                reason.as_ref().cloned()
                                    .unwrap_or_else(|_| "subagent_cancellation_observation_failed".into()),
                            );
                            // The tool still owns any managed command. Let it confirm
                            // shutdown and project its result before the worker exits.
                            let result = execute.await;
                            (result?, Some(reason?))
                        }
                    }
                } else {
                    (execute.await?, None)
                }
            };
            if let Some(events) = applied_intervention_events {
                response.runtime_events.splice(0..0, events);
            }
            if let Some(intervention) = satisfied_by_final {
                let change = agent_run_intervention_change(
                    &intervention,
                    AgentRunInterventionStatusV1::SatisfiedByFinal,
                    "provider_final",
                );
                let events = self.persist_agent_run_intervention_change(
                    session_id.as_str(),
                    response.turn_id.as_str(),
                    &change,
                    turn_id.as_str(),
                )?;
                response.runtime_events.splice(0..0, events);
            }
            if !pending_internal_events.is_empty() {
                let mut next_runtime_events = std::mem::take(&mut pending_internal_events);
                next_runtime_events.extend(response.runtime_events);
                response.runtime_events = next_runtime_events;
            }
            let continuation = response.continuation;
            let stop = continuation_run_stop(continuation);
            if !response.tool_results.is_empty() {
                if let Some(sink) = tool_safe_point {
                    sink.commit(ToolSafePoint::CompletedTurn(Box::new(response.clone())))?;
                }
            }
            if let Some(sink) = stream_sink.as_deref_mut() {
                emit_runtime_events_to_stream_excluding(
                    response.runtime_events.as_slice(),
                    sink,
                    Some(&streamed_session_event_ids),
                );
            }
            responses.push(response);

            if let Some(reason) = tool_interrupt {
                return Ok(AgentRunResult::new(
                    responses,
                    AgentRunStop::Cancelled(reason),
                ));
            }

            if convergence_intervention.is_some() && continuation != QueryContinuation::Finalize {
                return Err("answer_now_convergence_request_must_finalize".to_string());
            }

            if let Some(stop) = stop {
                if continuation == QueryContinuation::Finalize && !next_host_events.is_empty() {
                    continue;
                }
                if matches!(continuation, QueryContinuation::CompleteTerminalTool) {
                    if let Some(control) = turn_control {
                        collect_turn_control_inputs(
                            control.take_pending_or_close(next_turn_id.as_str())?,
                            &mut next_turn_supplements,
                            &mut next_host_events,
                            &mut pending_answer_now,
                        )?;
                    }
                    if !next_turn_supplements.is_empty()
                        || !next_host_events.is_empty()
                        || pending_answer_now.is_some()
                    {
                        continue;
                    }
                } else if matches!(
                    continuation,
                    QueryContinuation::AwaitQuestion | QueryContinuation::AwaitRuntimeJob
                ) {
                    if let Some(reason) =
                        poll_loop_cancellation_async(cancellation_probe, worker_cancellation)
                            .await?
                    {
                        if reason == "agent_run_cancel_requested" {
                            let wait_checkpoint = responses
                                .last()
                                .ok_or_else(|| {
                                    "agent_run_cancel_wait_response_missing".to_string()
                                })?
                                .checkpoint
                                .as_ref()
                                .ok_or_else(|| {
                                    "agent_run_cancel_wait_checkpoint_missing".to_string()
                                })?;
                            let resumed = self
                                .abandon_wait_for_agent_run_cancellation_async(
                                    continuation,
                                    session_id.as_str(),
                                    wait_checkpoint.turn_id.as_str(),
                                    agent_run_identity.as_ref(),
                                    tool_safe_point,
                                )
                                .await?;
                            if !resumed.tool_results.is_empty() {
                                if let Some(sink) = tool_safe_point {
                                    sink.commit(ToolSafePoint::CompletedTurn(Box::new(
                                        resumed.clone(),
                                    )))?;
                                }
                            }
                            if let Some(sink) = stream_sink.as_deref_mut() {
                                emit_runtime_events_to_stream(
                                    resumed.runtime_events.as_slice(),
                                    sink,
                                );
                            }
                            responses.push(resumed);
                        }
                        return Ok(AgentRunResult::new(
                            responses,
                            AgentRunStop::Cancelled(reason),
                        ));
                    }
                    if let Some(control) = turn_control {
                        if control.is_answer_now_requested()? {
                            collect_turn_control_inputs(
                                control.take_pending(next_turn_id.as_str())?,
                                &mut next_turn_supplements,
                                &mut next_host_events,
                                &mut pending_answer_now,
                            )?;
                        }
                    }
                    if pending_answer_now.is_some() {
                        let wait_checkpoint = responses
                            .last()
                            .ok_or_else(|| "answer_now_wait_response_missing".to_string())?
                            .checkpoint
                            .as_ref()
                            .ok_or_else(|| "answer_now_wait_checkpoint_missing".to_string())?;
                        let resumed = match continuation {
                            QueryContinuation::AwaitRuntimeJob => {
                                self.resume_runtime_job_wait_for_answer_now_async(
                                    session_id.as_str(),
                                    wait_checkpoint.turn_id.as_str(),
                                    agent_run_identity.as_ref(),
                                )
                                .await?
                            }
                            QueryContinuation::AwaitQuestion => {
                                self.resume_question_wait_for_answer_now_async(
                                    session_id.as_str(),
                                    wait_checkpoint.turn_id.as_str(),
                                    agent_run_identity.as_ref(),
                                    tool_safe_point,
                                )
                                .await?
                            }
                            _ => unreachable!("matched wait continuation"),
                        };
                        if !resumed.tool_results.is_empty() {
                            if let Some(sink) = tool_safe_point {
                                sink.commit(ToolSafePoint::CompletedTurn(Box::new(
                                    resumed.clone(),
                                )))?;
                            }
                        }
                        if let Some(sink) = stream_sink.as_deref_mut() {
                            emit_runtime_events_to_stream(resumed.runtime_events.as_slice(), sink);
                        }
                        agent_run_resource_usage = resumed.agent_run_resource_usage.clone();
                        responses.push(resumed);
                        continue;
                    }
                    turn_control_close_guard.keep_open();
                }
                return Ok(AgentRunResult::new(responses, stop));
            }
        }
    }

    fn materialize_active_host_inputs(
        &self,
        session_id: &str,
        identity: Option<&RuntimeAgentRunIdentityV1>,
        inputs: &mut Vec<crate::session::host_event_input::HostEventInput>,
        input_ids: &mut Vec<String>,
    ) -> Result<(), String> {
        if inputs.is_empty() {
            return Ok(());
        }
        let identity = identity.ok_or("turn_input_runtime_owner_mismatch")?;
        let mut session = self.session_manager.load_or_create_session(session_id)?;
        for input in inputs.iter() {
            input.validate(session_id)?;
            if let Some(existing) = session
                .messages
                .iter()
                .find(|message| message.message_id == input.message_id)
            {
                if crate::session::host_event_input::host_event_origin(session_id, existing)?
                    .as_ref()
                    != Some(input)
                    || crate::session::host_event_input::owning_run(existing)
                        != Some(identity.agent_run_id.as_str())
                {
                    return Err("host_event_input_identity_conflict".into());
                }
            } else {
                let mut message = input.chat_message(session_id, now_ms())?;
                crate::session::host_event_input::bind_owning_run(
                    &mut message,
                    &identity.agent_run_id,
                );
                session.model_semantics.insert(
                    message.message_id.clone(),
                    crate::session::state::ModelMessageSemanticsV1::Plain,
                );
                session.messages.push(message);
            }
            input_ids.push(input.input_id.clone());
        }
        refresh_session_context_window(&mut session);
        self.session_manager.save_session_owned(session)?;
        inputs.clear();
        Ok(())
    }

    pub(super) async fn route_after_generate_with_retry(
        &self,
        req: RouteGenerateResultRequest,
        question: Option<question::ValidatedQuestionCall>,
        stage: &str,
        recovery_policy_trace_json: &mut Vec<String>,
    ) -> Result<RouteGenerateResultResponse, String> {
        recovery::route_after_generate_with_retry(
            &self.checkpoint_store,
            req,
            question,
            stage,
            self.config.max_recovery_attempts,
            recovery_policy_trace_json,
        )
        .await
    }

    pub(super) async fn persist_query_state_with_retry(
        &self,
        req: PersistQueryStateRequest,
        question: question::ValidatedQuestionCall,
        stage: &str,
        recovery_policy_trace_json: &mut Vec<String>,
    ) -> Result<SubmitTurnResponse, String> {
        recovery::persist_query_state_with_retry(
            &self.checkpoint_store,
            req,
            question,
            stage,
            self.config.max_recovery_attempts,
            recovery_policy_trace_json,
        )
        .await
    }
}

fn merge_user_input_batch(
    input: &mut TurnInput,
    supplements: &mut Vec<super::driver::TurnSupplementInput>,
    input_ids: &mut Vec<String>,
) {
    if supplements.is_empty()
        || matches!(input, TurnInput::HostEvent(_) | TurnInput::AnswerNow { .. })
    {
        return;
    }
    let batch = TurnInput::turn_supplement(std::mem::take(supplements));
    input_ids.extend_from_slice(batch.supplement_ids());
    match input {
        TurnInput::UserMessage(message) => {
            *input = TurnInput::UserMessageBatch {
                message: format!(
                    "{message}\n\n{}",
                    batch.user_message().expect("user input batch")
                ),
                supplement_ids: batch.supplement_ids().to_vec(),
                attachments: batch.attachments().to_vec(),
            };
        }
        TurnInput::UserMessageBatch {
            message,
            supplement_ids,
            attachments,
        }
        | TurnInput::TurnSupplement {
            message,
            supplement_ids,
            attachments,
        } => {
            message.push_str("\n\n");
            message.push_str(batch.user_message().expect("user input batch"));
            supplement_ids.extend_from_slice(batch.supplement_ids());
            attachments.extend_from_slice(batch.attachments());
        }
        TurnInput::ToolContinuation { .. } | TurnInput::RestoredUserContext { .. } => {
            *input = batch
        }
        _ => unreachable!("ineligible batch inputs checked above"),
    }
}

pub(super) fn restore_prepared_input(
    session: &SessionStateSnapshot,
    turn_id: &str,
    initial: &AgentRunInitialInput,
    input_ids: &[String],
    supplements: &mut Vec<super::driver::TurnSupplementInput>,
) -> Result<TurnInput, String> {
    let driver_id = prompt_projection::driver_user_message_id(&session.session_id, turn_id);
    if let Some(message) = session
        .messages
        .iter()
        .find(|message| message.message_id == driver_id)
    {
        let mut user_ids = supplements
            .iter()
            .map(|input| input.supplement_id.clone())
            .collect::<Vec<_>>();
        supplements.clear();
        return match initial {
            AgentRunInitialInput::HostEvent(_) => Ok(TurnInput::TurnSupplement {
                message: message.content.clone(),
                supplement_ids: user_ids,
                attachments: Vec::new(),
            }),
            AgentRunInitialInput::UserMessage(_) | AgentRunInitialInput::UserInput { .. } => {
                if let Some(id) = initial.input_id() {
                    if !user_ids.iter().any(|existing| existing == id) {
                        user_ids.insert(0, id.to_owned());
                    }
                }
                Ok(TurnInput::UserMessageBatch {
                    message: message.content.clone(),
                    supplement_ids: user_ids,
                    attachments: Vec::new(),
                })
            }
        };
    }
    for id in input_ids {
        for message in &session.messages {
            if let Some(input) =
                crate::session::host_event_input::host_event_origin(&session.session_id, message)?
            {
                if &input.input_id == id {
                    return Ok(TurnInput::HostEvent(input));
                }
            }
        }
    }
    // A committed tool continuation has no incoming input batch or driver user
    // message. Its current context already contains the completed tool result.
    if input_ids.is_empty()
        && session.context_window.last().is_some_and(|message| {
            message.role == MessageRole::Tool
                && matches!(
                    session.model_semantics.get(&message.message_id),
                    Some(ModelMessageSemanticsV1::ToolResult { .. })
                )
        })
    {
        return Ok(TurnInput::ToolContinuation {
            objective: initial.turn_input().objective().to_owned(),
        });
    }
    Err("turn_input_prepared_message_missing".into())
}

fn exclude_initial_queue_input(
    initial: &AgentRunInitialInput,
    supplements: &mut Vec<super::driver::TurnSupplementInput>,
    host_events: &mut Vec<crate::session::host_event_input::HostEventInput>,
) -> Result<(), String> {
    if let AgentRunInitialInput::UserInput {
        input_id,
        message,
        attachments,
    } = initial
    {
        for supplement in supplements
            .iter()
            .filter(|input| &input.supplement_id == input_id)
        {
            if &supplement.message != message || &supplement.attachments != attachments {
                return Err("turn_input_initial_identity_conflict".into());
            }
        }
        supplements.retain(|input| &input.supplement_id != input_id);
    }
    if let AgentRunInitialInput::HostEvent(initial) = initial {
        for input in host_events
            .iter()
            .filter(|input| input.input_id == initial.input_id)
        {
            if input != initial {
                return Err("turn_input_initial_identity_conflict".into());
            }
        }
        host_events.retain(|input| input.input_id != initial.input_id);
    }
    Ok(())
}

fn collect_turn_control_inputs(
    inputs: Vec<TurnControlInput>,
    supplements: &mut Vec<super::driver::TurnSupplementInput>,
    host_events: &mut Vec<crate::session::host_event_input::HostEventInput>,
    answer_now: &mut Option<PendingAnswerNow>,
) -> Result<(), String> {
    for input in inputs {
        match input {
            TurnControlInput::HostEvent(input) => host_events.push(input),
            TurnControlInput::Supplement(supplement) if answer_now.is_none() => {
                supplements.push(supplement)
            }
            TurnControlInput::Supplement(_) => {
                return Err("turn_control_supplement_after_answer_now".to_string());
            }
            TurnControlInput::AnswerNow(intervention) => match answer_now.as_ref() {
                None => {
                    *answer_now = Some(PendingAnswerNow {
                        intervention,
                        applied: false,
                    })
                }
                Some(existing)
                    if existing.intervention.intervention_id == intervention.intervention_id
                        && existing.intervention.agent_run_id == intervention.agent_run_id
                        && existing.intervention.kind == intervention.kind => {}
                Some(_) => return Err("turn_control_duplicate_answer_now".to_string()),
            },
        }
    }
    Ok(())
}

fn pending_runtime_tool_batch(
    session: &SessionStateSnapshot,
) -> Result<Option<PendingRuntimeToolBatchV1>, String> {
    session
        .metadata
        .get(RUNTIME_PENDING_TOOL_BATCH_META_KEY)
        .map(|value| {
            let pending = serde_json::from_str::<PendingRuntimeToolBatchV1>(value)
                .map_err(|error| format!("decode pending runtime tool batch failed: {error}"))?;
            if pending.schema != "runtime.pending_tool_batch.v1" {
                return Err(format!(
                    "unsupported_pending_runtime_tool_batch_schema:{}",
                    pending.schema
                ));
            }
            pending.wait_checkpoint.validate()?;
            Ok(pending)
        })
        .transpose()
}

pub fn persist_answer_now_requested_fact<S: RuntimeStore>(
    store: &S,
    session_id: &str,
    display_turn_id: &str,
    intervention: &AgentRunInterventionV1,
    actor_id: &str,
) -> Result<RuntimeEventProjection, String> {
    intervention.validate()?;
    let actor_id = actor_id.trim();
    if actor_id.is_empty() {
        return Err("actorId is required".to_string());
    }
    let changes = list_agent_run_intervention_changes(store, session_id)?;
    if let Some(existing) = changes.iter().find(|change| {
        change.intervention_id == intervention.intervention_id
            && change.status == AgentRunInterventionStatusV1::Requested
    }) {
        if existing.agent_run_id != intervention.agent_run_id || existing.kind != intervention.kind
        {
            return Err("agent_run_intervention_idempotency_conflict".to_string());
        }
        return build_runtime_event_agent_run_intervention_changed(
            session_id,
            display_turn_id,
            existing,
        );
    }
    if pending_answer_now_from_changes(changes.as_slice(), intervention.agent_run_id.as_str())?
        .is_some()
    {
        return Err("alreadyConverging".to_string());
    }

    let change = AgentRunInterventionChangedV1 {
        schema: crate::runtime::contracts::AGENT_RUN_INTERVENTION_CHANGED_SCHEMA_V1.to_string(),
        intervention_id: intervention.intervention_id.clone(),
        agent_run_id: intervention.agent_run_id.clone(),
        kind: intervention.kind.clone(),
        status: AgentRunInterventionStatusV1::Requested,
        actor_id: actor_id.to_string(),
        at_ms: now_ms(),
        safe_boundary: None,
    };
    change.validate()?;
    let event = runtime_event_for_agent_run_intervention(session_id, display_turn_id, &change)?;
    if let Err(error) = store.append_event_idempotent(event) {
        let changes = list_agent_run_intervention_changes(store, session_id)?;
        let Some(existing) = changes.iter().find(|existing| {
            existing.intervention_id == change.intervention_id
                && existing.agent_run_id == change.agent_run_id
                && existing.kind == change.kind
                && existing.status == AgentRunInterventionStatusV1::Requested
        }) else {
            return Err(error.to_string());
        };
        return build_runtime_event_agent_run_intervention_changed(
            session_id,
            display_turn_id,
            existing,
        );
    }
    build_runtime_event_agent_run_intervention_changed(session_id, display_turn_id, &change)
}

fn list_agent_run_intervention_changes<S: RuntimeStore>(
    store: &S,
    session_id: &str,
) -> Result<Vec<AgentRunInterventionChangedV1>, String> {
    const PAGE_SIZE: usize = 256;
    let mut changes = Vec::new();
    let mut offset = 0;
    loop {
        let events = store
            .list_events(session_id, PAGE_SIZE, offset)
            .map_err(|error| error.to_string())?;
        let event_count = events.len();
        for event in events.into_iter().filter(|event| {
            event.event_type == crate::runtime::contracts::AGENT_RUN_INTERVENTION_CHANGED_SCHEMA_V1
        }) {
            let change =
                serde_json::from_str::<AgentRunInterventionChangedV1>(event.payload_json.as_str())
                    .map_err(|error| {
                        format!("decode AgentRun intervention event failed: {error}")
                    })?;
            change.validate()?;
            let expected_id = format!(
                "agent_run_intervention:{}:{}",
                change.intervention_id,
                agent_run_intervention_status_name(change.status)
            );
            if event.event_id != expected_id || event.session_id != session_id {
                return Err("agent_run_intervention_event_identity_mismatch".to_string());
            }
            changes.push(change);
        }
        if event_count < PAGE_SIZE {
            break;
        }
        offset = offset.saturating_add(PAGE_SIZE);
    }
    Ok(changes)
}

fn load_agent_run_intervention_projection<S: RuntimeStore>(
    store: &S,
    session_id: &str,
    intervention_id: &str,
    status: AgentRunInterventionStatusV1,
) -> Result<RuntimeEventProjection, String> {
    const PAGE_SIZE: usize = 256;
    let expected_event_id = format!(
        "agent_run_intervention:{}:{}",
        intervention_id,
        agent_run_intervention_status_name(status)
    );
    let mut offset = 0usize;
    let mut projection = None;
    loop {
        let events = store
            .list_events(session_id, PAGE_SIZE, offset)
            .map_err(|error| error.to_string())?;
        let event_count = events.len();
        for event in events
            .into_iter()
            .filter(|event| event.event_id == expected_event_id)
        {
            let change =
                serde_json::from_str::<AgentRunInterventionChangedV1>(event.payload_json.as_str())
                    .map_err(|error| {
                        format!("decode AgentRun intervention event failed: {error}")
                    })?;
            change.validate()?;
            let turn_id = event
                .task_id
                .as_deref()
                .filter(|value| !value.is_empty() && value.trim() == *value)
                .ok_or_else(|| "agent_run_intervention_event_turn_id_missing".to_string())?;
            if event.session_id != session_id
                || event.event_type
                    != crate::runtime::contracts::AGENT_RUN_INTERVENTION_CHANGED_SCHEMA_V1
                || change.intervention_id != intervention_id
                || change.status != status
                || projection
                    .replace(build_runtime_event_agent_run_intervention_changed(
                        session_id, turn_id, &change,
                    )?)
                    .is_some()
            {
                return Err("agent_run_intervention_event_identity_mismatch".to_string());
            }
        }
        if event_count < PAGE_SIZE {
            break;
        }
        offset = offset.saturating_add(PAGE_SIZE);
    }
    projection.ok_or_else(|| "agent_run_intervention_event_missing".to_string())
}

fn pending_answer_now_from_changes(
    changes: &[AgentRunInterventionChangedV1],
    agent_run_id: &str,
) -> Result<Option<PendingAnswerNow>, String> {
    let mut by_id = HashMap::<String, Vec<&AgentRunInterventionChangedV1>>::new();
    for change in changes
        .iter()
        .filter(|change| change.agent_run_id == agent_run_id)
    {
        by_id
            .entry(change.intervention_id.clone())
            .or_default()
            .push(change);
    }
    let mut active = Vec::new();
    for group in by_id.into_values() {
        let first = group[0];
        if group
            .iter()
            .any(|change| change.agent_run_id != first.agent_run_id || change.kind != first.kind)
        {
            return Err("agent_run_intervention_identity_changed".to_string());
        }
        let requested = group
            .iter()
            .filter(|change| change.status == AgentRunInterventionStatusV1::Requested)
            .count();
        let applied = group
            .iter()
            .filter(|change| change.status == AgentRunInterventionStatusV1::Applied)
            .count();
        let satisfied = group
            .iter()
            .filter(|change| change.status == AgentRunInterventionStatusV1::SatisfiedByFinal)
            .count();
        if requested != 1 || applied > 1 || satisfied > 1 || (applied == 1 && satisfied == 1) {
            return Err("agent_run_intervention_invalid_state_transition".to_string());
        }
        if satisfied == 1 {
            continue;
        }
        active.push(PendingAnswerNow {
            intervention: AgentRunInterventionV1 {
                schema: crate::runtime::contracts::AGENT_RUN_INTERVENTION_SCHEMA_V1.to_string(),
                intervention_id: first.intervention_id.clone(),
                agent_run_id: first.agent_run_id.clone(),
                kind: first.kind.clone(),
            },
            applied: applied == 1,
        });
    }
    if active.len() > 1 {
        return Err("agent_run_intervention_multiple_active_requests".to_string());
    }
    Ok(active.pop())
}

fn answer_now_safe_boundary(response: &TurnStepResult) -> &'static str {
    if response.runtime_events.iter().any(|event| {
        event.event_type == "RuntimeWaitChanged"
            && event
                .payload
                .get("transitionReason")
                .and_then(Value::as_str)
                == Some("question_cancelled_by_answer_now")
    }) {
        return "question_wait_boundary";
    }
    if response.tool_results.iter().any(|result| {
        result.details.get("schema").and_then(Value::as_str) == Some("runtime_job_tool_result.v1")
            && result.transition_reason.as_deref() == Some("cancelled_by_answer_now")
    }) {
        return "runtime_job_wait_boundary";
    }
    if response.continuation == QueryContinuation::AwaitQuestion {
        return "question_wait_boundary";
    }
    match response.continuation {
        QueryContinuation::AwaitQuestion => "question_wait_boundary",
        QueryContinuation::AwaitRuntimeJob => "runtime_job_wait_boundary",
        QueryContinuation::Continue | QueryContinuation::CompleteTerminalTool => {
            "tool_terminal_boundary"
        }
        QueryContinuation::Finalize => "provider_final_boundary",
    }
}

fn agent_run_intervention_change(
    intervention: &AgentRunInterventionV1,
    status: AgentRunInterventionStatusV1,
    safe_boundary: &str,
) -> AgentRunInterventionChangedV1 {
    AgentRunInterventionChangedV1 {
        schema: crate::runtime::contracts::AGENT_RUN_INTERVENTION_CHANGED_SCHEMA_V1.to_string(),
        intervention_id: intervention.intervention_id.clone(),
        agent_run_id: intervention.agent_run_id.clone(),
        kind: intervention.kind.clone(),
        status,
        actor_id: "core.agent_runtime".to_string(),
        at_ms: now_ms(),
        safe_boundary: Some(safe_boundary.to_string()),
    }
}

fn runtime_event_for_agent_run_intervention(
    session_id: &str,
    turn_id: &str,
    change: &AgentRunInterventionChangedV1,
) -> Result<RuntimeEvent, String> {
    change.validate()?;
    Ok(RuntimeEvent {
        event_id: format!(
            "agent_run_intervention:{}:{}",
            change.intervention_id,
            agent_run_intervention_status_name(change.status)
        ),
        session_id: session_id.to_string(),
        task_id: Some(turn_id.to_string()),
        event_type: crate::runtime::contracts::AGENT_RUN_INTERVENTION_CHANGED_SCHEMA_V1.to_string(),
        at_ms: change.at_ms,
        visibility: EventVisibility::User,
        payload_json: serde_json::to_string(change).map_err(|error| {
            format!("serialize AgentRun intervention state change failed: {error}")
        })?,
    })
}

fn agent_run_intervention_status_name(status: AgentRunInterventionStatusV1) -> &'static str {
    match status {
        AgentRunInterventionStatusV1::Requested => "requested",
        AgentRunInterventionStatusV1::Applied => "applied",
        AgentRunInterventionStatusV1::SatisfiedByFinal => "satisfied_by_final",
    }
}

fn runtime_wait_status_name(status: RuntimeWaitStatusV1) -> &'static str {
    match status {
        RuntimeWaitStatusV1::Waiting => "waiting",
        RuntimeWaitStatusV1::Resumed => "resumed",
        RuntimeWaitStatusV1::Abandoned => "abandoned",
    }
}

pub(super) fn runtime_job_session_scope_matches(
    job_session_id: Option<&str>,
    session_id: &str,
) -> bool {
    job_session_id.is_none() || job_session_id == Some(session_id)
}

fn tool_execution_facts_from_external_objects(
    objects: &[ExternalContextObject],
) -> Result<Vec<ToolExecutionFact>, String> {
    let mut facts = Vec::new();
    for object in objects {
        let Some(value) = object.metadata.get("toolExecutionFacts") else {
            continue;
        };
        let mut object_facts = serde_json::from_value::<Vec<ToolExecutionFact>>(value.clone())
            .map_err(|error| format!("decode provider poll facts failed: {error}"))?;
        if facts.len().saturating_add(object_facts.len()) > 64 {
            return Err("provider poll facts exceed 64 items".to_string());
        }
        facts.append(&mut object_facts);
    }
    Ok(facts)
}

fn runtime_job_abandoned_tool_result(
    wait: &RuntimeJobWaitV1,
    job: &RuntimeJobRecord,
    transition_reason: &str,
) -> ToolExecutionResult {
    let completed_at_ms = now_ms();
    let answer_now = transition_reason == "cancelled_by_answer_now";
    ToolExecutionResult {
        tool_call_id: wait.tool_call_id.clone(),
        tool_name: wait.source_tool_name.clone(),
        status: "cancelled".to_string(),
        content: if answer_now {
            "The pending background result was not awaited because the user requested an immediate answer."
        } else {
            "The pending background result was not awaited because the AgentRun was cancelled."
        }
        .to_string(),
        details: json!({
            "schema": "runtime_job_tool_result.v1",
            "jobId": job.job_id,
            "jobKind": job.job_kind,
            "status": transition_reason,
        }),
        facts: Vec::new(),
        error: Some(
            ToolErrorInfo::new(
                ToolFailureKind::Cancelled,
                if answer_now {
                    "runtime job waiter cancelled by answer-now"
                } else {
                    "runtime job waiter cancelled with AgentRun"
                },
                if answer_now {
                    "Pending background result was skipped to answer now"
                } else {
                    "Pending background result was skipped because the AgentRun was cancelled"
                },
            )
            .with_diagnostic(format!("runtime_job:{}", job.job_id)),
        ),
        started_at_ms: job.created_at_ms,
        completed_at_ms,
        latency_ms: completed_at_ms.saturating_sub(job.created_at_ms),
        parallel_group: None,
        transition_reason: Some(transition_reason.to_string()),
    }
}

fn model_context_changed(
    original: &crate::model::prepared_prompt::PreparedPromptV1,
    rebuilt: &crate::model::prepared_prompt::PreparedPromptV1,
) -> bool {
    original.system_prompt != rebuilt.system_prompt
        || original.messages.len() != rebuilt.messages.len()
        || original
            .messages
            .iter()
            .zip(&rebuilt.messages)
            .any(|(previous, next)| {
                previous.role != next.role
                    || previous.content != next.content
                    || previous.tool_calls != next.tool_calls
                    || previous.tool_call_id != next.tool_call_id
                    || previous.reasoning_content != next.reasoning_content
            })
}

fn provider_token_usage(generate_result: &GenerateResult) -> Result<ProviderTokenUsageV1, String> {
    fn non_negative(value: Option<i64>, field: &str) -> Result<Option<u64>, String> {
        value
            .map(|value| {
                u64::try_from(value)
                    .map_err(|_| format!("provider_usage_{field}_must_be_non_negative"))
            })
            .transpose()
    }
    let input_tokens = non_negative(generate_result.input_tokens, "input_tokens")?;
    let total_tokens = non_negative(generate_result.total_tokens, "total_tokens")?;
    let usage =
        ProviderTokenUsageV1 {
            input_tokens,
            output_tokens: match (total_tokens, input_tokens) {
                (Some(total), Some(input)) => Some(total.checked_sub(input).ok_or_else(|| {
                    "provider_usage_total_tokens_less_than_input_tokens".to_string()
                })?),
                _ => None,
            },
            total_tokens,
            prompt_cache_hit_tokens: non_negative(
                generate_result.prompt_cache_hit_tokens,
                "prompt_cache_hit_tokens",
            )?,
            prompt_cache_miss_tokens: non_negative(
                generate_result.prompt_cache_miss_tokens,
                "prompt_cache_miss_tokens",
            )?,
        };
    usage.validate()?;
    Ok(usage)
}

fn should_auto_continue_after_resume_wait(
    auto_continue_after_resume_wait: bool,
    continuation: QueryContinuation,
) -> bool {
    auto_continue_after_resume_wait && continuation == QueryContinuation::AwaitQuestion
}

#[cfg(test)]
mod tool_execution_fact_tests {
    use super::*;

    #[test]
    fn provider_poll_external_object_restores_typed_facts() {
        let expected = ToolExecutionFact::ExternalEvidenceRef(json!({
            "objectRef": "external_context:fact",
            "contentType": "text/plain",
            "sha256": format!("sha256:{}", "a".repeat(64)),
            "byteLength": 1,
            "sourceKind": "provider",
            "locator": "external_context:fact",
        }));
        let object = ExternalContextObject {
            schema_version: "external_context.v1".to_string(),
            object_id: "external_context:fact".to_string(),
            object_kind: "externalKnowledge".to_string(),
            source_provider_id: "banana.provider".to_string(),
            source_tool_name: "banana".to_string(),
            title: "fact".to_string(),
            content: "x".to_string(),
            metadata: json!({
                "toolExecutionFacts": [expected.clone()],
            }),
            updated_at_ms: 1,
        };
        assert_eq!(
            tool_execution_facts_from_external_objects(&[object]).expect("restore facts"),
            vec![expected]
        );
    }
}
