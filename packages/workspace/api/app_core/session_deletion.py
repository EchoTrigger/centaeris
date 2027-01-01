"""Erase verified conversations in the same transaction as the owner request."""
from django.db import connection
from django.db.models import F
from django.db.models.fields.json import KeyTextTransform
from django.utils import timezone

from .models import ChatChild, ModelRunLog
from .retired_sessions import erase_retired_scope, verified_retired_scope
from .runtime_contract import WORKSPACE_ADMISSION_SCHEMA
from .resource_commit import require_durable_commit
from .transcript_output import purge_session_outputs


def record_session_purge_intent(session):
    """Check ownership before an intent could hide a conversation or cancel a lease."""
    scope = _owned_archive(session)
    if session.purgeRequestedAt is None:
        require_durable_commit(connection, RuntimeError("session_delete_intent_durability_required"))
        session.purgeRequestedAt = timezone.now()
        session.save(update_fields=["purgeRequestedAt", "updatedAt"])
    return scope


def _owned_archive(session):
    if not session.workspaceBaselineKnown or session.purpose != "interactive":
        raise RuntimeError("session_delete_scope_unverified")
    runs = session.agent_runs.all()
    owned = runs.alias(granted_run=KeyTextTransform("agentRunId", "authorization__payload")).filter(
        workspace_id=session.workspace_id, user_id=session.owner_id, app_delegation__isnull=True,
        authorization__payload__sessionId=session.pk, authorization__payload__workspaceId=session.workspace_id,
        authorization__payload__userId=str(session.owner_id), granted_run=F("pk"),
    )
    legacy = owned.filter(allocation_state="legacy")
    worker = owned.filter(allocation_state="neverAllocated", authorization__payload__schema=WORKSPACE_ADMISSION_SCHEMA)
    if runs.exclude(pk__in=worker).exclude(pk__in=legacy).exists():
        raise RuntimeError("session_delete_scope_unverified")
    if legacy.exists():
        return verified_retired_scope(session, legacy)
    # A Worker-only history does not establish ownership of an older directory.
    if (session.workspaceGeneration or session.workspacePreservations.exists()
            or session.workspaceSnapshotObjects.exists() or session.environments.exclude(
                controller_epoch=0, environment_profile__isnull=True, historical_profile__isnull=True,
            ).exists()):
        raise RuntimeError("session_delete_scope_unverified")
    return []


def purge_worker_session_locked(session, archive):
    """The caller holds membership and Session locks and has fenced active leases."""
    runs = session.agent_runs.all()
    if session.purgeRequestedAt is None or runs.filter(status__in=("queued", "running")).exists():
        raise RuntimeError("session_delete_not_fenced")

    # Keep terminal facts, frozen grants, usage, publication receipts and independent library files.
    now = timezone.now()
    session.citationProjections.all().delete()
    body = session.events.exclude(payload__type__in=(
        "agent_run_completed", "agent_run_failed", "agent_run_interrupted",
    ))
    if archive:
        purge_session_outputs(session, now)
        captured = body.filter(payload__type="tool_result", transcriptoutputcapture__isnull=False)
        for event in captured.iterator(chunk_size=32):
            # Only the tombstone and immutable capture identity survive. Rebuild
            # the payload so even an escaped canonical copy cannot retain text.
            data = event.payload["payload"]
            event.payload["payload"] = {
                **{key: data[key] for key in ("callId", "toolName", "resultState", "latencyMs") if key in data},
                "modelContent": "", "summary": "purged", "outputComplete": True, "outputByteLength": 0,
                "fullOutputPath": None, "outputStartByte": None, "operations": [], "modelInputImages": [],
            }
            session.events.filter(pk=event.pk).update(payload=event.payload, projects_to_agent_run_stream=False)
        body = body.exclude(pk__in=captured)
    body.delete()
    for event in session.events.filter(payload__type__in=("agent_run_failed", "agent_run_interrupted")):
        if "message" in event.payload["payload"]:
            event.payload["payload"]["message"] = "purged"
            session.events.filter(pk=event.pk).update(payload=event.payload)
    ChatChild.objects.filter(parent__in=runs).update(prompt="", description="", result="")
    ModelRunLog.objects.filter(agentRunId__in=runs).update(error="")
    runs.update(prompt="", agent_instructions="")
    if archive:
        erase_retired_scope(session, archive)
    session.status = "deleted"
    session.title = ""
    session.archivedAt = None
    session.deletedAt = session.deletedAt or now
    session.deletedBy_id = session.owner_id
    session.purgedAt = now
    session.save(update_fields=["status", "title", "archivedAt", "deletedAt", "deletedBy", "purgedAt", "updatedAt"])
