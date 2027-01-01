"""Read sealed pre-Worker sessions. Never schedule a historical job."""
import hashlib
import json

from django.db import DatabaseError, connection
from django.db.models import F, Q, Value
from django.db.models.functions import Concat


FENCE = "workspace_runtime_jobs_retired"
UNRELEASED = """
    public.app_core_agentrun r
    WHERE r.allocation_state='legacy' AND r."preAdmissionCancelledAt" IS NULL
      AND NOT EXISTS(
        SELECT FROM runtime.agent_run_cleanup_receipts c
        JOIN public.app_core_agentrunenvironmentrelease p
          ON p.agent_run_id=c.agent_run_id AND p.environment_id=c.environment_id
          AND p.authorization_digest=c.authorization_digest AND p.controller_epoch>=c.controller_epoch
        JOIN public.app_core_agentrunauthorization g
          ON g.agent_run_id=c.agent_run_id AND g.digest=c.authorization_digest
        WHERE c.agent_run_id=r.id AND c.environment_id=r.environment_id AND c.cleanup_complete
    )"""


def fence_state(cursor):
    cursor.execute("SELECT convalidated FROM pg_constraint "
                   "WHERE conrelid=to_regclass('runtime.runtime_jobs') AND contype='c' AND conname=%s", [FENCE])
    row = cursor.fetchone()
    return row[0] if row else None


def released_session(cursor, session):
    if not fence_state(cursor):
        return False
    cursor.execute("SELECT EXISTS(SELECT FROM " + UNRELEASED + " AND r.session_id=%s)", [session.pk])
    return not cursor.fetchone()[0]


def pending_uploads(session=None):
    from .models import WorkspaceSnapshotUpload

    uploads = WorkspaceSnapshotUpload.objects.filter(state__in=("streaming", "staged"))
    if session is not None:
        uploads = uploads.filter(
            Q(agent_run__session=session) | Q(finalObject__session=session) | Q(temporaryObject__session=session)
        )
    return uploads


def unresolved_after_drain(uploads):
    """Call only after proving both lease drain and release receipts in this scope.

    Stage requests kept their state after HTTP completion, even when the old
    Runtime had retired the lifecycle job. A replacement lease could still
    use the stage until the drain. Preserve the original publication records.
    """
    retired = uploads.filter(
        state="staged", finishedAt__isnull=False, agent_run__allocation_state="legacy",
        agent_run__status="completed", agent_run__preAdmissionCancelledAt__isnull=True,
        jobId=Concat(Value("agent_run.lifecycle:"), F("agent_run_id")),
        authorizationDigest=F("agent_run__authorization__digest"),
        finalObject__session_id=F("agent_run__session_id"), finalObject__kind="snapshot",
        finalObject__registered=True, finalObject__state="live",
        finalPublicationToken=F("finalObject__publicationToken"),
        temporaryObject__session_id=F("agent_run__session_id"), temporaryObject__kind="temporary",
        temporaryObject__registered=True, temporaryObject__state="collected",
        temporaryPublicationToken=F("temporaryObject__publicationToken"),
    )
    return uploads.exclude(pk__in=retired)


def _require(condition):
    if not condition:
        raise ValueError("retired_session_scope_invalid")


