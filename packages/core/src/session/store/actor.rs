use super::{RuntimeJobWaiter, RuntimeJobWaiterCursor};
use std::sync::atomic::{AtomicU64, AtomicUsize, Ordering};
use std::sync::{mpsc as std_mpsc, Arc};
use std::time::{Duration, Instant};

use futures::FutureExt;
use tokio::sync::watch;
use tokio::sync::{mpsc, oneshot, OwnedSemaphorePermit, Semaphore};
use tokio_util::sync::CancellationToken;

use super::{
    AgentRuntimeSnapshotStorePort, ConsumeWaitCheckpointRequest, CreateDeadLetterAndFailJobRequest,
    RuntimeJobWaitCheckpointCursor, RuntimeStore, RuntimeStoreError, RuntimeStoreTransactionPort,
    SaveWaitCheckpointRequest, SessionDataStorePort, UpsertExternalContextAndScheduleJobRequest,
    UpsertExternalContextLinkAndCompleteJobRequest,
};
use crate::runtime::contracts::{CheckpointRecord, RuntimeEvent, TimestampMs};
use crate::session::external_context::{
    ExternalContextObject, ExternalContextObjectIndexEntry, ExternalContextObjectLink,
    ExternalContextStorePort, ListExternalContextObjectsRequest,
};
use crate::session::reliability::{
    AcquireResourceClaimRequest, AcquireResourceClaimResult, CancelRuntimeJobRequest,
    ClaimDueRuntimeJobsRequest, CompleteRuntimeJobRequest, CreateDeadLetterRequest,
    CreateDeadLetterResult, DeadLetterRecord, DeadLetterStorePort, DismissDeadLetterRequest,
    FailRuntimeJobRequest, ListDeadLettersRequest, ListRuntimeJobsRequest,
    MarkDeadLetterReplayedRequest, MarkDeadLetterReplayingRequest, ParentRunSubagentScope,
    ReleaseResourceClaimRequest, RenewRuntimeJobLeaseRequest, ReplayDeadLetterRequest,
    ReplayDeadLetterResult, RequestSubagentJobCancellation, ResourceClaimRecord,
    ResourceClaimStorePort, RuntimeJobRecord, RuntimeJobStorePort, ScheduleRuntimeJobRequest,
    ScheduleRuntimeJobResult, StartRuntimeJobRequest, SubagentJobCancellationReceipt,
    WakeRuntimeJobDisposition, WakeRuntimeJobRequest, YieldRuntimeJobRequest,
};
use crate::session::transcript::{
    TranscriptPageReadRequestV1, TranscriptPageReadResultV1, TranscriptPatchReadRequestV1,
    TranscriptPatchReadResultV1, TranscriptProjectionCheckpointV1,
    TranscriptProjectionCommitDispositionV1, TranscriptProjectionCommitV1,
    TranscriptProjectionCurrentGenerationV1, TranscriptProjectionGenerationRotationDispositionV1,
    TranscriptProjectionGenerationRotationV1, TranscriptProjectionGenerationStorePortV1,
    TranscriptProjectionHeadV1, TranscriptProjectionRecoveryV1, TranscriptProjectionStorePort,
    TranscriptResumeCursorV1,
};

const RUNTIME_STORE_ACTOR_CHANNEL_CAPACITY: usize = 128;
const RUNTIME_STORE_ACTOR_SYNC_TIMEOUT: Duration = Duration::from_secs(30);
const RUNTIME_STORE_ACTOR_SYNC_TIMEOUT_MS: u64 = 30_000;

pub trait RuntimeStoreActorBackend:
    RuntimeStore
    + RuntimeJobStorePort
    + ExternalContextStorePort
    + DeadLetterStorePort
    + RuntimeStoreTransactionPort
    + SessionDataStorePort
    + AgentRuntimeSnapshotStorePort
    + ResourceClaimStorePort
    + TranscriptProjectionStorePort
    + TranscriptProjectionGenerationStorePortV1
    + Clone
    + Send
    + Sync
    + 'static
{
}

impl<T> RuntimeStoreActorBackend for T where
    T: RuntimeStore
        + RuntimeJobStorePort
        + ExternalContextStorePort
        + DeadLetterStorePort
        + RuntimeStoreTransactionPort
        + SessionDataStorePort
        + AgentRuntimeSnapshotStorePort
        + ResourceClaimStorePort
        + TranscriptProjectionStorePort
        + TranscriptProjectionGenerationStorePortV1
        + Clone
        + Send
        + Sync
        + 'static
{
}

#[derive(Debug, Clone, PartialEq, Eq)]
struct RuntimeStoreActorOperationMeta {
    waiting_since: Instant,
    enqueued_at_ms: TimestampMs,
    deadline_after_ms: Option<u64>,
}

struct RuntimeStoreActorEnvelope {
    meta: RuntimeStoreActorOperationMeta,
    command: RuntimeStoreActorCommand,
    admission: Option<OwnedSemaphorePermit>,
}

#[derive(Clone)]
struct ActorAdmission {
    budget: Arc<Semaphore>,
    runtime: tokio::runtime::Handle,
}

#[derive(Clone)]
pub struct RuntimeStoreActor {
    sender: mpsc::Sender<RuntimeStoreActorEnvelope>,
    next_operation_id: Arc<AtomicU64>,
    metrics: Arc<ActorMetrics>,
    lifecycle: Arc<ActorLifecycle>,
    admission: Option<ActorAdmission>,
}

struct ActorLifecycle {
    stop: CancellationToken,
    closed: watch::Receiver<Option<Result<(), String>>>,
}

#[cfg(test)]
impl Default for ActorLifecycle {
    fn default() -> Self {
        Self {
            stop: CancellationToken::new(),
            closed: watch::channel(None).1,
        }
    }
}

#[derive(Default)]
struct ActorMetrics {
    admission_waiting: AtomicUsize,
    executing: AtomicUsize,
    started: AtomicU64,
    wait_ns: AtomicU64,
}

/// Accepted work: the bounded channel and its single executing operation.
#[derive(Debug, Clone, Copy)]
pub struct RuntimeStoreActorResourceMetrics {
    pub accepting: bool,
    /// Callers waiting for shared capacity, outside accepted work and SQL queues.
    pub admission_waiting: usize,
    pub queue_capacity: usize,
    pub queued: usize,
    pub executing: usize,
    pub started: u64,
    /// Cumulative admission plus queue wait for started operations (monotonic ns).
    pub wait_ns: u64,
}

struct ActorExecuting(Arc<ActorMetrics>);
impl Drop for ActorExecuting {
    fn drop(&mut self) {
        self.0.executing.fetch_sub(1, Ordering::Relaxed);
    }
}

struct ActorAdmissionWaiting(Arc<ActorMetrics>);
impl Drop for ActorAdmissionWaiting {
    fn drop(&mut self) {
        self.0.admission_waiting.fetch_sub(1, Ordering::Relaxed);
    }
}

enum RuntimeStoreActorReply<T, E = String> {
    Async(oneshot::Sender<Result<T, E>>),
    Sync(std_mpsc::SyncSender<Result<T, E>>),
}

impl<T, E> RuntimeStoreActorReply<T, E> {
    fn send(self, value: Result<T, E>) {
        match self {
            Self::Async(reply) => {
                let _ = reply.send(value);
            }
            Self::Sync(reply) => {
                let _ = reply.send(value);
            }
        }
    }
}

enum RuntimeStoreActorTransportError {
    Closed {
        operation_id: Option<u64>,
        operation_kind: Option<&'static str>,
    },
    ResponseDropped {
        operation_id: Option<u64>,
        operation_kind: Option<&'static str>,
    },
    QueueTimeout {
        operation_id: u64,
        operation_kind: &'static str,
    },
    OperationTimeout {
        operation_id: u64,
        operation_kind: &'static str,
    },
    InvalidRuntimeContext,
    OperationJoinFailed(String),
}

impl RuntimeStoreActorTransportError {
    fn into_runtime_store_error(self) -> RuntimeStoreError {
        match self {
            Self::Closed {
                operation_id,
                operation_kind,
            } => RuntimeStoreError::ActorClosed {
                operation_id,
                operation_kind,
            },
            Self::ResponseDropped {
                operation_id,
                operation_kind,
            } => RuntimeStoreError::ActorResponseDropped {
                operation_id,
                operation_kind,
            },
            Self::QueueTimeout {
                operation_id,
                operation_kind,
            } => RuntimeStoreError::ActorQueueTimeout {
                operation_id,
                operation_kind,
                timeout_ms: RUNTIME_STORE_ACTOR_SYNC_TIMEOUT_MS,
            },
            Self::OperationTimeout {
                operation_id,
                operation_kind,
            } => RuntimeStoreError::ActorOperationTimeout {
                operation_id,
                operation_kind,
                timeout_ms: RUNTIME_STORE_ACTOR_SYNC_TIMEOUT_MS,
            },
            Self::InvalidRuntimeContext => RuntimeStoreError::InvalidRuntimeContext,
            Self::OperationJoinFailed(message) => {
                RuntimeStoreError::ActorOperationJoinFailed { message }
            }
        }
    }
}

trait RuntimeStoreActorReplyError: Sized {
    fn from_actor_transport(error: RuntimeStoreActorTransportError) -> Self;
}

impl RuntimeStoreActorReplyError for RuntimeStoreError {
    fn from_actor_transport(error: RuntimeStoreActorTransportError) -> Self {
        error.into_runtime_store_error()
    }
}

impl RuntimeStoreActorReplyError for String {
    fn from_actor_transport(error: RuntimeStoreActorTransportError) -> Self {
        error.into_runtime_store_error().to_string()
    }
}

impl RuntimeStoreActorReplyError for super::job::JobStoreError {
    fn from_actor_transport(error: RuntimeStoreActorTransportError) -> Self {
        let not_executed = matches!(
            &error,
            RuntimeStoreActorTransportError::Closed { .. }
                | RuntimeStoreActorTransportError::QueueTimeout { .. }
                | RuntimeStoreActorTransportError::InvalidRuntimeContext
        );
        let message = error.into_runtime_store_error().to_string();
        if not_executed {
            Self::not_executed(super::job::JobStoreOperation::Read, message)
        } else {
            Self::unconfirmed(super::job::JobStoreOperation::Read, message)
        }
    }
}

impl RuntimeStoreActor {
    pub fn start<S>(store: S) -> Result<Self, RuntimeStoreError>
    where
        S: RuntimeStoreActorBackend,
    {
        Self::start_inner(store, None)
    }

    /// Shares the host's accepted-work budget with other managed store paths.
    pub fn start_with_admission<S>(
        store: S,
        admission: Arc<Semaphore>,
    ) -> Result<Self, RuntimeStoreError>
    where
        S: RuntimeStoreActorBackend,
    {
        Self::start_inner(store, Some(admission))
    }

