"""Commit Web chat facts under the Session and Run locks held by the lease guard."""
from itertools import groupby
from operator import attrgetter
import re

from django.db import connection, transaction
from django.db.models import Case, F, Max, Q, When
from django.utils import timezone

from .material_receipts import CITABLE_TOOLS
from .models import AgentRun, SessionEvent
from .presentation_changes import session_change_key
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


_TURN_BOUNDARIES = ("model_request_started", "agent_run_execution_ended")
_HISTORY_EVENTS = (*MESSAGE_FIELDS, "agent_run_started", *TERMINAL_STATES, *_TURN_BOUNDARIES)


def _sealed_turn(records, session_id):
    position = 0
    user_seen = False
    answer_status = None
    terminal = None
    turn = None
    for row in records:
        kind = row.kind
        if row.agent_run_sequence is None and kind == "tool_call_closure":
            continue
        position += 1
        if (terminal or row.agent_run_sequence != position or (kind == "agent_run_started") != (position == 1)
                or kind in ("tombstone", "host_event_input", "assistant_text_delta")
                or row.agent_run.session_id != session_id or row.workspace_id != row.agent_run.workspace_id):
            return False
        if kind not in _HISTORY_EVENTS:
            continue
        event = row.wire
        data = event.get("payload")
        # A legacy run can span several model turns. Its final execution
        # boundary and terminal event belong to the run itself.
        if not isinstance(data, dict) or (turn == row.agent_run_id and kind not in TERMINAL_STATES):
            return False
        if kind == "agent_run_started":
            turn = row.agent_run.turn_id
        elif kind in TERMINAL_STATES and event.get("turnId") == row.agent_run_id:
            # Recovery can commit a verified answer after its execution was
            # already released. In that case only the terminal event is added.
            turn = row.agent_run_id
        elif kind == "agent_run_execution_ended":
            checkpoint = data.get("lastCheckpointId")
            if (data.get("outcome") == "lost" and data.get("retryable") is True
                    and isinstance(checkpoint, str) and checkpoint.strip()):
                if event.get("turnId") not in (turn, row.agent_run.turn_id):
                    return False
                turn = event["turnId"]
            else:
                turn = row.agent_run_id
        elif (user_seen and kind in ("model_request_started", "turn_supplement")
              and isinstance(event.get("turnId"), str)
              and re.fullmatch(r"turn-[0-9a-f]{1,32}-[0-9a-f]{1,8}-[0-9a-f]{1,16}", event["turnId"])):
            turn = event["turnId"]
        if row.projects_to_agent_run_stream == (kind in _TURN_BOUNDARIES) or event != {
            "schemaVersion": "session.event.v1", "eventVersion": 1, "eventId": row.pk,
            "sessionId": session_id, "agentRunId": row.agent_run_id, "turnId": turn,
            "sequence": row.sequence, "createdAtMs": row.createdAtMs, "type": kind, "payload": data,
        }:
            return False
        if kind == "agent_run_started":
            continue
        if kind in _TURN_BOUNDARIES:
            if not user_seen:
                return False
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
    ).annotate(kind=F("payload__type"), wire=Case(When(payload__type__in=_HISTORY_EVENTS, then="payload")))
    # Exhaust the server-side cursor before releasing the admission savepoint,
    # even when a rejected turn stops consuming its own records early.
    sealed = True
    for run_id, records in groupby(rows.iterator(chunk_size=64), key=attrgetter("agent_run_id")):
        if not _sealed_turn(records, session_id):
            sealed = False
        required.discard(run_id)
    return sealed and not required


def begin_chat_locked(run, *, history_after=0, turn_ends=None, recent_files=None) -> list[dict]:
    if run.tailPolicy != "append":
        raise ValueError("chat_input_unsupported")
    history = SessionEvent.objects.filter(session_id=run.session_id)
    if not sealed_chat_history(run.session_id):
        raise ValueError("chat_history_unsupported")
    messages = []
    selected = Q(agent_run__status="completed", payload__type__in=MESSAGE_FIELDS)
    if recent_files is not None:
        # Publication can succeed even when the final model response fails or is cancelled.
        selected |= Q(agent_run__status__in=TERMINAL_STATES.values(), session_level=False,
                      payload__type__in=("artifact_published", "workspace_continue"))
    events = history.filter(selected, sequence__gt=history_after).order_by("sequence").values_list(
        "agent_run_id", "sequence", "pk", "payload",
    )
    for _, turn in groupby(events, key=lambda row: row[0]):
        delivered = set()
        group_start = message_end = None
        for _, sequence, event_id, event in turn:
            kind = event["type"]
            if kind == "workspace_continue":
                group_start = None
                continue
            if kind == "artifact_published":
                ref = event["payload"]["artifactRef"]
                if ref not in delivered:
                    delivered.add(ref)
                    group_start = group_start or sequence
                    recent_files.append((event_id, group_start))
                continue
            role = "assistant" if kind == "assistant_message" else "user"
            messages.append({"role": role, "content": event["payload"][MESSAGE_FIELDS[kind]]})
            message_end = sequence
        if turn_ends is not None and message_end is not None:
            turn_ends[len(messages)] = message_end
    if run.startedAt is None:
        _start(run)
    return [*messages, {"role": "user", "content": run.prompt}]


