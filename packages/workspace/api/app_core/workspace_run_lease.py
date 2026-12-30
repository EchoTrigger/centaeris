"""Exclusive ownership of Web runs before any execution resources are allocated."""
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from uuid import UUID, uuid4

from django.conf import settings
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Now

from .model_access import run_model_allowed
from .models import AgentRun, HostedOperationReceipt, Session, WorkspaceMembership
from .runtime_contract import WORKSPACE_ADMISSION_SCHEMA, validate_workspace_admission
from .session_event import project_committed_agent_run
from .workspace_access import shared_submission_membership_for


_LEASE_DURATION = timedelta(seconds=30)


@dataclass(frozen=True)
class WorkspaceRunLease:
    run_id: str
    token: UUID
    expires_at: datetime


class WorkspaceLeaseLost(RuntimeError):
    pass


def _admitted(*, cancelling=False):
    runs = AgentRun.objects.filter(
        allocation_state="neverAllocated", app_delegation__isnull=True,
        authorization__payload__schema=WORKSPACE_ADMISSION_SCHEMA,
        session__purpose="interactive",
    )
    # Deletion pins the Session and records purge intent *before* cancelling.
    # That intent bars further work, but must not prevent revocation.
    if cancelling:
        return runs
    return runs.filter(session__status="active", session__archivedAt__isnull=True,
                       session__purgeRequestedAt__isnull=True)


def _locked(run_id, *, claiming=False, cancelling=False):
    if settings.WORKSPACE_EXECUTOR != "worker":
        raise WorkspaceLeaseLost("workspace_executor_inactive")
    # Match submission's workspace, membership, session, run lock order. Re-read
    # the signed snapshot under lock instead of trusting a worker's cached run.
    try:
        admitted = _admitted(cancelling=cancelling)
        candidate = admitted.select_related("user").get(pk=run_id)
        member = shared_submission_membership_for(candidate.user, candidate.workspace_id)
        session = Session.objects.select_for_update(no_key=True, skip_locked=claiming).only("id").get(
            pk=candidate.session_id, owner_id=candidate.user_id, workspace_id=candidate.workspace_id,
        )
        if (member is None or member.pk != candidate.membership_ref
                or (member.revoked_at and member.revoked_at >= candidate.createdAt)):
            if claiming:
                cancel_revoked_workspace_runs(session)
                return None
            raise WorkspaceLeaseLost("workspace_membership_changed")
        run = admitted.select_for_update(
            of=("self", "authorization"), no_key=True, skip_locked=claiming,
        ).select_related("session", "authorization", "environment").get(
            pk=run_id, session_id=candidate.session_id, user_id=member.user_id,
            membership_ref=member.pk, workspace_id=member.workspace_id,
        )
        _validate(run)
    except ObjectDoesNotExist as exc:
        raise WorkspaceLeaseLost("workspace_admission_invalid") from exc
    return run


def _validate(run):
    try:
        if not HostedOperationReceipt.objects.filter(
            command="submitMessage", agentRunId=run.pk, sessionId=run.session_id,
            turnId=run.turn_id, user_id=run.user_id, workspace_id=run.workspace_id,
            app_delegation__isnull=True,
        ).exists():
            raise WorkspaceLeaseLost("workspace_operation_missing")
        validate_workspace_admission(run)
    except (ObjectDoesNotExist, ValueError) as exc:
        raise WorkspaceLeaseLost("workspace_admission_invalid") from exc


def _revoked():
    # The default manager hides suspended members. Only a deleted identity or
    # an explicit cutoff permanently invalidates the original admission.
    return ~Exists(WorkspaceMembership.all_objects.filter(
        Q(revoked_at__isnull=True) | Q(revoked_at__lt=OuterRef("createdAt")),
        pk=OuterRef("membership_ref"), workspace_id=OuterRef("workspace_id"),
        user_id=OuterRef("user_id"),
    ))


def cancel_revoked_workspace_runs(session: Session) -> None:
    """Platform cleanup under the caller's Session lock, never a transfer to a new member."""
    if settings.WORKSPACE_EXECUTOR != "worker":
        return
    revoked = _admitted(cancelling=True).filter(
        _revoked(), session_id=session.pk, status__in=("queued", "running"),
    ).select_for_update(of=("self", "authorization"), no_key=True).select_related(
        "session", "authorization", "environment",
    )
    for run in revoked:
        _validate(run)
        _cancel_locked(run)


