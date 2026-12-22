"""Validate the current execution controller and the delegated tool safe point."""

from dataclasses import dataclass, field
import json
from pathlib import Path

from django.db import connection

from .runtime_contract import require_opaque_ref


CHILD_FIELDS = {"subagentJobId", "subagentLeaseOwner"}
EXECUTION_AUTHORITY = Path(__file__).with_name("model_execution_authority.sql").read_text(encoding="utf-8")
_EXECUTION_SQL = f"""
    WITH requested AS (
        SELECT %s::text AS authorization_digest, %s::text AS child_job_id, %s::text AS child_lease_owner
    )
    SELECT job.lease_owner FROM requested
    JOIN public.app_core_agentrun run ON run.id = %s
    JOIN public.app_core_session session ON session.id = run.session_id
      AND session.current_environment_id = run.environment_id AND session."deletedAt" IS NULL
    JOIN LATERAL ({EXECUTION_AUTHORITY}) job ON TRUE
"""


def valid_execution_lease_owner(owner):
    return (isinstance(owner, str) and 16 <= len(owner.encode("utf-8")) <= 160
            and not any(ord(char) < 32 or 127 <= ord(char) < 160 for char in owner))


def current_execution_lease(run, digest, job_id=None, child_lease_owner=None):
    with connection.cursor() as cursor:
        cursor.execute(_EXECUTION_SQL, [digest, job_id, child_lease_owner, run.pk])
        row = cursor.fetchone()
    return row[0] if row else None


@dataclass(frozen=True)
class ChildExecution:
    job_id: str
    lease_owner: str = field(repr=False)

    def current(self, run, digest):
        return bool(current_execution_lease(run, digest, self.job_id, self.lease_owner))

    def committed_arguments(self, run, call_id, provider, name):
        """The child call is an internal Runtime event, never a parent chat event."""
        with connection.cursor() as cursor:
            cursor.execute("""
                SELECT e.payload_json, packet.content
                FROM runtime.subagent_job_bindings binding
                JOIN runtime.runtime_jobs job ON job.job_id = binding.job_id
                JOIN runtime.external_context_objects packet ON packet.object_id = job.payload_ref
                JOIN runtime.runtime_events e ON e.session_id = binding.child_session_id
                WHERE binding.job_id = %s AND binding.parent_agent_run_id = %s
                    AND e.event_id = %s AND e.task_id = %s
                    AND e.event_type = 'subagent_tool_call_committed' AND e.visibility = 'internal'
            """, [self.job_id, run.pk, f"subagent_tool_call_commit:{self.job_id}:{call_id}", call_id])
            row = cursor.fetchone()
        if not row:
            raise ValueError("delegated_tool_call_missing")
        try:
            event, envelope = map(json.loads, row)
            packet = envelope.get("workPacket", envelope)
            call = event["call"]
            contract = next(tool for tool in packet["delegatedToolContracts"] if tool["name"] == name)
            arguments = json.loads(call["args_json"])
            if (event["schema"] == "subagent_tool_call_commit.v1" and event["agentRunId"] == self.job_id
                    and call["id"] == call_id and call["name"] == name and name in packet["allowedTools"]
                    and event["providerId"] == contract["providerId"] == provider
                    and event["toolContractDigest"] and event["toolContractDigest"] == contract["contractDigest"]
                    and isinstance(arguments, dict)):
                return arguments
        except (KeyError, TypeError, AttributeError, StopIteration, ValueError):
            pass
        raise ValueError("delegated_tool_call_mismatch")


def parse_child(body):
    if not CHILD_FIELDS.intersection(body):
        return None
    job_id = body.get("subagentJobId")
    owner = body.get("subagentLeaseOwner")
    require_opaque_ref("subagentJobId", job_id)
    if (len(job_id.encode("utf-8")) > 160 or not job_id.isprintable()
            or not valid_execution_lease_owner(owner)):
        raise ValueError("invalid_subagent_dispatch")
    return ChildExecution(job_id, owner)
