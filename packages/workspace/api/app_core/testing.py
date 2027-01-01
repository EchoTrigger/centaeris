from app_core.models import Session


def create_session(*, workspace, owner, **fields):
    return Session.objects.create(workspace=workspace, owner=owner, **fields)


def deliver_chat_answer(lease, text):
    from .workspace_chat import deliver_response
    from .workspace_run_lease import guard_workspace_run

    message = {"type": "message", "role": "assistant", "content": [{"type": "output_text", "text": text}]}
    with guard_workspace_run(lease) as run:
        deliver_response(run, "answer", {"output": [message]}, "route", history_after=0, remote={},
                         context_tokens=run.modelConfig.contextTokens, breakdown=None)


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
