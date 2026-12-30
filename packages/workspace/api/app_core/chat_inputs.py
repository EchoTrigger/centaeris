"""Recover Web questions and queued user messages from the existing Session log."""
import base64
from hashlib import sha256
from time import sleep

from django.db import transaction

from .chat_children import children_ready_to_park
from .deferred_input import input_storage_batch
from .model_adapter.common import release_model_connection
from .model_adapter.images import validate_image_bytes
from .models import AgentRun
from .supplement_inputs import verified_copy
from .workspace_chat import append_locked, partial_answer
from .workspace_run_lease import guard_workspace_run, lock_active_input, park_workspace_run


def pending_question(run):
    last = run.events.filter(payload__type__in=("workspace_question", "workspace_answer")).order_by(
        "-sequence",
    ).values_list("payload", flat=True).first()
    if not last or last["type"] == "workspace_answer":
        return None, bool(last)
    return last["payload"]["question"], False


def ask(lease, key, question):
    while (result := _try_ask(lease, key, question)) is False:
        # Dispatched children need the current parent lease to settle.
        release_model_connection()
        sleep(0.1)
    return result


@transaction.atomic
def _try_ask(lease, key, question):
    with guard_workspace_run(lease) as run:
        existing = run.events.filter(payload__type="workspace_answer", payload__payload__key=key).first()
        if existing:
            return existing.payload["payload"]["answer"]
        if pending_question(run)[0]:
            raise ValueError("question_already_pending")
        if not children_ready_to_park(run):
            return False
        identity = sha256(key.encode()).hexdigest()
        append_locked(run, ("workspace_question", {
            "key": key, "question": {
                **question,
                "turnId": run.turn_id, "questionId": "question-" + identity,
                "continuationId": "continuation-" + identity,
            },
        }))
    park_workspace_run(lease)
    return None


@transaction.atomic
def respond(run, *, continuation_id, question_id, action, answer, operation_id):
    run = lock_active_input(run.pk)
    question, _ = pending_question(run)
    if (not question or question["continuationId"] != continuation_id
            or question["questionId"] != question_id or run.lease_token is not None):
        raise ValueError("question_not_pending")
    request = run.events.filter(payload__type="workspace_question").latest("sequence").payload["payload"]
    value = answer if action == "answer" else "User skipped this question."
    append_locked(run, ("workspace_answer", {
        "key": request["key"], "answer": value, "operationId": operation_id,
    }))
    AgentRun.objects.filter(pk=run.pk).update(status="queued", transitionReason="workspace_answer_received")


def queued(run):
    after = run.events.filter(payload__type="workspace_continue").order_by("-sequence").values_list(
        "sequence", flat=True,
    ).first() or 0
    return [item["payload"] for item in run.events.filter(
        payload__type="workspace_supplement", sequence__gt=after,
    ).order_by("sequence").values_list("payload", flat=True)]


@transaction.atomic
def supplement(run, supplement_id, message, attachments):
    run = lock_active_input(run.pk)
    data = {"supplementId": supplement_id, "message": message, "attachments": attachments}
    prior = run.events.filter(payload__type="workspace_supplement", payload__payload__supplementId=supplement_id).first()
    queue = queued(run)
    if prior:
        if prior.payload["payload"] != data:
            raise ValueError("turn_supplement_id_conflict")
        return {"disposition": "duplicate", "queuedCount": len(queue)}
    if len(queue) >= 8 or run.events.filter(payload__type="model_response").count() >= 8:
        raise ValueError("turn_supplement_queue_full")
    append_locked(run, ("workspace_supplement", data))
    return {"disposition": "accepted", "queuedCount": len(queue) + 1}


def supplement_messages(run, items, *, check_only=False):
    messages = []
    resolve = input_storage_batch(run, run.authorization.digest, authority_only=check_only)
    for item in items:
        message = {"role": "user", "content": item["message"]}
        for attachment in item["attachments"]:
            ref = attachment["inputRef"]
            mime = attachment["contentType"]
            _, source = resolve(ref)
            if check_only:
                continue
            if mime.startswith("image/"):
                with verified_copy(source, attachment["sizeBytes"], attachment["inputIdentity"]["sha256"]) as verified:
                    data = verified.read()
                validate_image_bytes(data, mime)
                message.setdefault("images", []).append(f"data:{mime};base64," + base64.b64encode(data).decode("ascii"))
            else:
                message["content"] += f"\nAttached document: {attachment['displayName']} (input_ref: {ref})"
        messages.append(message)
    return messages


def recheck_inputs(run):
    after = run.events.filter(payload__type="workspace_continue").order_by("-sequence").values_list(
        "sequence", flat=True,
    ).first()
    if after:
        items = run.events.filter(payload__type="workspace_supplement", sequence__lt=after).values_list(
            "payload__payload", flat=True,
        )
        supplement_messages(run, items, check_only=True)


def accept_supplements(run, items):
    # Bind the continuation to the completed request before releasing its next turn.
    response = run.events.filter(payload__type="model_response").latest("sequence")
    identity = response.payload["payload"]["attemptId"]
    text = partial_answer(run.events)
    if not text.strip():
        raise ValueError("chat_answer_missing")
    ids = [item["supplementId"] for item in items]
    append_locked(run, ("assistant_message", {
        "messageId": f"message:{identity}:assistant", "modelMarkdown": text, "artifactRefs": [], "status": "done",
    }), ("workspace_continue", {"attemptId": identity, "supplementIds": ids}), *(("user_message", {
        "messageId": f"message:{identity}:user:{index}", "text": item["message"],
        "attachments": [asset["inputRef"] for asset in item["attachments"]],
    }) for index, item in enumerate(items)))
