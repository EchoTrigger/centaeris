"""Project the worker's ordered Session log for Web snapshots, patches and content."""
import json

from django.db.models import Exists, OuterRef, Q

from .material_receipts import CITABLE_TOOLS
from .models import SessionEvent
from .transcript_validation import TranscriptRuntimeError, WORKSPACE_TRANSCRIPT_STREAM_ID
from .workspace_chat import MESSAGE_FIELDS, partial_answer, sealed_chat_history


# A page stays inside the Web contract even when every body needs escaping.
MAX_CONTENT_RANGE_BYTES = 65_536
MAX_CONTENT_REFERENCES = 128
_PAGE_SIZE = 16
_INLINE_BYTES = 4096
_DELTA = "assistant_text_delta"
# The summary is public. A process-state event is never a transcript body,
# even when a client supplies its exact event ID and byte count.
_SUMMARY = Q(payload__type="phase_event", payload__payload__stage="model_process_summary")
_TOOL_STATUS = {
    "successWithOutput": "completed",
    "successNoOutput": "completed",
    "successNoMatches": "completed",
    "failed": "failed",
    "denied": "failed",
    "aborted": "interrupted",
}


def _invalid():
    raise TranscriptRuntimeError({"error": "transcript_view_invalidated"})


def worker_generation(session_id):
    return "worker-" + session_id


def _identity(body):
    session_id = body["sessionId"]
    if not sealed_chat_history(session_id):
        raise RuntimeError("transcript_history_unavailable")
    generation = worker_generation(session_id)
    if body["projectionGeneration"] not in (None, generation):
        _invalid()
    return {"sessionId": session_id, "projectionVersion": body["projectionVersion"],
            "projectionGeneration": generation}


def _visible(session_id, water):
    events = SessionEvent.objects.filter(session_id=session_id, sequence__lte=int(water))
    # Upsert just the last progress batch at this waterline. Once the sealed
    # message is visible it replaces the draft, including on historic reads.
    newer = events.filter(agent_run_id=OuterRef("agent_run_id"), sequence__gt=OuterRef("sequence"),
                          payload__type__in=(_DELTA, "assistant_message"))
    return events.filter(
        Q(payload__type__in=(*MESSAGE_FIELDS, "tool_result",
                             "agent_run_failed", "agent_run_interrupted"))
        | _SUMMARY
        | (Q(payload__type=_DELTA, agent_run__allocation_state="neverAllocated") & ~Exists(newer))
    )


def _segment_start(event):
    return SessionEvent.objects.filter(
        agent_run_id=event.agent_run_id, payload__type="workspace_continue", sequence__lt=event.sequence,
    ).order_by("-sequence").values_list("sequence", flat=True).first() or 0


def _draft_id(event):
    return f"draft:{event.agent_run_id}:{_segment_start(event)}"


def _text(event):
    if event.payload["type"] == "phase_event":
        message = event.payload["payload"].get("message")
        if not isinstance(message, str) or not message.strip():
            _invalid()
        return message
    if event.payload["type"] == _DELTA:
        return partial_answer(SessionEvent.objects.filter(
            agent_run_id=event.agent_run_id, sequence__lte=event.sequence,
        ))
    return event.payload["payload"][MESSAGE_FIELDS[event.payload["type"]]]


def _content(event):
    text = _text(event)
    if len(json.dumps(text)) <= _INLINE_BYTES:
        return {"inlineContent": text, "sourceRef": None}
    return {"inlineContent": None, "sourceRef": {
        "refId": f"session-event:{event.eventId}", "revision": str(event.sequence),
        "byteLength": str(len(text.encode())),
    }}


