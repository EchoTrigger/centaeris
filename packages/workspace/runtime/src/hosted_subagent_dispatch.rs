use std::collections::{HashMap, HashSet};
use std::future::Future;
use std::sync::Arc;
use std::time::Duration;

use tokio::task::{Id, JoinSet};
use tokio::time::Instant;

use centaeris_core::runtime::subagent::{
    claim_subagent_run_job_async, run_claimed_subagent_job_with_panic_recovery_async,
    subagent_resource_claim_can_join, subagent_resource_claim_for_job_async,
    ClaimSubagentRunJobsRequest, RunClaimedSubagentJobRequest, SubagentResourceClaim,
};
use centaeris_core::runtime::{
    persist_subagent_result_projection_from_scheduler_events, AgentRuntime,
    QueryLifecycleSubagentObserver,
};
use centaeris_core::session::reliability::YieldRuntimeJobRequest;
use centaeris_core::session::store::job::JobStoreError;
use centaeris_core::session::store::RuntimeStoreActor;

use crate::lifecycle_executor::{WorkWake, IDLE_RECHECK};
use crate::postgres_store::hosted_subagent_dispatch::{
    HostedSubagentCandidate, HostedSubagentParent,
};
use crate::postgres_store::PostgresRuntimeStore;
use crate::{now_ms, HostedRuntimeContext, HostedSubagentRunner, ToolLayerRegistry};

const MAX_PARALLELISM: usize = 3;
const SCAN_LIMIT: usize = 64;
const LEASE_MS: u64 = 120_000;
const ACTIVE_RECHECK: Duration = Duration::from_millis(250);

#[derive(Clone)]
struct Slot {
    session_id: String,
    child_session_id: String,
    resource: Option<SubagentResourceClaim>,
}

struct Dispatch {
    candidate: HostedSubagentCandidate,
    slot: Slot,
}

struct Admission {
    dispatches: Vec<Dispatch>,
    recheck_after: Duration,
}

impl Default for Admission {
    fn default() -> Self {
        Self {
            dispatches: Vec::new(),
            recheck_after: IDLE_RECHECK,
        }
    }
}

pub(super) async fn run_hosted_subagent_worker(
    store: Arc<RuntimeStoreActor>,
    job_store: Arc<PostgresRuntimeStore>,
    contexts: ToolLayerRegistry,
) {
    run_worker(
        &contexts.work_wake,
        |active| admit_jobs(&store, &job_store, &contexts, active),
        |dispatch| {
            let store = store.clone();
            let job_store = job_store.clone();
            let contexts = contexts.clone();
            async move { run_job(&store, job_store, &contexts, dispatch).await }
        },
    )
    .await;
}

async fn run_worker<Plan, Planned, Run, Execution>(work_wake: &WorkWake, plan: Plan, run: Run)
where
    Plan: Fn(Vec<Slot>) -> Planned,
    Planned: Future<Output = Result<Admission, String>>,
    Run: Fn(Dispatch) -> Execution,
    Execution: Future<Output = Result<(), String>> + Send + 'static,
{
    let mut ready = work_wake.subscribe();
    let mut next_scan = Instant::now();
    let mut tasks = JoinSet::new();
    let mut active = HashMap::<Id, Slot>::new();
    loop {
        let has_capacity = active.len() < MAX_PARALLELISM;
        tokio::select! {
            Some(completed) = tasks.join_next_with_id(), if !tasks.is_empty() => {
                let (task_id, result) = match completed {
                    Ok((task_id, result)) => (task_id, result),
                    Err(error) => (error.id(), Err(error.to_string())),
                };
                active.remove(&task_id);
                if let Err(error) = result {
                    eprintln!("hosted subagent job failed: {error}");
                }
                next_scan = Instant::now();
            }
            result = async {
                tokio::select! {
                    _ = ready.changed() => {}
                    _ = tokio::time::sleep_until(next_scan) => {}
                }
                plan(active.values().cloned().collect()).await
            }, if has_capacity => {
                let wait = match result {
                    Ok(admission) => {
                        for dispatch in admission.dispatches {
                            let slot = dispatch.slot.clone();
                            let task = tasks.spawn(run(dispatch));
                            active.insert(task.id(), slot);
                        }
                        admission.recheck_after
                    }
                    Err(error) => {
                        eprintln!("hosted subagent worker failed: {error}");
                        Duration::from_secs(1)
                    }
                };
                next_scan = Instant::now() + wait;
            }
        }
    }
}