    fn start_inner<S>(
        store: S,
        admission: Option<Arc<Semaphore>>,
    ) -> Result<Self, RuntimeStoreError>
    where
        S: RuntimeStoreActorBackend,
    {
        let handle = tokio::runtime::Handle::try_current().map_err(|error| {
            RuntimeStoreError::ActorRuntimeUnavailable {
                message: format!("runtime store actor requires an active tokio runtime: {error}"),
            }
        })?;
        let (sender, receiver) = mpsc::channel(RUNTIME_STORE_ACTOR_CHANNEL_CAPACITY);
        let metrics = Arc::new(ActorMetrics::default());
        let (closed, completion) = watch::channel(None);
        let lifecycle = Arc::new(ActorLifecycle {
            stop: CancellationToken::new(),
            closed: completion,
        });
        let actor_stop = lifecycle.stop.clone();
        let actor_metrics = metrics.clone();
        handle.spawn(async move {
            let result = std::panic::AssertUnwindSafe(run_runtime_store_actor(
                store,
                receiver,
                actor_metrics,
                actor_stop,
            ))
            .catch_unwind()
            .await
            .map_err(|_| "runtime store actor panicked while draining".to_string());
            closed.send_replace(Some(result));
        });
        Ok(Self {
            sender,
            next_operation_id: Arc::new(AtomicU64::new(1)),
            metrics,
            lifecycle,
            admission: admission.map(|budget| ActorAdmission {
                budget,
                runtime: handle,
            }),
        })
    }

    pub fn resource_metrics(&self) -> RuntimeStoreActorResourceMetrics {
        RuntimeStoreActorResourceMetrics {
            accepting: !self.sender.is_closed(),
            admission_waiting: self.metrics.admission_waiting.load(Ordering::Relaxed),
            queue_capacity: self.sender.max_capacity(),
            queued: self.sender.max_capacity() - self.sender.capacity(),
            executing: self.metrics.executing.load(Ordering::Relaxed),
            started: self.metrics.started.load(Ordering::Relaxed),
            wait_ns: self.metrics.wait_ns.load(Ordering::Relaxed),
        }
    }

    /// Stop admission at receiver.close, then drain accepted SQL without cancelling it.
    /// The actor task and completion survive cancellation of any close waiter.
    pub async fn close(&self) -> Result<(), RuntimeStoreError> {
        self.lifecycle.stop.cancel();
        let mut closed = self.lifecycle.closed.clone();
        loop {
            if let Some(result) = closed.borrow().clone() {
                return result
                    .map_err(|message| RuntimeStoreError::ActorOperationJoinFailed { message });
            }
            closed
                .changed()
                .await
                .map_err(|_| RuntimeStoreError::ActorOperationJoinFailed {
                    message: "runtime store actor close completion unavailable".into(),
                })?;
        }
    }

    pub async fn save_checkpoint(
        &self,
        checkpoint: CheckpointRecord,
    ) -> Result<(), RuntimeStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::SaveCheckpoint {
                checkpoint,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn load_latest_checkpoint(
        &self,
        session_id: impl Into<String>,
    ) -> Result<Option<CheckpointRecord>, RuntimeStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LoadLatestCheckpoint {
                session_id: session_id.into(),
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn load_checkpoint_by_turn(
        &self,
        session_id: impl Into<String>,
        turn_id: impl Into<String>,
    ) -> Result<Option<CheckpointRecord>, RuntimeStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LoadCheckpointByTurn {
                session_id: session_id.into(),
                turn_id: turn_id.into(),
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn list_checkpoints(
        &self,
        session_id: impl Into<String>,
        limit: usize,
        offset: usize,
    ) -> Result<Vec<CheckpointRecord>, RuntimeStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ListCheckpoints {
                session_id: session_id.into(),
                limit,
                offset,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn list_waiting_runtime_job_checkpoints(
        &self,
        after: Option<RuntimeJobWaitCheckpointCursor>,
        limit: usize,
    ) -> Result<Vec<CheckpointRecord>, RuntimeStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ListWaitingRuntimeJobCheckpoints {
                after,
                limit,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn list_runtime_job_waiters(
        &self,
        source_job_id: Option<String>,
        after: Option<RuntimeJobWaiterCursor>,
        limit: usize,
    ) -> Result<Vec<RuntimeJobWaiter>, RuntimeStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ListRuntimeJobWaiters {
                source_job_id,
                after,
                limit,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn append_event(&self, event: RuntimeEvent) -> Result<(), RuntimeStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::AppendEvent {
                event,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn append_event_idempotent(
        &self,
        event: RuntimeEvent,
    ) -> Result<(), RuntimeStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::AppendEventIdempotent {
                event,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn list_events(
        &self,
        session_id: impl Into<String>,
        limit: usize,
        offset: usize,
    ) -> Result<Vec<RuntimeEvent>, RuntimeStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ListEvents {
                session_id: session_id.into(),
                limit,
                offset,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn save_wait_checkpoint(&self, req: SaveWaitCheckpointRequest) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::SaveWaitCheckpoint {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn consume_wait_checkpoint(
        &self,
        req: ConsumeWaitCheckpointRequest,
    ) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ConsumeWaitCheckpoint {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn commit_transcript_projection_async(
        &self,
        commit: TranscriptProjectionCommitV1,
    ) -> Result<TranscriptProjectionCommitDispositionV1, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::CommitTranscriptProjection {
                commit,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn load_transcript_projection_head_async(
        &self,
        session_id: impl Into<String>,
        projection_generation: impl Into<String>,
    ) -> Result<Option<TranscriptProjectionHeadV1>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LoadTranscriptProjectionHead {
                session_id: session_id.into(),
                projection_generation: projection_generation.into(),
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn load_current_transcript_projection_generation_async(
        &self,
        session_id: impl Into<String>,
    ) -> Result<Option<TranscriptProjectionCurrentGenerationV1>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LoadCurrentTranscriptProjectionGeneration {
                session_id: session_id.into(),
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn rotate_current_transcript_projection_generation_async(
        &self,
        rotation: TranscriptProjectionGenerationRotationV1,
    ) -> Result<TranscriptProjectionGenerationRotationDispositionV1, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::RotateCurrentTranscriptProjectionGeneration {
                rotation,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn load_transcript_page_async(
        &self,
        request: TranscriptPageReadRequestV1,
    ) -> Result<TranscriptPageReadResultV1, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LoadTranscriptPage {
                request,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn load_latest_transcript_checkpoint_async(
        &self,
        session_id: impl Into<String>,
        projection_generation: impl Into<String>,
        at_or_before_source_high_water: u64,
    ) -> Result<Option<TranscriptProjectionCheckpointV1>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LoadLatestTranscriptCheckpoint {
                session_id: session_id.into(),
                projection_generation: projection_generation.into(),
                at_or_before_source_high_water,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn load_latest_transcript_recovery_async(
        &self,
        session_id: impl Into<String>,
        projection_generation: impl Into<String>,
        at_or_before_source_high_water: u64,
    ) -> Result<Option<TranscriptProjectionRecoveryV1>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LoadLatestTranscriptRecovery {
                session_id: session_id.into(),
                projection_generation: projection_generation.into(),
                at_or_before_source_high_water,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn load_transcript_patches_async(
        &self,
        request: TranscriptPatchReadRequestV1,
    ) -> Result<TranscriptPatchReadResultV1, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LoadTranscriptPatches {
                request,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn load_transcript_resume_cursors_async(
        &self,
        session_id: impl Into<String>,
        projection_generation: impl Into<String>,
        at_or_before_source_high_water: u64,
    ) -> Result<Vec<TranscriptResumeCursorV1>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LoadTranscriptResumeCursors {
                session_id: session_id.into(),
                projection_generation: projection_generation.into(),
                at_or_before_source_high_water,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    async fn send<T, E>(
        &self,
        command: RuntimeStoreActorCommand,
        receiver: oneshot::Receiver<Result<T, E>>,
    ) -> Result<T, E>
    where
        E: RuntimeStoreActorReplyError,
    {
        let operation_id = self.next_operation_id.fetch_add(1, Ordering::Relaxed);
        let operation_kind = command.operation_kind();
        let meta = RuntimeStoreActorOperationMeta {
            waiting_since: Instant::now(),
            enqueued_at_ms: crate::runtime::contracts::current_timestamp_ms(),
            deadline_after_ms: None,
        };
        let closed = || {
            E::from_actor_transport(RuntimeStoreActorTransportError::Closed {
                operation_id: Some(operation_id),
                operation_kind: Some(operation_kind),
            })
        };
        let admission = self.acquire_admission().await.map_err(|()| closed())?;
        let envelope = RuntimeStoreActorEnvelope {
            meta,
            command,
            admission,
        };
        tokio::select! {
            biased;
            _ = self.lifecycle.stop.cancelled() => return Err(closed()),
            sent = self.sender.send(envelope) => sent.map_err(|_| closed())?,
        }
        receiver.await.map_err(|_| {
            E::from_actor_transport(RuntimeStoreActorTransportError::ResponseDropped {
                operation_id: Some(operation_id),
                operation_kind: Some(operation_kind),
            })
        })?
    }

    fn send_blocking<T, E, F>(&self, build_command: F) -> Result<T, E>
    where
        E: RuntimeStoreActorReplyError,
        F: FnOnce(RuntimeStoreActorReply<T, E>) -> RuntimeStoreActorCommand,
    {
        let runtime_flavor = tokio::runtime::Handle::try_current()
            .ok()
            .map(|handle| handle.runtime_flavor());
        if runtime_flavor == Some(tokio::runtime::RuntimeFlavor::CurrentThread) {
            return Err(E::from_actor_transport(
                RuntimeStoreActorTransportError::InvalidRuntimeContext,
            ));
        }

        let (reply, receiver) = std_mpsc::sync_channel(1);
        let command = build_command(RuntimeStoreActorReply::Sync(reply));
        let operation_id = self.next_operation_id.fetch_add(1, Ordering::Relaxed);
        let operation_kind = command.operation_kind();
        let meta = RuntimeStoreActorOperationMeta {
            waiting_since: Instant::now(),
            enqueued_at_ms: crate::runtime::contracts::current_timestamp_ms(),
            deadline_after_ms: Some(RUNTIME_STORE_ACTOR_SYNC_TIMEOUT_MS),
        };
        let wait_for_reply = || {
            let deadline = Instant::now() + RUNTIME_STORE_ACTOR_SYNC_TIMEOUT;
            let admission = if let Some(admission) = &self.admission {
                admission.runtime.block_on(async {
                    tokio::time::timeout_at(deadline.into(), self.acquire_admission())
                        .await
                        .map_err(|_| {
                            E::from_actor_transport(RuntimeStoreActorTransportError::QueueTimeout {
                                operation_id,
                                operation_kind,
                            })
                        })?
                        .map_err(|()| {
                            E::from_actor_transport(RuntimeStoreActorTransportError::Closed {
                                operation_id: Some(operation_id),
                                operation_kind: Some(operation_kind),
                            })
                        })
                })?
            } else {
                None
            };
            let mut envelope = RuntimeStoreActorEnvelope {
                meta,
                command,
                admission,
            };
            loop {
                if self.lifecycle.stop.is_cancelled() {
                    return Err(E::from_actor_transport(
                        RuntimeStoreActorTransportError::Closed {
                            operation_id: Some(operation_id),
                            operation_kind: Some(operation_kind),
                        },
                    ));
                }
                match self.sender.try_send(envelope) {
                    Ok(()) => break,
                    Err(mpsc::error::TrySendError::Full(returned)) => {
                        envelope = returned;
                        if Instant::now() >= deadline {
                            return Err(E::from_actor_transport(
                                RuntimeStoreActorTransportError::QueueTimeout {
                                    operation_id,
                                    operation_kind,
                                },
                            ));
                        }
                        std::thread::sleep(Duration::from_millis(1));
                    }
                    Err(mpsc::error::TrySendError::Closed(_)) => {
                        return Err(E::from_actor_transport(
                            RuntimeStoreActorTransportError::Closed {
                                operation_id: Some(operation_id),
                                operation_kind: Some(operation_kind),
                            },
                        ));
                    }
                }
            }

            receiver
                .recv_timeout(deadline.saturating_duration_since(Instant::now()))
                .map_err(|error| match error {
                    std_mpsc::RecvTimeoutError::Timeout => {
                        E::from_actor_transport(RuntimeStoreActorTransportError::OperationTimeout {
                            operation_id,
                            operation_kind,
                        })
                    }
                    std_mpsc::RecvTimeoutError::Disconnected => {
                        E::from_actor_transport(RuntimeStoreActorTransportError::ResponseDropped {
                            operation_id: Some(operation_id),
                            operation_kind: Some(operation_kind),
                        })
                    }
                })
        };
        let reply = if runtime_flavor == Some(tokio::runtime::RuntimeFlavor::MultiThread) {
            tokio::task::block_in_place(wait_for_reply)
        } else {
            wait_for_reply()
        };
        reply?
    }

    async fn acquire_admission(&self) -> Result<Option<OwnedSemaphorePermit>, ()> {
        if self.lifecycle.stop.is_cancelled() || self.sender.is_closed() {
            return Err(());
        }
        let Some(admission) = &self.admission else {
            return Ok(None);
        };
        self.metrics
            .admission_waiting
            .fetch_add(1, Ordering::Relaxed);
        let _waiting = ActorAdmissionWaiting(self.metrics.clone());
        tokio::select! {
            biased;
            _ = self.lifecycle.stop.cancelled() => Err(()),
            permit = admission.budget.clone().acquire_owned() => permit.map(Some).map_err(|_| ()),
        }
    }
}

impl RuntimeStore for RuntimeStoreActor {
    fn list_runtime_job_waiters(
        &self,
        source_job_id: Option<&str>,
        after: Option<&RuntimeJobWaiterCursor>,
        limit: usize,
    ) -> Result<Vec<RuntimeJobWaiter>, RuntimeStoreError> {
        let source_job_id = source_job_id.map(str::to_string);
        let after = after.cloned();
        self.send_blocking(|reply| RuntimeStoreActorCommand::ListRuntimeJobWaiters {
            source_job_id,
            after,
            limit,
            reply,
        })
    }
    fn save_checkpoint(&self, checkpoint: CheckpointRecord) -> Result<(), RuntimeStoreError> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::SaveCheckpoint { checkpoint, reply })
    }

    fn load_latest_checkpoint(
        &self,
        session_id: &str,
    ) -> Result<Option<CheckpointRecord>, RuntimeStoreError> {
        let session_id = session_id.to_string();
        self.send_blocking(|reply| RuntimeStoreActorCommand::LoadLatestCheckpoint {
            session_id,
            reply,
        })
    }

    fn load_question_checkpoint(
        &self,
        session_id: &str,
        agent_run_id: &str,
    ) -> Result<Option<CheckpointRecord>, RuntimeStoreError> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::LoadQuestionCheckpoint {
            session_id: session_id.to_owned(),
            agent_run_id: agent_run_id.to_owned(),
            reply,
        })
    }

    fn load_checkpoint_by_turn(
        &self,
        session_id: &str,
        turn_id: &str,
    ) -> Result<Option<CheckpointRecord>, RuntimeStoreError> {
        let session_id = session_id.to_string();
        let turn_id = turn_id.to_string();
        self.send_blocking(|reply| RuntimeStoreActorCommand::LoadCheckpointByTurn {
            session_id,
            turn_id,
            reply,
        })
    }

    fn list_checkpoints(
        &self,
        session_id: &str,
        limit: usize,
        offset: usize,
    ) -> Result<Vec<CheckpointRecord>, RuntimeStoreError> {
        let session_id = session_id.to_string();
        self.send_blocking(|reply| RuntimeStoreActorCommand::ListCheckpoints {
            session_id,
            limit,
            offset,
            reply,
        })
    }

    fn list_waiting_runtime_job_checkpoints(
        &self,
        after: Option<&RuntimeJobWaitCheckpointCursor>,
        limit: usize,
    ) -> Result<Vec<CheckpointRecord>, RuntimeStoreError> {
        let after = after.cloned();
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::ListWaitingRuntimeJobCheckpoints {
                after,
                limit,
                reply,
            },
        )
    }

    fn append_event(&self, event: RuntimeEvent) -> Result<(), RuntimeStoreError> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::AppendEvent { event, reply })
    }

    fn append_event_idempotent(&self, event: RuntimeEvent) -> Result<(), RuntimeStoreError> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::AppendEventIdempotent { event, reply })
    }

    fn list_events(
        &self,
        session_id: &str,
        limit: usize,
        offset: usize,
    ) -> Result<Vec<RuntimeEvent>, RuntimeStoreError> {
        let session_id = session_id.to_string();
        self.send_blocking(|reply| RuntimeStoreActorCommand::ListEvents {
            session_id,
            limit,
            offset,
            reply,
        })
    }
}

impl TranscriptProjectionStorePort for RuntimeStoreActor {
    fn commit_transcript_projection(
        &self,
        commit: TranscriptProjectionCommitV1,
    ) -> Result<TranscriptProjectionCommitDispositionV1, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::CommitTranscriptProjection { commit, reply },
        )
    }

    fn load_transcript_projection_head(
        &self,
        session_id: &str,
        projection_generation: &str,
    ) -> Result<Option<TranscriptProjectionHeadV1>, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::LoadTranscriptProjectionHead {
                session_id: session_id.to_string(),
                projection_generation: projection_generation.to_string(),
                reply,
            },
        )
    }

    fn load_transcript_page(
        &self,
        request: TranscriptPageReadRequestV1,
    ) -> Result<TranscriptPageReadResultV1, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::LoadTranscriptPage { request, reply })
    }

    fn load_latest_transcript_checkpoint(
        &self,
        session_id: &str,
        projection_generation: &str,
        at_or_before_source_high_water: u64,
    ) -> Result<Option<TranscriptProjectionCheckpointV1>, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::LoadLatestTranscriptCheckpoint {
                session_id: session_id.to_string(),
                projection_generation: projection_generation.to_string(),
                at_or_before_source_high_water,
                reply,
            },
        )
    }

    fn load_latest_transcript_recovery(
        &self,
        session_id: &str,
        projection_generation: &str,
        at_or_before_source_high_water: u64,
    ) -> Result<Option<TranscriptProjectionRecoveryV1>, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::LoadLatestTranscriptRecovery {
                session_id: session_id.to_string(),
                projection_generation: projection_generation.to_string(),
                at_or_before_source_high_water,
                reply,
            },
        )
    }

    fn load_transcript_patches(
        &self,
        request: TranscriptPatchReadRequestV1,
    ) -> Result<TranscriptPatchReadResultV1, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::LoadTranscriptPatches {
            request,
            reply,
        })
    }

    fn load_transcript_resume_cursors(
        &self,
        session_id: &str,
        projection_generation: &str,
        at_or_before_source_high_water: u64,
    ) -> Result<Vec<TranscriptResumeCursorV1>, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::LoadTranscriptResumeCursors {
                session_id: session_id.to_string(),
                projection_generation: projection_generation.to_string(),
                at_or_before_source_high_water,
                reply,
            },
        )
    }
}