def verified_retired_scope(session, runs):
    """Resolve the exact archive named by an owner DELETE while the Session is locked."""
    from .models import EnvironmentMaintenanceOperation, ModelRunLog
    from .workspace_chat import sealed_chat_history

    try:
        _require(not runs.exclude(status__in=("completed", "failed", "cancelled")).exists())
        _require(not session.environments.filter(controller_released=False).exists())
        _require(not EnvironmentMaintenanceOperation.objects.filter(session=session, state="active").exists())
        _require(not ModelRunLog.objects.filter(agentRunId__in=runs, status="pending").exists())
        _require(sealed_chat_history(session.pk))
        with connection.cursor() as cursor:
            _require(released_session(cursor, session))
            _require(not unresolved_after_drain(pending_uploads(session)).exists())
            cursor.execute("""
                SELECT EXISTS(SELECT FROM runtime.subagent_job_bindings WHERE child_session_id=%s)
                    OR EXISTS(SELECT FROM runtime.agent_run_cleanup_receipts c
                              JOIN public.app_core_agentrun r ON r.id=c.agent_run_id
                              WHERE r.session_id=%s AND c.instance_id IS NOT NULL AND NOT c.physical_removed
                              AND NOT EXISTS(SELECT FROM runtime.environment_retirements t
                                             WHERE t.instance_id=c.instance_id AND t.environment_id=c.environment_id
                                               AND t.state='destroyed'))
            """, [session.pk, session.pk])
            _require(not cursor.fetchone()[0])
            parents = set(runs.values_list("pk", flat=True))
            scope = {session.pk}
            for agent, _ in _children(cursor, session.pk):
                _require(agent["parentAgentRunId"] in parents)
                scope.add(agent["childSessionId"])
            # The archived bindings prove direct children only. Never follow
            # an unverified nested packet or a still unsettled lifecycle job.
            cursor.execute("""
                SELECT job_kind, status, session_id FROM runtime.runtime_jobs
                WHERE session_id=ANY(%s) ORDER BY job_id FOR UPDATE
            """, [sorted(scope)])
            for kind, status, owner in cursor.fetchall():
                _require(status in ("succeeded", "failed", "dead_lettered", "cancelled"))
                _require(kind != "agent_run.lifecycle" or status == "succeeded")
                _require(kind != "subagent.run" or owner == session.pk)
            return sorted(scope)
    except (AttributeError, DatabaseError, KeyError, TypeError, ValueError) as error:
        raise RuntimeError("session_delete_scope_unverified") from error


def erase_retired_scope(session, scope):
    """Remove archive bodies for the locked owner request, preserving shared objects."""
    _require(connection.in_atomic_block and session.purgeRequestedAt and session.pk in scope)
    with connection.cursor() as cursor:
        # These are the v30 body tables. Execution, release and billing
        # receipts stay in place, as do snapshots managed by storage GC.
        cursor.execute("""
            SELECT object_id FROM runtime.external_context_links WHERE session_id=ANY(%s)
            UNION SELECT payload_ref FROM runtime.runtime_jobs
                  WHERE session_id=ANY(%s) AND job_kind='subagent.run'
            UNION SELECT jsonb_array_elements_text(output_refs_json::jsonb) FROM runtime.runtime_jobs
                  WHERE session_id=ANY(%s)
        """, [scope, scope, scope])
        objects = [row[0] for row in cursor.fetchall()]
        for table in (
            "transcript_projection_heads", "runtime_events", "session_message_history_heads",
            "session_message_history_entries", "session_runtime_snapshots", "session_model_input_images",
            "checkpoints", "dead_letters", "resource_claims", "runtime_jobs", "external_context_links",
            "session_source_checkpoints", "session_source_mutations",
        ):
            cursor.execute(f"DELETE FROM runtime.{table} WHERE session_id=ANY(%s)", [scope])
        if objects:
            cursor.execute("""
                DELETE FROM runtime.external_context_objects o WHERE o.object_id=ANY(%s)
                AND NOT EXISTS(SELECT FROM runtime.external_context_links l WHERE l.object_id=o.object_id)
                AND NOT EXISTS(SELECT FROM runtime.runtime_jobs j
                               WHERE j.payload_ref=o.object_id OR j.output_refs_json::jsonb ? o.object_id)
            """, [objects])


def _children(cursor, root):
    # Cross-check the immutable job binding, source packet and metadata. The
    # child identifier by itself never grants access to a platform Session.
    cursor.execute("""
        SELECT j.job_id, j.status, j.created_at_ms, j.updated_at_ms, j.branch_id,
               b.parent_agent_run_id, b.child_session_id, o.content, o.metadata_json,
               EXISTS(SELECT FROM public.app_core_session WHERE id=b.child_session_id)
               OR EXISTS(SELECT FROM runtime.subagent_job_bindings other
                         JOIN runtime.runtime_jobs parent USING(job_id)
                         WHERE other.child_session_id=b.child_session_id
                           AND parent.session_id IS DISTINCT FROM j.session_id)
        FROM runtime.runtime_jobs j
        LEFT JOIN runtime.subagent_job_bindings b ON b.job_id=j.job_id
        LEFT JOIN runtime.external_context_objects o ON o.object_id=j.payload_ref
          AND o.schema_version='external_context.v1' AND o.object_kind='subagent_work_packet'
          AND o.source_provider_id='centaeris.core'
          AND o.source_tool_name IN ('agent','spawn_agent','followup_task')
        WHERE j.session_id=%s AND j.job_kind='subagent.run' ORDER BY j.created_at_ms, j.job_id
    """, [root])
    for job, status, created, updated, turn, run, child, content, metadata, conflict in cursor.fetchall():
        _require(child and child != root and run and turn and not conflict)
        wire, meta = json.loads(content), json.loads(metadata)
        packet = wire.get("workPacket", wire)
        context, brief = packet["run_context"], packet["task_brief"]
        _require(context["sessionId"] == root and context["branchId"] == child
                 and context["parentTurnId"] == turn and context["parentAgentRef"]["agentRunId"] == run)
        expected = {"schema": "agent_tool_work_packet_v1", "sessionId": root, "parentTurnId": turn,
                    "childTurnId": context["turnId"], "childSessionId": child,
                    "subagentId": context["agentRef"]["agentId"], "runtimeJobId": job}
        _require(all(meta[key] == value for key, value in expected.items()) and meta["toolCallId"].strip())
        yield {
            "runtimeJobId": job, "callId": meta["toolCallId"], "childSessionId": child,
            "parentAgentRunId": run, "parentTurnId": turn, "prompt": brief["objective"],
            "description": (brief.get("output_hint") or "").strip() or brief["objective"],
            "status": status, "createdAtMs": created, "updatedAtMs": updated,
        }, context["turnId"]


