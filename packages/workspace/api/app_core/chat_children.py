"""Lease-fenced, single-response tasks on the shared Workspace worker."""
import asyncio
from dataclasses import dataclass, field
import json
import re
from secrets import token_hex
from time import monotonic, sleep
from uuid import UUID, uuid4

from django.db import connection, transaction
from django.db.models import Exists, OuterRef, Q
from django.db.models.functions import Now

from .chat_compaction import ChatRequest, PendingRequest, RetryGate
from .chat_materials import ChatMaterials
from .credentials import decrypt_credential_secret
from .model_quota_dispatch import attempt_status, model_reservation, model_settlement, settle_model_attempt
from .model_usage import model_attempt
from .models import ChatChild, ModelRunLog
from .workspace_chat import response_text
from .workspace_run_lease import WorkspaceLeaseLost, WorkspaceRunLease, _LEASE_DURATION, guard_workspace_run


_ARGS = {
    "spawn_agent": {"prompt", "description"},
    "followup_task": {"agent_id", "prompt", "description"},
    "list_agents": set(),
    "interrupt_agent": {"task_id"},
    "wait_agent": {"task_id"},
}
CHILD_TOOLS = frozenset(_ARGS)
_ACTIVE = ("queued", "running")
_SUMMARY_CHARS = 16_000


def validate_child(name, args):
    if (name not in CHILD_TOOLS or not isinstance(args, dict) or args.keys() != _ARGS[name]
            or any(not isinstance(v, str) or not v.strip() or "\0" in v for v in args.values())
            or "task_id" in args and not re.fullmatch(r"subagent\.run:[0-9a-f]{16}", args["task_id"])
            or "agent_id" in args and not re.fullmatch(r"agent-[0-9a-f]{16}", args["agent_id"])):
        raise ValueError("chat_tool_invalid")


def child_attempts(run):
    children = ChatChild.objects.filter(parent=run)
    return children.filter(attempt_id__isnull=False).values_list("attempt_id", flat=True).union(
        children.filter(rejected_attempt_id__isnull=False).values_list("rejected_attempt_id", flat=True), all=True,
    )


def _close(tasks, status, result=""):
    return tasks.update(status=status, result=result, lease_token=None, lease_expires_at=None, updated_at=Now())


def cancel_children_locked(run):
    _close(ChatChild.objects.filter(parent=run, status__in=_ACTIVE), "cancelled")


def children_ready_to_park(run):
    # The caller holds the parent lock, also required for quota admission.
    # Drain dispatched calls before releasing that lock and the parent lease.
    running = ChatChild.objects.filter(parent=run, status="running")
    if running.filter(attempt_id__isnull=False, lease_expires_at__gt=Now()).exists():
        return False
    _close(running.filter(attempt_id__isnull=False), "failed")
    _close(running.filter(attempt_id__isnull=True), "queued")
    return True


def _summary(task):
    return {"taskId": task.pk, "agentId": task.agent_id, "childSessionId": task.agent_id,
            "description": task.description, "status": task.status}


def _route_for_child(run, *, lock=False):
    from .chat_dispatch import _route
    from .chat_inputs import recheck_inputs

    # The child prompt may quote earlier inputs even when it contains no attachments.
    recheck_inputs(run)
    materials = ChatMaterials.for_run(run)
    materials.recheck(run)
    route, credential = _route(run, lock=lock)
    return route, credential, route.digest(materials)