impl TranscriptProjectionGenerationStorePortV1 for RuntimeStoreActor {
    fn load_current_transcript_projection_generation(
        &self,
        session_id: &str,
    ) -> Result<Option<TranscriptProjectionCurrentGenerationV1>, String> {
        self.send_blocking(|reply| {
            RuntimeStoreActorCommand::LoadCurrentTranscriptProjectionGeneration {
                session_id: session_id.to_string(),
                reply,
            }
        })
    }

    fn rotate_current_transcript_projection_generation(
        &self,
        rotation: TranscriptProjectionGenerationRotationV1,
    ) -> Result<TranscriptProjectionGenerationRotationDispositionV1, String> {
        self.send_blocking(|reply| {
            RuntimeStoreActorCommand::RotateCurrentTranscriptProjectionGeneration {
                rotation,
                reply,
            }
        })
    }
}

impl RuntimeJobStorePort for RuntimeStoreActor {
    fn schedule_runtime_job(
        &self,
        req: ScheduleRuntimeJobRequest,
    ) -> Result<ScheduleRuntimeJobResult, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::ScheduleRuntimeJob { req, reply })
    }

    fn get_runtime_job(&self, job_id: &str) -> Result<Option<RuntimeJobRecord>, String> {
        let job_id = job_id.to_string();
        self.send_blocking(|reply| RuntimeStoreActorCommand::GetRuntimeJob { job_id, reply })
    }

    fn list_runtime_jobs(
        &self,
        req: ListRuntimeJobsRequest,
    ) -> Result<Vec<RuntimeJobRecord>, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::ListRuntimeJobs { req, reply })
    }

    fn list_cancellable_subagent_job_ids(
        &self,
        scope: ParentRunSubagentScope,
    ) -> Result<Vec<String>, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::ListCancellableSubagentJobs { scope, reply },
        )
    }

    fn claim_due_runtime_jobs(
        &self,
        req: ClaimDueRuntimeJobsRequest,
    ) -> Result<Vec<RuntimeJobRecord>, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::ClaimDueRuntimeJobs { req, reply })
    }

    fn start_runtime_job(&self, req: StartRuntimeJobRequest) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::StartRuntimeJob { req, reply })
    }

    fn renew_runtime_job_lease(&self, req: RenewRuntimeJobLeaseRequest) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::RenewRuntimeJobLease { req, reply })
    }

    fn yield_runtime_job(&self, req: YieldRuntimeJobRequest) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::YieldRuntimeJob { req, reply })
    }

    fn wake_runtime_job(
        &self,
        req: WakeRuntimeJobRequest,
    ) -> Result<WakeRuntimeJobDisposition, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::WakeRuntimeJob { req, reply })
    }

    fn complete_runtime_job(&self, req: CompleteRuntimeJobRequest) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::CompleteRuntimeJob { req, reply })
    }

    fn fail_runtime_job(&self, req: FailRuntimeJobRequest) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::FailRuntimeJob { req, reply })
    }

    fn cancel_runtime_job(&self, req: CancelRuntimeJobRequest) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::CancelRuntimeJob { req, reply })
    }

    fn request_subagent_job_cancellation(
        &self,
        req: RequestSubagentJobCancellation,
    ) -> Result<SubagentJobCancellationReceipt, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::RequestSubagentJobCancellation { req, reply },
        )
    }

    fn subagent_job_cancellation_requested(&self, job_id: &str) -> Result<bool, String> {
        let job_id = job_id.to_owned();
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::SubagentJobCancellationRequested { job_id, reply },
        )
    }

    fn reclaim_expired_runtime_job_leases(&self, now_ms: TimestampMs) -> Result<usize, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::ReclaimExpiredRuntimeJobLeases { now_ms, reply },
        )
    }
}

