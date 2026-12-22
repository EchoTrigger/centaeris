"""Business controller authority, never physical instance liveness.

Lock order is Workspace → original membership → Session → Environment → Run →
original grant → lifecycle job. Read-only Workspace/membership authorization uses
FOR SHARE; mutable controller bindings remain exclusive. Every lock uses NOWAIT
so contention rolls back the complete transaction before returning retryable busy.
Snapshot preservation takes the Session owner lock to fence concurrent GC.
The job lock only pins existing authority; this module never creates a lease.
Callers must not enter with partial locks acquired in a different order.
Public authority operations require an outermost transaction: they return only
after its durable commit and reject invocation inside a caller-owned transaction.
"""
import hashlib

from django.conf import settings
from django.db import DatabaseError, connection, transaction

from .models import AgentRun, AgentRunAuthorization, AgentRunEnvironmentRelease, Session, SessionEnvironment, Workspace, WorkspaceMembership
from .runtime_contract import agent_run_binding_matches, authorization_digest, verify_agent_run_authorization_signature
from .resource_commit import require_durable_commit

MAX_CONTROLLER_EPOCH = 2**63 - 1


class EnvironmentControllerBusy(ValueError):
    """Authority is valid but a concurrent operation requires a retry."""


class EnvironmentControllerTerminal(ValueError):
    """Core terminal committed while execute authority was being acquired."""


def controller_lease_digest(lease_owner):
    if not isinstance(lease_owner, str) or not 1 <= len(lease_owner) <= 160:
        raise ValueError("environment_controller_lease_invalid")
    return "sha256:" + hashlib.sha256(b"workspace:environment-controller-lease:v1\0"
        + lease_owner.encode("utf-8")).hexdigest()


def _authority(environment):
    return {"environmentId": environment.pk, "controllerId": environment.controller_run_id,
        "controllerEpoch": environment.controller_epoch,
        "controllerLeaseDigest": controller_lease_digest(environment.controller_lease_owner),
        "controllerPurpose": environment.controller_purpose}


def _locked_binding(run_id, lease_owner, *, acquiring, lease_purpose=None, protect_session_owner=False):
    controller_lease_digest(lease_owner)
    initial = AgentRun.objects.only("session_id", "environment_id", "workspace_id", "membership_ref", "user_id").get(pk=run_id)
    # SHARE also conflicts with non-key status/role updates, while allowing
    # physical operations in other Sessions to retain their authorization locks.
    workspace = next(iter(Workspace.objects.raw(
        "SELECT * FROM app_core_workspace WHERE id=%s FOR SHARE NOWAIT", [initial.workspace_id])), None)
    if workspace is None:
        raise Workspace.DoesNotExist("controller Workspace missing")
    member = next(iter(WorkspaceMembership.objects.raw(
        "SELECT * FROM app_core_workspacemembership WHERE id=%s AND workspace_id=%s "
        "AND user_id=%s AND role IN ('owner','admin','member') FOR SHARE NOWAIT",
        [initial.membership_ref, initial.workspace_id, initial.user_id])), None)
    session = Session.objects.select_for_update(of=("self",), nowait=True).get(pk=initial.session_id)
    environment = SessionEnvironment.objects.select_for_update(nowait=True).get(pk=initial.environment_id)
    run = AgentRun.objects.select_for_update(of=("self",), nowait=True).select_related("session").get(pk=run_id)
    grant = AgentRunAuthorization.objects.select_for_update(nowait=True).get(agent_run_id=run_id)
    if (run.session_id != session.pk or run.environment_id != environment.pk
            or environment.session_id != session.pk or run.workspace_id != workspace.pk):
        raise ValueError("environment_controller_binding_invalid")
    if acquiring and (member is None or workspace.status != "active"
            or session.current_environment_id != environment.pk or session.deletedAt is not None):
        raise ValueError("environment_controller_membership_invalid")
    if (authorization_digest(grant.payload) != grant.digest or not agent_run_binding_matches(grant.payload, run)
            or grant.payload["thinkingMode"] != (run.thinkingMode or None)):
        raise ValueError("environment_controller_grant_invalid")
    verify_agent_run_authorization_signature(grant.payload, settings.AGENT_RUN_AUTHORIZATION_SIGNING_KEY, grant.signature)
    job = f"agent_run.lifecycle:{run.pk}"
    with connection.cursor() as cursor:
        cursor.execute("SELECT lease_purpose FROM runtime.runtime_jobs WHERE job_id=%s "
            "AND job_kind='agent_run.lifecycle' AND status IN ('leased','running') "
            "AND lease_owner=%s AND session_id=%s AND idempotency_key=%s AND payload_ref=%s "
            "AND lease_expires_at_ms>(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint FOR SHARE NOWAIT",
            [job, lease_owner, run.session_id, f"{job}:{grant.digest}", f"record:agent_run:{run.pk}"])
        current = cursor.fetchone()
        if current is None or (lease_purpose is not None and current[0] != lease_purpose):
            raise ValueError("environment_controller_lease_rejected")
    return run, environment


