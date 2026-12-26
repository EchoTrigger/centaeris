-- Recheck both audiences in one snapshot. The API separately validates the
-- material selection and the original or child execution lease for each batch.
WITH requested AS (
    SELECT $1::text AS kind, $2::text AS workspace_id, $3::text AS membership_id,
           $4::text AS run_id, $5::bigint AS revision, $6::text AS provider_id,
           $7::text AS endpoint, $8::text AS model, $9::text AS credential_id,
           $10::integer AS credential_version, $11::text AS template_id, $12::text AS api_base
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
      AND NOT COALESCE(ranking.requires_review, false)
      AND (
          (requested.credential_id IS NULL AND requested.credential_version IS NULL
           AND requested.template_id IS NULL AND requested.api_base IS NULL)
          OR linked.id IS NOT NULL
      )
      AND (
          (requested.kind = 'probe' AND requested.run_id IS NULL AND member.role IN ('owner', 'admin')
           AND (ranking.id IS NULL OR ranking."providerId" = ''
                OR (ranking."providerId" = requested.provider_id AND ranking.endpoint = requested.endpoint)))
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
                  JOIN public.app_core_modelconfig AS model ON model.id = run."modelConfig_id"
                  LEFT JOIN public.app_core_modelprovider AS provider
                    ON provider.id = model.provider_id AND provider.workspace_id = workspace.id
                   AND provider.enabled AND provider."archivedAt" IS NULL
                  LEFT JOIN public.app_core_workspacemodelaccess AS access
                    ON access.workspace_id = workspace.id AND access.family_id = model."familyId"
                   AND NOT access.requires_review
                  WHERE run.id = requested.run_id AND run.workspace_id = workspace.id
                    AND run.membership_ref = member.id AND run.user_id = actor.id
                    AND run.status IN ('queued', 'running', 'completed') AND run."preAdmissionCancelledAt" IS NULL
                    AND (
                        session.purpose = 'interactive'
                        OR (
                            session.purpose = 'agentRunApi' AND member.role IN ('owner', 'admin')
                            AND EXISTS (
                                SELECT 1
                                FROM public.app_core_agentrunapioperation AS operation
                                JOIN public.app_core_agentrunapicredential AS sponsor ON sponsor.id = operation.credential_id
                                JOIN public.app_core_agentrunauthorization AS grant_row ON grant_row.agent_run_id = run.id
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
