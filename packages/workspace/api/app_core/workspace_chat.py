"""Commit Web chat facts under the Session and Run locks held by the lease guard."""
import hashlib
from itertools import groupby
from operator import attrgetter

from django.db import transaction
from django.db.models import Case, F, Max, When
from django.utils import timezone

from .material_receipts import CITABLE_TOOLS
from .models import AgentRun, SessionEvent
from .session_event import TERMINAL_STATES, project_committed_agent_run
from .workspace_run_lease import WorkspaceRunLease, guard_workspace_run


def append_locked(run, *facts):
    # Both counters are gap-free while Session is locked. Progress batches are
    # private to the Web projection. The original stream gets one sealed answer.
    sequence = SessionEvent.objects.filter(session_id=run.session_id).aggregate(last=Max("sequence"))["last"] or 0
    position = run.events.aggregate(last=Max("agent_run_sequence"))["last"] or 0
    now = int(timezone.now().timestamp() * 1000)
    events = []
    for kind, data in facts:
        sequence += 1
        position += 1
        event_id = f"event:{run.pk}:{position}"
        event = {
            "schemaVersion": "session.event.v1", "eventVersion": 1, "eventId": event_id,
            "sessionId": run.session_id, "agentRunId": run.pk, "turnId": run.turn_id,
            "sequence": sequence, "createdAtMs": now, "type": kind, "payload": data,
        }
        # The Web transcript gets a summary. Tool arguments, results and
        # authorization decisions never stream as raw Session events.
        private = kind.startswith("workspace_") or (
            kind in ("tool_call", "tool_result") and (
                data["toolName"] in CITABLE_TOOLS or data["callId"].startswith("workspace:")
            )
        )
        events.append(SessionEvent(
            eventId=event_id, session_id=run.session_id, workspace_id=run.workspace_id,
            agent_run=run, sequence=sequence, agent_run_sequence=position, createdAtMs=now,
            projects_to_agent_run_stream=not private and kind not in ("assistant_text_delta", "model_response"),
            payload=event,
        ))
    SessionEvent.objects.bulk_create(events)


def message_attachments(run):
    grant = run.authorization.payload
    selected = set(grant["messageAssetRefs"])
    return [item for item in grant["assetRefs"] if item["inputRef"] in selected]


def attachment_payload(attachments):
    return [{key: item[key] for key in ("inputRef", "displayName", "contentType")} for item in attachments]


def _start(run):
    append_locked(run,
        ("agent_run_started", {"userObjective": run.prompt}),
        ("user_message", {"messageId": f"message:{run.turn_id}:user", "text": run.prompt,
                          "attachments": attachment_payload(message_attachments(run))}),
    )
    AgentRun.objects.filter(pk=run.pk).update(startedAt=timezone.now())


MESSAGE_FIELDS = {"user_message": "text", "turn_supplement": "message", "assistant_message": "modelMarkdown"}


def _valid_message(kind, data):
    if (not isinstance(data.get("messageId"), str) or not data["messageId"].strip()
            or not isinstance(data.get(MESSAGE_FIELDS[kind]), str)):
        return False
    if kind == "assistant_message":
        return data.get("status") in ("done", "error")
    attachments = data.get("attachments", [])
    if not isinstance(attachments, list):
        return False
    refs = [item.get("inputRef") for item in attachments if isinstance(item, dict)]
    return (len(refs) == len(attachments) and all(isinstance(ref, str) and ref.strip() for ref in refs)
            and len(set(refs)) == len(refs))


_PUBLIC_HISTORY = (*MESSAGE_FIELDS, "agent_run_started", *TERMINAL_STATES)


