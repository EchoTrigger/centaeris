"""Reclaim Agent Run API payloads after execution, physical cleanup and delivery settle."""

from dataclasses import dataclass
from datetime import timedelta
import logging
from pathlib import Path
import urllib.error

import redis
from django.apps import apps
from django.conf import settings
from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q, Subquery
from django.db.models.expressions import RawSQL
from django.db.models.functions import Coalesce, Now
from django.utils import timezone

from . import models
from .artifact_storage import ArtifactLocator, ArtifactWriteUnresolved, reconcile_artifact_write
from .assets import delete_stored_object_for_gc
from .runtime_client import build_agent_run_control
from .runtime_http import request_json
from .workspace_snapshot_gc import (
    WorkspaceSnapshotGcReport, _checked_path, _legacy_file_keys, _local_storage_root, _session_prefix, _snapshot_keys,
)


logger = logging.getLogger(__name__)
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
CLEANUP_RETRY_DELAY = timedelta(seconds=60)


@dataclass
class AgentRunApiCleanupReport:
    planned: list[str]
    cleaned: list[str]
    blocked: list[str]
    failures: list[str]


def _session_ready(session_id):
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT agent_run_api_session_retired(%s) AND agent_run_api_session_settled(%s)",
            [session_id, session_id],
        )
        return cursor.fetchone()[0]


def _purge_runtime(run):
    result = request_json("/internal/agent-runs/api-run-purge", {
        "schema": "runtime.agent_run.api_purge.v1",
        "agentRunControl": build_agent_run_control(run, require_current_authority=False),
    }, timeout=settings.RUNTIME_CONTROL_TIMEOUT_SECONDS)
    if result != {
        "schema": "runtime.agent_run.api_purged.v1",
        "agentRunId": run.pk, "sessionId": run.session_id, "purged": True,
    }:
        raise ValueError("agent_run_api_runtime_purge_receipt_invalid")


def _owned_rows(session):
    """Capture the relational deletion set and reject cross-session references."""
    doomed = {models.Session: {session.pk}}
    candidates = list(apps.get_app_config("app_core").get_models())
    changed = True
    while changed:
        changed = False
        for model in candidates:
            identities = set(doomed.get(model, ()))
            for field in model._meta.fields:
                target = getattr(field.remote_field, "model", None)
                if target not in doomed or not doomed[target]:
                    continue
                rows = model.objects.filter(**{field.attname + "__in": doomed[target]})
                if any(item.name == "session" for item in model._meta.fields):
                    if rows.exclude(session_id=session.pk).exists():
                        raise ValueError("agent_run_api_cross_session_reference")
                if model is models.Session and rows.exclude(pk=session.pk).exists():
                    raise ValueError("agent_run_api_cross_session_reference")
                if model is models.WorkspaceSnapshotMigration and rows.exclude(
                        source__session=session, archive__session=session).exists():
                    raise ValueError("agent_run_api_cross_session_snapshot_reference")
                identities.update(rows.values_list("pk", flat=True))
            if identities != doomed.get(model, set()):
                doomed[model] = identities
                changed = True
    return doomed


def _storage_objects(session, artifact_ids):
    artifact_keys = {}
    artifacts = set()
    keys = {session.workspaceStorageKey}
    for row in models.Artifact.objects.filter(pk__in=artifact_ids):
        artifact_keys[row.pk] = row.storageKey
        if row.storageWriteStarted:
            if row.storageVersionId is None:
                raise ArtifactWriteUnresolved("artifact_storage_write_unresolved")
            artifacts.add(ArtifactLocator.from_artifact(row))
    keys.update(models.WorkspaceSnapshotObject.objects.filter(session=session).values_list("storageKey", flat=True))
    keys.update(models.SessionWorkspacePreservation.objects.filter(session=session).values_list("storage_key", flat=True))
    for owner_id, key in models.DerivedResource.objects.filter(
        ownerKind="artifact", ownerId__in=artifact_ids,
    ).values_list("ownerId", "resourceKey"):
        if artifact_keys.get(owner_id) != key:
            keys.add(key)
    for row in models.DerivedRepresentation.objects.filter(ownerKind="artifact", ownerId__in=artifact_ids):
        keys.update((row.canonicalTextKey, row.previewPdfKey, row.workbookPreviewKey))
    root = _local_storage_root()
    if root is None:
        raise ValueError("agent_run_api_workspace_storage_enumeration_unavailable")
    report = WorkspaceSnapshotGcReport([], [], [], [])
    prefix = _session_prefix(session)
    for key in (*_legacy_file_keys(root, prefix, report), *_snapshot_keys(root, prefix, session.pk, report)):
        _checked_path(root, key, directory=False)
        keys.add(key)
    if report.failures or report.blocked:
        raise ValueError("agent_run_api_workspace_storage_unsettled")
    return artifacts, {key for key in keys if key}