async fn admit_jobs(
    store: &RuntimeStoreActor,
    job_store: &Arc<PostgresRuntimeStore>,
    contexts: &ToolLayerRegistry,
    mut active: Vec<Slot>,
) -> Result<Admission, String> {
    if active.iter().any(|slot| slot.resource.is_none()) {
        return Ok(Admission::default());
    }
    let parents: Arc<[HostedSubagentParent]> = contexts
        .lock()
        .map_err(|_| "hosted runtime context registry lock poisoned")?
        .iter()
        .map(|(session_id, context)| HostedSubagentParent {
            agent_run_id: context.agent_run_id.clone(),
            session_id: session_id.clone(),
            lifecycle_job_id: context.lifecycle_lease.job_id.clone(),
            lease_owner: context.lifecycle_lease.lease_owner.clone(),
        })
        .collect();
    if parents.is_empty() {
        return Ok(Admission::default());
    }

    // After a restart the replacement parent can become current before
    // the previous worker's children are reclaimed. Do not double-count
    // local slots or treat a lease timeout as a release.
    let now = now_ms()?;
    let capacity = MAX_PARALLELISM.saturating_sub(active.len());
    let occupied = tokio::task::spawn_blocking({
        let job_store = job_store.clone();
        let parents = parents.clone();
        let local: Vec<_> = active
            .iter()
            .map(|slot| slot.child_session_id.clone())
            .collect();
        move || job_store.list_occupied_hosted_subagent_jobs(&parents, &local, now, capacity)
    })
    .await
    .map_err(|error| error.to_string())??;
    if occupied.len() == capacity {
        return Ok(Admission {
            dispatches: Vec::new(),
            recheck_after: ACTIVE_RECHECK,
        });
    }
    let awaiting_reclaim = !occupied.is_empty();
    for candidate in occupied {
        active.push(candidate_slot(store, &candidate).await?);
    }
    let mut dispatches = Vec::with_capacity(MAX_PARALLELISM - active.len());
    // Give a Session without a slot first access to the remaining capacity.
    for prefer_unrepresented_sessions in [true, false] {
        if prefer_unrepresented_sessions && parents.len() == 1 {
            continue;
        }
        let excluded_children: Arc<[String]> = active
            .iter()
            .map(|slot| slot.child_session_id.clone())
            .collect();
        let mut seen_children = HashSet::new();
        let mut after = None;
        while active.len() < MAX_PARALLELISM {
            let page_parents: Arc<[HostedSubagentParent]> = if prefer_unrepresented_sessions {
                parents
                    .iter()
                    .filter(|parent| {
                        !active
                            .iter()
                            .any(|slot| slot.session_id == parent.session_id)
                    })
                    .cloned()
                    .collect()
            } else {
                parents.clone()
            };
            if page_parents.is_empty() {
                break;
            }
            let candidates = tokio::task::spawn_blocking({
                let job_store = job_store.clone();
                let excluded_children = excluded_children.clone();
                let after = after.take();
                move || {
                    job_store.list_due_hosted_subagent_jobs(
                        &page_parents,
                        &excluded_children,
                        now,
                        after.as_ref(),
                        SCAN_LIMIT,
                    )
                }
            })
            .await
            .map_err(|error| error.to_string())??;
            let more = candidates.len() == SCAN_LIMIT;
            after = candidates.last().filter(|_| more).cloned();
            for candidate in candidates {
                if active.len() == MAX_PARALLELISM {
                    break;
                }
                let session_id = parent_session(&candidate)?;
                if !seen_children.insert(candidate.child_session_id.clone()) {
                    continue;
                }
                if prefer_unrepresented_sessions
                    && active.iter().any(|slot| slot.session_id == session_id)
                {
                    continue;
                }
                let slot = candidate_slot(store, &candidate).await?;
                if can_reserve_slot(&active, slot.resource.as_ref()) {
                    let requires_isolation = slot.resource.is_none();
                    active.push(slot.clone());
                    dispatches.push(Dispatch { candidate, slot });
                    if requires_isolation {
                        return Ok(Admission {
                            dispatches,
                            recheck_after: ACTIVE_RECHECK,
                        });
                    }
                }
            }
            if !more {
                break;
            }
        }
        if active.is_empty() {
            break;
        }
    }
    let recheck_after = if dispatches.is_empty() && !awaiting_reclaim {
        let excluded_children: Vec<_> = active
            .into_iter()
            .map(|slot| slot.child_session_id)
            .collect();
        let job_store = job_store.clone();
        let next_due = tokio::task::spawn_blocking(move || {
            job_store.next_hosted_subagent_due(&parents, &excluded_children, now)
        })
        .await
        .map_err(|error| error.to_string())??;
        due_recheck_delay(now_ms()?, next_due)
    } else {
        ACTIVE_RECHECK
    };
    Ok(Admission {
        dispatches,
        recheck_after,
    })
}

