"""Read activity from committed Run facts and Core's current wait authority."""
import json

from django.db import connection

from .models import AgentRunEnvironmentRelease, SessionEvent


ACTIVITY_EVENTS = (
    "model_request_started", "tool_call", "tool_result", "tool_call_closure",
    "agent_run_execution_started", "agent_run_execution_ended", "phase_event",
)
QUESTION_FIELDS = {
    "schema", "continuationId", "agentRunId", "authorizationDigest", "turnId", "questionId", "question", "toolCall",
}


def pending_agent_run_supplements(run):
    """Project accepted inputs without claiming or acknowledging Runtime's queue."""
    if run is None:
        return []
    if run.allocation_state == "neverAllocated":
        from .chat_inputs import queued
        return [{"supplementId": item["supplementId"], "message": item["message"],
                 "attachmentRefs": [a["inputRef"] for a in item["attachments"]]} for item in queued(run)]
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT entries_json FROM runtime.runtime_turn_supplement_queues "
            "WHERE agent_run_id=%s AND session_id=%s AND authorization_digest=%s",
            [run.id, run.session_id, run.authorization.digest],
        )
        row = cursor.fetchone()
    if row is None:
        return []
    entries = json.loads(row[0])
    fields = {"supplementId", "sequence", "message", "createdAtMs", "claimToken", "claimLeaseOwner", "attachments"}
    if not isinstance(entries, list) or len(entries) > 8:
        raise RuntimeError("presentation_supplement_queue_invalid")
    pending = []
    for item in entries:
        if (not isinstance(item, dict) or set(item) != fields
                or not isinstance(item["supplementId"], str) or not item["supplementId"]
                or not isinstance(item["message"], str) or not isinstance(item["attachments"], list)
                or len(item["attachments"]) > 50 or not (item["message"].strip() or item["attachments"])):
            raise RuntimeError("presentation_supplement_queue_invalid")
        refs = []
        for attachment in item["attachments"]:
            if (not isinstance(attachment, dict) or set(attachment) != {"inputRef", "displayName", "contentType"}
                    or not isinstance(attachment["inputRef"], str) or not attachment["inputRef"].strip()
                    or attachment["inputRef"] in refs):
                raise RuntimeError("presentation_supplement_queue_invalid")
            refs.append(attachment["inputRef"])
        pending.append({"supplementId": item["supplementId"], "message": item["message"], "attachmentRefs": refs})
    return pending


def presentation_question(run):
    if run is None or run.status != "running":
        return None, False
    if run.allocation_state == "neverAllocated":
        from .chat_inputs import pending_question
        return pending_question(run)
    # Scope by owner before decoding. Even valid Core text may contain escaped
    # nulls, which PostgreSQL cannot represent in jsonb.
    with connection.cursor() as cursor:
        cursor.execute(
            "SELECT c.turn_id,c.payload_json FROM runtime.question_waiters w "
            "JOIN runtime.checkpoints c USING(checkpoint_id,session_id) "
            "WHERE w.session_id=%s AND w.agent_run_id=%s AND w.authorization_digest=%s "
            "AND c.kind='wait' AND c.status='paused_question' AND c.done_reason='question' "
            "AND w.payload_digest=sha256(convert_to(c.payload_json,'UTF8')) "
            "AND NOT EXISTS (SELECT 1 FROM runtime.runtime_events e "
            "WHERE e.event_id='agent_run_cancel_requested:'||w.agent_run_id "
            "AND e.session_id=w.session_id AND e.task_id=w.agent_run_id "
            "AND e.event_type='runtime.agent_run.cancel_requested.v1')",
            [run.session_id, run.id, run.authorization.digest],
        )
        row = cursor.fetchone()
        if row is None:
            return None, False
        turn_id, raw = row
        payload = json.loads(raw)
        if set(payload) != QUESTION_FIELDS or payload["schema"] != "runtime.await_question.v2":
            raise RuntimeError("presentation_question_checkpoint_invalid")
        if payload["agentRunId"] != run.id or payload["authorizationDigest"] != run.authorization.digest:
            return None, False
        question, tool = payload["question"], payload["toolCall"]
        if (not isinstance(question, dict) or set(question) != {"question", "options"}
                or not isinstance(question["question"], str) or not question["question"].strip()
                or not isinstance(question["options"], list)
                or any(not isinstance(option, str) or not option.strip() for option in question["options"])
                or not isinstance(tool, dict) or set(tool) != {"id", "name", "argsJson"}
                or tool["name"] != "request_user_input"
                or any(not isinstance(tool[key], str) or not tool[key].strip() for key in ("id", "argsJson"))):
            raise RuntimeError("presentation_question_checkpoint_invalid")
        if payload["turnId"] != turn_id or any(
            not isinstance(payload[field], str) or not payload[field].strip()
            for field in QUESTION_FIELDS - {"question", "toolCall"}
        ):
            return None, False
        # The response receipt is authoritative before Core resumes the
        # original Job and consumes its checkpoint. Restore that fact in
        # every tab rather than reviving an already answered question.
        cursor.execute(
            "SELECT payload_json FROM runtime.runtime_events WHERE event_id=%s "
            "AND session_id=%s AND task_id=%s AND event_type='runtime.question.response.v1'",
            ["runtime_question_response:" + payload["continuationId"], run.session_id, turn_id],
        )
        receipt = cursor.fetchone()
        if receipt:
            response = json.loads(receipt[0])
            if (isinstance(response, dict) and response.get("schema") == "runtime.question.response.v1"
                    and all(response.get(field) == payload[field] for field in
                        ("agentRunId", "authorizationDigest", "continuationId", "questionId"))):
                return None, True
        return {key: payload[key] for key in ("questionId", "continuationId", "turnId")} | question, False


def presentation_activity(run, source_high_water, *, question, response_accepted):
    if run is None:
        return None
    if run.status in {"completed", "failed", "cancelled"}:
        return "preserving" if (run.allocation_state != "neverAllocated"
            and run.environment_id == run.session.current_environment_id
            and not AgentRunEnvironmentRelease.objects.filter(agent_run=run).exists()) else None
    if question is not None:
        return "waitingInput"
    if response_accepted:
        return "working"
    if run.status == "queued":
        return "working"
    latest = SessionEvent.objects.filter(
        session_id=run.session_id, agent_run_id=run.id, sequence__lte=source_high_water,
        payload__type__in=ACTIVITY_EVENTS,
    ).order_by("-sequence").values_list("payload", flat=True).first()
    if latest is not None and latest["type"] == "phase_event":
        phase = latest["payload"]
        if phase["stage"] == "model_process_state":
            return {"retrying": "retrying", "thinking": "thinking"}.get(phase["processState"], "working")
    return "thinking" if latest is not None and latest["type"] == "model_request_started" else "working"
