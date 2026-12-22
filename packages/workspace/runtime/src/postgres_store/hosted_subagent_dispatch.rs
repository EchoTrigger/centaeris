use centaeris_core::runtime::subagent::SUBAGENT_RUN_JOB_KIND;
use centaeris_core::session::reliability::{RuntimeJobRecord, AGENT_RUN_LIFECYCLE_JOB_KIND};

use super::reliability::{row_job, JOB_COLUMNS};
use super::runtime::to_i64;
use super::PostgresRuntimeStore;

#[derive(Clone)]
pub(crate) struct HostedSubagentParent {
    pub(crate) agent_run_id: String,
    pub(crate) session_id: String,
    pub(crate) lifecycle_job_id: String,
    pub(crate) lease_owner: String,
}

#[derive(Clone)]
pub(crate) struct HostedSubagentCandidate {
    pub(crate) job: RuntimeJobRecord,
    pub(crate) parent_agent_run_id: String,
    pub(crate) child_session_id: String,
    pub(crate) due_at_ms: i64,
}

pub(super) fn pending_children(
    client: &mut impl postgres::GenericClient,
    session_id: &str,
    parent_agent_run_id: &str,
) -> Result<bool, String> {
    client
        .query_one(
            "SELECT EXISTS (
                    SELECT 1 FROM runtime.subagent_job_bindings b
                    JOIN runtime.runtime_jobs j USING (job_id)
                    WHERE b.parent_agent_run_id=$1 AND j.session_id=$2
                      AND j.job_kind=$3 AND j.status IN ('queued','leased','running')
                )",
            &[&parent_agent_run_id, &session_id, &SUBAGENT_RUN_JOB_KIND],
        )
        .map(|row| row.get(0))
        .map_err(|error| error.to_string())
}

impl PostgresRuntimeStore {
    pub(crate) fn has_unfinished_hosted_children(
        &self,
        session_id: &str,
        parent_agent_run_id: &str,
    ) -> Result<bool, String> {
        self.with_client(|client| pending_children(client, session_id, parent_agent_run_id))
    }

    pub(crate) fn list_occupied_hosted_subagent_jobs(
        &self,
        parents: &[HostedSubagentParent],
        excluded_child_session_ids: &[String],
        now_ms: i64,
        limit: usize,
    ) -> Result<Vec<HostedSubagentCandidate>, String> {
        self.list_hosted_subagent_jobs(
            parents,
            excluded_child_session_ids,
            now_ms,
            None,
            None,
            limit,
        )
    }

    pub(crate) fn list_due_hosted_subagent_jobs(
        &self,
        parents: &[HostedSubagentParent],
        excluded_child_session_ids: &[String],
        now_ms: i64,
        after: Option<&HostedSubagentCandidate>,
        limit: usize,
    ) -> Result<Vec<HostedSubagentCandidate>, String> {
        self.list_hosted_subagent_jobs(
            parents,
            excluded_child_session_ids,
            now_ms,
            Some(now_ms),
            after,
            limit,
        )
    }

    pub(crate) fn next_hosted_subagent_due(
        &self,
        parents: &[HostedSubagentParent],
        excluded_child_session_ids: &[String],
        now_ms: i64,
    ) -> Result<Option<i64>, String> {
        self.list_hosted_subagent_jobs(
            parents,
            excluded_child_session_ids,
            now_ms,
            Some(i64::MAX),
            None,
            1,
        )
        .map(|jobs| jobs.first().map(|candidate| candidate.due_at_ms))
    }

