"""Erase Worker-owned conversations locally. Runtime owns legacy execution trees."""
import json
import urllib.error

from django.conf import settings
from django.db import connection
from django.utils import timezone

from .models import ChatChild, ModelRunLog
from .runtime_contract import WORKSPACE_ADMISSION_SCHEMA
from .resource_commit import require_durable_commit
from .runtime_http import request_json


def record_session_purge_intent(session):
    """Caller holds the Session admission lock; Runtime acts after commit."""
    if session.purgeRequestedAt is None:
        require_durable_commit(connection, RuntimeError("session_delete_intent_durability_required"))
        session.purgeRequestedAt = timezone.now()
        session.save(update_fields=["purgeRequestedAt", "updatedAt"])


def purge_worker_session_locked(session):
    """The caller holds membership and Session locks and has fenced active leases."""
    if settings.WORKSPACE_EXECUTOR != "worker":
        return False
    # Generation zero alone does not establish that a legacy execution tree is absent.
    if (not session.workspaceBaselineKnown or session.workspaceGeneration or session.workspacePreservations.exists()
            or session.workspaceSnapshotObjects.exists() or session.environments.exclude(
                controller_epoch=0, environment_profile__isnull=True, historical_profile__isnull=True,
            ).exists()):
        return False
    runs = session.agent_runs.all()
    owned = runs.filter(allocation_state="neverAllocated", authorization__payload__schema=WORKSPACE_ADMISSION_SCHEMA,
                        app_delegation__isnull=True)
    if runs.exclude(pk__in=owned).exists():
        return False
    if session.purgeRequestedAt is None or runs.filter(status__in=("queued", "running")).exists():
        raise RuntimeError("session_delete_not_fenced")

    # Keep terminal facts, frozen grants, usage, publication receipts and independent library files.
    # Cascades retire the event's material snapshots, evidence and transcript chunks.
    session.citationProjections.all().delete()
    session.events.exclude(payload__type__in=(
        "agent_run_completed", "agent_run_failed", "agent_run_interrupted",
    )).delete()
    ChatChild.objects.filter(parent__in=runs).update(prompt="", description="", result="")
    ModelRunLog.objects.filter(agentRunId__in=runs).update(error="")
    runs.update(prompt="", agent_instructions="")
    now = timezone.now()
    session.status = "deleted"
    session.title = ""
    session.archivedAt = None
    session.deletedAt = session.deletedAt or now
    session.deletedBy_id = session.owner_id
    session.purgedAt = now
    session.save(update_fields=["status", "title", "archivedAt", "deletedAt", "deletedBy", "purgedAt", "updatedAt"])
    return True


def purge_session_runtime(session):
    # Historical owners retain their data until their old execution tree can
    # be accounted for. Never send them to an inactive service.
    if settings.WORKSPACE_EXECUTOR == "worker":
        raise RuntimeError("session_purge_requires_drained_runtime")
    try:
        receipt = request_json(
            "/internal/sessions/purge",
            {
                "schema": "runtime.session.purge.v1",
                "sessionId": session.id,
                "workspaceId": session.workspace_id,
                "ownerId": session.owner_id,
            },
            timeout=settings.RUNTIME_CONTROL_TIMEOUT_SECONDS,
        )
    except (urllib.error.HTTPError, urllib.error.URLError, TimeoutError, json.JSONDecodeError) as error:
        if isinstance(error, urllib.error.HTTPError):
            error.close()
        raise RuntimeError("session_purge_runtime_unavailable") from error
    if not isinstance(receipt, dict) or receipt.get("purged") is not True or receipt != {
        "schema": "runtime.session.purged.v1",
        "sessionId": session.id,
        "workspaceId": session.workspace_id,
        "purged": True,
    }:
        raise RuntimeError("session_purge_runtime_receipt_invalid")