def _translate_contention(operation):
    if connection.in_atomic_block:
        raise RuntimeError("environment_controller_requires_outermost_transaction")
    try:
        with transaction.atomic(durable=True):
            require_durable_commit(connection, ValueError("environment_controller_durability_required"))
            return operation()
    except DatabaseError as error:
        if getattr(error.__cause__, "sqlstate", None) == "55P03":
            raise EnvironmentControllerBusy("environment_controller_busy") from error
        raise


def _can_resume_children(run, environment, lease_owner):
    if (environment.controller_released or environment.controller_run_id != run.pk
            or environment.controller_purpose != "execute" or run.status != "completed"
            or run.preAdmissionCancelledAt is not None):
        return False
    with connection.cursor() as cursor:
        cursor.execute("SELECT 1 FROM runtime.runtime_jobs WHERE job_kind='subagent.run' "
                       "AND session_id=%s AND status IN ('queued','leased','running') LIMIT 1", [run.session_id])
        if cursor.fetchone() is None:
            return False
        cursor.execute("""
            SELECT 1 FROM runtime.runtime_jobs lifecycle
            WHERE lifecycle.job_id=%s AND lifecycle.lease_owner=%s AND lifecycle.lease_purpose='execute'
              AND NOT EXISTS (SELECT 1 FROM runtime.runtime_events WHERE event_id=%s)
              AND EXISTS (SELECT 1 FROM runtime.subagent_job_bindings b
                          JOIN runtime.runtime_jobs j USING (job_id)
                          WHERE b.parent_agent_run_id=%s AND j.session_id=lifecycle.session_id
                          AND j.job_kind='subagent.run' AND j.status IN ('queued','leased','running'))
        """, [f"agent_run.lifecycle:{run.pk}", lease_owner, f"agent_run_cancel_requested:{run.pk}", run.pk])
        return cursor.fetchone() is not None


def _acquire_controller(run_id, lease_owner, requested, *, resume_children=False):
    def acquire():
        purpose = requested
        run, environment = _locked_binding(run_id, lease_owner, acquiring=purpose == "execute",
                                           lease_purpose="execute" if purpose == "execute" else None)
        draining = resume_children and _can_resume_children(run, environment, lease_owner)
        if draining:
            # Retain the original grant and environment. Only the child dispatch
            # path accepts a completed Run under this replacement controller.
            _locked_binding(run_id, lease_owner, acquiring=True, lease_purpose="execute")
            purpose = "execute"
        if purpose == "execute":
            from .session_event import committed_session_terminal_state
            terminal = committed_session_terminal_state(run)
            if draining and terminal != "completed":
                raise ValueError("environment_controller_child_terminal_invalid")
            if not draining and terminal is not None:
                raise EnvironmentControllerTerminal("environment_controller_core_terminal")
        if _stored_release(run) is not None:
            raise ValueError("environment_controller_already_released")
        allowed = {"queued", "running"} if purpose == "execute" else {"completed", "failed", "cancelled"}
        if not draining and run.status not in allowed:
            raise ValueError("environment_controller_run_terminal")
        if purpose == "cleanup" and environment.controller_run_id == run.pk and environment.controller_released:
            raise ValueError("environment_release_history_missing")
        if not environment.controller_released and environment.controller_maintenance_operation_id is not None:
            raise ValueError("environment_controller_owned")
        if not environment.controller_released and environment.controller_run_id not in (None, run.pk):
            raise ValueError("environment_controller_owned")
        if (not environment.controller_released and environment.controller_run_id == run.pk
                and environment.controller_lease_owner == lease_owner
                and environment.controller_purpose == purpose):
            return _authority(environment)
        if environment.controller_epoch >= MAX_CONTROLLER_EPOCH:
            raise ValueError("environment_controller_epoch_exhausted")
        environment.controller_epoch += 1
        environment.controller_run = run
        environment.controller_maintenance_operation = None
        environment.controller_lease_owner = lease_owner
        environment.controller_released = False
        environment.controller_purpose = purpose
        environment.save(update_fields=["controller_epoch", "controller_run", "controller_maintenance_operation",
            "controller_lease_owner", "controller_released", "controller_purpose"])
        return _authority(environment)
    return _translate_contention(acquire)