def _sealed_turn(records, session_id):
    position = 0
    user_seen = False
    answer_status = None
    terminal = None
    for row in records:
        kind = row.kind
        if row.agent_run_sequence is None and kind == "tool_call_closure":
            continue
        position += 1
        if (terminal or row.agent_run_sequence != position or (kind == "agent_run_started") != (position == 1)
                or kind in ("tombstone", "host_event_input", "assistant_text_delta")
                or row.agent_run.session_id != session_id or row.workspace_id != row.agent_run.workspace_id):
            return False
        if kind not in _PUBLIC_HISTORY:
            continue
        event = row.wire
        data = event.get("payload")
        if (not row.projects_to_agent_run_stream or not isinstance(data, dict) or event != {
            "schemaVersion": "session.event.v1", "eventVersion": 1, "eventId": row.pk,
            "sessionId": session_id, "agentRunId": row.agent_run_id, "turnId": row.agent_run.turn_id,
            "sequence": row.sequence, "createdAtMs": row.createdAtMs, "type": kind, "payload": data,
        }):
            return False
        if kind == "agent_run_started":
            continue
        if kind == "user_message":
            if user_seen:
                return False
            user_seen = True
        if not user_seen:
            return False
        if kind in MESSAGE_FIELDS:
            if not _valid_message(kind, data):
                return False
            if kind == "assistant_message":
                answer_status = data["status"]
        else:
            terminal = TERMINAL_STATES[kind]
            if terminal != row.agent_run.status or (terminal == "completed" and answer_status != "done"):
                return False
    return terminal is not None


def sealed_chat_history(session_id):
    """Only replay immutable, append-only Runtime turns. Core owns tombstone recovery."""
    runs = AgentRun.objects.filter(session_id=session_id).exclude(allocation_state="neverAllocated")
    required = set(runs.filter(status="completed").values_list("pk", flat=True))
    # Read public messages and boundaries without loading tool output or private model state.
    rows = SessionEvent.objects.filter(session_id=session_id).exclude(
        agent_run__allocation_state="neverAllocated",
    ).order_by("agent_run_id", "sequence").select_related("agent_run").only(
        "agent_run_id", "agent_run__session_id", "agent_run__workspace_id", "agent_run__turn_id",
        "agent_run__status", "agent_run_sequence", "workspace_id", "sequence", "createdAtMs",
        "projects_to_agent_run_stream",
    ).annotate(kind=F("payload__type"), wire=Case(When(payload__type__in=_PUBLIC_HISTORY, then="payload")))
    # Exhaust the server-side cursor before releasing the admission savepoint,
    # even when a rejected turn stops consuming its own records early.
    sealed = True
    for run_id, records in groupby(rows.iterator(chunk_size=64), key=attrgetter("agent_run_id")):
        if not _sealed_turn(records, session_id):
            sealed = False
        required.discard(run_id)
    return sealed and not required


def begin_chat_locked(run, *, history_after=0) -> list[dict]:
    if run.tailPolicy != "append":
        raise ValueError("chat_input_unsupported")
    history = SessionEvent.objects.filter(session_id=run.session_id)
    if not sealed_chat_history(run.session_id):
        raise ValueError("chat_history_unsupported")
    messages = []
    for event in history.filter(
        sequence__gt=history_after, agent_run__status="completed", payload__type__in=MESSAGE_FIELDS,
    ).order_by("sequence").values_list("payload", flat=True):
        kind = event["type"]
        role = "assistant" if kind == "assistant_message" else "user"
        messages.append({"role": role, "content": event["payload"][MESSAGE_FIELDS[kind]]})
    if run.startedAt is None:
        _start(run)
    return [*messages, {"role": "user", "content": run.prompt}]


def append_text(lease: WorkspaceRunLease, text: str):
    with guard_workspace_run(lease) as run:
        append_locked(run, ("assistant_text_delta", {"text": text}))


def deliver_response(run, attempt_id, response, route_digest, *, history_after, remote):
    # The ModelRunLog row is locked. If COMMIT succeeded but the caller lost
    # its acknowledgement, retry the same delivery without appending twice.
    payload = {"attemptId": attempt_id, "response": response, "routeDigest": route_digest}
    if remote and not run.events.filter(payload__type="model_response").exclude(
        payload__payload__attemptId=attempt_id,
    ).exists():
        # Only public contracts and credential references, never credentials.
        payload["workspaceTools"] = remote
    if history_after:
        payload["historyAfter"] = history_after
    prior = run.events.filter(
        payload__type="model_response", payload__payload__attemptId=attempt_id,
    ).values_list("payload", flat=True).first()
    if prior is None:
        append_locked(run, ("model_response", payload))
    elif prior["payload"] != payload:
        raise ValueError("chat_response_conflict")