def _attachment_refs(event):
    data = event.payload["payload"]
    attachments = data["attachments"]
    if all(isinstance(item, dict) for item in attachments):
        return [item["inputRef"] for item in attachments]

    # Earlier Worker supplements stored only refs. Recover the attachment list
    # from the accepted continuation, without changing the immutable event.
    prior = SessionEvent.objects.filter(agent_run_id=event.agent_run_id, sequence__lt=event.sequence)
    continuation = prior.filter(payload__type="workspace_continue").order_by("-sequence").values_list(
        "payload__payload", flat=True,
    ).first()
    if continuation and event.payload["type"] == "user_message":
        for index, key in enumerate(continuation["supplementIds"]):
            if data["messageId"] != f"message:{continuation['attemptId']}:user:{index}":
                continue
            item = prior.filter(payload__type="workspace_supplement", payload__payload__supplementId=key).values_list(
                "payload__payload", flat=True,
            ).first()
            if item and item["message"] == data["text"]:
                refs = [attachment["inputRef"] for attachment in item["attachments"]]
                if refs == attachments:
                    return refs
    _invalid()


def _block(event):
    kind = event.payload["type"]
    data = event.payload["payload"]
    source = event.sequence
    presentation = {
        "agentRunId": event.agent_run_id, "sourceType": kind, "observedAtMs": event.createdAtMs,
        "displayTarget": None, "durationMs": None, "operation": None,
    }
    if kind in ("user_message", "turn_supplement"):
        key = data["messageId"]
        body = {"kind": "userText", "content": _content(event)}
        if kind == "turn_supplement":
            body.update(kind="notice", noticeType=kind, status="completed")
        if data.get("attachments"):
            body["attachmentRefs"] = _attachment_refs(event)
    elif kind == _DELTA:
        key = _draft_id(event)
        source = SessionEvent.objects.filter(
            agent_run_id=event.agent_run_id, payload__type=_DELTA, sequence__gt=_segment_start(event),
        ).order_by("sequence").values_list("sequence", flat=True).first()
        body = {"kind": "assistantText", "status": "running", "content": _content(event)}
    elif kind == "assistant_message":
        key = data["messageId"]
        status = "completed" if data["status"] == "done" else "failed"
        body = {"kind": "assistantText", "status": status, "content": _content(event)}
    elif kind == "phase_event":
        key = "notice:" + event.eventId
        presentation = None
        body = {"kind": "notice", "noticeType": data["stage"], "status": "running", "content": _content(event)}
    elif kind == "tool_result":
        key = "tool:" + data["callId"]
        status = _TOOL_STATUS.get(data["resultState"])
        if status is None:
            _invalid()
        if data["toolName"] == "update_plan" and data["resultState"] == "successWithOutput":
            # Web requires the checklist, but the rest of the operation can include private previews.
            operations = data.get("operations")
            if not operations or not isinstance(operations[0].get("taskPlan"), dict):
                _invalid()
            presentation["operation"] = {"taskPlan": operations[0]["taskPlan"]}
        body = {
            "kind": "tool", "status": status,
            "callId": data["callId"], "toolName": data["toolName"],
            "summary": data["toolName"] if data["callId"].startswith("workspace:") else data["summary"],
            "summaryRef": None,
            # Material text is opened via individually authorized citations.
            "outputRef": None if (
                not data["outputByteLength"] or data["toolName"] in CITABLE_TOOLS
                or data["callId"].startswith("workspace:")
            ) else {
                "refId": "tool-output:" + data["callId"], "revision": "2",
                "byteLength": str(data["outputByteLength"]),
            },
        }
    else:
        key = "run-boundary:" + event.eventId
        presentation["reasonType"] = data["reasonType"]
        body = {"kind": "notice", "noticeType": "run_boundary", "status": "completed",
                "content": {"inlineContent": "" if kind == "agent_run_interrupted" else data["message"],
                            "sourceRef": None}}
    return {
        "blockId": key, "blockRevision": str(event.sequence), "presentation": presentation, "body": body,
        "orderKey": {"sourceSequence": str(source), "ordinal": 0},
    }