def child_tool(lease, call_id, name, args):
    validate_child(name, args)
    # Return a running status for longer tasks. No lock spans a wait.
    deadline = monotonic() + 2
    while True:
        with guard_workspace_run(lease) as run:
            tasks = ChatChild.objects.filter(parent=run).order_by("created_at", "pk")
            if name == "list_agents":
                return json.dumps({"tasks": [_summary(item) for item in tasks]})
            if name in ("spawn_agent", "followup_task"):
                agent = args.get("agent_id")
                if agent and not tasks.filter(agent_id=agent).exists():
                    raise ValueError("chat_agent_missing")
                _, _, digest = _route_for_child(run)
                task, _ = ChatChild.objects.get_or_create(parent=run, call_id=call_id, defaults={
                    "id": "subagent.run:" + token_hex(8), "agent_id": agent or "agent-" + token_hex(8),
                    "prompt": args["prompt"], "description": args["description"], "route_digest": digest,
                })
                if (task.prompt != args["prompt"] or task.description != args["description"]
                        or agent and task.agent_id != agent or task.route_digest != digest):
                    raise ValueError("chat_child_conflict")
                return json.dumps(_summary(task))
            target = tasks.filter(pk=args["task_id"])
            if name == "interrupt_agent":
                _close(target.filter(status__in=_ACTIVE), "cancelled")
            task = target.first()
            if task is None:
                raise ValueError("chat_task_missing")
            if name == "interrupt_agent" or task.status not in _ACTIVE or monotonic() >= deadline:
                if task.result and _route_for_child(run)[2] != task.route_digest:
                    raise ValueError("chat_route_changed")
                return json.dumps(_summary(task) | {
                    "result": task.result[:_SUMMARY_CHARS],
                    "truncated": len(task.result) > _SUMMARY_CHARS,
                }, ensure_ascii=False)
        if connection.settings_dict["OPTIONS"].get("pool"):
            connection.close()
        sleep(0.1)


@transaction.atomic
def _claim():
    # Order follow-ups per agent without serializing independent agents.
    earlier = ChatChild.objects.filter(
        parent_id=OuterRef("parent_id"), agent_id=OuterRef("agent_id"), status__in=_ACTIVE,
    ).filter(Q(created_at__lt=OuterRef("created_at")) | Q(created_at=OuterRef("created_at"), pk__lt=OuterRef("pk")))
    task = ChatChild.objects.select_for_update(of=("parent", "self"), skip_locked=True).select_related("parent").filter(
        Q(status="queued") | Q(status="running", lease_expires_at__lte=Now()), ~Exists(earlier),
        parent__status="running", parent__lease_expires_at__gt=Now(),
    ).order_by("created_at", "pk").first()
    if task is None:
        return None
    row = ChatChild.objects.filter(pk=task.pk)
    if task.attempt_id:
        # An admitted request can already have reached the provider. Never send it again.
        _close(row, "failed")
        return None
    retries = RetryGate()
    if task.rejected_attempt_id:
        previous = ModelRunLog.objects.filter(pk=task.rejected_attempt_id, agentRunId=task.parent_id).first()
        if previous and previous.requestFingerprint:
            retries.settled(ChatRequest(previous.requestFingerprint), attempt_status(previous), previous.error)
        if retries.blocked or not retries.repeat:
            _close(row, "failed")
            return None
    token = uuid4()
    row.update(status="running", lease_token=token, lease_expires_at=Now() + _LEASE_DURATION, updated_at=Now())
    run = task.parent
    return ChildDispatch(WorkspaceRunLease(run.pk, run.lease_token, run.lease_expires_at), task, token, retries)


