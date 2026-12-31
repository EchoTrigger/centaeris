"""Bind each provider request to one Web lease and one durable reservation."""
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from hashlib import sha256
import json

from django.db import transaction

from .chat_children import child_attempts
from .chat_inputs import accept_supplements, initial_message, input_messages, queued, recheck_inputs
from .chat_materials import ChatMaterials
from .chat_local import add_local_tools, local_actions
from .chat_mcp import McpToolError, load_mcp_tools
from .chat_tools import _key, execute_tool, validate_tool
from .credentials import decrypt_credential_secret
from .material_receipts import CITABLE_TOOLS
from .material_tool_catalog import VALIDATORS
from .model_adapter.common import credential_for_model, provider_client_options, resolve_model_route
from .model_quota_dispatch import model_reservation, model_settlement, settle_model_attempt
from .model_usage import ModelAttempt, model_attempt
from .models import ModelRunLog
from .shared_source_scope import render_shared_material_message
from .workspace_chat import append_text, begin_chat_locked, deliver_response, finish_chat, response_text
from .workspace_run_lease import WorkspaceLeaseLost, WorkspaceRunLease, guard_workspace_run


@dataclass(frozen=True)
class ChatRoute:
    model_id: str
    model: str
    base_url: str
    context_tokens: int
    max_output_tokens: int
    credential_id: str
    credential_version: int
    api: str
    thinking_mode: str
    headers: dict

    def digest(self, materials, remote=None):
        # An accepted query can contain text derived from the previous context.
        # A takeover may not resume that query after access has changed.
        binding = asdict(self)
        if remote:
            binding["tools"] = remote
        if materials.sources or materials.history_after:
            binding["materials"] = asdict(materials)
        return sha256(json.dumps(binding, sort_keys=True).encode()).hexdigest()


def _route(run, *, lock=False):
    model = run.modelConfig
    api, base_url = resolve_model_route(model)
    if api not in ("openai-completions", "openai-responses", "anthropic-messages"):
        raise ValueError("chat_protocol_unsupported")
    credential = credential_for_model(model, lock=lock)
    options = provider_client_options(model, {"agentRunId": run.pk})
    return ChatRoute(
        model.pk, model.modelName, base_url, model.contextTokens, model.maxOutputTokens,
        credential.pk, credential.version, api, run.thinkingMode or "", options.get("default_headers", {}),
    ), credential


def _batch(response, remote=None):
    calls = {}
    if not isinstance(response, dict) or not isinstance(response.get("output"), list) or not response["output"]:
        raise ValueError("chat_response_invalid")
    for item in response["output"]:
        if item["type"] != "function_call":
            continue
        call_id = item["callId"]
        args = json.loads(item["arguments"])
        name = item["name"]
        if (not isinstance(call_id, str) or not call_id.strip() or not call_id.isprintable()
                or len(call_id.encode()) > 192 or call_id in calls or not isinstance(args, dict)):
            raise ValueError("chat_tool_invalid")
        if name in CITABLE_TOOLS:
            if "delivery" in args or not VALIDATORS[name].is_valid(args):
                raise ValueError("chat_tool_invalid")
        else:
            validate_tool(name, args, remote or {})
        calls[call_id] = (name, args)
    return calls