def read_transcript_page(body):
    identity = _identity(body)
    water = body["sourceHighWater"]
    events = _visible(body["sessionId"], water)
    cursor = body["olderCursor"]
    if cursor is not None:
        if (not cursor.isascii() or not cursor.isdecimal() or len(cursor) > 10
                or not 0 < int(cursor) <= int(water) or not events.filter(sequence=int(cursor)).exists()):
            _invalid()
        events = events.filter(sequence__lt=int(cursor))
    if "anchorSequence" in body:
        events = events.filter(sequence__lte=int(body["anchorSequence"]))
    visible = list(events.order_by("-sequence")[:_PAGE_SIZE + 1])
    older = len(visible) > _PAGE_SIZE
    blocks = [_block(event) for event in visible[:_PAGE_SIZE]]
    blocks.sort(key=lambda block: int(block["orderKey"]["sourceSequence"]))
    return {
        **identity, "schema": "transcript.page.v1", "sourceHighWater": water, "blocks": blocks,
        "hasOlder": older, "olderCursor": str(visible[_PAGE_SIZE - 1].sequence) if older else None,
        "resumeCursors": [] if water == "0" else [{"streamId": WORKSPACE_TRANSCRIPT_STREAM_ID, "cursor": water}],
    }


def read_transcript_patches(body):
    identity = _identity(body)
    if body["projectionGeneration"] is None:
        _invalid()
    through = body["throughSourceHighWater"]
    after = body["afterSourceHighWater"]
    events = _visible(body["sessionId"], through).filter(sequence__gt=int(after))
    rows = list(events.order_by("sequence")[:_PAGE_SIZE + 1])
    more = len(rows) > _PAGE_SIZE
    visible = rows[:_PAGE_SIZE]
    water = str(visible[-1].sequence) if more else through
    patches = []
    if after != through:
        patches.append({
            **identity, "schema": "transcript.patch.v1", "sourceHighWater": water,
            "streamId": WORKSPACE_TRANSCRIPT_STREAM_ID, "appliedCursor": water,
            "upserts": [_block(event) for event in visible],
            "removals": [{"blockId": _draft_id(event), "blockRevision": str(event.sequence)}
                         for event in visible if event.payload["type"] == "assistant_message"],
        })
    return {
        **identity, "schema": "transcript.patch.page.v1", "throughSourceHighWater": through,
        "patches": patches, "nextSourceHighWater": water, "hasMore": more,
    }


def _reference_bytes(session_id, reference):
    event = SessionEvent.objects.filter(
        Q(payload__type__in=(*MESSAGE_FIELDS, _DELTA)) | _SUMMARY,
        session_id=session_id, eventId=reference["refId"].removeprefix("session-event:"),
    ).first()
    if event is None or str(event.sequence) != reference["revision"]:
        _invalid()
    data = _text(event).encode()
    if str(len(data)) != reference["byteLength"]:
        _invalid()
    return data


def _range(binding, data, offset, limit):
    chunk = data[offset:offset + limit]
    if offset < len(data) and data[offset] & 0xc0 == 0x80:
        _invalid()
    text = chunk.decode(errors="ignore")  # The slice may end inside a UTF-8 code point.
    end = offset + len(text.encode())
    return {
        **binding, "schema": "transcript.content.range.v1", "startOffset": str(offset),
        "endOffset": str(end), "content": text, "hasMore": end < len(data),
    }


def read_transcript_content(body):
    identity = _identity(body)
    reference = {field: body[field] for field in ("refId", "revision", "byteLength")}
    data = _reference_bytes(body["sessionId"], reference)
    return _range(identity | reference, data, int(body["offset"]), body["maxBytes"])


async def stream_transcript_content(session_id, version, generation, references, cap):
    from .http.stream_response import stream_database_call

    binding = {"sessionId": session_id, "projectionVersion": version, "projectionGeneration": generation}
    if generation != worker_generation(session_id):
        _invalid()
    await stream_database_call(_identity)(binding)
    for reference in references:
        data = await stream_database_call(_reference_bytes)(session_id, reference)
        offset = 0
        while offset < min(len(data), cap):
            item = _range(binding | reference, data, offset, min(MAX_CONTENT_RANGE_BYTES, cap - offset))
            if item["endOffset"] == str(offset):
                break
            yield item
            offset = int(item["endOffset"])
