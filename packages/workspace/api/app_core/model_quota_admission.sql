-- Evaluate every allowance at the final dispatch snapshot, after taking the
-- member and shared-rule locks. The caller supplies one time for all windows.
WITH current_groups AS MATERIALIZED (
    SELECT group_id, revoked_at
    FROM public.app_core_effective_group_membership
    WHERE workspace_id = workspace.id AND membership_id = member.id
), matched AS (
    SELECT q.*,
           CASE WHEN q.user_id = member.user_id THEN 2
                WHEN team.kind = 'all_members' THEN 0
                WHEN EXISTS (
                    SELECT 1 FROM current_groups g
                    WHERE g.group_id = q.group_id
                      AND (g.revoked_at IS NULL OR run."createdAt" > g.revoked_at)
                ) THEN 1
                -- A restored group may restrict an older Run but cannot grant
                -- it a larger allowance by replacing its existing limit.
                ELSE -1 END AS priority,
           CASE WHEN quota_time.at >= q."temporaryFrom" AND quota_time.at < q."temporaryUntil"
                THEN q."temporaryLimit" ELSE q."limit" END AS cap
    FROM public.app_core_modelquota q
    LEFT JOIN public.app_core_workspacegroup team
      ON team.id = q.group_id AND team.workspace_id = workspace.id
    WHERE q.workspace_id = workspace.id AND q.enabled
      AND (q."validFrom" IS NULL OR q."validFrom" <= quota_time.at)
      AND (q."validUntil" IS NULL OR quota_time.at < q."validUntil")
      AND (q."familyId" IS NULL OR q."familyId" = model."familyId")
      AND (q.user_id = member.user_id OR team.kind = 'all_members'
           OR EXISTS (SELECT 1 FROM current_groups g WHERE g.group_id = q.group_id))
), ranked AS (
    SELECT matched.*,
           max(priority) OVER (
               PARTITION BY scope, "familyId", "windowKind", "durationSeconds",
                            "anchorAt", "timeZone", "resetDay", "resetMinute"
           ) AS highest
    FROM matched
), windows AS (
    SELECT r.*,
           /* model_quota_window */ AS window_start
    FROM ranked r
    WHERE r.scope = 'shared' OR r.priority = r.highest
       -- A restored group can tighten the group allowance for an older
       -- Run. A direct user limit still takes precedence over all groups.
       OR (r.priority = -1 AND r.highest < 2)
)
SELECT COALESCE(array_agg(q.id::text ORDER BY q.id) FILTER (WHERE q.scope = 'shared'), '{}'::text[]) AS shared_ids,
       COALESCE(bool_or(spent.incomplete OR spent.total >= q.cap), false) AS exhausted,
       count(*) > 0 AS has_limits,
       COALESCE(bool_or(spent.incomplete), false) AS incomplete
FROM windows q
CROSS JOIN LATERAL (
    -- A reported total, including zero, replaces its reservation. Never let
    -- SUM silently skip a receipt that has neither a total nor a reservation.
    SELECT COALESCE(sum(COALESCE(fact."totalTokens", fact."estimatedTokens")), 0) AS total,
           count(*) FILTER (WHERE fact."totalTokens" IS NULL AND fact."estimatedTokens" IS NULL) > 0 AS incomplete
    FROM (
        -- Separate these scans so personal checks can use the member index
        -- without visiting the whole workspace's history.
        SELECT receipt.* FROM public.app_core_modelrunlog receipt
        WHERE q.scope = 'member' AND receipt."userId" = member.user_id
        UNION ALL
        SELECT receipt.* FROM public.app_core_modelrunlog receipt
        WHERE q.scope = 'shared'
          AND receipt."sharedQuotaIds" > '{}'::text[]
          AND receipt."sharedQuotaIds" @> ARRAY[q.id::text]
    ) fact
    WHERE fact."workspaceId" = workspace.id AND fact.status <> 'not_sent'
      AND fact."admittedAt" >= q.window_start AND fact."admittedAt" <= quota_time.at
      AND (q."windowKind" <> 'rolling' OR fact."admittedAt" > q.window_start)
      AND (q."familyId" IS NULL OR EXISTS (
          SELECT 1 FROM public.app_core_modelconfig used
          WHERE used.id = fact."modelConfig_id" AND used."familyId" = q."familyId"
      ))
) spent
