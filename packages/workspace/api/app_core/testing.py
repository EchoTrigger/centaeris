from app_core.models import Session


def create_session(*, workspace, owner, **fields):
    return Session.objects.create(workspace=workspace, owner=owner, **fields)


def deliver_chat_answer(lease, text):
    from .workspace_chat import deliver_response
    from .workspace_run_lease import guard_workspace_run

    message = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
    with guard_workspace_run(lease) as run:
        deliver_response(run, "answer", {"output": [message]}, "route", history_after=0, remote={})


def release_simulated_run(test_case, agent_run):
    """Drive business release for a Run whose execution is simulated."""
    from .environment_lifecycle import (
        acquire_environment_controller, acquire_environment_cleanup_controller,
        release_environment_controller,
    )
    owner = leased_lifecycle_job_fixture(test_case, agent_run)
    acquire_environment_controller(agent_run.pk, owner)
    agent_run.status = "completed"
    agent_run.save(update_fields=["status", "updatedAt"])
    cleanup = acquire_environment_cleanup_controller(agent_run.pk, owner)
    return release_environment_controller(agent_run.pk, cleanup["controllerEpoch"], owner)


def fenced_start_fixture(agent_run, *, execution_mode='perRun', lease_owner=None):
    """Arrange persisted controller facts for serializer/input fixtures only.

    This is not an acquisition or lease test. Real admission, contention and
    durability are exercised through environment_lifecycle on PostgreSQL.
    """
    from .environment_lifecycle import _authority
    from .models import SessionEnvironment
    from .runtime_client import build_agent_run_start
    environment = SessionEnvironment.objects.get(pk=agent_run.environment_id)
    if environment.session_id != agent_run.session_id:
        raise ValueError('fixture_environment_binding_invalid')
    if environment.controller_run_id != agent_run.pk or environment.controller_released:
        environment.controller_epoch += 1
        environment.controller_run = agent_run
        environment.controller_maintenance_operation = None
        environment.controller_lease_owner = lease_owner or 'fixture:' + agent_run.pk
        environment.controller_purpose = 'execute'
        environment.controller_released = False
        environment.save(update_fields=['controller_epoch', 'controller_run', 'controller_maintenance_operation',
            'controller_lease_owner', 'controller_purpose', 'controller_released'])
    agent_run.environment = environment
    return build_agent_run_start(agent_run, controller_authority=_authority(environment), execution_mode=execution_mode)


def leased_lifecycle_job_fixture(test_case, agent_run, *, isolate_schema=True):
    """Persist the worker lease used by real lifecycle HTTP/controller fixtures.

    Set isolate_schema=False only after the caller has isolated the namespace,
    so the job can share it with that fixture's other Runtime tables.
    """
    from django.db import connection
    from .runtime_schema_test_helpers import isolate_runtime_schema

    test_case.assertTrue(connection.settings_dict["NAME"].startswith("test_"))
    if isolate_schema:
        isolate_runtime_schema(test_case)
    job_id = f"agent_run.lifecycle:{agent_run.pk}"
    lease_owner = "worker:fixture:" + agent_run.pk
    with connection.cursor() as cursor:
        cursor.execute("CREATE SCHEMA IF NOT EXISTS runtime")
        cursor.execute("CREATE TABLE IF NOT EXISTS runtime.runtime_jobs("
            "job_id text PRIMARY KEY, job_kind text NOT NULL, status text NOT NULL, lease_purpose text NOT NULL DEFAULT 'execute', "
            "lease_owner text, lease_expires_at_ms bigint, idempotency_key text NOT NULL, "
            "session_id text, payload_ref text)")
        cursor.execute("INSERT INTO runtime.runtime_jobs(job_id,job_kind,status,lease_owner,"
            "lease_expires_at_ms,idempotency_key,session_id,payload_ref) "
            "VALUES(%s,'agent_run.lifecycle','running',%s,"
            "(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint+60000,%s,%s,%s)",
            [job_id, lease_owner, f"{job_id}:{agent_run.authorization.digest}",
             agent_run.session_id, f"record:agent_run:{agent_run.pk}"])

    def delete_job():
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM runtime.runtime_jobs WHERE job_id=%s", [job_id])

    test_case.addCleanup(delete_job)
    return lease_owner


def leased_model_execution_fixture(test_case, run):
    from django.db import connection
    from .environment_lifecycle import acquire_environment_controller

    owner = leased_lifecycle_job_fixture(test_case, run)
    if connection.in_atomic_block:
        # Django TestCase owns the transaction. Controller acquisition needs
        # an outermost transaction, so persist the same fixture facts here.
        fenced_start_fixture(run, lease_owner=owner)
    else:
        acquire_environment_controller(run.pk, owner)
    with connection.cursor() as cursor:
        cursor.execute("ALTER TABLE runtime.runtime_jobs ADD COLUMN branch_id text")
        cursor.execute("CREATE TABLE runtime.runtime_events(event_id text PRIMARY KEY, event_type text)")
        cursor.execute("CREATE TABLE runtime.subagent_job_bindings(job_id text PRIMARY KEY, "
                       "parent_agent_run_id text, child_session_id text)")
        cursor.execute("CREATE TABLE runtime.external_context_objects(object_id text PRIMARY KEY, content text)")
    return owner


def leased_subagent_job_fixture(run, job_id="subagent.run:review", child_session="child"):
    import json
    from django.db import connection

    lease_owner = "test-child-execution-owner:" + job_id
    packet = {"workPacket": {"run_context": {
        "parentAgentRef": {"agentRunId": run.pk}, "agentRunId": job_id,
        "branchId": child_session, "sessionId": run.session_id, "parentTurnId": run.turn_id,
    }}}
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO runtime.external_context_objects VALUES (%s, %s)", [job_id, json.dumps(packet)])
        cursor.execute("INSERT INTO runtime.subagent_job_bindings VALUES (%s,%s,%s)", [job_id, run.pk, child_session])
        cursor.execute(
            "INSERT INTO runtime.runtime_jobs(job_id, job_kind, status, lease_owner, lease_expires_at_ms, "
            "idempotency_key, session_id, payload_ref, branch_id) VALUES (%s, 'subagent.run', 'running', %s, "
            "(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint+60000,%s,%s,%s,%s)",
            [job_id, lease_owner, job_id, run.session_id, job_id, run.turn_id],
        )
    return {"subagentJobId": job_id, "subagentLeaseOwner": lease_owner}