impl DeadLetterStorePort for RuntimeStoreActor {
    fn create_dead_letter(
        &self,
        req: CreateDeadLetterRequest,
    ) -> Result<CreateDeadLetterResult, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::CreateDeadLetter { req, reply })
    }

    fn get_dead_letter(&self, dead_letter_id: &str) -> Result<Option<DeadLetterRecord>, String> {
        let dead_letter_id = dead_letter_id.to_string();
        self.send_blocking(|reply| RuntimeStoreActorCommand::GetDeadLetter {
            dead_letter_id,
            reply,
        })
    }

    fn list_dead_letters(
        &self,
        req: ListDeadLettersRequest,
    ) -> Result<Vec<DeadLetterRecord>, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::ListDeadLetters { req, reply })
    }

    fn mark_dead_letter_replaying(
        &self,
        req: MarkDeadLetterReplayingRequest,
    ) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::MarkDeadLetterReplaying { req, reply })
    }

    fn mark_dead_letter_replayed(&self, req: MarkDeadLetterReplayedRequest) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::MarkDeadLetterReplayed { req, reply })
    }

    fn replay_dead_letter(
        &self,
        req: ReplayDeadLetterRequest,
    ) -> Result<ReplayDeadLetterResult, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::ReplayDeadLetter { req, reply })
    }

    fn dismiss_dead_letter(&self, req: DismissDeadLetterRequest) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::DismissDeadLetter { req, reply })
    }
}

impl ExternalContextStorePort for RuntimeStoreActor {
    fn upsert_external_context_object(&self, object: ExternalContextObject) -> Result<(), String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::UpsertExternalContextObject { object, reply },
        )
    }

    fn load_external_context_object(
        &self,
        object_id: &str,
    ) -> Result<Option<ExternalContextObject>, String> {
        self.load_external_context_object_for_job(object_id)
            .map_err(|error| error.to_string())
    }

    fn load_external_context_object_for_job(
        &self,
        object_id: &str,
    ) -> Result<Option<ExternalContextObject>, super::job::JobStoreError> {
        let object_id = object_id.to_string();
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::LoadExternalContextObject { object_id, reply },
        )
    }

    fn link_external_context_object(&self, link: ExternalContextObjectLink) -> Result<(), String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::LinkExternalContextObject { link, reply },
        )
    }

    fn load_external_context_object_link(
        &self,
        session_id: &str,
        object_id: &str,
        turn_id: &str,
        tool_call_id: &str,
    ) -> Result<Option<ExternalContextObjectLink>, String> {
        let session_id = session_id.to_string();
        let object_id = object_id.to_string();
        let turn_id = turn_id.to_string();
        let tool_call_id = tool_call_id.to_string();
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::LoadExternalContextObjectLink {
                session_id,
                object_id,
                turn_id,
                tool_call_id,
                reply,
            },
        )
    }

    fn list_external_context_objects(
        &self,
        req: ListExternalContextObjectsRequest,
    ) -> Result<Vec<ExternalContextObjectIndexEntry>, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::ListExternalContextObjects { req, reply },
        )
    }
}

impl ResourceClaimStorePort for RuntimeStoreActor {
    fn acquire_resource_claim(
        &self,
        req: AcquireResourceClaimRequest,
    ) -> Result<AcquireResourceClaimResult, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::AcquireResourceClaim { req, reply })
    }

    fn get_resource_claim(
        &self,
        resource_kind: &str,
        resource_key: &str,
    ) -> Result<Option<ResourceClaimRecord>, String> {
        let resource_kind = resource_kind.to_string();
        let resource_key = resource_key.to_string();
        self.send_blocking(|reply| RuntimeStoreActorCommand::GetResourceClaim {
            resource_kind,
            resource_key,
            reply,
        })
    }

    fn release_resource_claim(&self, req: ReleaseResourceClaimRequest) -> Result<bool, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::ReleaseResourceClaim { req, reply })
    }

    fn reclaim_expired_resource_claims(&self, now_ms: TimestampMs) -> Result<usize, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::ReclaimExpiredResourceClaims { now_ms, reply },
        )
    }
}

impl RuntimeStoreTransactionPort for RuntimeStoreActor {
    fn save_wait_checkpoint(&self, req: SaveWaitCheckpointRequest) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::SaveWaitCheckpoint { req, reply })
    }

    fn consume_wait_checkpoint(&self, req: ConsumeWaitCheckpointRequest) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::ConsumeWaitCheckpoint { req, reply })
    }

    fn upsert_external_context_and_schedule_job(
        &self,
        req: UpsertExternalContextAndScheduleJobRequest,
    ) -> Result<ScheduleRuntimeJobResult, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::UpsertExternalContextAndScheduleJob { req, reply },
        )
    }

    fn upsert_external_context_link_and_complete_job(
        &self,
        req: UpsertExternalContextLinkAndCompleteJobRequest,
    ) -> Result<(), String> {
        self.send_blocking(|reply| {
            RuntimeStoreActorCommand::UpsertExternalContextLinkAndCompleteJob { req, reply }
        })
    }

    fn create_dead_letter_and_fail_job(
        &self,
        req: CreateDeadLetterAndFailJobRequest,
    ) -> Result<CreateDeadLetterResult, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::CreateDeadLetterAndFailJob { req, reply },
        )
    }
}

impl RuntimeStoreActor {
    pub async fn upsert_external_context_link_and_complete_job(
        &self,
        req: UpsertExternalContextLinkAndCompleteJobRequest,
    ) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::UpsertExternalContextLinkAndCompleteJob {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }
}

impl AgentRuntimeSnapshotStorePort for RuntimeStoreActor {
    fn save_prepared_agent_runtime_snapshot(
        &self,
        prepared: crate::session::history::SessionSnapshotWriteV1,
        updated_at_ms: i64,
    ) -> Result<crate::session::state::SessionStateSnapshot, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::SavePreparedAgentRuntimeSnapshot {
                prepared,
                updated_at_ms,
                reply,
            },
        )
    }

    fn load_session_history_page(
        &self,
        session_id: &str,
        before_position: Option<u64>,
        limit: usize,
        selection: crate::session::history::SessionHistorySelectionV1,
    ) -> Result<Vec<crate::session::history::SessionHistoryRecordV1>, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::LoadSessionHistoryPage {
            session_id: session_id.into(),
            before_position,
            limit,
            selection,
            reply,
        })
    }

    fn save_model_input_image(
        &self,
        session_id: &str,
        content_digest: &str,
        bytes: &[u8],
    ) -> Result<(), String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::SaveModelInputImage {
            session_id: session_id.into(),
            content_digest: content_digest.into(),
            bytes: bytes.into(),
            reply,
        })
    }

    fn load_model_input_image(
        &self,
        session_id: &str,
        content_digest: &str,
    ) -> Result<Option<Vec<u8>>, String> {
        self.send_blocking(|reply| RuntimeStoreActorCommand::LoadModelInputImage {
            session_id: session_id.into(),
            content_digest: content_digest.into(),
            reply,
        })
    }

    fn compare_and_save_agent_runtime_snapshot(
        &self,
        session_id: &str,
        expected_snapshot: Option<&str>,
        snapshot_json: &str,
        updated_at_ms: i64,
    ) -> Result<bool, String> {
        self.send_blocking(
            |reply| RuntimeStoreActorCommand::CompareAndSaveAgentRuntimeSnapshot {
                session_id: session_id.to_string(),
                expected_snapshot: expected_snapshot.map(str::to_string),
                snapshot_json: snapshot_json.to_string(),
                updated_at_ms,
                reply,
            },
        )
    }

    fn load_agent_runtime_snapshot(&self, session_id: &str) -> Result<Option<String>, String> {
        let session_id = session_id.to_string();
        self.send_blocking(|reply| RuntimeStoreActorCommand::LoadAgentRuntimeSnapshot {
            session_id,
            reply,
        })
    }

    fn save_agent_runtime_snapshot(
        &self,
        session_id: &str,
        snapshot_json: &str,
        updated_at_ms: i64,
    ) -> Result<(), String> {
        let session_id = session_id.to_string();
        let snapshot_json = snapshot_json.to_string();
        self.send_blocking(|reply| RuntimeStoreActorCommand::SaveAgentRuntimeSnapshot {
            session_id,
            snapshot_json,
            updated_at_ms,
            reply,
        })
    }
}

impl SessionDataStorePort for RuntimeStoreActor {
    fn delete_session_data(&self, session_id: &str) -> Result<(), String> {
        let session_id = session_id.to_string();
        self.send_blocking(|reply| RuntimeStoreActorCommand::DeleteSessionData {
            session_id,
            reply,
        })
    }
}

