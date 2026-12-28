use super::*;
use centaeris_core::execution::ExecutionCancellationProbe;
use centaeris_core::runtime::subagent::SUBAGENT_RUN_JOB_KIND;
use centaeris_core::session::reliability::{
    RuntimeJobRecord, RuntimeJobStorePort, WakeRuntimeJobDisposition, WakeRuntimeJobRequest,
};
use postgres::fallible_iterator::FallibleIterator;
use std::sync::atomic::{AtomicBool, AtomicUsize, Ordering};
use std::sync::mpsc;
use std::time::Duration;

fn running_child(store: &PostgresRuntimeStore, id: &str) -> RuntimeJobRecord {
    let mut job = super::super::job(id, id);
    job.job_kind = SUBAGENT_RUN_JOB_KIND.to_string();
    job.status = RuntimeJobStatus::Running;
    job.lease_owner = Some(format!("owner-{id}"));
    job.lease_expires_at_ms = Some(4_000_000_000_000);
    job.session_id = Some("sess_1".to_string());
    store
        .schedule_runtime_job(ScheduleRuntimeJobRequest { job: job.clone() })
        .unwrap();
    job
}

fn dispatch(
    store: &PostgresRuntimeStore,
    parent: &Run,
    allocation: &RetainedInstanceAllocation,
    probe: &ExecutionCancellationProbe,
    operation: impl FnOnce(&RetainedInstanceAllocation) -> Result<(), String> + Send,
) -> Result<(), String> {
    if let Some(reason) = probe()? {
        return Err(reason);
    }
    let profile = parent.original.environment_profile.digest()?;
    store.with_retained_instance_operation(
        &parent.request("subagent-shared-execution", &profile),
        allocation,
        operation,
    )
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_subagent_shared_parent_authority_preserves_parallel_multistep_execution() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let (_url, store, mut db) = setup();
    let parent = run(&store, &mut db, "subagent-shared-parent", 1);
    let physical = Arc::new(Mutex::new(Vec::new()));
    let allocation = prepare(&store, &parent, "subagent-shared-execution", &physical).unwrap();
    let probes = (0..3)
        .map(|index| {
            let child = running_child(&store, &format!("subagent-parallel-{index}"));
            crate::hosted_subagent_cancellation_probe(
                Arc::new(store.clone()),
                &child,
                Arc::new(|| Ok(None)),
                true,
            )
            .unwrap()
        })
        .collect::<Vec<_>>();
    let calls = AtomicUsize::new(0);
    let (entered_tx, entered_rx) = mpsc::channel();
    std::thread::scope(|scope| {
        let mut releases = Vec::new();
        let mut workers = Vec::new();
        for probe in &probes {
            let (release_tx, release_rx) = mpsc::channel();
            releases.push(release_tx);
            let entered_tx = entered_tx.clone();
            let store = &store;
            let parent = &parent;
            let allocation = &allocation;
            let calls = &calls;
            workers.push(scope.spawn(move || {
                dispatch(store, parent, allocation, probe.as_ref(), move |actual| {
                    assert_eq!(actual.instance_id, allocation.instance_id);
                    assert_eq!(actual.container_id, allocation.container_id);
                    calls.fetch_add(1, Ordering::SeqCst);
                    entered_tx.send(()).map_err(|error| error.to_string())?;
                    release_rx
                        .recv_timeout(Duration::from_secs(10))
                        .map_err(|error| error.to_string())
                })?;
                dispatch(store, parent, allocation, probe.as_ref(), |actual| {
                    assert_eq!(actual.instance_id, allocation.instance_id);
                    calls.fetch_add(1, Ordering::SeqCst);
                    Ok(())
                })
            }));
        }
        // All first operations must overlap; serializing children cannot satisfy this.
        let overlap = (0..probes.len())
            .map(|_| entered_rx.recv_timeout(Duration::from_secs(5)))
            .collect::<Result<Vec<_>, _>>();
        for release in releases {
            let _ = release.send(());
        }
        let results = workers
            .into_iter()
            .map(|worker| worker.join().unwrap())
            .collect::<Vec<_>>();
        assert!(
            overlap.is_ok(),
            "child operations failed to overlap: {results:?}"
        );
        for result in results {
            result.unwrap();
        }
    });
    assert_eq!(calls.load(Ordering::SeqCst), 6);
    assert_eq!(physical.lock().unwrap().len(), 1);
    for probe in probes {
        assert_eq!(probe().unwrap(), None);
    }
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_subagent_stable_parent_authority_does_not_bypass_child_fences() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let (_url, store, mut db) = setup();
    let parent = run(&store, &mut db, "subagent-fenced-parent", 1);
    let physical = Arc::new(Mutex::new(Vec::new()));
    let allocation = prepare(&store, &parent, "subagent-shared-execution", &physical).unwrap();
    let sibling = running_child(&store, "subagent-current-sibling");
    let parent_cancelled = Arc::new(AtomicBool::new(false));
    let parent_lease_current = Arc::new(AtomicBool::new(true));
    let observed_parent_cancelled = parent_cancelled.clone();
    let observed_parent_lease_current = parent_lease_current.clone();
    let parent_probe: Arc<ExecutionCancellationProbe> = Arc::new(move || {
        Ok(crate::agent_run_execution_control_reason(
            crate::postgres_store::AgentRunExecutionControlState {
                cancellation_requested: observed_parent_cancelled.load(Ordering::SeqCst),
                lifecycle_lease_current: observed_parent_lease_current.load(Ordering::SeqCst),
            },
        ))
    });
    let sibling_probe = crate::hosted_subagent_cancellation_probe(
        Arc::new(store.clone()),
        &sibling,
        parent_probe.clone(),
        true,
    )
    .unwrap();
    let independent_probe = crate::hosted_subagent_cancellation_probe(
        Arc::new(store.clone()),
        &sibling,
        parent_probe.clone(),
        false,
    )
    .unwrap();
    let calls = AtomicUsize::new(0);
    for (id, update, expected) in [
        (
            "subagent-cancelled",
            "UPDATE runtime.runtime_jobs SET status='cancelled',last_error='user_cancelled' WHERE job_id=$1",
            "user_cancelled",
        ),
        (
            "subagent-reclaimed",
            "UPDATE runtime.runtime_jobs SET lease_owner='replacement-owner' WHERE job_id=$1",
            "subagent_lease_lost",
        ),
        (
            "subagent-expired",
            "UPDATE runtime.runtime_jobs SET lease_expires_at_ms=1 WHERE job_id=$1",
            "subagent_lease_lost",
        ),
    ] {
        let child = running_child(&store, id);
        let probe = crate::hosted_subagent_cancellation_probe(
            Arc::new(store.clone()),
            &child,
            parent_probe.clone(),
            true,
        )
        .unwrap();
        dispatch(&store, &parent, &allocation, probe.as_ref(), |_| {
            calls.fetch_add(1, Ordering::SeqCst);
            Ok(())
        })
        .unwrap();
        db.execute(update, &[&id]).unwrap();
        let before = calls.load(Ordering::SeqCst);
        let rejected = dispatch(&store, &parent, &allocation, probe.as_ref(), |_| {
            calls.fetch_add(1, Ordering::SeqCst);
            Ok(())
        });
        assert_eq!(rejected.unwrap_err(), expected);
        assert_eq!(calls.load(Ordering::SeqCst), before);
        dispatch(&store, &parent, &allocation, sibling_probe.as_ref(), |_| {
            calls.fetch_add(1, Ordering::SeqCst);
            Ok(())
        })
        .unwrap();
    }
    assert_eq!(calls.load(Ordering::SeqCst), 6);
    assert_eq!(physical.lock().unwrap().len(), 1);
    parent_cancelled.store(true, Ordering::SeqCst);
    assert_eq!(
        sibling_probe().unwrap().as_deref(),
        Some("agent_run_cancel_requested")
    );
    assert_eq!(independent_probe().unwrap(), None);
    parent_lease_current.store(false, Ordering::SeqCst);
    for cancellation_requested in [false, true] {
        parent_cancelled.store(cancellation_requested, Ordering::SeqCst);
        assert_eq!(
            independent_probe().unwrap().as_deref(),
            Some("agent_run_lifecycle_lease_lost")
        );
        assert_eq!(
            sibling_probe().unwrap().as_deref(),
            Some("agent_run_lifecycle_lease_lost")
        );
    }
    assert_eq!(
        store
            .get_runtime_job(&sibling.job_id)
            .unwrap()
            .unwrap()
            .status,
        RuntimeJobStatus::Running,
        "the running child retains its lease until execution has settled"
    );
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_subagent_owned_wait_consumes_wakes_without_handing_off_parent_authority() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let (url, store, mut db) = setup();
    let parent = run(&store, &mut db, "subagent-wait-parent", 1);
    let physical = Arc::new(Mutex::new(Vec::new()));
    let allocation = prepare(&store, &parent, "subagent-shared-execution", &physical).unwrap();
    let mut listener = Client::connect(&url, NoTls).unwrap();
    listener
        .batch_execute("LISTEN runtime_job_wake_v1")
        .unwrap();
    for source in ["first-child", "second-child"] {
        let request = WakeRuntimeJobRequest {
            job_id: parent.fence.job_id.clone(),
            source_job_id: source.to_string(),
            woken_at_ms: 100,
            transition_reason: "runtime_job_terminal".to_string(),
        };
        assert_eq!(
            store.wake_runtime_job(request.clone()).unwrap(),
            WakeRuntimeJobDisposition::Active
        );
        let notification = listener
            .notifications()
            .timeout_iter(Duration::from_secs(2))
            .next()
            .unwrap()
            .expect("an active owner must receive the committed wake notification");
        assert_eq!(notification.payload(), parent.fence.job_id);
        // The notification was sent before this new waiter registered. The
        // persisted receipt must still wake it, without requiring a timeout.
        assert!(store
            .wait_for_owned_runtime_job_wake(&parent.fence, Duration::ZERO)
            .unwrap());
        assert_eq!(
            store.wake_runtime_job(request).unwrap(),
            WakeRuntimeJobDisposition::Active
        );
        assert!(!store
            .wait_for_owned_runtime_job_wake(&parent.fence, Duration::ZERO)
            .unwrap());
        dispatch(&store, &parent, &allocation, &|| Ok(None), |_| Ok(())).unwrap();
        let job = store
            .get_runtime_job(&parent.fence.job_id)
            .unwrap()
            .unwrap();
        assert_eq!(job.status, RuntimeJobStatus::Running);
        assert_eq!(
            job.lease_owner.as_deref(),
            Some(parent.fence.lease_owner.as_str())
        );
    }
    assert_eq!(
        db.query_one(
            "SELECT count(*) FROM runtime.runtime_events WHERE task_id=$1 AND event_type='runtime_job_wake_consumed'",
            &[&parent.fence.job_id],
        ).unwrap().get::<_, i64>(0),
        2
    );
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_subagent_owned_wait_rejects_replaced_or_expired_parent_before_consuming_wake() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let (_url, store, mut db) = setup();
    let parent = run(&store, &mut db, "subagent-invalid-wait-parent", 1);
    store
        .wake_runtime_job(WakeRuntimeJobRequest {
            job_id: parent.fence.job_id.clone(),
            source_job_id: "finished-child".to_string(),
            woken_at_ms: 100,
            transition_reason: "runtime_job_terminal".to_string(),
        })
        .unwrap();
    for update in [
        "UPDATE runtime.runtime_jobs SET lease_owner='replacement' WHERE job_id=$1",
        "UPDATE runtime.runtime_jobs SET lease_owner=$2,lease_expires_at_ms=1 WHERE job_id=$1",
    ] {
        if update.contains("$2") {
            db.execute(update, &[&parent.fence.job_id, &parent.fence.lease_owner])
                .unwrap();
        } else {
            db.execute(update, &[&parent.fence.job_id]).unwrap();
        }
        assert_eq!(
            store
                .wait_for_owned_runtime_job_wake(&parent.fence, Duration::ZERO)
                .unwrap_err(),
            "owned runtime job wake lease rejected"
        );
        assert_eq!(
            db.query_one(
                "SELECT count(*) FROM runtime.runtime_events WHERE task_id=$1 AND event_type='runtime_job_wake_consumed'",
                &[&parent.fence.job_id],
            ).unwrap().get::<_, i64>(0),
            0
        );
    }
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_completed_parent_allows_only_current_child_on_original_sandbox() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let (_, store, mut db) = setup();
    let parent = run(&store, &mut db, "parent", 1);
    let physical = Arc::new(Mutex::new(Vec::new()));
    let allocation = prepare(&store, &parent, "subagent-shared-execution", &physical).unwrap();
    let child = running_child(&store, "subagent.run:accepted");
    let fence = RuntimeJobLeaseFence {
        job_id: child.job_id.clone(),
        job_kind: child.job_kind.clone(),
        lease_owner: child.lease_owner.unwrap(),
    };
    let delegated = store
        .hosted_execution_view("sess_1", "child", fence.clone())
        .unwrap();
    db.batch_execute(r#"
        INSERT INTO runtime.subagent_job_bindings VALUES ('subagent.run:accepted','parent','child',true);
        INSERT INTO public.app_core_sessionevent VALUES('ws_1','sess_1','parent',false,'{"type":"agent_run_completed"}');
    "#).unwrap();
    let invoke = |view: &PostgresRuntimeStore| {
        dispatch(view, &parent, &allocation, &|| Ok(None), |actual| {
            assert_eq!(actual.container_id, allocation.container_id);
            assert_eq!(actual.instance_id, allocation.instance_id);
            Ok(())
        })
    };
    // Core terminal can precede the application status projection.
    assert!(invoke(&store).is_err());
    invoke(&delegated).unwrap();
    db.batch_execute("UPDATE public.app_core_agentrun SET status='completed'")
        .unwrap();
    invoke(&delegated).unwrap();
    assert!(invoke(&store).is_err());
    for (session, target) in [("other", "child"), ("sess_1", "sibling")] {
        let foreign = store
            .hosted_execution_view(session, target, fence.clone())
            .unwrap();
        assert!(invoke(&foreign).is_err());
    }
    for (change, restore) in [
        ("UPDATE runtime.subagent_job_bindings SET parent_agent_run_id='other'", "UPDATE runtime.subagent_job_bindings SET parent_agent_run_id='parent'"),
        ("UPDATE runtime.runtime_jobs SET lease_owner='new' WHERE job_kind='subagent.run'", "UPDATE runtime.runtime_jobs SET lease_owner='owner-subagent.run:accepted' WHERE job_kind='subagent.run'"),
        ("UPDATE runtime.runtime_jobs SET lease_expires_at_ms=1 WHERE job_kind='subagent.run'", "UPDATE runtime.runtime_jobs SET lease_expires_at_ms=4000000000000 WHERE job_kind='subagent.run'"),
        ("UPDATE runtime.runtime_jobs SET status='cancelled' WHERE job_kind='subagent.run'", "UPDATE runtime.runtime_jobs SET status='running' WHERE job_kind='subagent.run'"),
        ("UPDATE public.app_core_workspacemembership SET suspended_at=now()", "UPDATE public.app_core_workspacemembership SET suspended_at=NULL"),
        ("UPDATE public.app_core_workspacemembership SET revoked_at=now()", "UPDATE public.app_core_workspacemembership SET revoked_at=NULL"),
        ("UPDATE public.app_core_workspacemembership SET role='revoked'", "UPDATE public.app_core_workspacemembership SET role='member'"),
        (r#"UPDATE public.app_core_sessionevent SET payload='{"type":"agent_run_interrupted"}'"#,r#"UPDATE public.app_core_sessionevent SET payload='{"type":"agent_run_completed"}'"#),
        ("DELETE FROM public.app_core_sessionevent",r#"INSERT INTO public.app_core_sessionevent VALUES('ws_1','sess_1','parent',false,'{"type":"agent_run_completed"}')"#),
    ] {
        db.batch_execute(change).unwrap();
        assert!(invoke(&delegated).is_err(), "{change}");
        db.batch_execute(restore).unwrap();
        invoke(&delegated).unwrap();
    }
    assert_eq!(physical.lock().unwrap().len(), 1);
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_subagent_accepted_queue_drains_after_parent_completion() {
    use crate::postgres_store::hosted_subagent_dispatch::HostedSubagentParent;
    use centaeris_core::runtime::keys::external_context::subagent_result_ref;
    use centaeris_core::runtime::persist_subagent_result_projection_from_scheduler_events;
    use centaeris_core::runtime::subagent::{
        claim_subagent_run_job_async, complete_subagent_run_job_async, ClaimSubagentRunJobsRequest,
        CompleteSubagentRunJobRequest,
    };
    use centaeris_core::session::reliability::StartRuntimeJobRequest;
    use centaeris_core::session::store::RuntimeStoreActor;

    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let (_, store, mut db) = setup();
    db.batch_execute(
        r#"ALTER TABLE public.app_core_session
        ADD COLUMN status text DEFAULT 'active', ADD COLUMN "purgedAt" timestamptz"#,
    )
    .unwrap();
    let parent = run(&store, &mut db, "parent", 1);
    let physical = Arc::new(Mutex::new(Vec::new()));
    let allocation = prepare(&store, &parent, "subagent-shared-execution", &physical).unwrap();
    let parent_job = store
        .get_runtime_job(&parent.fence.job_id)
        .unwrap()
        .unwrap();
    let owners = [HostedSubagentParent {
        agent_run_id: "parent".into(),
        session_id: "sess_1".into(),
        lifecycle_job_id: parent.fence.job_id.clone(),
        lease_owner: parent.fence.lease_owner.clone(),
    }];
    let ids =
        crate::hosted_subagent_dispatch::tests::seed_borrowed_queue(&store, "sess_1", "parent");
    let rt = tokio::runtime::Runtime::new().unwrap();
    let actor = rt.block_on(async { RuntimeStoreActor::start(store.clone()).unwrap() });
    let projection = store.subagent_terminal_projection_view("sess_1").unwrap();
    let claim = |index: usize| {
        let now = crate::now_ms().unwrap();
        let due = store
            .list_due_hosted_subagent_jobs(&owners, &[], now, None, 1)
            .unwrap();
        assert_eq!(due[0].job.job_id, ids[index]);
        let job = rt
            .block_on(claim_subagent_run_job_async(
                &actor,
                &ids[index],
                ClaimSubagentRunJobsRequest {
                    now_ms: now,
                    worker_id: "worker".into(),
                    session_id: Some("sess_1".into()),
                    limit: 1,
                    lease_ms: 60_000,
                },
            ))
            .unwrap()
            .unwrap()
            .job;
        let fence = RuntimeJobLeaseFence {
            job_id: job.job_id,
            job_kind: job.job_kind,
            lease_owner: job.lease_owner.unwrap(),
        };
        store
            .start_runtime_job(StartRuntimeJobRequest {
                job_id: fence.job_id.clone(),
                lease_owner: fence.lease_owner.clone(),
                started_at_ms: now,
            })
            .unwrap();
        let child = store
            .hosted_execution_view("sess_1", &due[0].child_session_id, fence.clone())
            .unwrap();
        (child, fence)
    };
    let mut active = std::collections::VecDeque::from([claim(0), claim(1), claim(2)]);
    db.batch_execute(
        r#"INSERT INTO public.app_core_sessionevent VALUES
        ('ws_1','sess_1','parent',false,'{"type":"agent_run_completed"}');
        UPDATE public.app_core_agentrun SET status='completed' WHERE id='parent'"#,
    )
    .unwrap();
    assert!(!store
        .has_unfinished_hosted_children("sess_1", "other")
        .unwrap());
    assert!(!store
        .has_unfinished_hosted_children("other", "parent")
        .unwrap());
    std::thread::scope(|scope| {
        let (entered, observed) = mpsc::sync_channel(1);
        let deadline = std::time::Instant::now() + Duration::from_secs(20);
        let controller_store = &store;
        let drain = scope.spawn(move || {
            crate::lifecycle_executor::drain_accepted_children(
                controller_store,
                &parent_job,
                || {
                    assert!(std::time::Instant::now() < deadline);
                    let _ = entered.try_send(());
                    Ok(())
                },
            )
            .unwrap();
        });
        observed.recv_timeout(Duration::from_secs(5)).unwrap();
        for index in 0..8 {
            assert!(!drain.is_finished());
            let (child, fence) = active.pop_front().unwrap();
            assert_eq!(fence.job_id, ids[index]);
            // Start writes the durable consumer before dispatch. All eight
            // jobs deliberately reuse the same tool call and command.
            let record = |operation| {
                crate::docker_execution_host::record_child_test_output(child.clone(), operation)
            };
            assert!(record("same").unwrap());
            assert!(!record("same").unwrap());
            assert_eq!(db.query_one(
                "SELECT count(*) FROM runtime.runtime_events e JOIN runtime.subagent_job_bindings b
                 ON b.job_id=e.task_id AND b.child_session_id=e.session_id
                 WHERE e.event_type='runtime.execution_output.ticket.v1' AND b.job_id=$1",
                &[&fence.job_id],
            ).unwrap().get::<_, i64>(0), 1);
            dispatch(&child, &parent, &allocation, &|| Ok(None), |actual| {
                assert_eq!(actual.instance_id, allocation.instance_id);
                assert_eq!(actual.container_id, allocation.container_id);
                Ok(())
            })
            .unwrap();
            let event = rt
                .block_on(complete_subagent_run_job_async(
                    &actor,
                    CompleteSubagentRunJobRequest {
                        output_refs: vec![subagent_result_ref(&fence.job_id)],
                        job_id: fence.job_id,
                        lease_owner: fence.lease_owner,
                        completed_at_ms: crate::now_ms().unwrap(),
                    },
                ))
                .unwrap();
            assert_eq!(
                persist_subagent_result_projection_from_scheduler_events(
                    &projection,
                    "sess_1",
                    &[event],
                )
                .unwrap(),
                1
            );
            assert!(dispatch(&child, &parent, &allocation, &|| Ok(None), |_| Ok(())).is_err());
            assert!(record("after-terminal").is_err());
            if index + 3 < ids.len() {
                active.push_back(claim(index + 3));
            }
        }
        drain.join().unwrap();
    });
    rt.block_on(actor.close()).unwrap();
    for id in ids {
        let job = store.get_runtime_job(&id).unwrap().unwrap();
        assert_eq!(job.status, RuntimeJobStatus::Succeeded);
        assert_eq!(job.output_refs, [subagent_result_ref(&id)]);
    }
    assert_eq!(
        db.query_one(
            "SELECT count(*) FROM runtime.runtime_job_outbox
        WHERE event_type='runtime_job.terminal' AND generation=0",
            &[]
        )
        .unwrap()
        .get::<_, i64>(0),
        8
    );
    db.batch_execute("UPDATE public.app_core_sessionenvironment SET controller_released=true")
        .unwrap();
    let next = run(&store, &mut db, "next", 2);
    let reused = prepare(&store, &next, "next-execution", &physical).unwrap();
    assert!(reused.reused);
    assert_eq!(reused.instance_id, allocation.instance_id);
    assert_eq!(physical.lock().unwrap().len(), 1);
}

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_subagent_takeover_restores_only_original_incarnation_without_parent_dispatch() {
    let _guard = TEST_LOCK.lock().unwrap_or_else(|error| error.into_inner());
    let (_, store, mut db) = setup();
    let mut parent = run(&store, &mut db, "parent", 1);
    let physical = Arc::new(Mutex::new(Vec::new()));
    let original = prepare(&store, &parent, "subagent-shared-execution", &physical).unwrap();
    let profile = parent.original.environment_profile.digest().unwrap();
    let child = running_child(&store, "subagent.run:accepted");
    db.batch_execute(r#"
        INSERT INTO runtime.subagent_job_bindings VALUES ('subagent.run:accepted','parent','child',true);
        INSERT INTO public.app_core_sessionevent VALUES('ws_1','sess_1','parent',false,'{"type":"agent_run_completed"}');
        UPDATE public.app_core_agentrun SET status='completed';
        UPDATE runtime.runtime_jobs SET lease_owner='new-controller' WHERE job_kind='agent_run.lifecycle';
        UPDATE public.app_core_sessionenvironment SET controller_epoch=2, controller_lease_owner='new-controller';
    "#).unwrap();
    let execution = store
        .child_execution_id(
            "parent",
            &parent.grant.payload.agent_run_authorization_digest,
        )
        .unwrap();
    assert_eq!(execution, "subagent-shared-execution");
    let reconnect = |run: &Run| {
        store.reconnect_child_allocation(&run.request(&execution, &profile), |a| {
            assert_eq!(a.container_id, original.container_id);
            assert_eq!(a.instance_id, original.instance_id);
            Ok(())
        })
    };
    assert!(reconnect(&parent).is_err());
    parent.fence.lease_owner = "new-controller".into();
    let mut payload = parent.grant.payload.clone();
    let controller = payload.controller.as_mut().unwrap();
    controller.controller_epoch = 2;
    controller.controller_lease_digest = controller_lease_digest("new-controller");
    parent.grant = sign(payload);
    let recovered = reconnect(&parent).unwrap();
    assert!(dispatch(&store, &parent, &recovered, &|| Ok(None), |_| Ok(())).is_err());
    let delegated = store
        .hosted_execution_view(
            "sess_1",
            "child",
            RuntimeJobLeaseFence {
                job_id: child.job_id,
                job_kind: child.job_kind,
                lease_owner: child.lease_owner.unwrap(),
            },
        )
        .unwrap();
    dispatch(&delegated, &parent, &recovered, &|| Ok(None), |_| Ok(())).unwrap();
    db.batch_execute(
        "UPDATE runtime.runtime_jobs SET status='succeeded' WHERE job_kind='subagent.run'",
    )
    .unwrap();
    assert!(reconnect(&parent).is_err());
    assert_eq!(physical.lock().unwrap().len(), 1);
}