def acquire_environment_controller(run_id, lease_owner):
    return _acquire_controller(run_id, lease_owner, "execute")


def resolve_completed_controller(run_id, lease_owner):
    """Keep the original environment for pending work before authorizing cleanup."""
    return _acquire_controller(run_id, lease_owner, "cleanup", resume_children=True)


def acquire_environment_cleanup_controller(run_id, lease_owner):
    """Issue terminal cleanup authority; this cannot authorize command execution."""
    return _acquire_controller(run_id, lease_owner, "cleanup")


def project_run_for_environment_cleanup(run_id, lease_owner, project):
    """Pin current lifecycle authority through the short terminal projection."""
    def apply_projection():
        run, _ = _locked_binding(run_id, lease_owner, acquiring=False)
        return project(run)
    return _translate_contention(apply_projection)


def _stored_release(run):
    receipt = AgentRunEnvironmentRelease.objects.filter(agent_run_id=run.pk).first()
    if receipt is not None and (receipt.environment_id != run.environment_id
            or receipt.authorization_digest != run.authorization.digest):
        raise ValueError("environment_release_binding_invalid")
    return receipt


def _release_result(receipt):
    return {"environmentId": receipt.environment_id, "controllerId": receipt.agent_run_id,
        "controllerEpoch": receipt.controller_epoch, "controllerLeaseDigest": receipt.controller_lease_digest,
        "controllerPurpose": "cleanup", "released": True, "releaseReceiptId": receipt.pk}


def get_environment_release_receipt(run_id, lease_owner):
    """Read only the authenticated job's release history without acquiring control."""
    def read():
        run, _ = _locked_binding(run_id, lease_owner, acquiring=False)
        receipt = _stored_release(run)
        return None if receipt is None else _release_result(receipt)
    return _translate_contention(read)


def release_environment_controller(run_id, controller_epoch, lease_owner):
    if type(controller_epoch) is not int or not 1 <= controller_epoch <= MAX_CONTROLLER_EPOCH:
        raise ValueError("environment_controller_epoch_invalid")
    def release():
        run, environment = _locked_binding(run_id, lease_owner, acquiring=False)
        receipt = _stored_release(run)
        if receipt is not None:
            if receipt.controller_epoch != controller_epoch:
                raise ValueError("environment_controller_release_rejected")
            return _release_result(receipt)
        if (run.status not in {"completed", "failed", "cancelled"}
                or environment.controller_run_id != run.pk
                or environment.controller_lease_owner != lease_owner
                or environment.controller_epoch != controller_epoch
                or environment.controller_purpose != "cleanup"):
            raise ValueError("environment_controller_release_rejected")
        environment.controller_released = True
        environment.save(update_fields=["controller_released"])
        receipt = AgentRunEnvironmentRelease.objects.create(agent_run=run, environment=environment,
            authorization_digest=run.authorization.digest, controller_epoch=controller_epoch,
            controller_lease_digest=controller_lease_digest(lease_owner))
        with connection.cursor() as cursor:
            cursor.execute("SELECT public.workspace_presentation_bump_v1(%s)",
                [f"session:{run.session_id}:state"])
        return _release_result(receipt)
    return _translate_contention(release)


def read_control_authorization(run_id, lease_owner):
    """Read the original Run grant under a current control lease, without taking Environment control."""
    def read():
        run, _ = _locked_binding(run_id, lease_owner, acquiring=False, lease_purpose="control")
        return {"agentRunId": run.pk, "authorizationDigest": run.authorization.digest,
                "authorizationSignature": run.authorization.signature,
                "authorization": run.authorization.payload}
    return _translate_contention(read)