def _eligible():
    return _admitted().filter(
        Q(status="queued") | (Q(status="running") & (Q(lease_expires_at__lte=Now()) | _revoked())),
        preAdmissionCancelledAt__isnull=True,
    )


def _lease(run):
    run.refresh_from_db(fields=["lease_token", "lease_expires_at"])
    return WorkspaceRunLease(run.pk, run.lease_token, run.lease_expires_at)


def claim_workspace_run(run_id: str | None = None) -> WorkspaceRunLease | None:
    """Claim the requested run, or the oldest eligible run across workspaces."""
    if settings.WORKSPACE_EXECUTOR != "worker":
        return None
    candidates = _eligible()
    if run_id is not None:
        candidates = candidates.filter(pk=run_id)
    ids = candidates.order_by("createdAt", "pk").values_list("pk", flat=True)
    for candidate_id in ids.iterator(chunk_size=32):
        try:
            with transaction.atomic():
                run = _locked(candidate_id, claiming=True)
                if run is None:
                    continue
                if not run_model_allowed(run):
                    if _eligible().filter(pk=run.pk).exists():
                        _cancel_locked(run)
                    continue
                if _eligible().filter(pk=run.pk).update(
                    status="running", transitionReason="workspace_run_claimed",
                    lease_token=uuid4(), lease_expires_at=Now() + _LEASE_DURATION, updatedAt=Now(),
                ):
                    return _lease(run)
        except WorkspaceLeaseLost:
            continue
    return None


def _owned(lease):
    return AgentRun.objects.filter(
        pk=lease.run_id, status="running", allocation_state="neverAllocated",
        preAdmissionCancelledAt__isnull=True,
        lease_token=lease.token, lease_expires_at__gt=Now(),
    )


def renew_workspace_run(lease: WorkspaceRunLease) -> WorkspaceRunLease:
    with transaction.atomic():
        run = _locked(lease.run_id)
        if run_model_allowed(run):
            if _owned(lease).update(lease_expires_at=Now() + _LEASE_DURATION):
                return _lease(run)
        elif _owned(lease).exists():
            # Commit revocation before reporting lease loss to the old worker.
            _cancel_locked(run)
    raise WorkspaceLeaseLost("workspace_lease_lost")


@contextmanager
def guard_workspace_run(lease: WorkspaceRunLease):
    """Fence a short database write, never a model request or other external I/O."""
    with transaction.atomic():
        run = _locked(lease.run_id)
        if not _owned(lease).exists() or not run_model_allowed(run):
            raise WorkspaceLeaseLost("workspace_lease_lost")
        yield run
        # Use database time after the write too. Expiry inside the transaction
        # rolls back its effects even when no other worker has taken over yet.
        if not _owned(lease).exists():
            raise WorkspaceLeaseLost("workspace_lease_lost")


def lock_active_input(run_id):
    try:
        run = _locked(run_id)
    except WorkspaceLeaseLost as error:
        raise ValueError("agent_run_not_active") from error
    if run.status not in ("queued", "running") or not run_model_allowed(run):
        raise ValueError("agent_run_not_active")
    return run


def park_workspace_run(lease):
    # Called in the same transaction as the question, after the guard
    # rechecked ownership. Only an answer can make this run eligible again.
    if not _owned(lease).update(lease_token=None, lease_expires_at=None, transitionReason="workspace_waiting_input"):
        raise WorkspaceLeaseLost("workspace_lease_lost")


@transaction.atomic
def cancel_workspace_run(run: AgentRun) -> AgentRun:
    """Revoke the lease and project the cancellation receipt in the same commit."""
    return _cancel_locked(_locked(run.pk, cancelling=True))


def _cancel_locked(current):
    if current.status in ("cancelled", "completed", "failed"):
        return current
    if current.events.filter(session_level=False).exists():
        from .workspace_chat import interrupt_chat_locked
        return interrupt_chat_locked(current)
    AgentRun.objects.filter(pk=current.pk).update(
        lease_token=None, lease_expires_at=None,
        preAdmissionCancelledAt=Now(), transitionReason="workspace_run_cancelled",
    )
    return project_committed_agent_run(current, expected_status="cancelled")
