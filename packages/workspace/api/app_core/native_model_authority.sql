WITH requested AS (
    SELECT $1::text AS run_id, $2::text AS authorization_ref, $3::text AS authorization_digest,
           $4::text AS lease_owner, $5::text AS provider_id,
           $6::text AS child_job_id, $7::text AS child_lease_owner
)
SELECT jsonb_build_object(
    'agentRunId', run.id,
    'authorizationRef', grant_row.id,
    'authorizationDigest', grant_row.digest,
    'leaseOwner', job.lease_owner,
    'workspaceId', workspace.id,
    'sessionId', session.id,
    'environmentId', environment.id,
    'modelConfigRef', model.id,
    'providerId', provider.id,
    'providerTemplate', provider.template_id,
    'api', model."resolvedApi",
    'apiBase', model."resolvedApiBase",
    'model', model."modelName",
    'contextTokens', model."contextTokens",
    'maxOutputTokens', model."maxOutputTokens",
    'thinkingMode', grant_row.payload->>'thinkingMode',
    'thinkingModes', model."thinkingModes",
    'credentialId', credential.id,
    'credentialVersion', credential.version
)::text, (
    SELECT binding.child_session_id FROM runtime.subagent_job_bindings binding
    WHERE binding.job_id = requested.child_job_id AND binding.parent_agent_run_id = run.id
) AS child_session_id
/* dispatch_columns */
FROM requested
JOIN public.app_core_agentrun AS run ON run.id = requested.run_id
JOIN public.app_core_agentrunauthorization AS grant_row
  ON grant_row.agent_run_id = run.id
 AND grant_row.id = requested.authorization_ref
 AND grant_row.digest = requested.authorization_digest
JOIN public.app_core_workspace AS workspace
  ON workspace.id = run.workspace_id AND workspace.status = 'active'
JOIN public.app_core_workspacemembership AS member
  ON member.id = run.membership_ref AND member.workspace_id = workspace.id
 AND member.user_id = run.user_id AND member.role IN ('owner', 'admin', 'member')
 AND member.suspended_at IS NULL AND (member.revoked_at IS NULL OR run."createdAt" > member.revoked_at)
JOIN public.app_core_session AS session
  ON session.id = run.session_id AND session.workspace_id = workspace.id
 AND session.owner_id = run.user_id
 AND session."deletedAt" IS NULL AND session.current_environment_id = run.environment_id
JOIN public.app_core_sessionenvironment AS environment
  ON environment.id = run.environment_id AND environment.session_id = session.id
 AND environment.controller_run_id = run.id AND environment.controller_lease_owner = requested.lease_owner
 AND environment.controller_purpose = 'execute' AND NOT environment.controller_released
JOIN public.app_core_modelconfig AS model ON model.id = run."modelConfig_id"
JOIN public.app_core_modelprovider AS provider
  ON provider.id = model.provider_id AND provider.id = requested.provider_id
 AND provider.workspace_id = workspace.id AND provider.enabled AND provider."archivedAt" IS NULL
JOIN public.auth_user AS current_user_row ON current_user_row.id = member.user_id AND current_user_row.is_active
JOIN public.app_core_workspacemodelaccess AS access
  ON access.workspace_id = workspace.id AND access.family_id = model."familyId"
 AND model.enabled AND model."isCurrent"
 AND (
     access.chat_all_members OR EXISTS (
         SELECT 1
         FROM public.app_core_workspacemodelaccess_chat_groups AS permitted
         JOIN public.app_core_effective_group_membership AS belonging
           ON belonging.group_id = permitted.workspacegroup_id AND belonging.workspace_id = workspace.id
          AND belonging.membership_id = member.id
          AND (belonging.revoked_at IS NULL OR run."createdAt" > belonging.revoked_at)
         WHERE permitted.workspacemodelaccess_id = access.id
     )
 )
JOIN public.app_core_providercredential AS credential ON credential.provider_id = provider.id
JOIN LATERAL (
    /* model_execution_authority */
) job ON job.lease_owner = requested.lease_owner
/* dispatch_quotas */
WHERE model."resolvedApi" IN ('openai-responses', 'openai-completions', 'anthropic-messages')
  AND (
      (session.purpose = 'interactive' AND grant_row.payload->>'schema' = 'workspace.agent_run_authorization.v2')
      OR (
          session.purpose = 'agentRunApi' AND grant_row.payload->>'schema' = 'workspace.agent_run_authorization.v3'
          AND grant_row.payload#>>'{executionPolicy,purpose}' = 'agentRunApi'
          AND (grant_row.payload#>>'{executionPolicy,deadlineAtMs}')::bigint
              > (EXTRACT(EPOCH FROM clock_timestamp()) * 1000)::bigint
          AND member.role IN ('owner', 'admin')
          AND EXISTS (
              SELECT 1 FROM public.app_core_agentrunapioperation operation
              JOIN public.app_core_agentrunapicredential sponsor ON sponsor.id = operation.credential_id
              JOIN public.auth_user actor ON actor.id = sponsor.user_id AND actor.is_active
              WHERE operation."agentRunId" = run.id AND operation."sessionId" = session.id
                AND sponsor.workspace_id = workspace.id AND sponsor.user_id = run.user_id
                AND sponsor.membership_ref = member.id AND sponsor."modelConfig_id" = model.id
                AND (member.revoked_at IS NULL OR sponsor."createdAt" > member.revoked_at)
          )
      )
  )
  AND grant_row.payload->>'id' = grant_row.id
  AND grant_row.payload->>'agentRunId' = run.id
  AND grant_row.payload->>'sessionId' = session.id
  AND grant_row.payload->>'workspaceId' = workspace.id
  AND grant_row.payload->>'userId' = run.user_id::text
  AND grant_row.payload->>'modelConfigRef' = model.id
  AND NULLIF(run."thinkingMode", '') IS NOT DISTINCT FROM grant_row.payload->>'thinkingMode'
  AND (grant_row.payload->>'thinkingMode' IS NULL OR model."thinkingModes" ? (grant_row.payload->>'thinkingMode'))
  AND grant_row.payload->'environmentProfile' = environment.environment_profile
  AND grant_row.payload->>'environmentProfileDigest' = environment.environment_profile_digest
  AND grant_row.payload->'environmentProfile'->>'network' = environment.network