@dataclass
class ChatDispatch:
    lease: WorkspaceRunLease
    route: ChatRoute | None = None
    pending: ModelAttempt | None = None
    calls: dict = field(default_factory=dict)
    completed: set = field(default_factory=set)
    materials: ChatMaterials | None = None
    tools: bool = False
    final_output: str | None = None
    failure: str = "model_request_failed"
    retry_fingerprint: str = ""
    retry_used: bool = False
    remote: dict = field(default_factory=dict)
    replay_inputs: list = field(default_factory=list)
    delivered_inputs: list = field(default_factory=list)
    local_call: str | None = None
    local_authorized: bool = False
    released: bool = False
    on_discovery: Callable[[], None] | None = None

    def _recover(self, run, route):
        # The reservation itself is the dispatch permission. Only a confirmed
        # pre-send failure can authorize another attempt across a handover.
        attempts = ModelRunLog.objects.filter(agentRunId=run.pk).exclude(
            pk__in=child_attempts(run),
        ).order_by("admittedAt", "pk")
        delivered = []
        retry = None
        for row in attempts.only("status", "requestFingerprint", "estimatedTokens", "totalTokens"):
            if row.status == "success":
                delivered.append(row.pk)
                retry = None
            elif row.estimatedTokens and row.totalTokens is None:
                self.failure = "provider_outcome_unknown"
                raise ValueError(self.failure)
            elif retry or row.estimatedTokens != 0:
                raise ValueError("chat_retry_denied")
            else:
                retry = row
        if retry:
            if retry.status != "not_sent":
                raise ValueError("chat_retry_denied")
            self.retry_fingerprint = retry.requestFingerprint
        replay = []
        continuations = {p["attemptId"]: p["supplementIds"] for p in run.events.filter(
            payload__type="workspace_continue",
        ).values_list("payload__payload", flat=True)}
        supplements = {p["supplementId"]: p for p in run.events.filter(
            payload__type="workspace_supplement",
        ).values_list("payload__payload", flat=True)} if continuations else {}
        facts = run.events.filter(payload__type="model_response").order_by("sequence")
        for attempt_id, item in zip(delivered, facts.values_list("payload__payload", flat=True), strict=True):
            if item["attemptId"] != attempt_id or item["routeDigest"] != route.digest(self.materials, self.remote):
                raise ValueError("chat_response_conflict")
            self._accept(item["response"])
            replay.append({"response": item["response"]})
            if attempt_id in continuations:
                if not self.final_output:
                    raise ValueError("chat_response_conflict")
                items = [supplements[key] for key in continuations[attempt_id]]
                self.replay_inputs.append((self.final_output, input_messages(run, items)))
                self.delivered_inputs.extend(items)
                self.final_output = None
        return replay

    def _accept(self, response):
        calls = _batch(response, self.remote)
        if self.final_output or (calls and not self.tools) or self.calls.keys() & calls.keys():
            raise ValueError("chat_response_conflict")
        self.calls.update(calls)
        self.final_output = None if calls else response_text(response)

    def start(self, tools):
        # A predecessor released the send permission without a receipt. Only
        # its usage can still arrive. Do not reopen a route, decrypt a secret
        # or read images to fail this Run. finish_chat fences the terminal.
        if ModelRunLog.objects.filter(agentRunId=self.lease.run_id, status="pending").exclude(
            pk__in=child_attempts(self.lease.run_id),
        ).exists():
            self.failure = "provider_outcome_unknown"
            raise ValueError(self.failure)
        if tools:
            # Replay the original tool contracts. A live directory change must neither
            # redirect an old call nor invalidate unrelated steps in this turn.
            with guard_workspace_run(self.lease) as run:
                first = run.events.filter(payload__type="model_response").order_by("sequence").values_list(
                    "payload__payload", flat=True,
                ).first()
            self.remote = first.get("workspaceTools", {}) if first else load_mcp_tools(self.lease, self.on_discovery)
        with guard_workspace_run(self.lease) as run:
            route, _ = _route(run)
            self.tools = tools
            if tools and not first:
                add_local_tools(run, self.remote)
            self.materials = ChatMaterials.for_run(run)
            replay = self._recover(run, route) if run.startedAt is not None else []
            messages = begin_chat_locked(run, history_after=self.materials.history_after)
            if tools and self.materials.sources:
                messages.insert(-1, {"role": "user", "content": render_shared_material_message(self.materials.sources)})
        if run.authorization.payload["messageAssetRefs"]:
            messages[-1] = input_messages(run, [initial_message(run)])[0]
        self.route = route
        return {
            "op": "run", "model": self.route.model, "baseUrl": self.route.base_url,
            "api": self.route.api, "thinkingMode": self.route.thinking_mode, "headers": self.route.headers,
            "maxOutputTokens": self.route.max_output_tokens, "tools": tools,
            "instructions": run.agent_instructions, "messages": messages, "replay": replay,
            "workspaceTools": [
                {field: tool[field] for field in ("name", "description", "inputSchema")}
                for tool in self.remote.values()
            ],
        }

    def _recheck(self, run):
        self.materials.recheck(run)
        recheck_inputs(run, self.delivered_inputs)

    @transaction.atomic
    def _continue(self, final_output):
        if self.pending:
            raise ValueError("chat_attempt_invalid")
        if self.replay_inputs:
            expected, messages = self.replay_inputs[0]
            if final_output != expected:
                raise ValueError("chat_response_conflict")
            self.replay_inputs.pop(0)
            return {"messages": messages}
        if final_output != self.final_output or self.calls.keys() != self.completed:
            raise ValueError("chat_response_conflict")
        with guard_workspace_run(self.lease) as run:
            self._recheck(run)
            items = queued(run)
            if items:
                messages = input_messages(run, items)
                accept_supplements(run, items)
                self.delivered_inputs.extend(items)
                self.final_output = None
                return {"messages": messages}
        # Seal under the same Session lock as the queue read. No late input can
        # get an acceptance receipt between an empty read and completion.
        self.finish(True)
        self.released = True
        return {}

    def reserve(self, fingerprint):
        if self.pending or self.route is None or self.final_output or self.calls.keys() != self.completed:
            raise ValueError("chat_attempt_invalid")
        if self.retry_fingerprint and (self.retry_used or self.retry_fingerprint != fingerprint):
            raise ValueError("chat_retry_denied")
        with guard_workspace_run(self.lease) as run:
            attempt = model_attempt(run)

        with model_reservation(
            attempt, request_fingerprint=fingerprint, estimated_tokens=self.route.context_tokens,
        ) as admitted:
            # Check again after waiting for the shared quota. Any failure rolls back the hold.
            with guard_workspace_run(self.lease) as current:
                route, credential = _route(current, lock=True)
                if route != self.route or current.user_id != attempt.user_id:
                    raise ValueError("chat_route_changed")
                self._recheck(current)
                key = decrypt_credential_secret(credential.encryptedSecret)
        self.retry_used = bool(self.retry_fingerprint)
        self.retry_fingerprint = fingerprint
        self.pending = admitted
        return {"apiKey": key}

    def _settle(self, message):
        response = message.get("response")
        status = message["status"]
        if ((status == "success") != isinstance(response, dict)
                or set(message) != ({"op", "status", "usage", "error", "response"} if status == "success"
                                    else {"op", "status", "usage", "error"})):
            raise ValueError("chat_worker_message_invalid")
        # If acknowledgement of COMMIT is lost, repeat this same receipt and
        # delivery. Never generate another attempt or recalculate usage.
        lost = False
        for retry in (False, True):
            try:
                with model_settlement(
                    self.pending, status=status, usage=message["usage"], error=message["error"],
                ):
                    if response is not None:
                        try:
                            with guard_workspace_run(self.lease) as run:
                                deliver_response(
                                    run, self.pending.id, response, self.route.digest(self.materials, self.remote),
                                    history_after=self.materials.history_after, remote=self.remote,
                                )
                        except WorkspaceLeaseLost:
                            # Cancellation revokes publication, not the original charge.
                            lost = True
                break
            except ValueError as exc:
                if retry or str(exc) != "model_quota_unavailable":
                    raise
        self.pending = None
        if lost:
            raise WorkspaceLeaseLost()
        if response is not None:
            self._accept(response)
            self.retry_fingerprint = ""
        elif status not in ("not_sent", "unmetered_rejection"):
            self.retry_used = True
            if (message["usage"] or {}).get("total_tokens") is None:
                self.failure = "provider_outcome_unknown"

    def _authorize_local(self, call_id):
        name, args = self.calls[call_id]
        try:
            with guard_workspace_run(self.lease) as run:
                self._recheck(run)
                local_actions(run, self.remote[name], args, _key(self.lease, call_id))
        except McpToolError:
            return False
        return True

    def receive(self, message):
        if self.released:
            raise WorkspaceLeaseLost()
        if self.local_call is not None:
            call_id = self.local_call
            if message == {"op": "authorizeLocal", "callId": call_id}:
                self.local_authorized = self._authorize_local(call_id)
                return {"authorized": self.local_authorized}
            outcome = message.get("outcome")
            if (set(message) != {"op", "callId", "outcome"} or message["op"] != "finishLocal"
                    or message["callId"] != call_id or not isinstance(outcome, dict)
                    or (not self.local_authorized and outcome.get("status") == "success")):
                raise ValueError("chat_worker_message_invalid")
            name, args = self.calls[call_id]
            result = execute_tool(self.lease, call_id, name, args, self.remote, self._recheck, outcome=outcome)
            self.local_call = None
            self.completed.add(call_id)
            return {"result": result}
        match message:
            case {"op": "continue", "finalOutput": str(output)} if len(message) == 2:
                return self._continue(output)
            case {"op": "reserve", "fingerprint": fingerprint} if len(message) == 2:
                return self.reserve(fingerprint)
            case {"op": "settle", "status": _, "usage": _, "error": _} if self.pending:
                self._settle(message)
            case {"op": "text", "text": str(text)} if len(message) == 2 and text:
                append_text(self.lease, text)
            case {"op": "beginTool", "callId": str(call_id), "name": str(name), "arguments": dict() as args} if (
                len(message) == 4 and self.calls.get(call_id) == (name, args)
            ):
                # Execute the accepted arguments, never a worker-supplied replacement.
                _, accepted = self.calls[call_id]
                try:
                    if name in CITABLE_TOOLS:
                        result = self.materials.execute(self.lease, call_id, name, accepted)
                    else:
                        result = execute_tool(self.lease, call_id, name, accepted, self.remote, self._recheck)
                        if isinstance(result, dict):
                            self.local_call = call_id
                            self.local_authorized = False
                            return result
                        if result is None:
                            self.released = True
                            return {"waiting": True}
                except ValueError as exc:
                    if str(exc) == "chat_tool_outcome_unknown":
                        self.failure = str(exc)
                    raise
                self.completed.add(call_id)
                return {"result": result}
            case _:
                raise ValueError("chat_worker_message_invalid")
        return {}

    def finish(self, success):
        if self.released:
            return
        if self.pending:
            # An interrupted request has unknown usage. Keep the reservation in force.
            self.failure = "provider_outcome_unknown"
            settle_model_attempt(self.pending, status="error", error=self.failure)
            self.pending = None
            success = False
        finish_chat(self.lease, success and self.final_output is not None and self.calls.keys() == self.completed, self.failure)