def _shared_local_storage_key(key, session, artifact_ids):
    if models.SourceObject.objects.filter(storageKey=key).exists():
        return True
    if models.UserLibraryObject.objects.filter(storageKey=key).exists():
        return True
    if models.Session.objects.filter(workspaceStorageKey=key).exclude(pk=session.pk).exists():
        return True
    if models.WorkspaceSnapshotObject.objects.filter(storageKey=key).exclude(session=session).exists():
        return True
    if models.SessionWorkspacePreservation.objects.filter(storage_key=key).exclude(session=session).exists():
        return True
    representations = models.DerivedRepresentation.objects.filter(
        Q(canonicalTextKey=key) | Q(previewPdfKey=key) | Q(workbookPreviewKey=key),
    )
    if representations.exclude(ownerKind="artifact", ownerId__in=artifact_ids).exists():
        return True
    return models.DerivedResource.objects.filter(resourceKey=key).exclude(
        ownerKind="artifact", ownerId__in=artifact_ids,
    ).exclude(state="cleaned").exists()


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


def _purge_model_logs(logs):
    # Serialize retention with rule edits. Run the update in a new statement
    # so it sees any newly committed windows after waiting for the locks.
    workspaces = list(logs.exclude(workspaceId=None).values_list("workspaceId", flat=True).distinct())
    if workspaces:
        with connection.cursor() as cursor:
            cursor.execute("SELECT id FROM public.app_core_workspace WHERE id = ANY(%s) ORDER BY id FOR SHARE",
                           [workspaces])
    logs.update(error="", requestFingerprint=None, quotaCleanupAt=RawSQL(_QUOTA_RETENTION, []))
    logs.filter(Q(quotaCleanupAt__isnull=True) | Q(quotaCleanupAt__lte=Now())).delete()


@transaction.atomic
def _collect_expired_model_logs(limit):
    # A longer allowance may have been configured since the Run was purged.
    # Re-evaluate only due rows and never remove a live Run's attempt.
    owner = models.AgentRun.objects.filter(pk=OuterRef("agentRunId"))
    due = models.ModelRunLog.objects.filter(~Exists(owner), quotaCleanupAt__lte=Now())
    ids = list(due.select_for_update(skip_locked=True).order_by("quotaCleanupAt", "id")
               .values_list("pk", flat=True)[:limit])
    if ids:
        _purge_model_logs(models.ModelRunLog.objects.filter(pk__in=ids))


def _purge_payloads(operations, session):
    doomed = _owned_rows(session)
    artifact_ids = doomed.get(models.Artifact, set())
    artifacts, local_keys = _storage_objects(session, artifact_ids)
    for key in sorted(local_keys):
        if not _shared_local_storage_key(key, session, artifact_ids):
            delete_stored_object_for_gc(key)
    for locator in sorted(artifacts, key=lambda item: (item.key, item.version_id)):
        if not models.Artifact.objects.filter(
            storageKey=locator.key, storageVersionId=locator.version_id,
        ).exclude(pk__in=artifact_ids).exists():
            # Locators remain recoverable from their owners if this transaction aborts.
            locator.delete()
    transient = redis.Redis.from_url(settings.REDIS_URL, socket_timeout=5, socket_connect_timeout=5)
    try:
        for operation in operations:
            prefix = f"workspace-agent:agent-run:{{{operation.agentRunId}}}"
            transient.delete(f"{prefix}:signals", f"{prefix}:live:text", f"{prefix}:live:meta", f"{prefix}:live:reasoning")
    finally:
        transient.close()
    representations = models.DerivedRepresentation.objects.filter(ownerKind="artifact", ownerId__in=artifact_ids)
    models.KnowledgeSegment.objects.filter(representation__in=representations).delete()
    representations.delete()
    models.DerivedResource.objects.filter(ownerKind="artifact", ownerId__in=artifact_ids).delete()
    _purge_model_logs(models.ModelRunLog.objects.filter(agentRunId__in=[item.agentRunId for item in operations]))
    # These two guards need the signed Run and Session while evaluating deletes.
    first = (models.SessionEnvironment, models.AgentRunEnvironmentRelease)
    last = (models.AgentRunAuthorization, models.AgentRun, models.Session)
    order = [*first, *(model for model in doomed if model not in first + last), *last]
    for model in order:
        identities = doomed.get(model)
        if identities:
            model.objects.filter(pk__in=identities)._raw_delete(connection.alias)
    change_keys = [f"session:{session.pk}:{kind}" for kind in ("state", "context")]
    models.PresentationChangeOutbox.objects.filter(key__in=change_keys).delete()
    models.PresentationChange.objects.filter(key__in=change_keys).delete()
    # Remove only successfully erased exact-key ledger entries from this owner.
    models.StorageCleanupRetry.objects.filter(storageKey__in=local_keys, state="cleaned").delete()