async fn candidate_slot(
    store: &RuntimeStoreActor,
    candidate: &HostedSubagentCandidate,
) -> Result<Slot, String> {
    let resource = match subagent_resource_claim_for_job_async(store, &candidate.job).await {
        Ok(resource) => Some(resource),
        Err(JobStoreError::Rejected(_)) => None,
        Err(error) => return Err(error.diagnostic_message()),
    };
    Ok(Slot {
        session_id: parent_session(candidate)?.to_owned(),
        child_session_id: candidate.child_session_id.clone(),
        resource,
    })
}

fn due_recheck_delay(now: i64, next_due: Option<i64>) -> Duration {
    next_due.map_or(IDLE_RECHECK, |due_at| {
        let delay_ms = u64::try_from(due_at.saturating_sub(now)).unwrap_or_default();
        Duration::from_millis(delay_ms).clamp(ACTIVE_RECHECK, IDLE_RECHECK)
    })
}

fn can_reserve_slot(active: &[Slot], resource: Option<&SubagentResourceClaim>) -> bool {
    let Some(resource) = resource else {
        // Let Core settle a malformed packet in isolation.
        return active.is_empty();
    };
    let active_claims: Option<Vec<_>> = active.iter().map(|slot| slot.resource.clone()).collect();
    active_claims.is_some_and(|claims| subagent_resource_claim_can_join(&claims, resource))
}

fn parent_session(candidate: &HostedSubagentCandidate) -> Result<&str, String> {
    candidate.job.session_id.as_deref().ok_or_else(|| {
        format!(
            "hosted subagent parent Session missing: {}",
            candidate.job.job_id
        )
    })
}

fn registered_context(
    contexts: &ToolLayerRegistry,
    session_id: &str,
    parent_agent_run_id: &str,
) -> Result<Option<HostedRuntimeContext>, String> {
    Ok(contexts
        .lock()
        .map_err(|_| "hosted runtime context registry lock poisoned")?
        .get(session_id)
        .filter(|context| context.agent_run_id == parent_agent_run_id)
        .cloned())
}