def _messages(cursor, child, turn):
    # Followups can reuse a child. Stop before the next original input,
    # including retired inputs. Never expose system or compacted replay text.
    requested = f"msg:{child}:{turn}:driver_user"
    cursor.execute("""
        WITH input AS (
            SELECT position FROM runtime.session_message_history_heads
            WHERE session_id=%s AND message_id=%s AND is_original_user_request AND NOT retired
        )
        SELECT h.message_id, h.current_record_id, e.entry_json
        FROM input JOIN runtime.session_message_history_heads h
          ON h.session_id=%s AND h.position>=input.position AND NOT h.retired
        JOIN runtime.session_message_history_entries e
          ON e.session_id=h.session_id AND e.record_id=h.current_record_id
        WHERE NOT EXISTS (SELECT FROM runtime.session_message_history_heads n
                          WHERE n.session_id=h.session_id AND n.is_original_user_request
                            AND n.position>input.position AND n.position<=h.position)
        ORDER BY h.position
    """, [child, requested, child])
    for message_id, record_id, text in cursor.fetchall():
        entry = json.loads(text)
        message, semantics = entry["message"], entry["modelSemantics"]
        original = {"message_id": message["messageId"], "created_at_ms": message["createdAtMs"],
                    "role": message["role"], "content": message["content"], "metadata": message["metadata"]}
        wire = json.dumps([original, semantics], ensure_ascii=False, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(b"centaeris.session_history_entry.v1\x00" + wire.encode()).hexdigest()
        _require(record_id == entry["recordId"] == "sha256:" + digest and message_id == message["messageId"])
        role = message["role"]
        if message_id == requested:
            _require(role == "User" and message["metadata"].get("message_semantic_kind") == "user_request"
                     and message["metadata"].get("kind") != "prompt_compaction_user_replay")
        elif role not in ("Assistant", "Tool"):
            continue
        calls = [{"id": c["id"], "name": c["name"], "argsJson": c["argsJson"]}
                 for c in semantics.get("tool_calls", [])]
        yield {"messageId": message_id, "role": role.lower(), "content": message["content"],
               "createdAtMs": message["createdAtMs"], "reasoningContent": semantics.get("reasoning_content"),
               "toolCalls": calls, "toolCallId": semantics.get("tool_call_id"),
               "toolName": semantics.get("tool_name"), "resultState": semantics.get("result_state")}


def historical_children(session, job_id):
    if not session.agent_runs.filter(allocation_state="legacy", user_id=session.owner_id,
                                     workspace_id=session.workspace_id).exists():
        return []
    with connection.cursor() as cursor:
        if not fence_state(cursor):
            raise RuntimeError("session_subagent_history_unavailable")
        try:
            agents = []
            for agent, turn in _children(cursor, session.pk):
                if job_id == agent["runtimeJobId"]:
                    return {"schema": "workspace.session.subagent.v1", "sessionId": session.pk,
                            "agent": agent, "messages": list(_messages(cursor, agent["childSessionId"], turn))}
                agents.append(agent)
            return agents if job_id is None else []
        except (AttributeError, KeyError, TypeError, ValueError) as error:
            raise RuntimeError("session_subagent_response_invalid") from error