def begin_tool(lease: WorkspaceRunLease, call_id: str, name: str, arguments: dict):
    with guard_workspace_run(lease) as run:
        if (name != "count_words" or not call_id.strip() or not call_id.isprintable() or len(call_id.encode()) > 192
                or set(arguments) != {"text"} or not isinstance(arguments["text"], str)):
            raise ValueError("chat_tool_invalid")
        # Operation detail lookup is Session-scoped. Bind the provider's call ID to this Run.
        identity = {"toolName": name, "callId": f"{run.pk}:{call_id}"}
        prior = list(run.events.filter(payload__payload__callId=identity["callId"]).order_by(
            "sequence",
        ).values_list("payload", flat=True))
        if prior:
            if ([event["type"] for event in prior] == ["tool_call", "tool_result"]
                    and prior[0]["payload"]["normalizedInput"] == arguments
                    and all(event["payload"]["toolName"] == name for event in prior)):
                return prior[1]["payload"]["modelContent"]
            raise ValueError("chat_tool_outcome_unknown")
        # This commit is the dispatch permission. A lost reply must not cause
        # a second execution, even for a tool that happens to be pure today.
        append_locked(run, ("tool_call", {
            **identity, "normalizedInput": arguments, "displayTarget": name, "providerId": "workspace",
            "toolContractDigest": "sha256:" + hashlib.sha256(b"count_words(text:string)").hexdigest(),
        }))


def record_tool(lease: WorkspaceRunLease, call_id: str, name: str, arguments: dict, result: str):
    with guard_workspace_run(lease) as run:
        identity = {"toolName": name, "callId": f"{run.pk}:{call_id}"}
        prior = list(run.events.filter(payload__payload__callId=identity["callId"]).values_list("payload", flat=True))
        if (len(prior) != 1 or prior[0]["type"] != "tool_call"
                or prior[0]["payload"]["toolName"] != name or prior[0]["payload"]["normalizedInput"] != arguments):
            raise ValueError("chat_tool_invalid")
        append_tool_result_locked(run, identity, result, summary=result)


def append_tool_result_locked(run, identity, result, *, summary, state="successWithOutput"):
    append_locked(run, ("tool_result", {
        **identity, "resultState": state, "modelContent": result,
        "fullOutputPath": None, "outputStartByte": None, "outputByteLength": len(result.encode()),
        "outputComplete": True, "summary": summary, "operations": [], "modelInputImages": [], "latencyMs": 0,
    }))


def partial_answer(events):
    after = events.filter(payload__type="workspace_continue").order_by("-sequence").values_list(
        "sequence", flat=True,
    ).first() or 0
    return "".join(item["payload"]["text"] for item in events.filter(
        payload__type="assistant_text_delta", sequence__gt=after,
    ).order_by("sequence").values_list("payload", flat=True))


def published_refs(run):
    refs = run.events.filter(payload__type="artifact_published").order_by("sequence").values_list(
        "payload__payload__artifactRef", flat=True,
    )
    return list(dict.fromkeys(refs))


def _seal(run, terminal):
    text = partial_answer(run.events)
    facts = []
    if terminal[0] == "agent_run_completed" and not text.strip():
        raise ValueError("chat_answer_missing")
    if text:
        facts.append(("assistant_message", {
            "messageId": f"message:{run.turn_id}:assistant", "modelMarkdown": text, "artifactRefs": published_refs(run),
            "status": "done" if terminal[0] == "agent_run_completed" else "error",
        }))
    append_locked(run, *facts, terminal)


def _project_terminal(run, status):
    from .chat_children import cancel_children_locked
    cancel_children_locked(run)
    AgentRun.objects.filter(pk=run.pk).update(
        lease_token=None, lease_expires_at=None, transitionReason=f"workspace_run_{status}",
    )
    return project_committed_agent_run(run, expected_status=status)


def interrupt_chat_locked(run):
    _seal(run, ("agent_run_interrupted", {"reasonType": "cancelled", "message": "cancelled", "retryable": False}))
    return _project_terminal(run, "cancelled")


@transaction.atomic
def finish_chat(lease: WorkspaceRunLease, success: bool, failure="model_request_failed"):
    with guard_workspace_run(lease) as run:
        if not run.events.exists():
            if success:
                raise ValueError("chat_not_started")
            _start(run)
        if success:
            _seal(run, ("agent_run_completed", {"doneReason": "finalized"}))
        else:
            _seal(run, ("agent_run_failed", {"reasonType": "model_error", "message": failure}))
    # The guard rechecks the lease at database time after the append. Retire
    # that lease before projecting terminal status, still under the same locks.
    return _project_terminal(run, "completed" if success else "failed")
