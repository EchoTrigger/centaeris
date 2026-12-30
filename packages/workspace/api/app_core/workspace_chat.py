"""Commit Web chat facts under the Session and Run locks held by the lease guard."""
import hashlib

from django.db import transaction
from django.db.models import Max
from django.utils import timezone

from .material_receipts import CITABLE_TOOLS
from .models import AgentRun, SessionEvent
from .session_event import project_committed_agent_run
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


def _start(run):
    append_locked(run,
        ("agent_run_started", {"userObjective": run.prompt}),
        ("user_message", {"messageId": f"message:{run.turn_id}:user", "text": run.prompt, "attachments": []}),
    )
    AgentRun.objects.filter(pk=run.pk).update(startedAt=timezone.now())


def begin_chat_locked(run, *, history_after=0) -> list[dict]:
    if run.tailPolicy != "append":
        raise ValueError("chat_input_unsupported")
    history = SessionEvent.objects.filter(session_id=run.session_id)
    if history.exclude(agent_run__allocation_state="neverAllocated").exists():
        raise ValueError("chat_history_unsupported")
    messages = []
    for event in history.filter(
        sequence__gt=history_after, agent_run__status="completed", payload__type__in=("user_message", "assistant_message"),
    ).order_by("sequence").values_list("payload", flat=True):
        payload = event["payload"]
        if event["type"] == "user_message":
            messages.append({"role": "user", "content": payload["text"]})
        else:
            messages.append({"role": "assistant", "content": payload["modelMarkdown"]})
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


def _seal(run, terminal):
    text = partial_answer(run.events)
    facts = []
    if terminal[0] == "agent_run_completed" and not text.strip():
        raise ValueError("chat_answer_missing")
    if text:
        facts.append(("assistant_message", {
            "messageId": f"message:{run.turn_id}:assistant", "modelMarkdown": text, "artifactRefs": [],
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