impl RuntimeStoreActor {
    pub async fn schedule_runtime_job(
        &self,
        req: ScheduleRuntimeJobRequest,
    ) -> Result<ScheduleRuntimeJobResult, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ScheduleRuntimeJob {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn get_runtime_job(&self, job_id: &str) -> Result<Option<RuntimeJobRecord>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::GetRuntimeJob {
                job_id: job_id.to_string(),
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn list_runtime_jobs(
        &self,
        req: ListRuntimeJobsRequest,
    ) -> Result<Vec<RuntimeJobRecord>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ListRuntimeJobs {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    async fn list_cancellable_subagent_job_ids(
        &self,
        scope: ParentRunSubagentScope,
    ) -> Result<Vec<String>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ListCancellableSubagentJobs {
                scope,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn claim_due_runtime_jobs(
        &self,
        req: ClaimDueRuntimeJobsRequest,
    ) -> Result<Vec<RuntimeJobRecord>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ClaimDueRuntimeJobs {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn start_runtime_job(&self, req: StartRuntimeJobRequest) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::StartRuntimeJob {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn renew_runtime_job_lease(
        &self,
        req: RenewRuntimeJobLeaseRequest,
    ) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::RenewRuntimeJobLease {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn yield_runtime_job(&self, req: YieldRuntimeJobRequest) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::YieldRuntimeJob {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn wake_runtime_job(
        &self,
        req: WakeRuntimeJobRequest,
    ) -> Result<WakeRuntimeJobDisposition, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::WakeRuntimeJob {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn complete_runtime_job(&self, req: CompleteRuntimeJobRequest) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::CompleteRuntimeJob {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn fail_runtime_job(&self, req: FailRuntimeJobRequest) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::FailRuntimeJob {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn cancel_runtime_job(&self, req: CancelRuntimeJobRequest) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::CancelRuntimeJob {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn reclaim_expired_runtime_job_leases(
        &self,
        now_ms: TimestampMs,
    ) -> Result<usize, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ReclaimExpiredRuntimeJobLeases {
                now_ms,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }
}

impl RuntimeStoreActor {
    pub async fn create_dead_letter(
        &self,
        req: CreateDeadLetterRequest,
    ) -> Result<CreateDeadLetterResult, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::CreateDeadLetter {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn get_dead_letter(
        &self,
        dead_letter_id: &str,
    ) -> Result<Option<DeadLetterRecord>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::GetDeadLetter {
                dead_letter_id: dead_letter_id.to_string(),
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn list_dead_letters(
        &self,
        req: ListDeadLettersRequest,
    ) -> Result<Vec<DeadLetterRecord>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ListDeadLetters {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn mark_dead_letter_replaying(
        &self,
        req: MarkDeadLetterReplayingRequest,
    ) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::MarkDeadLetterReplaying {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn mark_dead_letter_replayed(
        &self,
        req: MarkDeadLetterReplayedRequest,
    ) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::MarkDeadLetterReplayed {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn replay_dead_letter(
        &self,
        req: ReplayDeadLetterRequest,
    ) -> Result<ReplayDeadLetterResult, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ReplayDeadLetter {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn dismiss_dead_letter(&self, req: DismissDeadLetterRequest) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::DismissDeadLetter {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }
}

impl RuntimeStoreActor {
    pub async fn upsert_external_context_object(
        &self,
        object: ExternalContextObject,
    ) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::UpsertExternalContextObject {
                object,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn load_external_context_object(
        &self,
        object_id: &str,
    ) -> Result<Option<ExternalContextObject>, String> {
        self.load_job_external_context_object(object_id)
            .await
            .map_err(|error| error.to_string())
    }

    async fn load_job_external_context_object(
        &self,
        object_id: &str,
    ) -> Result<Option<ExternalContextObject>, super::job::JobStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LoadExternalContextObject {
                object_id: object_id.to_string(),
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn link_external_context_object(
        &self,
        link: ExternalContextObjectLink,
    ) -> Result<(), String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::LinkExternalContextObject {
                link,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }

    pub async fn list_external_context_objects(
        &self,
        req: ListExternalContextObjectsRequest,
    ) -> Result<Vec<ExternalContextObjectIndexEntry>, String> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::ListExternalContextObjects {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
    }
}

enum RuntimeStoreActorCommand {
    SaveModelInputImage {
        session_id: String,
        content_digest: String,
        bytes: Vec<u8>,
        reply: RuntimeStoreActorReply<()>,
    },
    LoadModelInputImage {
        session_id: String,
        content_digest: String,
        reply: RuntimeStoreActorReply<Option<Vec<u8>>>,
    },
    SaveWaitCheckpoint {
        req: SaveWaitCheckpointRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    ConsumeWaitCheckpoint {
        req: ConsumeWaitCheckpointRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    SaveCheckpoint {
        checkpoint: CheckpointRecord,
        reply: RuntimeStoreActorReply<(), RuntimeStoreError>,
    },
    LoadLatestCheckpoint {
        session_id: String,
        reply: RuntimeStoreActorReply<Option<CheckpointRecord>, RuntimeStoreError>,
    },
    LoadQuestionCheckpoint {
        session_id: String,
        agent_run_id: String,
        reply: RuntimeStoreActorReply<Option<CheckpointRecord>, RuntimeStoreError>,
    },
    LoadCheckpointByTurn {
        session_id: String,
        turn_id: String,
        reply: RuntimeStoreActorReply<Option<CheckpointRecord>, RuntimeStoreError>,
    },
    ListCheckpoints {
        session_id: String,
        limit: usize,
        offset: usize,
        reply: RuntimeStoreActorReply<Vec<CheckpointRecord>, RuntimeStoreError>,
    },
    ListWaitingRuntimeJobCheckpoints {
        after: Option<RuntimeJobWaitCheckpointCursor>,
        limit: usize,
        reply: RuntimeStoreActorReply<Vec<CheckpointRecord>, RuntimeStoreError>,
    },
    ListRuntimeJobWaiters {
        source_job_id: Option<String>,
        after: Option<RuntimeJobWaiterCursor>,
        limit: usize,
        reply: RuntimeStoreActorReply<Vec<RuntimeJobWaiter>, RuntimeStoreError>,
    },
    AppendEvent {
        event: RuntimeEvent,
        reply: RuntimeStoreActorReply<(), RuntimeStoreError>,
    },
    AppendEventIdempotent {
        event: RuntimeEvent,
        reply: RuntimeStoreActorReply<(), RuntimeStoreError>,
    },
    ListEvents {
        session_id: String,
        limit: usize,
        offset: usize,
        reply: RuntimeStoreActorReply<Vec<RuntimeEvent>, RuntimeStoreError>,
    },
    ScheduleRuntimeJob {
        req: ScheduleRuntimeJobRequest,
        reply: RuntimeStoreActorReply<ScheduleRuntimeJobResult>,
    },
    GetRuntimeJob {
        job_id: String,
        reply: RuntimeStoreActorReply<Option<RuntimeJobRecord>>,
    },
    ListRuntimeJobs {
        req: ListRuntimeJobsRequest,
        reply: RuntimeStoreActorReply<Vec<RuntimeJobRecord>>,
    },
    ListCancellableSubagentJobs {
        scope: ParentRunSubagentScope,
        reply: RuntimeStoreActorReply<Vec<String>>,
    },
    ClaimDueRuntimeJobs {
        req: ClaimDueRuntimeJobsRequest,
        reply: RuntimeStoreActorReply<Vec<RuntimeJobRecord>>,
    },
    StartRuntimeJob {
        req: StartRuntimeJobRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    RenewRuntimeJobLease {
        req: RenewRuntimeJobLeaseRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    YieldRuntimeJob {
        req: YieldRuntimeJobRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    WakeRuntimeJob {
        req: WakeRuntimeJobRequest,
        reply: RuntimeStoreActorReply<WakeRuntimeJobDisposition>,
    },
    CompleteRuntimeJob {
        req: CompleteRuntimeJobRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    FailRuntimeJob {
        req: FailRuntimeJobRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    CancelRuntimeJob {
        req: CancelRuntimeJobRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    RequestSubagentJobCancellation {
        req: RequestSubagentJobCancellation,
        reply: RuntimeStoreActorReply<SubagentJobCancellationReceipt>,
    },
    SubagentJobCancellationRequested {
        job_id: String,
        reply: RuntimeStoreActorReply<bool>,
    },
    ReclaimExpiredRuntimeJobLeases {
        now_ms: TimestampMs,
        reply: RuntimeStoreActorReply<usize>,
    },
    CreateDeadLetter {
        req: CreateDeadLetterRequest,
        reply: RuntimeStoreActorReply<CreateDeadLetterResult>,
    },
    GetDeadLetter {
        dead_letter_id: String,
        reply: RuntimeStoreActorReply<Option<DeadLetterRecord>>,
    },
    ListDeadLetters {
        req: ListDeadLettersRequest,
        reply: RuntimeStoreActorReply<Vec<DeadLetterRecord>>,
    },
    MarkDeadLetterReplaying {
        req: MarkDeadLetterReplayingRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    MarkDeadLetterReplayed {
        req: MarkDeadLetterReplayedRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    ReplayDeadLetter {
        req: ReplayDeadLetterRequest,
        reply: RuntimeStoreActorReply<ReplayDeadLetterResult>,
    },
    DismissDeadLetter {
        req: DismissDeadLetterRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    UpsertExternalContextObject {
        object: ExternalContextObject,
        reply: RuntimeStoreActorReply<()>,
    },
    LoadExternalContextObject {
        object_id: String,
        reply: RuntimeStoreActorReply<Option<ExternalContextObject>, super::job::JobStoreError>,
    },
    LinkExternalContextObject {
        link: ExternalContextObjectLink,
        reply: RuntimeStoreActorReply<()>,
    },
    LoadExternalContextObjectLink {
        session_id: String,
        object_id: String,
        turn_id: String,
        tool_call_id: String,
        reply: RuntimeStoreActorReply<Option<ExternalContextObjectLink>>,
    },
    ListExternalContextObjects {
        req: ListExternalContextObjectsRequest,
        reply: RuntimeStoreActorReply<Vec<ExternalContextObjectIndexEntry>>,
    },
    AcquireResourceClaim {
        req: AcquireResourceClaimRequest,
        reply: RuntimeStoreActorReply<AcquireResourceClaimResult>,
    },
    GetResourceClaim {
        resource_kind: String,
        resource_key: String,
        reply: RuntimeStoreActorReply<Option<ResourceClaimRecord>>,
    },
    ReleaseResourceClaim {
        req: ReleaseResourceClaimRequest,
        reply: RuntimeStoreActorReply<bool>,
    },
    ReclaimExpiredResourceClaims {
        now_ms: TimestampMs,
        reply: RuntimeStoreActorReply<usize>,
    },
    UpsertExternalContextAndScheduleJob {
        req: UpsertExternalContextAndScheduleJobRequest,
        reply: RuntimeStoreActorReply<ScheduleRuntimeJobResult>,
    },
    UpsertExternalContextLinkAndCompleteJob {
        req: UpsertExternalContextLinkAndCompleteJobRequest,
        reply: RuntimeStoreActorReply<()>,
    },
    CreateDeadLetterAndFailJob {
        req: CreateDeadLetterAndFailJobRequest,
        reply: RuntimeStoreActorReply<CreateDeadLetterResult>,
    },
    LoadAgentRuntimeSnapshot {
        session_id: String,
        reply: RuntimeStoreActorReply<Option<String>>,
    },
    LoadSessionHistoryPage {
        session_id: String,
        before_position: Option<u64>,
        limit: usize,
        selection: crate::session::history::SessionHistorySelectionV1,
        reply: RuntimeStoreActorReply<Vec<crate::session::history::SessionHistoryRecordV1>>,
    },
    CompareAndSaveAgentRuntimeSnapshot {
        session_id: String,
        expected_snapshot: Option<String>,
        snapshot_json: String,
        updated_at_ms: i64,
        reply: RuntimeStoreActorReply<bool>,
    },
    SaveAgentRuntimeSnapshot {
        session_id: String,
        snapshot_json: String,
        updated_at_ms: i64,
        reply: RuntimeStoreActorReply<()>,
    },
    SavePreparedAgentRuntimeSnapshot {
        prepared: crate::session::history::SessionSnapshotWriteV1,
        updated_at_ms: i64,
        reply: RuntimeStoreActorReply<crate::session::state::SessionStateSnapshot>,
    },
    DeleteSessionData {
        session_id: String,
        reply: RuntimeStoreActorReply<()>,
    },
    CommitTranscriptProjection {
        commit: TranscriptProjectionCommitV1,
        reply: RuntimeStoreActorReply<TranscriptProjectionCommitDispositionV1>,
    },
    LoadTranscriptProjectionHead {
        session_id: String,
        projection_generation: String,
        reply: RuntimeStoreActorReply<Option<TranscriptProjectionHeadV1>>,
    },
    LoadCurrentTranscriptProjectionGeneration {
        session_id: String,
        reply: RuntimeStoreActorReply<Option<TranscriptProjectionCurrentGenerationV1>>,
    },
    RotateCurrentTranscriptProjectionGeneration {
        rotation: TranscriptProjectionGenerationRotationV1,
        reply: RuntimeStoreActorReply<TranscriptProjectionGenerationRotationDispositionV1>,
    },
    LoadTranscriptPage {
        request: TranscriptPageReadRequestV1,
        reply: RuntimeStoreActorReply<TranscriptPageReadResultV1>,
    },
    LoadLatestTranscriptCheckpoint {
        session_id: String,
        projection_generation: String,
        at_or_before_source_high_water: u64,
        reply: RuntimeStoreActorReply<Option<TranscriptProjectionCheckpointV1>>,
    },
    LoadLatestTranscriptRecovery {
        session_id: String,
        projection_generation: String,
        at_or_before_source_high_water: u64,
        reply: RuntimeStoreActorReply<Option<TranscriptProjectionRecoveryV1>>,
    },
    LoadTranscriptPatches {
        request: TranscriptPatchReadRequestV1,
        reply: RuntimeStoreActorReply<TranscriptPatchReadResultV1>,
    },
    LoadTranscriptResumeCursors {
        session_id: String,
        projection_generation: String,
        at_or_before_source_high_water: u64,
        reply: RuntimeStoreActorReply<Vec<TranscriptResumeCursorV1>>,
    },
}

impl RuntimeStoreActorCommand {
    fn operation_kind(&self) -> &'static str {
        match self {
            Self::SaveWaitCheckpoint { .. } => "save_wait_checkpoint",
            Self::ConsumeWaitCheckpoint { .. } => "consume_wait_checkpoint",
            Self::SaveCheckpoint { .. } => "save_checkpoint",
            Self::LoadLatestCheckpoint { .. } => "load_latest_checkpoint",
            Self::LoadQuestionCheckpoint { .. } => "load_question_checkpoint",
            Self::LoadCheckpointByTurn { .. } => "load_checkpoint_by_turn",
            Self::ListCheckpoints { .. } => "list_checkpoints",
            Self::ListWaitingRuntimeJobCheckpoints { .. } => "list_waiting_runtime_job_checkpoints",
            Self::ListRuntimeJobWaiters { .. } => "list_runtime_job_waiters",
            Self::AppendEvent { .. } => "append_event",
            Self::AppendEventIdempotent { .. } => "append_event_idempotent",
            Self::ListEvents { .. } => "list_events",
            Self::ScheduleRuntimeJob { .. } => "schedule_runtime_job",
            Self::GetRuntimeJob { .. } => "get_runtime_job",
            Self::ListRuntimeJobs { .. } => "list_runtime_jobs",
            Self::ListCancellableSubagentJobs { .. } => "list_cancellable_subagent_job_ids",
            Self::ClaimDueRuntimeJobs { .. } => "claim_due_runtime_jobs",
            Self::StartRuntimeJob { .. } => "start_runtime_job",
            Self::RenewRuntimeJobLease { .. } => "renew_runtime_job_lease",
            Self::YieldRuntimeJob { .. } => "yield_runtime_job",
            Self::WakeRuntimeJob { .. } => "wake_runtime_job",
            Self::CompleteRuntimeJob { .. } => "complete_runtime_job",
            Self::FailRuntimeJob { .. } => "fail_runtime_job",
            Self::CancelRuntimeJob { .. } => "cancel_runtime_job",
            Self::RequestSubagentJobCancellation { .. } => "request_subagent_job_cancellation",
            Self::SubagentJobCancellationRequested { .. } => "subagent_job_cancellation_requested",
            Self::ReclaimExpiredRuntimeJobLeases { .. } => "reclaim_expired_runtime_job_leases",
            Self::CreateDeadLetter { .. } => "create_dead_letter",
            Self::GetDeadLetter { .. } => "get_dead_letter",
            Self::ListDeadLetters { .. } => "list_dead_letters",
            Self::MarkDeadLetterReplaying { .. } => "mark_dead_letter_replaying",
            Self::MarkDeadLetterReplayed { .. } => "mark_dead_letter_replayed",
            Self::ReplayDeadLetter { .. } => "replay_dead_letter",
            Self::DismissDeadLetter { .. } => "dismiss_dead_letter",
            Self::UpsertExternalContextObject { .. } => "upsert_external_context_object",
            Self::LoadExternalContextObject { .. } => "load_external_context_object",
            Self::LinkExternalContextObject { .. } => "link_external_context_object",
            Self::LoadExternalContextObjectLink { .. } => "load_external_context_object_link",
            Self::ListExternalContextObjects { .. } => "list_external_context_objects",
            Self::AcquireResourceClaim { .. } => "acquire_resource_claim",
            Self::GetResourceClaim { .. } => "get_resource_claim",
            Self::ReleaseResourceClaim { .. } => "release_resource_claim",
            Self::ReclaimExpiredResourceClaims { .. } => "reclaim_expired_resource_claims",
            Self::UpsertExternalContextAndScheduleJob { .. } => {
                "upsert_external_context_and_schedule_job"
            }
            Self::UpsertExternalContextLinkAndCompleteJob { .. } => {
                "upsert_external_context_link_and_complete_job"
            }
            Self::CreateDeadLetterAndFailJob { .. } => "create_dead_letter_and_fail_job",
            Self::SaveModelInputImage { .. } => "save_model_input_image",
            Self::LoadModelInputImage { .. } => "load_model_input_image",
            Self::LoadAgentRuntimeSnapshot { .. } => "load_agent_runtime_snapshot",
            Self::LoadSessionHistoryPage { .. } => "load_session_history_page",
            Self::CompareAndSaveAgentRuntimeSnapshot { .. } => {
                "compare_and_save_agent_runtime_snapshot"
            }
            Self::SaveAgentRuntimeSnapshot { .. } => "save_agent_runtime_snapshot",
            Self::SavePreparedAgentRuntimeSnapshot { .. } => "save_prepared_agent_runtime_snapshot",
            Self::DeleteSessionData { .. } => "delete_session_data",
            Self::CommitTranscriptProjection { .. } => "commit_transcript_projection",
            Self::LoadTranscriptProjectionHead { .. } => "load_transcript_projection_head",
            Self::LoadCurrentTranscriptProjectionGeneration { .. } => {
                "load_current_transcript_projection_generation"
            }
            Self::RotateCurrentTranscriptProjectionGeneration { .. } => {
                "rotate_current_transcript_projection_generation"
            }
            Self::LoadTranscriptPage { .. } => "load_transcript_page",
            Self::LoadLatestTranscriptCheckpoint { .. } => "load_latest_transcript_checkpoint",
            Self::LoadLatestTranscriptRecovery { .. } => "load_latest_transcript_recovery",
            Self::LoadTranscriptPatches { .. } => "load_transcript_patches",
            Self::LoadTranscriptResumeCursors { .. } => "load_transcript_resume_cursors",
        }
    }
}

async fn run_runtime_store_actor<S>(
    store: S,
    mut receiver: mpsc::Receiver<RuntimeStoreActorEnvelope>,
    metrics: Arc<ActorMetrics>,
    stop: CancellationToken,
) where
    S: RuntimeStoreActorBackend,
{
    let mut draining = false;
    loop {
        let envelope = tokio::select! {
            biased;
            _ = stop.cancelled(), if !draining => {
                receiver.close();
                draining = true;
                continue;
            }
            envelope = receiver.recv() => match envelope {
                Some(envelope) => envelope,
                None => break,
            }
        };
        let RuntimeStoreActorEnvelope {
            meta,
            command,
            admission,
        } = envelope;
        let started_at_ms = crate::runtime::contracts::current_timestamp_ms();
        if operation_deadline_expired(&meta, started_at_ms) {
            continue;
        }
        metrics.wait_ns.fetch_add(
            u64::try_from(meta.waiting_since.elapsed().as_nanos()).unwrap_or(u64::MAX),
            Ordering::Relaxed,
        );
        metrics.started.fetch_add(1, Ordering::Relaxed);
        metrics.executing.fetch_add(1, Ordering::Relaxed);
        let _executing = ActorExecuting(metrics.clone());
        let operation = async {
            match command {
                RuntimeStoreActorCommand::SaveWaitCheckpoint { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.save_wait_checkpoint(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ConsumeWaitCheckpoint { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.consume_wait_checkpoint(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::SaveCheckpoint { checkpoint, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.save_checkpoint(checkpoint)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadQuestionCheckpoint {
                    session_id,
                    agent_run_id,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_question_checkpoint(&session_id, &agent_run_id)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadLatestCheckpoint { session_id, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_latest_checkpoint(session_id.as_str())
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadCheckpointByTurn {
                    session_id,
                    turn_id,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_checkpoint_by_turn(session_id.as_str(), turn_id.as_str())
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ListCheckpoints {
                    session_id,
                    limit,
                    offset,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.list_checkpoints(session_id.as_str(), limit, offset)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ListWaitingRuntimeJobCheckpoints {
                    after,
                    limit,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.list_waiting_runtime_job_checkpoints(after.as_ref(), limit)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::AppendEvent { event, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.append_event(event)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ListRuntimeJobWaiters {
                    source_job_id,
                    after,
                    limit,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.list_runtime_job_waiters(
                                source_job_id.as_deref(),
                                after.as_ref(),
                                limit,
                            )
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ListEvents {
                    session_id,
                    limit,
                    offset,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.list_events(session_id.as_str(), limit, offset)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ScheduleRuntimeJob { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.schedule_runtime_job(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::GetRuntimeJob { job_id, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.get_runtime_job(job_id.as_str())
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ListRuntimeJobs { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.list_runtime_jobs(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ListCancellableSubagentJobs { scope, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.list_cancellable_subagent_job_ids(scope)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ClaimDueRuntimeJobs { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.claim_due_runtime_jobs(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::StartRuntimeJob { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.start_runtime_job(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::RenewRuntimeJobLease { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.renew_runtime_job_lease(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::YieldRuntimeJob { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.yield_runtime_job(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::WakeRuntimeJob { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.wake_runtime_job(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::CompleteRuntimeJob { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.complete_runtime_job(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::FailRuntimeJob { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.fail_runtime_job(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::CancelRuntimeJob { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.cancel_runtime_job(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::RequestSubagentJobCancellation { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.request_subagent_job_cancellation(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::SubagentJobCancellationRequested { job_id, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.subagent_job_cancellation_requested(&job_id)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ReclaimExpiredRuntimeJobLeases { now_ms, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.reclaim_expired_runtime_job_leases(now_ms)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::CreateDeadLetter { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.create_dead_letter(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::GetDeadLetter {
                    dead_letter_id,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.get_dead_letter(dead_letter_id.as_str())
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ListDeadLetters { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.list_dead_letters(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::MarkDeadLetterReplaying { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.mark_dead_letter_replaying(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::MarkDeadLetterReplayed { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.mark_dead_letter_replayed(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ReplayDeadLetter { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.replay_dead_letter(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::DismissDeadLetter { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.dismiss_dead_letter(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::UpsertExternalContextObject { object, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.upsert_external_context_object(object)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadExternalContextObject { object_id, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_external_context_object_for_job(object_id.as_str())
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LinkExternalContextObject { link, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.link_external_context_object(link)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadExternalContextObjectLink {
                    session_id,
                    object_id,
                    turn_id,
                    tool_call_id,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_external_context_object_link(
                                session_id.as_str(),
                                object_id.as_str(),
                                turn_id.as_str(),
                                tool_call_id.as_str(),
                            )
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ListExternalContextObjects { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.list_external_context_objects(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::AcquireResourceClaim { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.acquire_resource_claim(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::GetResourceClaim {
                    resource_kind,
                    resource_key,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.get_resource_claim(resource_kind.as_str(), resource_key.as_str())
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ReleaseResourceClaim { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.release_resource_claim(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::ReclaimExpiredResourceClaims { now_ms, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.reclaim_expired_resource_claims(now_ms)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::UpsertExternalContextAndScheduleJob { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.upsert_external_context_and_schedule_job(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::UpsertExternalContextLinkAndCompleteJob {
                    req,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.upsert_external_context_link_and_complete_job(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::CreateDeadLetterAndFailJob { req, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.create_dead_letter_and_fail_job(req)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::SaveModelInputImage {
                    session_id,
                    content_digest,
                    bytes,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.save_model_input_image(&session_id, &content_digest, &bytes)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadModelInputImage {
                    session_id,
                    content_digest,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_model_input_image(&session_id, &content_digest)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadAgentRuntimeSnapshot { session_id, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_agent_runtime_snapshot(session_id.as_str())
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadSessionHistoryPage {
                    session_id,
                    before_position,
                    limit,
                    selection,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_session_history_page(
                                &session_id,
                                before_position,
                                limit,
                                selection,
                            )
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::CompareAndSaveAgentRuntimeSnapshot {
                    session_id,
                    expected_snapshot,
                    snapshot_json,
                    updated_at_ms,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.compare_and_save_agent_runtime_snapshot(
                                &session_id,
                                expected_snapshot.as_deref(),
                                &snapshot_json,
                                updated_at_ms,
                            )
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::SaveAgentRuntimeSnapshot {
                    session_id,
                    snapshot_json,
                    updated_at_ms,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.save_agent_runtime_snapshot(
                                session_id.as_str(),
                                snapshot_json.as_str(),
                                updated_at_ms,
                            )
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::SavePreparedAgentRuntimeSnapshot {
                    prepared,
                    updated_at_ms,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.save_prepared_agent_runtime_snapshot(prepared, updated_at_ms)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::AppendEventIdempotent { event, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.append_event_idempotent(event)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::DeleteSessionData { session_id, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.delete_session_data(session_id.as_str())
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::CommitTranscriptProjection { commit, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.commit_transcript_projection(commit)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadTranscriptProjectionHead {
                    session_id,
                    projection_generation,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_transcript_projection_head(
                                session_id.as_str(),
                                projection_generation.as_str(),
                            )
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadCurrentTranscriptProjectionGeneration {
                    session_id,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_current_transcript_projection_generation(session_id.as_str())
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::RotateCurrentTranscriptProjectionGeneration {
                    rotation,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.rotate_current_transcript_projection_generation(rotation)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadTranscriptPage { request, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_transcript_page(request)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadLatestTranscriptCheckpoint {
                    session_id,
                    projection_generation,
                    at_or_before_source_high_water,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_latest_transcript_checkpoint(
                                session_id.as_str(),
                                projection_generation.as_str(),
                                at_or_before_source_high_water,
                            )
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadLatestTranscriptRecovery {
                    session_id,
                    projection_generation,
                    at_or_before_source_high_water,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_latest_transcript_recovery(
                                session_id.as_str(),
                                projection_generation.as_str(),
                                at_or_before_source_high_water,
                            )
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadTranscriptPatches { request, reply } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_transcript_patches(request)
                        })
                        .await,
                    );
                }
                RuntimeStoreActorCommand::LoadTranscriptResumeCursors {
                    session_id,
                    projection_generation,
                    at_or_before_source_high_water,
                    reply,
                } => {
                    reply.send(
                        run_store_operation(store.clone(), admission, move |store| {
                            store.load_transcript_resume_cursors(
                                session_id.as_str(),
                                projection_generation.as_str(),
                                at_or_before_source_high_water,
                            )
                        })
                        .await,
                    );
                }
            }
        };
        tokio::pin!(operation);
        tokio::select! {
            biased;
            _ = stop.cancelled(), if !draining => {
                receiver.close();
                draining = true;
                // Keep the same future and its real blocking work alive.
                operation.await;
            }
            _ = &mut operation => {}
        }
    }
}

fn operation_deadline_expired(
    meta: &RuntimeStoreActorOperationMeta,
    started_at_ms: TimestampMs,
) -> bool {
    let Some(deadline_after_ms) = meta.deadline_after_ms else {
        return false;
    };
    let deadline_after_ms = i64::try_from(deadline_after_ms).unwrap_or(i64::MAX);
    started_at_ms > meta.enqueued_at_ms.saturating_add(deadline_after_ms)
}

async fn run_store_operation<S, T, E, F>(
    store: S,
    admission: Option<OwnedSemaphorePermit>,
    operation: F,
) -> Result<T, E>
where
    S: Send + 'static,
    T: Send + 'static,
    E: RuntimeStoreActorReplyError + Send + 'static,
    F: FnOnce(S) -> Result<T, E> + Send + 'static,
{
    tokio::task::spawn_blocking(move || {
        // SQL and backend cleanup own admission even if the Actor future exits.
        let _admission = admission;
        operation(store)
    })
    .await
    .map_err(|error| {
        E::from_actor_transport(RuntimeStoreActorTransportError::OperationJoinFailed(
            format!("runtime store actor operation join failed: {error}"),
        ))
    })?
}

#[async_trait::async_trait]
impl super::AsyncJobStorePort for RuntimeStoreActor {
    async fn settle_job_operations(&self) -> Result<(), super::job::JobStoreError> {
        // The Actor is sequential. The reply to this read follows completion of
        // every previously accepted command, including a dropped reply waiter.
        self.list_runtime_jobs(crate::session::reliability::ListRuntimeJobsRequest {
            limit: 0,
            ..Default::default()
        })
        .await
        .map(|_| ())
        .map_err(|error| {
            super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Read, error)
        })
    }
    async fn get_runtime_job(
        &self,
        job_id: &str,
    ) -> Result<Option<RuntimeJobRecord>, super::job::JobStoreError> {
        RuntimeStoreActor::get_runtime_job(self, job_id)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Read, error)
            })
    }
    async fn list_runtime_jobs(
        &self,
        req: ListRuntimeJobsRequest,
    ) -> Result<Vec<RuntimeJobRecord>, super::job::JobStoreError> {
        RuntimeStoreActor::list_runtime_jobs(self, req)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Read, error)
            })
    }
    async fn list_cancellable_subagent_job_ids(
        &self,
        scope: ParentRunSubagentScope,
    ) -> Result<Vec<String>, super::job::JobStoreError> {
        RuntimeStoreActor::list_cancellable_subagent_job_ids(self, scope)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Read, error)
            })
    }
    async fn claim_due_runtime_jobs(
        &self,
        req: ClaimDueRuntimeJobsRequest,
    ) -> Result<Vec<RuntimeJobRecord>, super::job::JobStoreError> {
        RuntimeStoreActor::claim_due_runtime_jobs(self, req)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Claim, error)
            })
    }
    async fn start_runtime_job(
        &self,
        req: StartRuntimeJobRequest,
    ) -> Result<(), super::job::JobStoreError> {
        RuntimeStoreActor::start_runtime_job(self, req)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Start, error)
            })
    }
    async fn renew_runtime_job_lease(
        &self,
        req: RenewRuntimeJobLeaseRequest,
    ) -> Result<(), super::job::JobStoreError> {
        RuntimeStoreActor::renew_runtime_job_lease(self, req)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Renew, error)
            })
    }
    async fn complete_runtime_job(
        &self,
        req: CompleteRuntimeJobRequest,
    ) -> Result<(), super::job::JobStoreError> {
        RuntimeStoreActor::complete_runtime_job(self, req)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(
                    super::job::JobStoreOperation::Complete,
                    error,
                )
            })
    }
    async fn fail_runtime_job(
        &self,
        req: FailRuntimeJobRequest,
    ) -> Result<(), super::job::JobStoreError> {
        RuntimeStoreActor::fail_runtime_job(self, req)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Fail, error)
            })
    }
    async fn cancel_runtime_job(
        &self,
        req: CancelRuntimeJobRequest,
    ) -> Result<(), super::job::JobStoreError> {
        RuntimeStoreActor::cancel_runtime_job(self, req)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Cancel, error)
            })
    }
    async fn request_subagent_job_cancellation(
        &self,
        req: RequestSubagentJobCancellation,
    ) -> Result<SubagentJobCancellationReceipt, super::job::JobStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::RequestSubagentJobCancellation {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
        .map_err(|error| {
            super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Cancel, error)
        })
    }

    async fn subagent_job_cancellation_requested(
        &self,
        job_id: &str,
    ) -> Result<bool, super::job::JobStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::SubagentJobCancellationRequested {
                job_id: job_id.to_owned(),
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
        .map_err(|error| {
            super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Read, error)
        })
    }
    async fn reclaim_expired_runtime_job_leases(
        &self,
        now_ms: TimestampMs,
    ) -> Result<usize, super::job::JobStoreError> {
        RuntimeStoreActor::reclaim_expired_runtime_job_leases(self, now_ms)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(
                    super::job::JobStoreOperation::Reclaim,
                    error,
                )
            })
    }
    async fn load_external_context_object(
        &self,
        object_id: &str,
    ) -> Result<Option<ExternalContextObject>, super::job::JobStoreError> {
        self.load_job_external_context_object(object_id).await
    }
    async fn upsert_external_context_and_schedule_job(
        &self,
        req: UpsertExternalContextAndScheduleJobRequest,
    ) -> Result<ScheduleRuntimeJobResult, super::job::JobStoreError> {
        let (reply, receiver) = oneshot::channel();
        self.send(
            RuntimeStoreActorCommand::UpsertExternalContextAndScheduleJob {
                req,
                reply: RuntimeStoreActorReply::Async(reply),
            },
            receiver,
        )
        .await
        .map_err(|error| {
            super::job::JobStoreError::unconfirmed(super::job::JobStoreOperation::Create, error)
        })
    }
    async fn upsert_external_context_link_and_complete_job(
        &self,
        req: UpsertExternalContextLinkAndCompleteJobRequest,
    ) -> Result<(), super::job::JobStoreError> {
        RuntimeStoreActor::upsert_external_context_link_and_complete_job(self, req)
            .await
            .map_err(|error| {
                super::job::JobStoreError::unconfirmed(
                    super::job::JobStoreOperation::Complete,
                    error,
                )
            })
    }
}

#[cfg(test)]
mod tests {
    use std::time::{Duration, Instant};

    use crate::session::store::RuntimeStore;
    use crate::session::transcript::{
        validate_transcript_resume_cursor_read, TranscriptPatchReadRequestV1,
        TranscriptPatchReadResultV1, TranscriptProjectionCurrentGenerationV1,
        TranscriptProjectionGenerationRotationDispositionV1,
        TranscriptProjectionGenerationRotationV1, TranscriptProjectionGenerationStorePortV1,
        TranscriptProjectionStorePort, TranscriptResumeCursorV1, TRANSCRIPT_PROJECTION_VERSION_V1,
    };

    use super::{
        operation_deadline_expired, RuntimeStoreActor, RuntimeStoreActorCommand,
        RuntimeStoreActorEnvelope, RuntimeStoreActorOperationMeta, RuntimeStoreActorReply,
    };

    #[tokio::test(flavor = "multi_thread", worker_threads = 2)]
    async fn shared_admission_actor_actual_closure_keeps_permit_after_future_abort() {
        let admission = std::sync::Arc::new(tokio::sync::Semaphore::new(1));
        let permit = admission.clone().acquire_owned().await.unwrap();
        let (started, ready) = tokio::sync::oneshot::channel();
        let (release, blocked) = std::sync::mpsc::channel();
        let waiting = tokio::spawn(super::run_store_operation((), Some(permit), move |_| {
            started.send(()).unwrap();
            blocked.recv_timeout(Duration::from_secs(5)).unwrap();
            Ok::<_, super::RuntimeStoreError>(())
        }));
        tokio::time::timeout(Duration::from_secs(5), ready)
            .await
            .unwrap()
            .unwrap();
        waiting.abort();
        assert!(waiting.await.unwrap_err().is_cancelled());
        assert_eq!(
            admission.available_permits(),
            0,
            "real backend work still owns admission"
        );
        release.send(()).unwrap();
        let recovered =
            tokio::time::timeout(Duration::from_secs(5), admission.clone().acquire_owned())
                .await
                .unwrap()
                .unwrap();
        drop(recovered);
        assert_eq!(admission.available_permits(), 1);
    }

    #[test]
    fn runtime_store_actor_deadline_gate_rejects_expired_operation_before_start() {
        let meta = RuntimeStoreActorOperationMeta {
            waiting_since: Instant::now(),
            enqueued_at_ms: 1_000,
            deadline_after_ms: Some(30_000),
        };

        assert!(!operation_deadline_expired(&meta, 31_000));
        assert!(operation_deadline_expired(&meta, 31_001));
    }

    #[test]
    fn runtime_store_actor_proxies_the_complete_transcript_projection_store_port() {
        fn assert_transcript_projection_store<T: TranscriptProjectionStorePort>() {}
        fn assert_transcript_generation_store<T: TranscriptProjectionGenerationStorePortV1>() {}

        assert_transcript_projection_store::<RuntimeStoreActor>();
        assert_transcript_generation_store::<RuntimeStoreActor>();
    }

    #[tokio::test]
    async fn runtime_store_actor_async_patch_read_uses_the_serial_actor_queue() {
        let (sender, mut receiver) = tokio::sync::mpsc::channel(1);
        let actor = RuntimeStoreActor {
            sender,
            next_operation_id: std::sync::Arc::new(std::sync::atomic::AtomicU64::new(1)),
            metrics: Default::default(),
            lifecycle: Default::default(),
            admission: None,
        };
        let request = TranscriptPatchReadRequestV1 {
            session_id: "chat-patches".to_string(),
            projection_version: TRANSCRIPT_PROJECTION_VERSION_V1.to_string(),
            projection_generation: "generation-1".to_string(),
            after_source_high_water: "8".to_string(),
            through_source_high_water: "8".to_string(),
        };
        let task = tokio::spawn({
            let actor = actor.clone();
            let request = request.clone();
            async move { actor.load_transcript_patches_async(request).await }
        });

        let envelope = receiver.recv().await.expect("receive transcript command");
        assert_eq!(envelope.command.operation_kind(), "load_transcript_patches");
        match envelope.command {
            RuntimeStoreActorCommand::LoadTranscriptPatches {
                request: actual,
                reply,
            } => {
                assert_eq!(actual, request);
                reply.send(Ok(TranscriptPatchReadResultV1 {
                    patches: Vec::new(),
                    next_source_high_water: "8".to_string(),
                    has_more: false,
                    work: Default::default(),
                }));
            }
            _ => panic!("unexpected actor command"),
        }

        let result = task.await.expect("join patch read").expect("patch read");
        result.validate(&request).expect("valid caught-up result");
    }

    #[tokio::test]
    async fn runtime_store_actor_async_generation_owner_calls_use_the_serial_actor_queue() {
        let (sender, mut receiver) = tokio::sync::mpsc::channel(1);
        let actor = RuntimeStoreActor {
            sender,
            next_operation_id: std::sync::Arc::new(std::sync::atomic::AtomicU64::new(1)),
            metrics: Default::default(),
            lifecycle: Default::default(),
            admission: None,
        };
        let load = tokio::spawn({
            let actor = actor.clone();
            async move {
                actor
                    .load_current_transcript_projection_generation_async("session-1")
                    .await
            }
        });
        let envelope = receiver.recv().await.expect("receive load current command");
        assert_eq!(
            envelope.command.operation_kind(),
            "load_current_transcript_projection_generation"
        );
        match envelope.command {
            RuntimeStoreActorCommand::LoadCurrentTranscriptProjectionGeneration {
                session_id,
                reply,
            } => {
                assert_eq!(session_id, "session-1");
                reply.send(Ok(Some(TranscriptProjectionCurrentGenerationV1 {
                    session_id,
                    projection_version: TRANSCRIPT_PROJECTION_VERSION_V1.to_string(),
                    projection_generation: "generation-1".to_string(),
                    source_high_water: "8".to_string(),
                })));
            }
            _ => panic!("unexpected actor command"),
        }
        assert_eq!(
            load.await
                .expect("join load")
                .expect("load current")
                .expect("current")
                .source_high_water,
            "8"
        );

        let rotation = TranscriptProjectionGenerationRotationV1 {
            session_id: "session-1".to_string(),
            projection_version: TRANSCRIPT_PROJECTION_VERSION_V1.to_string(),
            expected_current_generation: Some("generation-1".to_string()),
            next_generation: "generation-2".to_string(),
            target_source_high_water: "8".to_string(),
        };
        let rotate = tokio::spawn({
            let actor = actor.clone();
            let rotation = rotation.clone();
            async move {
                actor
                    .rotate_current_transcript_projection_generation_async(rotation)
                    .await
            }
        });
        let envelope = receiver.recv().await.expect("receive rotate command");
        assert_eq!(
            envelope.command.operation_kind(),
            "rotate_current_transcript_projection_generation"
        );
        match envelope.command {
            RuntimeStoreActorCommand::RotateCurrentTranscriptProjectionGeneration {
                rotation: actual,
                reply,
            } => {
                assert_eq!(actual, rotation);
                reply.send(Ok(
                    TranscriptProjectionGenerationRotationDispositionV1::Applied,
                ));
            }
            _ => panic!("unexpected actor command"),
        }
        assert_eq!(
            rotate.await.expect("join rotate").expect("rotate"),
            TranscriptProjectionGenerationRotationDispositionV1::Applied
        );
    }

    #[tokio::test]
    async fn runtime_store_actor_async_resume_cursor_read_preserves_the_requested_waterline() {
        let (sender, mut receiver) = tokio::sync::mpsc::channel(1);
        let actor = RuntimeStoreActor {
            sender,
            next_operation_id: std::sync::Arc::new(std::sync::atomic::AtomicU64::new(1)),
            metrics: Default::default(),
            lifecycle: Default::default(),
            admission: None,
        };
        let task = tokio::spawn(async move {
            actor
                .load_transcript_resume_cursors_async("session-1", "generation-1", 42)
                .await
        });

        let envelope = receiver.recv().await.expect("receive cursor command");
        match envelope.command {
            RuntimeStoreActorCommand::LoadTranscriptResumeCursors {
                session_id,
                projection_generation,
                at_or_before_source_high_water,
                reply,
            } => {
                assert_eq!(session_id, "session-1");
                assert_eq!(projection_generation, "generation-1");
                assert_eq!(at_or_before_source_high_water, 42);
                reply.send(Ok(vec![TranscriptResumeCursorV1 {
                    stream_id: "run-1".to_string(),
                    cursor: "cursor-42".to_string(),
                }]));
            }
            _ => panic!("unexpected actor command"),
        }

        let cursors = task.await.expect("join cursor read").expect("cursor read");
        validate_transcript_resume_cursor_read(&cursors).expect("bounded cursor result");
    }

    #[tokio::test]
    async fn runtime_store_actor_sync_trait_proxy_waits_for_queue_capacity() {
        let (sender, mut receiver) = tokio::sync::mpsc::channel(1);
        let actor = RuntimeStoreActor {
            sender: sender.clone(),
            next_operation_id: std::sync::Arc::new(std::sync::atomic::AtomicU64::new(1)),
            metrics: Default::default(),
            lifecycle: Default::default(),
            admission: None,
        };
        let (prefill_reply, _prefill_receiver) = std::sync::mpsc::sync_channel(1);
        sender
            .try_send(RuntimeStoreActorEnvelope {
                admission: None,
                meta: RuntimeStoreActorOperationMeta {
                    waiting_since: Instant::now(),
                    enqueued_at_ms: 0,
                    deadline_after_ms: None,
                },
                command: RuntimeStoreActorCommand::LoadLatestCheckpoint {
                    session_id: "chat-prefill".to_string(),
                    reply: RuntimeStoreActorReply::Sync(prefill_reply),
                },
            })
            .expect("prefill actor queue");

        let started = Instant::now();
        let actor_for_thread = actor.clone();
        let join = std::thread::spawn(move || {
            RuntimeStore::load_latest_checkpoint(&actor_for_thread, "chat-backpressure")
        });
        std::thread::sleep(Duration::from_millis(20));
        let _ = receiver.try_recv().expect("drain prefilled command");
        let envelope = receiver.recv().await.expect("receive waiting sync command");
        match envelope.command {
            RuntimeStoreActorCommand::LoadLatestCheckpoint { reply, .. } => {
                reply.send(Ok(None));
            }
            _ => panic!("unexpected actor command"),
        }

        assert!(join.join().expect("join sync caller").is_ok());
        assert!(started.elapsed() >= Duration::from_millis(20));
    }
}