@dataclass
class ChildDispatch:
    parent: WorkspaceRunLease
    task: ChatChild
    token: UUID
    retries: RetryGate = field(default_factory=RetryGate)
    pending: PendingRequest | None = None

    def _owned(self):
        return ChatChild.objects.filter(pk=self.task.pk, status="running", lease_token=self.token,
                                        lease_expires_at__gt=Now())

    def renew(self, lease):
        with guard_workspace_run(self.parent):
            if not self._owned().update(lease_expires_at=Now() + _LEASE_DURATION):
                raise WorkspaceLeaseLost()

    def start(self, tools):
        with guard_workspace_run(self.parent) as run:
            route, _, digest = _route_for_child(run)
            if digest != self.task.route_digest or not self._owned().exists():
                raise WorkspaceLeaseLost()
            prior = ChatChild.objects.filter(parent=run, agent_id=self.task.agent_id, status="succeeded")
            messages = []
            for item in prior.order_by("created_at", "pk"):
                if item.route_digest != digest:
                    raise ValueError("chat_route_changed")
                messages.extend([{"role": "user", "content": item.prompt},
                                 {"role": "assistant", "content": item.result}])
            messages.append({"role": "user", "content": self.task.prompt})
            return {
                "op": "run", "model": route.model, "baseUrl": route.base_url,
                "api": route.api, "thinkingMode": route.thinking_mode, "headers": route.headers,
                "maxOutputTokens": route.max_output_tokens, "tools": False,
                "instructions": run.agent_instructions, "messages": messages, "replay": [],
            }

    def _reserve(self, fingerprint):
        request = ChatRequest(fingerprint)
        self.retries.check(request, has_summary=False)
        with guard_workspace_run(self.parent) as run:
            attempt = model_attempt(run)
            context = run.modelConfig.contextTokens
        with model_reservation(attempt, request_fingerprint=fingerprint, estimated_tokens=context) as admitted:
            with guard_workspace_run(self.parent) as run:
                route, credential, digest = _route_for_child(run, lock=True)
                if (digest != self.task.route_digest or route.context_tokens != context
                        or not self._owned().filter(attempt_id=None).update(attempt_id=attempt.id)):
                    raise WorkspaceLeaseLost()
                key = decrypt_credential_secret(credential.encryptedSecret)
        self.pending = PendingRequest(admitted, request, route.api)
        return {"apiKey": key}

    def receive(self, message):
        match message:
            case {"op": "reserve", "fingerprint": fingerprint} if not self.pending and len(message) == 2:
                return self._reserve(fingerprint)
            case {"op": "text", "text": str(text)} if self.pending and text and len(message) == 2:
                # Even a private draft proves that the provider received this request.
                self.pending.sent_text = True
                return {}
            case {"op": "settle", "status": status, "usage": usage, "error": error} if self.pending:
                expected = {"op", "status", "usage", "error"}
                if status == "success":
                    expected.add("response")
                if message.keys() != expected:
                    raise ValueError("chat_worker_message_invalid")
                result = response_text(message["response"]) if status == "success" else ""
                status, error = self.pending.outcome(status, error, usage)
                attempt = self.pending.attempt
                self.retries.settled(self.pending.request, status, error)
                with model_settlement(attempt, status=status, usage=usage, error=error, api=self.pending.api):
                    try:
                        with guard_workspace_run(self.parent):
                            owned = self._owned().filter(attempt_id=attempt.id)
                            if self.retries.repeat and not self.retries.blocked:
                                # Keep the release and permission for one fresh admission atomic.
                                owned.filter(rejected_attempt_id=None).update(
                                    rejected_attempt_id=attempt.id, attempt_id=None, updated_at=Now(),
                                )
                            else:
                                _close(owned, "succeeded" if result else "failed", result)
                    except WorkspaceLeaseLost:
                        # A revoked worker may settle usage but may not publish the answer.
                        pass
                self.pending = None
                return {}
        raise ValueError("chat_worker_message_invalid")

    def finish(self, success):
        if self.pending:
            settle_model_attempt(self.pending.attempt, status="error", error="provider_outcome_unknown")
        with guard_workspace_run(self.parent):
            _close(self._owned(), "failed")


async def serve_children(supervisor):
    from .management.commands.run_chat_worker import database
    async with asyncio.TaskGroup() as tasks:
        while True:
            child = await database(_claim)
            if child is None:
                await asyncio.sleep(0.1)
                continue
            inbox = asyncio.Queue(maxsize=2)
            supervisor.inboxes[str(child.token)] = inbox
            started = asyncio.Event()
            tasks.create_task(supervisor.execute(child, inbox, started, dispatch=child))
            await started.wait()