    // No due-time window selects occupied slots. Even an expired lease
    // occupies its slot until the lifecycle worker actually reclaims it.
    fn list_hosted_subagent_jobs(
        &self,
        parents: &[HostedSubagentParent],
        excluded_child_session_ids: &[String],
        now_ms: i64,
        max_due_at_ms: Option<i64>,
        after: Option<&HostedSubagentCandidate>,
        limit: usize,
    ) -> Result<Vec<HostedSubagentCandidate>, String> {
        if parents.is_empty() || limit == 0 {
            return Ok(Vec::new());
        }
        let mut run_ids = Vec::with_capacity(parents.len());
        let mut session_ids = Vec::with_capacity(parents.len());
        let mut lifecycle_ids = Vec::with_capacity(parents.len());
        let mut lease_owners = Vec::with_capacity(parents.len());
        for parent in parents {
            run_ids.push(parent.agent_run_id.as_str());
            session_ids.push(parent.session_id.as_str());
            lifecycle_ids.push(parent.lifecycle_job_id.as_str());
            lease_owners.push(parent.lease_owner.as_str());
        }
        let after_due = after.map(|candidate| candidate.due_at_ms);
        let after_created = after.map(|candidate| candidate.job.created_at_ms);
        let after_id = after.map(|candidate| candidate.job.job_id.as_str());
        let limit = to_i64(limit)?;
        self.with_client(|client| {
            client
                .query(
                    &format!(
                        "SELECT {JOB_COLUMNS}, binding.parent_agent_run_id,
                            binding.child_session_id, timing.due_at_ms
                         FROM subagent_job_bindings binding
                         JOIN runtime_jobs job USING (job_id)
                         JOIN unnest($2::text[], $3::text[], $4::text[], $5::text[])
                             AS ready(ready_run, ready_session, ready_lifecycle, ready_owner)
                           ON ready.ready_run = binding.parent_agent_run_id
                          AND ready.ready_session = job.session_id
                         CROSS JOIN LATERAL (
                             SELECT GREATEST(job.run_at_ms, job.lease_reclaim_not_before_ms) AS due_at_ms
                         ) timing
                         WHERE job.job_kind = $1
                           AND binding.child_session_id <> ALL($6::text[])
                           AND (
                             ($13::bigint IS NULL AND job.status IN ('leased', 'running'))
                             OR (job.status = 'queued' AND timing.due_at_ms <= $13
                             AND NOT EXISTS (
                               SELECT 1 FROM subagent_job_bindings sibling
                               JOIN runtime_jobs occupied ON occupied.job_id = sibling.job_id
                               WHERE sibling.child_session_id = binding.child_session_id
                                 AND occupied.session_id = job.session_id
                                 AND (
                                     occupied.status IN ('leased', 'running')
                                     OR (
                                         occupied.status = 'queued'
                                         AND sibling.parent_agent_run_id = binding.parent_agent_run_id
                                         -- A retry moves the due time, not the child's queue position.
                                         -- For same-ms submissions the attempted head precedes new work.
                                         AND (occupied.created_at_ms,
                                              occupied.retry_count = 0 AND occupied.lease_reclaim_count = 0,
                                              occupied.run_at_ms, occupied.job_id)
                                           < (job.created_at_ms,
                                              job.retry_count = 0 AND job.lease_reclaim_count = 0,
                                              job.run_at_ms, job.job_id)
                                     )
                                 )
                             ))
                           )
                           AND EXISTS (
                               SELECT 1 FROM runtime_jobs parent
                               WHERE parent.job_id = ready.ready_lifecycle
                                 AND parent.session_id = ready.ready_session
                                 AND parent.job_kind = $8
                                 AND parent.status = 'running'
                                 AND parent.lease_owner = ready.ready_owner
                                 AND parent.lease_expires_at_ms > $7
                           )
                           AND ($9::bigint IS NULL OR
                               (timing.due_at_ms, job.created_at_ms, job.job_id) > ($9, $10, $11))
                         ORDER BY timing.due_at_ms, job.created_at_ms, job.job_id
                         LIMIT $12"
                    ),
                    &[
                        &SUBAGENT_RUN_JOB_KIND,
                        &run_ids,
                        &session_ids,
                        &lifecycle_ids,
                        &lease_owners,
                        &excluded_child_session_ids,
                        &now_ms,
                        &AGENT_RUN_LIFECYCLE_JOB_KIND,
                        &after_due,
                        &after_created,
                        &after_id,
                        &limit,
                        &max_due_at_ms,
                    ],
                )
                .map_err(|error| format!("select hosted subagent jobs failed: {error}"))?
                .iter()
                .map(|row| {
                    Ok(HostedSubagentCandidate {
                        job: row_job(row)?,
                        parent_agent_run_id: row.get("parent_agent_run_id"),
                        child_session_id: row.get("child_session_id"),
                        due_at_ms: row.get("due_at_ms"),
                    })
                })
                .collect()
        })
    }
}
