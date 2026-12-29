"""Keep an erased Run's usage until every applicable quota window closes."""
from pathlib import Path

from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.expressions import RawSQL
from django.db.models.functions import Now

from .models import AgentRun, ModelRunLog


# A member can join another group while a window is open. Keep all
# potentially applicable per-member windows, including disabled rules.
# Only the fixed validFrom can rule out an entire window. A disabled rule
# can be re-enabled and validUntil can be extended. Shared pools count
# only attempts admitted to that pool.
_QUOTA_WINDOW = Path(__file__).with_name("model_quota_window.sql").read_text(encoding="utf-8")
_QUOTA_RETENTION = f"""
    SELECT max(deadline.expires)
    FROM public.app_core_modelquota r
    CROSS JOIN LATERAL (SELECT app_core_modelrunlog."admittedAt" AS at, true AS expiry) quota_time
    CROSS JOIN LATERAL (SELECT {_QUOTA_WINDOW} AS expires) deadline
    WHERE r.workspace_id = app_core_modelrunlog."workspaceId"
      AND (r."validFrom" IS NULL OR r."validFrom" < deadline.expires)
      AND app_core_modelrunlog.status <> 'not_sent'
      AND ((r.scope = 'member' AND (r.user_id IS NULL OR r.user_id = app_core_modelrunlog."userId"))
           OR (r.scope = 'shared' AND r.id::text = ANY(app_core_modelrunlog."sharedQuotaIds")))
      AND (r."familyId" IS NULL OR EXISTS (
          SELECT 1 FROM public.app_core_modelconfig used
          WHERE used.id = app_core_modelrunlog."modelConfig_id" AND used."familyId" = r."familyId"
      ))
"""


@transaction.atomic
def retire_model_usage(logs):
    """Erase diagnostics and keep only receipts still needed to evaluate allowances."""
    # Rule changes lock the workspace. Use a fresh statement after waiting so
    # the retention deadline includes rules committed while we were blocked.
    workspaces = list(logs.exclude(workspaceId=None).values_list("workspaceId", flat=True).distinct())
    if workspaces:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM public.app_core_workspace WHERE id = ANY(%s) ORDER BY id FOR SHARE",
                           [workspaces])
    logs.update(error="", requestFingerprint=None, quotaCleanupAt=RawSQL(_QUOTA_RETENTION, []))
    logs.filter(Q(quotaCleanupAt__isnull=True) | Q(quotaCleanupAt__lte=Now())).delete()


@transaction.atomic
def collect_due_quota_receipts(dry_run=False, *, limit=4096):
    """Recheck one batch of detached receipts, including later extensions of their windows."""
    owner = AgentRun.objects.filter(pk=OuterRef("agentRunId"))
    due = ModelRunLog.objects.filter(~Exists(owner), quotaCleanupAt__lte=Now()).order_by("quotaCleanupAt", "id")
    if dry_run:
        return due[:limit].count()
    ids = list(due.select_for_update(skip_locked=True).values_list("pk", flat=True)[:limit])
    if ids:
        retire_model_usage(ModelRunLog.objects.filter(pk__in=ids))
    return len(ids)