def _collect_operation(operation_id, dry_run):
    operation = models.AgentRunApiOperation.objects.filter(pk=operation_id).first()
    if operation is None or operation.cleanupStatus == "completed" or not _session_ready(operation.sessionId):
        return "blocked"
    run = models.AgentRun.objects.select_related("session", "authorization", "workspace", "modelConfig").filter(
        pk=operation.agentRunId, session_id=operation.sessionId, session__purpose="agentRunApi",
    ).first()
    if run is None:
        return "blocked"
    if dry_run:
        return "planned"
    try:
        # Runtime fences the same Session. Release our DB transaction before HTTP.
        _purge_runtime(run)
    except urllib.error.HTTPError as error:
        status = error.code
        error.close()
        if models.AgentRunApiOperation.objects.filter(pk=operation_id, cleanupStatus="completed").exists():
            return "cleaned"
        if status == 409:
            return "blocked"
        raise
    # Pin a reconciled version in a separate commit so a later failed transaction
    # can retry the exact deletion even if remote bytes have already disappeared.
    try:
        for row in models.Artifact.objects.filter(
            session_id=run.session_id,
            storageWriteStarted=True,
            storageVersionId__isnull=True,
        ):
            reconcile_artifact_write(row)
    except ArtifactWriteUnresolved:
        return "blocked"
    with transaction.atomic():
        operation = models.AgentRunApiOperation.objects.select_for_update(skip_locked=True).filter(pk=operation_id).first()
        if operation is None or operation.cleanupStatus == "completed":
            return "blocked"
        session = models.Session.objects.select_for_update().get(pk=operation.sessionId, purpose="agentRunApi")
        if not _session_ready(session.pk):
            return "blocked"
        if models.Artifact.objects.filter(
            session=session, storageWriteStarted=True, storageVersionId__isnull=True,
        ).exists():
            return "blocked"
        operations = list(models.AgentRunApiOperation.objects.filter(sessionId=session.pk))
        terminal = {item.pk: (item.status, item.transitionReason) for item in session.agent_runs.all()}
        operation.cleanupStatus = "cleaning"
        operation.save(update_fields=["cleanupStatus"])
        _purge_payloads(operations, session)
        now = timezone.now()
        for item in operations:
            item.runStatus, reason = terminal[item.agentRunId]
            item.reasonCode = reason if item.runStatus in {"failed", "cancelled"} else ""
            item.cleanupStatus = "completed"
            item.deliveryClosedAt = item.deliveryClosedAt or now
            item.deliveryLeaseUntil = None
        models.AgentRunApiOperation.objects.bulk_update(
            operations, ["runStatus", "reasonCode", "cleanupStatus", "deliveryClosedAt", "deliveryLeaseUntil"],
            batch_size=64,
        )
        models.AgentRunApiConversation.objects.filter(sessionId=session.pk).update(purgedAt=now)
        return "cleaned"


def _claim_due_operations(due, limit):
    for _ in range(limit):
        with transaction.atomic():
            operation = due.select_for_update(skip_locked=True).first()
            if operation is None:
                return
            operation.nextCleanupAt = timezone.now() + CLEANUP_RETRY_DELAY
            operation.save(update_fields=["nextCleanupAt"])
        # Commit the retry time and release the lock before calling Runtime.
        yield operation


def collect_agent_run_api_cleanup(dry_run=False, *, limit=64):
    started_at = timezone.now()
    report = AgentRunApiCleanupReport([], [], [], [])
    retired = models.AgentRunApiConversation.objects.filter(
        Q(credential__isnull=True) | ~Q(supersededById=""), purgedAt__isnull=True,
    )
    latest = models.AgentRunApiOperation.objects.filter(sessionId=OuterRef("sessionId")).order_by("-pk").values("pk")[:1]
    due = models.AgentRunApiOperation.objects.exclude(cleanupStatus="completed").filter(
        Q(conversationId="") | Q(sessionId__in=retired.values("sessionId"), pk=Subquery(latest)),
        agentRunId__in=models.AgentRun.objects.filter(status__in=TERMINAL_STATUSES).values("pk"),
    ).filter(
        Q(deliveryClosedAt__isnull=False) | Q(deliveryLeaseUntil__lte=started_at),
    ).alias(
        cleanupDueAt=Coalesce("nextCleanupAt", "acceptedAt"),
    ).filter(cleanupDueAt__lte=started_at).order_by("cleanupDueAt", "pk")
    operations = due[:limit] if dry_run else _claim_due_operations(due, limit)
    for operation in operations:
        try:
            state = _collect_operation(operation.pk, dry_run)
            getattr(report, state).append(operation.agentRunId)
        except Exception as error:
            if not dry_run:
                models.AgentRunApiOperation.objects.filter(pk=operation.pk).exclude(
                    cleanupStatus="completed",
                ).update(cleanupStatus="failed")
            report.failures.append(operation.agentRunId)
            logger.exception("Agent Run API cleanup failed", extra={"agentRunId": operation.agentRunId, "exceptionType": type(error).__name__})
    if not dry_run:
        _collect_expired_model_logs(limit)
        models.AgentRunApiOperation.objects.filter(cleanupStatus="completed").filter(
            Q(credential__isnull=True) | Q(expiresAt__lte=timezone.now()),
        ).delete()
        models.AgentRunApiConversation.objects.filter(purgedAt__isnull=False).filter(
            Q(credential__isnull=True) | Q(purgedAt__lte=timezone.now() - timedelta(hours=24)),
        ).delete()
    return report