async fn run_job(
    store: &RuntimeStoreActor,
    job_store: Arc<PostgresRuntimeStore>,
    contexts: &ToolLayerRegistry,
    dispatch: Dispatch,
) -> Result<(), String> {
    let Dispatch { candidate, slot } = dispatch;
    let session_id = slot.session_id.as_str();
    let Some(context) = registered_context(contexts, session_id, &candidate.parent_agent_run_id)?
    else {
        return Ok(());
    };
    let worker_id = format!("hosted-subagent-worker-{}", std::process::id());
    let Some(claimed) = claim_subagent_run_job_async(
        store,
        &candidate.job.job_id,
        ClaimSubagentRunJobsRequest {
            now_ms: now_ms()?,
            worker_id: worker_id.clone(),
            session_id: Some(session_id.to_owned()),
            limit: 1,
            lease_ms: LEASE_MS,
        },
    )
    .await
    .map_err(|error| error.diagnostic_message())?
    else {
        return Ok(());
    };
    let parent_lease_current = tokio::task::spawn_blocking({
        let job_store = job_store.clone();
        let agent_run_id = context.agent_run_id.clone();
        let lifecycle_lease = context.lifecycle_lease.clone();
        move || {
            job_store
                .agent_run_execution_control_state(
                    &agent_run_id,
                    &lifecycle_lease.job_id,
                    &lifecycle_lease.lease_owner,
                    now_ms()?,
                )
                .map(|state| state.lifecycle_lease_current)
        }
    })
    .await
    .map_err(|error| error.to_string())??;
    let same_activation = registered_context(contexts, session_id, &candidate.parent_agent_run_id)?
        .is_some_and(|current| {
            Arc::ptr_eq(&current.cancellation_probe, &context.cancellation_probe)
        });
    if !parent_lease_current || !same_activation {
        let released_at_ms = now_ms()?;
        let lease_owner = claimed.job.lease_owner.ok_or_else(|| {
            format!(
                "hosted subagent lease owner missing: {}",
                candidate.job.job_id
            )
        })?;
        return store
            .yield_runtime_job(YieldRuntimeJobRequest {
                job_id: claimed.job.job_id,
                lease_owner,
                yielded_at_ms: released_at_ms,
                run_at_ms: released_at_ms,
                transition_reason: "hosted_subagent_parent_context_changed".to_owned(),
            })
            .await;
    }
    let runner = HostedSubagentRunner {
        job_store: job_store.clone(),
        context: context.clone(),
    };
    let projection_store =
        RuntimeStoreActor::start(job_store.subagent_terminal_projection_view(session_id)?)
            .map_err(|error| error.to_string())?;
    let observer_runtime = AgentRuntime::new(
        Arc::new(projection_store.clone()),
        projection_store.clone(),
        context.tool_layer,
        context.agent_runtime_config,
        context.tool_concurrency,
    );
    let observer = QueryLifecycleSubagentObserver::new(&observer_runtime);
    let started_at_ms = now_ms()?;
    let result = run_claimed_subagent_job_with_panic_recovery_async(
        store,
        claimed,
        &runner,
        &observer,
        RunClaimedSubagentJobRequest {
            worker_id,
            started_at_ms,
            finished_at_ms: started_at_ms,
        },
    )
    .await;
    let projection = result
        .map_err(|error| error.diagnostic_message())
        .and_then(|result| {
            persist_subagent_result_projection_from_scheduler_events(
                &projection_store,
                session_id,
                &result.events,
            )
        });
    projection_store
        .close()
        .await
        .map_err(|error| error.to_string())?;
    projection.map(|_| ())
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    #[test]
    fn replacing_a_sessions_parent_does_not_activate_the_previous_run() {
        let contexts = ToolLayerRegistry::default();
        let current_session = "sess_1";
        let mut context = crate::tests::hosted_context();
        let previous_run = context.agent_run_id.clone();
        context.agent_run_id = "agent_run_2".to_string();
        contexts
            .register(current_session.to_string(), context)
            .expect("register the new parent Run");

        assert!(
            registered_context(&contexts, current_session, &previous_run)
                .expect("look up previous parent")
                .is_none()
        );
        assert_eq!(
            registered_context(&contexts, current_session, "agent_run_2")
                .expect("look up current parent")
                .map(|context| context.agent_run_id)
                .as_deref(),
            Some("agent_run_2")
        );
    }
    #[test]
    #[ignore = "requires destructive dedicated Postgres test database"]
    fn postgres_admission_prioritizes_new_sessions_and_preserves_child_resource_order() {
        use crate::postgres_store::integration_tests::{reset_store, test_url, TEST_LOCK};
        use centaeris_core::runtime::subagent::SubagentResourceAccessMode;
        use centaeris_core::session::reliability::{
            agent_run_lifecycle_job_id, RuntimeBackoffPolicy,
        };
        use centaeris_core::session::RuntimeJobLeaseFence;

        let _guard = TEST_LOCK.lock().expect("own the Postgres fixture");
        let url = test_url();
        reset_store(&url);
        let job_store = Arc::new(PostgresRuntimeStore::new(&url).expect("open test Postgres"));
        let contexts = ToolLayerRegistry::default();
        let now = now_ms().expect("fixture clock");
        let policy =
            serde_json::to_string(&RuntimeBackoffPolicy::default()).expect("fixture retry policy");
        let activate_parent = |session_id: &str, run_id: &str| {
            let mut context = crate::tests::hosted_context();
            context.agent_run_id = run_id.to_owned();
            context.agent_run_identity.agent_run_id = run_id.to_owned();
            context.lifecycle_lease = RuntimeJobLeaseFence {
                job_id: agent_run_lifecycle_job_id(run_id).expect("fixture lifecycle ID"),
                job_kind: "agent_run.lifecycle".into(),
                lease_owner: format!("lease-{run_id}"),
            };
            let lease = &context.lifecycle_lease;
            job_store
                .with_client(|client| {
                    client.execute(
                        "INSERT INTO runtime_jobs
                          (job_id, job_kind, status, run_at_ms, lease_owner, lease_expires_at_ms,
                           backoff_policy_json, idempotency_key, session_id, created_at_ms, updated_at_ms)
                         VALUES ($1, $2, 'running', $3, $4, $5, $6, $1, $7, $3, $3)",
                        &[&lease.job_id, &lease.job_kind, &now, &lease.lease_owner, &(now + 60_000), &policy, &session_id],
                    ).map_err(|error| error.to_string())?;
                    Ok(())
                })
                .expect("activate fixture lifecycle");
            contexts
                .register(session_id.to_owned(), context)
                .expect("register fixture parent");
            FixtureParent {
                session_id: session_id.to_owned(),
                run_id: run_id.to_owned(),
                turn_id: format!("turn-{run_id}"),
                created_at_ms: now - 100,
            }
        };
        let busy = activate_parent("busy-session", "busy-run");
        let fresh = activate_parent("fresh-session", "fresh-run");
        let seed = |parent: &FixtureParent, child, seq, workspace, exclusive| {
            seed_dispatch_job(&job_store, parent, child, seq, Some(workspace), exclusive)
        };
        seed(&busy, "running-child-a", 1, "workspace-a", false);
        seed(&busy, "blocked-child", 2, "workspace-a", true);
        seed(&busy, "blocked-child", 3, "workspace-a", false);
        let next_busy = seed(&busy, "ready-busy-child", 4, "workspace-a", false);
        let next_fresh = seed(&fresh, "ready-fresh-child", 5, "workspace-b", false);
        let active: Vec<Slot> = ["running-child-a", "running-child-b"]
            .map(|child_session_id| Slot {
                session_id: busy.session_id.clone(),
                child_session_id: child_session_id.into(),
                resource: Some(SubagentResourceClaim {
                    resource_key: "workspace-a".into(),
                    access_mode: SubagentResourceAccessMode::Shared,
                }),
            })
            .into();
        let runtime = tokio::runtime::Runtime::new().expect("test runtime");
        runtime.block_on(async {
            let actor =
                RuntimeStoreActor::start(job_store.as_ref().clone()).expect("test Jobs actor");
            let selected = admit_jobs(&actor, &job_store, &contexts, active.clone())
                .await
                .expect("select from both Sessions")
                .dispatches;
            assert_eq!(selected.len(), 1);
            assert_eq!(selected[0].candidate.job.job_id, next_fresh);

            contexts
                .lock()
                .expect("fixture registry")
                .remove(&fresh.session_id);
            let selected = admit_jobs(&actor, &job_store, &contexts, active)
                .await
                .expect("select across busy Session's remaining children")
                .dispatches;
            actor.close().await.expect("close test Jobs actor");
            assert_eq!(selected.len(), 1);
            assert_eq!(selected[0].candidate.job.job_id, next_busy);
        });

        contexts.lock().expect("fixture registry").clear();
        let parent = activate_parent("single-session", "single-run");
        let jobs = seed_borrowed_queue(&job_store, &parent.session_id, &parent.run_id);
        let select = |active| {
            runtime.block_on(async {
                let actor =
                    RuntimeStoreActor::start(job_store.as_ref().clone()).expect("test actor");
                let selected = admit_jobs(&actor, &job_store, &contexts, active)
                    .await
                    .expect("admit borrowed jobs")
                    .dispatches;
                actor.close().await.expect("close test actor");
                selected
                    .into_iter()
                    .map(|item| (item.candidate.job.job_id, item.slot))
                    .collect::<Vec<_>>()
            })
        };
        let mut first = select(vec![]);
        assert_eq!(
            first.iter().map(|(id, _)| id).collect::<Vec<_>>(),
            jobs[..3].iter().collect::<Vec<_>>()
        );
        // A new scheduler has no local slots, but the previous worker's
        // three child leases still precede the fourth job.
        let update_jobs = |sql: &str, params: &[&(dyn postgres::types::ToSql + Sync)]| {
            job_store
                .with_client(|client| {
                    client
                        .execute(sql, params)
                        .map_err(|error| error.to_string())
                })
                .unwrap()
        };
        let future = now + 60_000;
        assert_eq!(
            update_jobs(
                "UPDATE runtime_jobs SET status='running', lease_owner='previous-worker',
                lease_expires_at_ms=$1 WHERE job_id=ANY($2::text[])",
                &[&future, &&jobs[..3]],
            ),
            3
        );
        assert!(select(vec![]).is_empty());
        let (finished, _) = first.remove(1);
        update_jobs(
            "UPDATE runtime_jobs SET status='leased', lease_expires_at_ms=1 WHERE job_id=$1",
            &[&finished],
        );
        assert!(
            select(vec![]).is_empty(),
            "expiry alone must not free a slot"
        );
        update_jobs(
            "UPDATE runtime_jobs SET status='queued', lease_owner=NULL, lease_expires_at_ms=NULL,
                lease_reclaim_count=1, lease_reclaim_not_before_ms=$2 WHERE job_id=$1",
            &[&finished, &future],
        );
        let recovered = select(vec![]);
        assert_eq!(recovered.len(), 1);
        assert_eq!(recovered[0].0, jobs[3]);

        // Local slots already account for both remaining leases.
        update_jobs(
            "UPDATE runtime_jobs SET status='succeeded' WHERE job_id=$1",
            &[&finished],
        );
        let refill = select(first.into_iter().map(|(_, slot)| slot).collect());
        assert_eq!(refill.len(), 1);
        assert_eq!(
            refill[0].0, jobs[3],
            "the fourth child precedes queued followups"
        );
    }

    pub(crate) fn seed_borrowed_queue(
        store: &PostgresRuntimeStore,
        session: &str,
        run: &str,
    ) -> Vec<String> {
        let parent = FixtureParent {
            session_id: session.into(),
            run_id: run.into(),
            turn_id: format!("turn-{run}"),
            created_at_ms: now_ms().unwrap() - 100,
        };
        (0..8)
            .map(|index| {
                seed_dispatch_job(
                    store,
                    &parent,
                    &format!("agent-{}", index % 4),
                    index + 10,
                    None,
                    false,
                )
            })
            .collect()
    }

    struct FixtureParent {
        session_id: String,
        run_id: String,
        turn_id: String,
        created_at_ms: i64,
    }

    fn seed_dispatch_job(
        store: &PostgresRuntimeStore,
        parent: &FixtureParent,
        child_session_id: &str,
        seq: i64,
        resource: Option<&str>,
        exclusive: bool,
    ) -> String {
        use centaeris_core::runtime::keys::external_context::{
            subagent_result_ref, subagent_work_packet_ref,
        };
        use centaeris_core::runtime::subagent::{
            build_subagent_run_job, SubagentRunJobRequest, SUBAGENT_WORK_PACKET_METADATA_SCHEMA,
        };
        use centaeris_core::session::external_context::{
            ExternalContextObject, EXTERNAL_CONTEXT_SCHEMA_VERSION,
        };
        use centaeris_core::session::store::{
            RuntimeStoreTransactionPort, UpsertExternalContextAndScheduleJobRequest,
        };

        let tool_call_id = format!("tool-call-{seq}");
        let child_turn_id = format!("child-turn-{seq}");
        let packet_ref = subagent_work_packet_ref(&format!("{child_session_id}-{seq}"));
        let at_ms = parent.created_at_ms + seq;
        let job = build_subagent_run_job(SubagentRunJobRequest {
            session_id: parent.session_id.clone(),
            parent_turn_id: parent.turn_id.clone(),
            tool_call_id: tool_call_id.clone(),
            subagent_id: child_session_id.to_owned(),
            work_packet_ref: packet_ref.clone(),
            checkpoint_id: None,
            run_at_ms: at_ms,
            created_at_ms: at_ms,
            max_retries: 0,
        });
        let tools = centaeris_core::tool::list_tool_contracts()
            .into_iter()
            .filter(|tool| matches!(tool.name.as_str(), "read" | "write" | "bash" | "edit"))
            .map(|tool| {
                serde_json::json!({
                    "name": tool.name,
                    "providerId": tool.provider_id,
                    "contractDigest": tool.contract_digest().expect("fixture tool digest"),
                    "concurrencySafe": tool.concurrency_safe
                })
            })
            .collect::<Vec<_>>();
        let state = resource.map_or_else(
            || serde_json::json!({}),
            |key| serde_json::json!({"subagentResourceKey": key}),
        );
        let cwd = std::env::current_dir().expect("fixture workspace");
        let job_id = job.job_id.clone();
        let packet = serde_json::json!({
            "run_context": {
                "schema": "agent_run_context_v1",
                "sessionId": parent.session_id,
                "branchId": child_session_id,
                "turnId": child_turn_id,
                "agentRunId": job_id,
                "agentRef": { "agentId": child_session_id, "agentRunId": job_id },
                "parentAgentRef": { "agentId": "parent", "agentRunId": parent.run_id },
                "parentTurnId": parent.turn_id,
                "depth": 1,
                "cwd": cwd,
                "cancellationScopeId": format!("cancel:{job_id}"),
                "parentCancellationScopeId": format!("cancel:{}", parent.run_id),
                "cancelOnParentCancel": true,
                "createdAtMs": at_ms
            },
            "task_brief": { "objective": "read fixture", "success_criteria": [], "constraints": [] },
            "hot_view": { "summary": "", "recent_message_ids": [], "state_kv": state },
            "object_refs": [],
            "allowedTools": ["read", "write", "bash", "edit"],
            "delegatedToolContracts": tools,
            "writablePathPrefixes": [cwd],
            "output_contract": { "response_mode": "summary", "expected_sections": [], "require_artifact_refs": false },
            "parent_checkpoint_id": exclusive.then_some("fixture-checkpoint"),
            "context_mode": if exclusive { "Move" } else { "Borrow" }
        });
        store
            .upsert_external_context_and_schedule_job(UpsertExternalContextAndScheduleJobRequest {
                object: ExternalContextObject {
                    schema_version: EXTERNAL_CONTEXT_SCHEMA_VERSION.to_owned(),
                    object_id: packet_ref,
                    object_kind: "subagent_work_packet".into(),
                    source_provider_id: "centaeris.core".into(),
                    source_tool_name: "agent".into(),
                    title: child_session_id.to_owned(),
                    content: packet.to_string(),
                    metadata: serde_json::json!({
                        "schema": SUBAGENT_WORK_PACKET_METADATA_SCHEMA,
                        "sessionId": parent.session_id,
                        "parentTurnId": parent.turn_id,
                        "childTurnId": child_turn_id,
                        "toolCallId": tool_call_id,
                        "subagentId": child_session_id,
                        "runtimeJobId": job_id,
                        "childSessionId": child_session_id,
                        "resultRef": subagent_result_ref(&job_id),
                    }),
                    updated_at_ms: at_ms,
                },
                job,
            })
            .expect("schedule a fixture child with a canonical packet");
        job_id
    }

    #[tokio::test]
    async fn fourth_session_starts_when_one_slot_frees_before_slow_siblings_finish() {
        use centaeris_core::runtime::subagent::{
            build_subagent_run_job, SubagentResourceAccessMode, SubagentRunJobRequest,
        };
        use std::collections::VecDeque;
        use std::sync::Mutex;
        use tokio::sync::{mpsc, Semaphore};

        let dispatches: VecDeque<_> = (1..=4)
            .map(|index| {
                let session_id = format!("session_{index}");
                let child_session_id = format!("child_{index}");
                let parent_agent_run_id = format!("run_{index}");
                Dispatch {
                    candidate: HostedSubagentCandidate {
                        job: build_subagent_run_job(SubagentRunJobRequest {
                            session_id: session_id.clone(),
                            parent_turn_id: format!("turn_{index}"),
                            tool_call_id: format!("call_{index}"),
                            subagent_id: format!("agent_{index}"),
                            work_packet_ref: format!("work_packet_{index}"),
                            checkpoint_id: None,
                            run_at_ms: 1,
                            created_at_ms: 1,
                            max_retries: 0,
                        }),
                        parent_agent_run_id,
                        child_session_id: child_session_id.clone(),
                        due_at_ms: 1,
                    },
                    slot: Slot {
                        resource: Some(SubagentResourceClaim {
                            resource_key: session_id.clone(),
                            access_mode: SubagentResourceAccessMode::Shared,
                        }),
                        session_id,
                        child_session_id,
                    },
                }
            })
            .collect();
        let pending = Mutex::new(dispatches);
        let release_fast = Arc::new(Semaphore::new(0));
        let release_slow = Arc::new(Semaphore::new(0));
        let (started, mut starts) = mpsc::unbounded_channel();
        let (finished, mut finishes) = mpsc::unbounded_channel();
        let task = tokio::spawn({
            let release_fast = release_fast.clone();
            let release_slow = release_slow.clone();
            async move {
                let wake = WorkWake::default();
                run_worker(
                    &wake,
                    |active| {
                        let mut pending = pending.lock().expect("fixture queue");
                        let count = pending.len().min(MAX_PARALLELISM - active.len());
                        std::future::ready(Ok(Admission {
                            dispatches: pending.drain(..count).collect(),
                            recheck_after: ACTIVE_RECHECK,
                        }))
                    },
                    |dispatch| {
                        let release_fast = release_fast.clone();
                        let release_slow = release_slow.clone();
                        let started = started.clone();
                        let finished = finished.clone();
                        async move {
                            let session = dispatch.slot.session_id;
                            started.send(session.clone()).expect("observe started job");
                            if session == "session_1" {
                                release_fast
                                    .acquire()
                                    .await
                                    .expect("release fast job")
                                    .forget();
                                return Err("expected fast job failure".to_owned());
                            }
                            if session != "session_4" {
                                release_slow
                                    .acquire()
                                    .await
                                    .expect("release slow job")
                                    .forget();
                                finished.send(session).expect("observe finished sibling");
                            }
                            Ok(())
                        }
                    },
                )
                .await;
            }
        });
        let max_wait = Duration::from_secs(2);
        let initial = tokio::time::timeout(max_wait, async {
            let mut sessions = HashSet::new();
            for _ in 0..3 {
                sessions.insert(starts.recv().await.expect("started job"));
            }
            sessions
        })
        .await
        .expect("start the three initial Sessions");
        assert_eq!(
            initial,
            HashSet::from_iter(["session_1", "session_2", "session_3"].map(str::to_owned))
        );

        release_fast.add_permits(1);
        let fourth_before_release = tokio::time::timeout(max_wait, starts.recv()).await;
        release_slow.add_permits(2);
        let completed = tokio::time::timeout(max_wait, async {
            let mut sessions = HashSet::new();
            for _ in 0..2 {
                sessions.insert(finishes.recv().await.expect("finished sibling"));
            }
            sessions
        })
        .await
        .expect("the failed job must leave both running siblings alive");
        task.abort();

        assert_eq!(
            completed,
            HashSet::from_iter(["session_2", "session_3"].map(str::to_owned))
        );
        assert_eq!(
            fourth_before_release.ok().flatten().as_deref(),
            Some("session_4"),
            "a free slot should admit the fourth Session while both slow siblings are blocked"
        );
    }

    #[tokio::test(start_paused = true)]
    async fn worker_rechecks_empty_admission_at_next_due_time() {
        let (scanned, mut scans) = tokio::sync::mpsc::unbounded_channel();
        let task = tokio::spawn(async move {
            run_worker(
                &WorkWake::default(),
                |_| {
                    scanned.send(Instant::now()).expect("observe queue scan");
                    std::future::ready(Ok(Admission {
                        dispatches: Vec::new(),
                        recheck_after: due_recheck_delay(1000, Some(1750)),
                    }))
                },
                |_| std::future::ready(Ok(())),
            )
            .await;
        });
        let first = scans.recv().await.expect("initial scan");
        tokio::time::advance(Duration::from_millis(749)).await;
        assert!(scans.try_recv().is_err(), "the job is still in backoff");
        tokio::time::advance(Duration::from_millis(1)).await;
        let second = scans.recv().await.expect("scan when backoff expires");
        task.abort();

        assert_eq!(second - first, Duration::from_millis(750));
        assert_eq!(due_recheck_delay(1000, Some(999)), ACTIVE_RECHECK);
        assert_eq!(due_recheck_delay(1000, Some(11_000)), IDLE_RECHECK);
        assert_eq!(due_recheck_delay(1000, None), IDLE_RECHECK);
    }
}