def append_text(lease: WorkspaceRunLease, text: str):
    with guard_workspace_run(lease) as run:
        append_locked(run, ("assistant_text_delta", {"text": text}))


def deliver_response(run, attempt_id, response, route_digest, *, history_after, remote, context_tokens, breakdown):
    # The ModelRunLog row is locked. If COMMIT succeeded but the caller lost
    # its acknowledgement, retry the same delivery without appending twice.
    payload = {
        "attemptId": attempt_id, "response": response, "routeDigest": route_digest,
        "maxContextTokens": context_tokens, "contextTokenBreakdown": breakdown,
    }
    if remote and not run.events.filter(payload__type="model_response").exclude(
        payload__payload__attemptId=attempt_id,
    ).exists():
        # Only public contracts and credential references, never credentials.
        payload["workspaceTools"] = remote
    if history_after:
        payload["historyAfter"] = history_after
    if deliver_attempt(run, "model_response", payload):
        with connection.cursor() as cursor:
            cursor.execute("SELECT public.workspace_presentation_bump_v1(%s)", [session_change_key(run.session_id, "context")])


def deliver_attempt(run, kind, payload):
    prior = run.events.filter(
        payload__type=kind, payload__payload__attemptId=payload["attemptId"],
    ).values_list("payload", flat=True).first()
    if prior is None:
        append_locked(run, (kind, payload))
        return True
    if prior["payload"] != payload:
        raise ValueError("chat_response_conflict")
    return False


def append_tool_result_locked(run, identity, result, *, summary, state="successWithOutput"):
    started = run.events.values_list("createdAtMs", flat=True).get(
        payload__type="tool_call", payload__payload__callId=identity["callId"],
    )
    latency = max(0, int(timezone.now().timestamp() * 1000) - started)
    append_locked(run, ("tool_result", {
        **identity, "resultState": state, "modelContent": result,
        "fullOutputPath": None, "outputStartByte": None, "outputByteLength": len(result.encode()),
        "outputComplete": True, "summary": summary, "operations": [], "modelInputImages": [], "latencyMs": latency,
    }))


def response_text(response, *, summary=False):
    """Summary calls join every text block. Final answers follow SDK getOutputText."""
    if not isinstance(response, dict) or not isinstance(response.get("output"), list):
        raise ValueError("chat_response_invalid")
    messages = []
    segmented = False
    for item in response["output"]:
        match item:
            case {"type": "reasoning"}:
                segmented = True
            case {"type": "message", "role": "assistant", "content": list(parts)}:
                if item.get("status", "completed") != "completed":
                    raise ValueError("chat_response_invalid")
                blocks = []
                for part in parts:
                    match part:
                        case {"type": "output_text", "text": str(text)}:
                            blocks.append(text)
                        case _:
                            raise ValueError("chat_response_invalid")
                messages.append("".join(blocks))
            case _:
                raise ValueError("chat_response_invalid")
    text = "".join(messages if summary or segmented else messages[-1:])
    if not text.strip() or "\0" in text:
        raise ValueError("chat_answer_missing")
    return text


def committed_answer(run):
    latest = run.events.filter(payload__type__in=("model_response", "workspace_continue")).order_by(
        "-sequence",
    ).values_list("payload__payload", flat=True).first()
    if not latest or "response" not in latest:
        raise ValueError("chat_answer_missing")
    return latest["attemptId"], response_text(latest["response"])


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
    success = terminal[0] == "agent_run_completed"
    text = committed_answer(run)[1] if success else partial_answer(run.events)
    facts = []
    if text:
        facts.append(("assistant_message", {
            "messageId": f"message:{run.turn_id}:assistant", "modelMarkdown": text, "artifactRefs": published_refs(run),
            "status": "done" if success else "error",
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
    # The cancellation transaction owns the last write. Never ask a fenced Worker to acknowledge it.
    finished = run.events.filter(payload__type="tool_result").values("payload__payload__callId")
    pending = run.events.filter(
        payload__type="tool_call", payload__payload__callId__startswith="workspace:",
    ).exclude(payload__payload__callId__in=finished)
    for call in pending.values_list("payload__payload", flat=True):
        identity = {"callId": call["callId"], "toolName": call["toolName"]}
        append_tool_result_locked(run, identity, "Cancelled.", summary="cancelled", state="failed")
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
