-- Shared by the relay and native transport. A parent can finish while its
-- execution controller remains leased to drain already accepted child jobs.
SELECT lifecycle.lease_owner
FROM runtime.runtime_jobs lifecycle
JOIN public.app_core_sessionenvironment controller
  ON controller.controller_lease_owner = lifecycle.lease_owner
WHERE lifecycle.job_id = 'agent_run.lifecycle:' || run.id
  AND lifecycle.job_kind = 'agent_run.lifecycle' AND lifecycle.status = 'running'
  AND lifecycle.lease_purpose = 'execute' AND lifecycle.session_id = run.session_id
  AND lifecycle.idempotency_key = lifecycle.job_id || ':' || requested.authorization_digest
  AND lifecycle.payload_ref = 'record:agent_run:' || run.id
  AND lifecycle.lease_expires_at_ms > (EXTRACT(EPOCH FROM clock_timestamp()) * 1000)::bigint
  AND controller.id = run.environment_id AND controller.session_id = run.session_id
  AND controller.controller_run_id = run.id AND controller.controller_purpose = 'execute'
  AND NOT controller.controller_released AND run."preAdmissionCancelledAt" IS NULL
  AND NOT EXISTS (
      SELECT 1 FROM runtime.runtime_events AS control_fact
      WHERE (control_fact.event_id, control_fact.event_type) IN (
          ('agent_run_cancel_requested:' || run.id, 'runtime.agent_run.cancel_requested.v1'),
          ('agent_run_pre_admission_failure:' || run.id, 'runtime.agent_run.pre_admission_failure.v1')
      )
  )
  AND (
      (requested.child_job_id IS NULL AND requested.child_lease_owner IS NULL)
      OR EXISTS (
          SELECT 1 FROM runtime.runtime_jobs child
          JOIN runtime.subagent_job_bindings binding ON binding.job_id = child.job_id
          JOIN runtime.external_context_objects packet ON packet.object_id = child.payload_ref
          CROSS JOIN LATERAL (
              SELECT COALESCE(packet.content::jsonb->'workPacket', packet.content::jsonb)
                     ->'run_context' AS ctx
          ) work
          WHERE child.job_id = requested.child_job_id AND child.session_id = run.session_id
            AND child.job_kind = 'subagent.run' AND child.status = 'running'
            AND child.lease_purpose = 'execute' AND child.lease_owner = requested.child_lease_owner
            AND child.lease_expires_at_ms > (EXTRACT(EPOCH FROM clock_timestamp()) * 1000)::bigint
            AND binding.parent_agent_run_id = run.id AND binding.child_session_id <> run.session_id
            AND work.ctx#>>'{parentAgentRef,agentRunId}' = binding.parent_agent_run_id
            AND work.ctx->>'agentRunId' = child.job_id
            AND work.ctx->>'sessionId' = child.session_id
            AND work.ctx->>'branchId' = binding.child_session_id
            AND work.ctx->>'parentTurnId' = child.branch_id
            AND NOT EXISTS (
                SELECT 1 FROM runtime.runtime_events
                WHERE event_id = 'subagent_cancel_requested:' || child.job_id
                  AND event_type = 'subagent.cancel_requested.v1'
            )
      )
  )
  -- The committed terminal fact can precede the status projection. Only a
  -- normal completion permits a child to continue, never a parent request.
  AND (
      SELECT CASE
          WHEN count(*) = 0 THEN run.status IN ('queued', 'running')
          ELSE requested.child_job_id IS NOT NULL AND count(*) = 1
              AND bool_and(terminal.payload->>'type' = 'agent_run_completed')
              AND run.status IN ('queued', 'running', 'completed')
          END
      FROM public.app_core_sessionevent AS terminal
      WHERE terminal.workspace_id = run.workspace_id AND terminal.session_id = run.session_id
        AND terminal.agent_run_id = run.id AND NOT terminal.session_level
        AND terminal.payload->>'type' IN ('agent_run_completed', 'agent_run_failed', 'agent_run_interrupted')
  )
