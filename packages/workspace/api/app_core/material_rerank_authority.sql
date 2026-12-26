-- Recheck both audiences and the original material call's execution lease
-- together at dispatch. Administrative probes cannot carry a run or call.
WITH requested AS (
    SELECT $1::text AS kind, $2::text AS workspace_id, $3::text AS membership_id,
           $4::text AS run_id, $5::bigint AS revision, $6::text AS provider_id,
           $7::text AS endpoint, $8::text AS model, $9::text AS credential_id,
           $10::integer AS credential_version, $11::text AS template_id, $12::text AS api_base,
           $13::text AS authorization_digest, $14::text AS lease_owner, $15::text AS child_job_id,
           $16::text AS child_lease_owner, $17::text AS material_call_ref
), member_groups AS (
    SELECT team.id
    FROM requested
    JOIN public.app_core_workspacegroup AS team
      ON team.workspace_id = requested.workspace_id AND team.kind = 'custom'
    JOIN public.app_core_workspacegroup_members AS belonging
      ON belonging.workspacegroup_id = team.id AND belonging.workspacemembership_id = requested.membership_id
)
SELECT EXISTS (
    SELECT 1
    FROM requested
    JOIN public.app_core_workspace AS workspace
      ON workspace.id = requested.workspace_id AND workspace.status = 'active'
    JOIN public.app_core_workspacemembership AS member
      ON member.workspace_id = workspace.id AND member.id = requested.membership_id
     AND member.role IN ('owner', 'admin', 'member')
    JOIN public.auth_user AS actor ON actor.id = member.user_id AND actor.is_active
    LEFT JOIN public.app_core_workspacematerialranking AS ranking ON ranking.workspace_id = workspace.id
    LEFT JOIN public.app_core_providercredential AS credential
      ON credential.id = requested.credential_id AND credential.version = requested.credential_version
    LEFT JOIN public.app_core_modelprovider AS linked
      ON linked.id = credential.provider_id AND linked.workspace_id = workspace.id
     AND linked.enabled AND linked."archivedAt" IS NULL
     AND linked.template_id = requested.template_id AND linked."apiBase" = requested.api_base
    WHERE COALESCE(ranking.revision, 0) = requested.revision
      AND (
          (requested.credential_id IS NULL AND requested.credential_version IS NULL
           AND requested.template_id IS NULL AND requested.api_base IS NULL)
          OR linked.id IS NOT NULL
      )
      AND (
          (requested.kind = 'probe' AND requested.run_id IS NULL AND member.role IN ('owner', 'admin')
           AND requested.authorization_digest IS NULL AND requested.lease_owner IS NULL
           AND requested.child_job_id IS NULL AND requested.child_lease_owner IS NULL
           AND requested.material_call_ref IS NULL
           AND (ranking.id IS NULL OR ranking."providerId" = ''
                OR (ranking."providerId" = requested.provider_id AND ranking.endpoint = requested.endpoint
                    AND ranking.model = requested.model)))
          OR (
              requested.kind = 'run' AND ranking.enabled
              AND ranking."providerId" = requested.provider_id AND ranking.endpoint = requested.endpoint
              AND ranking.model = requested.model AND ranking."credentialProvider_id" IS NOT DISTINCT FROM linked.id
              AND (linked.id IS NOT NULL OR ranking."encryptedSecret" <> '')
              AND (ranking.all_members OR EXISTS (
                  SELECT 1 FROM public.app_core_workspacematerialranking_groups AS permitted
                  JOIN member_groups ON member_groups.id = permitted.workspacegroup_id
                  WHERE permitted.workspacematerialranking_id = ranking.id
              ))
              AND EXISTS (
                  SELECT 1
                  FROM public.app_core_agentrun AS run
                  JOIN public.app_core_session AS session
                    ON session.id = run.session_id AND session.workspace_id = workspace.id
                   AND session.owner_id = actor.id AND session."deletedAt" IS NULL
                   AND session.current_environment_id = run.environment_id
                  JOIN public.app_core_agentrunauthorization AS grant_row
                    ON grant_row.agent_run_id = run.id AND grant_row.digest = requested.authorization_digest
                  JOIN LATERAL (
                      /* model_execution_authority */
                  ) job ON job.lease_owner = requested.lease_owner
                  JOIN public.app_core_modelconfig AS model ON model.id = run."modelConfig_id"
                  LEFT JOIN public.app_core_modelprovider AS provider
                    ON provider.id = model.provider_id AND provider.workspace_id = workspace.id
                   AND provider.enabled AND provider."archivedAt" IS NULL
                  LEFT JOIN public.app_core_workspacemodelaccess AS access
                    ON access.workspace_id = workspace.id AND access.family_id = model."familyId"
                  WHERE run.id = requested.run_id AND run.workspace_id = workspace.id
                    AND run.membership_ref = member.id AND run.user_id = actor.id
                    AND grant_row.payload->>'modelConfigRef' = model.id
                    AND (
                        (requested.child_job_id IS NULL AND run.status = 'running' AND EXISTS (
                            SELECT 1 FROM public.app_core_sessionevent AS origin
                            WHERE origin."eventId" = requested.material_call_ref AND origin.agent_run_id = run.id
                              AND origin.workspace_id = workspace.id AND origin.session_id = session.id
                              AND origin.payload->>'type' = 'tool_call'
                              AND origin.payload#>>'{payload,providerId}' = 'workspace.materials'
                              AND origin.payload#>>'{payload,toolName}' = 'search_materials'
                        ))
                        OR (requested.child_job_id IS NOT NULL AND EXISTS (
                            SELECT 1 FROM public.app_core_subagentmaterialcall AS origin
                            WHERE origin.id = requested.material_call_ref AND origin.agent_run_id = run.id
                              AND origin.job_id = requested.child_job_id
                        ))
                    )
                    AND (
                        (session.purpose = 'interactive' AND grant_row.payload->>'schema' = 'workspace.agent_run_authorization.v2')
                        OR (
                            session.purpose = 'agentRunApi' AND member.role IN ('owner', 'admin')
                            AND EXISTS (
                                SELECT 1
                                FROM public.app_core_agentrunapioperation AS operation
                                JOIN public.app_core_agentrunapicredential AS sponsor ON sponsor.id = operation.credential_id
                                WHERE operation."agentRunId" = run.id AND operation."sessionId" = session.id
                                  AND sponsor.workspace_id = workspace.id AND sponsor.user_id = actor.id
                                  AND sponsor.membership_ref = member.id AND sponsor."modelConfig_id" = model.id
                                  AND grant_row.payload->>'schema' = 'workspace.agent_run_authorization.v3'
                                  AND grant_row.payload#>>'{executionPolicy,purpose}' = 'agentRunApi'
                                  AND (grant_row.payload#>>'{executionPolicy,deadlineAtMs}')::bigint
                                      > (EXTRACT(EPOCH FROM clock_timestamp()) * 1000)::bigint
                            )
                        )
                    )
                    AND (
                        model.provider_id IS NULL
                        OR (provider.id IS NOT NULL AND model.enabled AND model."isCurrent"
                            AND (access.chat_all_members OR EXISTS (
                                SELECT 1 FROM public.app_core_workspacemodelaccess_chat_groups AS permitted
                                JOIN member_groups ON member_groups.id = permitted.workspacegroup_id
                                WHERE permitted.workspacemodelaccess_id = access.id
                            )))
                    )
              )
          )
      )
)
