use super::{reset_store, test_url, PostgresRuntimeStore};
use crate::postgres_store::hosted_subagent_dispatch::HostedSubagentParent;
use centaeris_core::session::reliability::RuntimeBackoffPolicy;

#[test]
#[ignore = "requires destructive dedicated Postgres test database"]
fn postgres_subagent_ready_selection_applies_authority_and_due_before_limit() {
    let _guard = super::TEST_LOCK.lock().unwrap();
    let url = test_url();
    reset_store(&url);
    let store = PostgresRuntimeStore::new(&url).unwrap();
    store
        .with_client(|client| {
            let policy = serde_json::to_string(&RuntimeBackoffPolicy::default()).unwrap();
            client
                .execute(
                    "INSERT INTO runtime_jobs
                        (job_id, job_kind, status, run_at_ms, lease_owner, lease_expires_at_ms,
                         backoff_policy_json, idempotency_key, session_id, created_at_ms, updated_at_ms)
                     VALUES
                        ('ready-lifecycle', 'agent_run.lifecycle', 'running', 0, 'ready-owner',
                         3000, $1, 'ready-lifecycle', 'ready-session', 0, 0),
                        ('stale-lifecycle', 'agent_run.lifecycle', 'running', 0, 'other-owner',
                         3000, $1, 'stale-lifecycle', 'stale-session', 0, 0),
                        ('expired-lifecycle', 'agent_run.lifecycle', 'running', 0, 'expired-owner',
                         2000, $1, 'expired-lifecycle', 'expired-session', 0, 0)",
                    &[&policy],
                )
                .map_err(|error| error.to_string())?;
            client
                .execute(
                    "WITH candidates AS (
                         SELECT 'unready-' || i AS id, 'unready-run' AS parent_run,
                             'unready-session' AS session_id, 'unknown-' || i AS child_session,
                             10::bigint AS due, NULL::bigint AS backoff
                         FROM generate_series(1, 64) i
                         UNION ALL VALUES
                             ('stale', 'stale-run', 'stale-session', 'stale-child', 10, NULL),
                             ('expired', 'expired-run', 'expired-session', 'expired-child', 10, NULL),
                             ('wrong-session', 'ready-run', 'unready-session', 'wrong-child', 10, NULL),
                             ('future', 'ready-run', 'ready-session', 'future-child', 3000, NULL),
                             ('in-backoff', 'ready-run', 'ready-session', 'backoff-child', 10, 3000),
                             ('after-backoff', 'ready-run', 'ready-session', 'backoff-child', 11, NULL),
                             ('retry-head', 'ready-run', 'ready-session', 'retry-child', 3000, NULL),
                             ('after-retry', 'ready-run', 'ready-session', 'retry-child', 12, NULL),
                             ('retired-head', 'retired-run', 'ready-session', 'first-child', 1, NULL),
                             ('reclaimed', 'ready-run', 'ready-session', 'same-tick', 3000, 3000),
                             ('after-reclaim', 'ready-run', 'ready-session', 'same-tick', 13, NULL),
                             ('excluded', 'ready-run', 'ready-session', 'active-child', 10, NULL),
                             ('durable-child-owner', 'ready-run', 'ready-session', 'durable-child', 0, NULL),
                             ('durable-child-successor', 'ready-run', 'ready-session', 'durable-child', 10, NULL),
                             ('ready-first', 'ready-run', 'ready-session', 'first-child', 20, NULL),
                             ('ready-second', 'ready-run', 'ready-session', 'second-child', 10, 30)
                     ), jobs AS (
                         INSERT INTO runtime_jobs
                             (job_id, job_kind, status, run_at_ms, lease_reclaim_not_before_ms,
                              backoff_policy_json, idempotency_key, session_id, created_at_ms,
                              updated_at_ms, lease_reclaim_count)
                         SELECT id, 'subagent.run', 'queued', due, backoff, $1, id, session_id,
                             CASE WHEN id='after-retry' THEN 1 ELSE 0 END, 1,
                             CASE WHEN id='reclaimed' THEN 1 ELSE 0 END
                         FROM candidates
                         RETURNING job_id
                     )
                     INSERT INTO subagent_job_bindings
                         (job_id, parent_agent_run_id, child_session_id, cancel_on_parent_cancel)
                     SELECT jobs.job_id, candidates.parent_run, candidates.child_session, TRUE
                     FROM jobs JOIN candidates ON candidates.id = jobs.job_id",
                    &[&policy],
                )
                .map_err(|error| error.to_string())?;
            client
                .execute(
                    "UPDATE runtime_jobs SET status='running', lease_owner='child-owner',
                         lease_expires_at_ms=2500 WHERE job_id='durable-child-owner'",
                    &[],
                )
                .map_err(|error| error.to_string())?;
            Ok(())
        })
        .unwrap();
    let parents = [
        HostedSubagentParent {
            agent_run_id: "ready-run".into(),
            session_id: "ready-session".into(),
            lifecycle_job_id: "ready-lifecycle".into(),
            lease_owner: "ready-owner".into(),
        },
        HostedSubagentParent {
            agent_run_id: "stale-run".into(),
            session_id: "stale-session".into(),
            lifecycle_job_id: "stale-lifecycle".into(),
            lease_owner: "lost-owner".into(),
        },
        HostedSubagentParent {
            agent_run_id: "expired-run".into(),
            session_id: "expired-session".into(),
            lifecycle_job_id: "expired-lifecycle".into(),
            lease_owner: "expired-owner".into(),
        },
    ];
    let excluded = ["active-child".into()];
    let first = store
        .list_due_hosted_subagent_jobs(&parents, &excluded, 2000, None, 1)
        .unwrap();
    assert_eq!(first.len(), 1);
    assert_eq!(first[0].job.job_id, "ready-first");
    assert_eq!(first[0].parent_agent_run_id, "ready-run");
    assert_eq!(first[0].child_session_id, "first-child");
    let next = store
        .list_due_hosted_subagent_jobs(&parents, &excluded, 2000, first.first(), 3)
        .unwrap();
    assert_eq!(next.len(), 1);
    assert_eq!(next[0].job.job_id, "ready-second");

    let excluded = [
        "active-child".into(),
        "first-child".into(),
        "second-child".into(),
    ];
    assert_eq!(
        store
            .next_hosted_subagent_due(&parents, &excluded, 2000)
            .unwrap(),
        Some(3000),
    );
    assert_eq!(
        store.next_hosted_subagent_due(&[], &[], 2000).unwrap(),
        None
    );

    store
        .with_client(|client| {
            client
                .execute(
                    "UPDATE runtime_jobs SET status='succeeded', lease_owner=NULL,
                         lease_expires_at_ms=NULL WHERE job_id IN ('durable-child-owner', 'in-backoff', 'retry-head', 'reclaimed')",
                    &[],
                )
                .map_err(|error| error.to_string())?;
            Ok(())
        })
        .unwrap();
    let successor = store
        .list_due_hosted_subagent_jobs(&parents, &excluded, 2000, None, 4)
        .unwrap();
    assert_eq!(
        successor
            .iter()
            .map(|job| job.job.job_id.as_str())
            .collect::<Vec<_>>(),
        [
            "durable-child-successor",
            "after-backoff",
            "after-retry",
            "after-reclaim"
        ]
    );
}
