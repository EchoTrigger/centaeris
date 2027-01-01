"""Bind each provider request to one Web lease and one durable reservation."""
from collections import deque
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
import json

from django.db import transaction
from django.db.models import Q

from .chat_children import child_attempts
from .chat_compaction import ChatCompaction, ChatRequest, PendingRequest, RetryGate
from .chat_inputs import accept_supplements, initial_message, input_messages, queued, recheck_inputs
from .chat_materials import ChatMaterials
from .chat_local import add_local_tools, previous_files_message
from .chat_mcp import McpToolError, load_mcp_tools, signed_mcp_packages
from .chat_tools import _key, authorize_local, execute_tool, validate_tool
from .credentials import decrypt_credential_secret
from .material_receipts import CITABLE_TOOLS
from .material_tool_catalog import VALIDATORS
from .model_adapter.common import credential_for_model, provider_client_options, resolve_model_route
from .model_quota_dispatch import attempt_status, model_reservation, model_settlement, settle_model_attempt
from .model_usage import model_attempt
from .models import ModelRunLog
from .shared_source_scope import render_shared_material_message
from .workspace_chat import (
    append_locked, append_text, begin_chat_locked, deliver_attempt, deliver_response, finish_chat, response_text,
)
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
            if ("delivery" in args or not VALIDATORS[name].is_valid(args)
                    or args.get("start_line", 1) > 2**53 - 1):
                raise ValueError("chat_tool_invalid")
            # JSON Schema and the SDK accept 1.0 as an integer. Use the same
            # representation for the host operation and the durable receipt.
            for key in ("start_line", "max_lines", "limit"):
                if key in args:
                    args[key] = int(args[key])
            query = args.get("query")
            if query is not None and (not query.strip() or len(query.encode()) > 2048):
                raise ValueError("chat_tool_invalid")
            if any("\0" in value for value in (*args.values(), *args.get("input_refs", [])) if isinstance(value, str)):
                raise ValueError("chat_tool_invalid")
        else:
            validate_tool(name, args, remote or {})
        calls[call_id] = (name, args)
    return calls


def _context_breakdown(estimate, remote):
    fields = {"messageTokens", "systemPromptTokens", "systemToolTokens"}
    if (not isinstance(estimate, dict) or estimate.keys() != fields | {"workspaceTools"}
            or any(type(estimate[k]) is not int or estimate[k] < 0 for k in fields)
            or not isinstance(estimate["workspaceTools"], list)):
        raise ValueError("chat_worker_message_invalid")
    system = estimate["systemToolTokens"]
    tools = []
    seen = set()
    for tool in estimate["workspaceTools"]:
        if (not isinstance(tool, dict) or tool.keys() != {"name", "tokens"}
                or type(tool["tokens"]) is not int or tool["tokens"] <= 0
                or not isinstance(tool["name"], str) or tool["name"] not in remote or tool["name"] in seen):
            raise ValueError("chat_worker_message_invalid")
        seen.add(tool["name"])
        binding = remote[tool["name"]]
        if binding.get("local"):
            system += tool["tokens"]
        else:
            tools.append({"providerId": binding["plugin"], **tool})
    if seen != remote.keys():
        raise ValueError("chat_worker_message_invalid")
    return {
        "messageTokens": estimate["messageTokens"], "systemPromptTokens": estimate["systemPromptTokens"],
        "systemToolTokens": system, "mcpToolTokens": sum(t["tokens"] for t in tools), "mcpTools": tools,
    }


@dataclass
class ChatDispatch:
    lease: WorkspaceRunLease
    route: ChatRoute | None = None
    pending: PendingRequest | None = None
    calls: dict = field(default_factory=dict)
    completed: set = field(default_factory=set)
    materials: ChatMaterials | None = None
    tools: bool = False
    final_output: str | None = None
    failure: str = "model_request_failed"
    retries: RetryGate = field(default_factory=RetryGate)
    compaction: ChatCompaction | None = None
    remote: dict = field(default_factory=dict)
    replay_inputs: list = field(default_factory=list)
    delivered_inputs: list = field(default_factory=list)
    staged_outputs: dict = field(default_factory=dict)
    local_call: str | None = None
    local_authorized: bool = False
    released: bool = False
    on_discovery: Callable[[], None] | None = None

    def _recover(self, run, route):
        attempts = ModelRunLog.objects.filter(agentRunId=run.pk).exclude(
            pk__in=child_attempts(run),
        ).order_by("admittedAt", "pk")
        # A released summary has no text receipt. Its original purpose and
        # boundary must still match before any retry can obtain a new permit.
        requests = {p["attemptId"]: p for p in run.events.filter(
            payload__type="workspace_compaction_requested",
        ).values_list("payload__payload", flat=True)}
        facts = iter(run.events.filter(
            payload__type__in=("model_response", "workspace_compaction"),
        ).order_by("sequence").values_list("payload", flat=True))
        replay = []
        continuations = {p["attemptId"]: p["supplementIds"] for p in run.events.filter(
            payload__type="workspace_continue",
        ).values_list("payload__payload", flat=True)}
        supplements = {p["supplementId"]: p for p in run.events.filter(
            payload__type="workspace_supplement",
        ).values_list("payload__payload", flat=True)} if continuations else {}
        legacy_limit = False
        for row in attempts.only("status", "requestFingerprint", "receiptDigest", "error", "promptTokens"):
            binding = requests.pop(row.pk, None)
            through = binding["through"] if binding else None
            if binding and binding != self.compaction.binding(row.pk, through):
                raise ValueError("chat_response_conflict")
            request = ChatRequest(row.requestFingerprint, through)
            self.retries.check(request, has_summary=bool(self.compaction.summary))
            status = attempt_status(row)
            # Older releases may have already retried an ambiguous 429. Match
            # that committed attempt, but never issue a fresh permit from it.
            legacy_limit = status == "unmetered_rejection" and row.error == "rate_limited"
            self.retries.settled(request, status, "rate_limited_without_retry_after" if legacy_limit else row.error)
            if status != "success":
                if self.retries.context_retry == "shorten" and self.compaction.rejected_turn is None:
                    # Neither the rejection nor a private summary occupies a replay slot.
                    self.compaction.rejected_turn = len(replay)
                self._failure(row.error)
                continue
            fact = next(facts, None)
            if not fact or fact["payload"]["attemptId"] != row.pk:
                raise ValueError("chat_response_conflict")
            item = fact["payload"]
            if binding:
                if fact["type"] != "workspace_compaction" or item["through"] != through:
                    raise ValueError("chat_response_conflict")
                self.compaction.accept(item)
                continue
            if fact["type"] != "model_response" or item["routeDigest"] != route.digest(self.materials, self.remote):
                raise ValueError("chat_response_conflict")
            self.failure = "model_request_failed"
            self._accept(item["response"])
            self.compaction.replay_input_tokens = row.promptTokens
            replay.append({"response": item["response"]})
            if row.pk in continuations:
                if not self.final_output:
                    raise ValueError("chat_response_conflict")
                items = [supplements[key] for key in continuations[row.pk]]
                self.replay_inputs.append((self.final_output, input_messages(run, items)))
                self.delivered_inputs.extend(items)
                self.final_output = None
        if requests or next(facts, None):
            raise ValueError("chat_response_conflict")
        if self.retries.blocked or legacy_limit:
            raise ValueError("chat_retry_denied")
        return replay

    def _failure(self, error):
        if error == "context_length_exceeded":
            self.failure = error
        elif error == "summary_truncated":
            self.failure = "incomplete_output_token_limit"

    def _accept(self, response):
        calls = _batch(response, self.remote)
        if self.final_output or (calls and not self.tools) or self.calls.keys() & calls.keys():
            raise ValueError("chat_response_conflict")
        self.calls.update(calls)
        self.final_output = None if calls else response_text(response)

    def start(self, tools):
        # A known truncation still holds quota if the provider omitted its
        # total. Neither that failure nor an unknown send may reopen a route.
        incomplete = ModelRunLog.objects.filter(
            Q(status="pending") | Q(status__in=("error", "cancelled"), totalTokens=None)
            | Q(status="error", error="summary_truncated"), agentRunId=self.lease.run_id,
        ).exclude(pk__in=child_attempts(self.lease.run_id)).only("status", "error", "receiptDigest")
        stopped = {(row.status, row.error) for row in incomplete if attempt_status(row) != "unmetered_rejection"}
        if stopped:
            self.failure = ("incomplete_output_token_limit" if stopped == {("error", "summary_truncated")}
                            else "provider_outcome_unknown")
            raise ValueError(self.failure)
        with ExitStack() as guards:
            run = guards.enter_context(guard_workspace_run(self.lease))
            first = None
            if tools:
                first = run.events.filter(payload__type="model_response").order_by("sequence").values_list(
                    "payload__payload", flat=True,
                ).first()
                if first is not None:
                    # An empty directory is part of the original contract too.
                    self.remote = first.get("workspaceTools", {})
                elif signed_mcp_packages(run):
                    # Discovery can block on a remote server. Recheck the lease on return.
                    guards.close()
                    self.remote = load_mcp_tools(self.lease, self.on_discovery)
                    run = guards.enter_context(guard_workspace_run(self.lease))
            route, _ = _route(run)
            self.tools = tools
            self.materials = ChatMaterials.for_run(run)
            # Summary input contains only completed history. Tool contracts
            # and per-request transport headers belong to main replay alone.
            self.compaction = ChatCompaction(replace(route, headers={}).digest(self.materials),
                                             self.materials.history_after)
            # One extra reference detects a file group split at the eight-file boundary.
            discover = tools and first is None
            recent = deque(maxlen=9) if discover and not run.authorization.payload["messageAssetRefs"] else None
            messages = begin_chat_locked(run, history_after=self.materials.history_after,
                                         turn_ends=self.compaction.turn_ends, recent_files=recent)
            if discover:
                add_local_tools(run, self.remote, recent_files=recent)
            self.compaction.load_previous(run)
            replay = self._recover(run, route) if run.startedAt is not None else []
            if tools and self.materials.sources:
                messages.insert(-1, {"role": "user", "content": render_shared_material_message(self.materials.sources)})
        if run.authorization.payload["messageAssetRefs"]:
            messages[-1] = input_messages(run, [initial_message(run)])[0]
        else:
            messages[-1]["content"] += previous_files_message(self.remote)
        self.route = route
        return {
            "op": "run", "model": self.route.model, "baseUrl": self.route.base_url,
            "api": self.route.api, "thinkingMode": self.route.thinking_mode, "headers": self.route.headers,
            "maxOutputTokens": self.route.max_output_tokens, "tools": tools,
            "context": self.compaction.context(self.route.context_tokens, self.retries.context_retry),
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

    def reserve(self, fingerprint, *, summary_through=None):
        if self.pending or self.route is None or self.final_output or self.calls.keys() != self.completed:
            raise ValueError("chat_attempt_invalid")
        request = ChatRequest(fingerprint, summary_through)
        self.retries.check(request, has_summary=bool(self.compaction.summary))
        with guard_workspace_run(self.lease) as run:
            attempt = model_attempt(run)
            binding = self.compaction.binding(attempt.id, summary_through) if summary_through is not None else None

        with model_reservation(
            attempt, request_fingerprint=fingerprint, estimated_tokens=self.route.context_tokens,
        ) as admitted:
            # Check again after waiting for the shared quota. Any failure rolls back the hold.
            with guard_workspace_run(self.lease) as current:
                route, credential = _route(current, lock=True)
                if route != self.route or current.user_id != attempt.user_id:
                    raise ValueError("chat_route_changed")
                self._recheck(current)
                if binding:
                    append_locked(current, ("workspace_compaction_requested", binding))
                key = decrypt_credential_secret(credential.encryptedSecret)
        self.pending = PendingRequest(admitted, request, self.route.api)
        return {"apiKey": key}

    def _settle(self, message):
        attempt, request = self.pending.attempt, self.pending.request
        response = message.get("response")
        status, error, usage = message["status"], message["error"], message["usage"]
        expected = {"op", "status", "usage", "error"}
        breakdown = None
        if status == "success":
            expected.add("response")
            if not request.summary_through and "contextEstimate" in message:
                expected.add("contextEstimate")
                breakdown = _context_breakdown(message["contextEstimate"], self.remote)
        if ((status == "success") != isinstance(response, dict) or message.keys() != expected
                or (error == "summary_truncated" and (status != "error" or not request.summary_through))):
            raise ValueError("chat_worker_message_invalid")
        summary = None
        invalid = None
        if request.summary_through and response is not None:
            try:
                text = response_text(response, summary=True)
                summary = {**self.compaction.binding(attempt.id, request.summary_through), "text": text}
            except ValueError as exc:
                # Keep reported usage even if the worker returned a malformed
                # summary. A tool call or partial message cannot advance history.
                status, error, response = "error", "provider_response_invalid", None
                invalid = exc
        status, error = self.pending.outcome(status, error, usage)
        # If acknowledgement of COMMIT is lost, repeat this same receipt and
        # delivery. Never generate another attempt or recalculate usage.
        lost = False
        for retry in (False, True):
            try:
                with model_settlement(attempt, status=status, usage=usage, error=error, api=self.pending.api):
                    if response is not None:
                        try:
                            with guard_workspace_run(self.lease) as run:
                                if summary:
                                    if ChatMaterials.for_run(run) != self.materials:
                                        raise WorkspaceLeaseLost("chat_route_changed")
                                    deliver_attempt(run, "workspace_compaction", summary)
                                else:
                                    deliver_response(
                                        run, attempt.id, response, self.route.digest(self.materials, self.remote),
                                        history_after=self.materials.history_after, remote=self.remote,
                                        context_tokens=self.route.context_tokens, breakdown=breakdown,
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
        self.retries.settled(request, status, error)
        if summary:
            self.compaction.accept(summary)
        elif response is not None:
            self.failure = "model_request_failed"
            self._accept(response)
        else:
            self._failure(error)
            if (status not in ("not_sent", "unmetered_rejection") and error != "summary_truncated"
                    and (usage or {}).get("total_tokens") is None):
                self.failure = "provider_outcome_unknown"
        if invalid:
            raise invalid

    def _authorize_local(self, call_id):
        name, args = self.calls[call_id]
        try:
            with guard_workspace_run(self.lease) as run:
                self._recheck(run)
                authorize_local(run, self.remote[name], args, _key(self.lease, call_id), self.staged_outputs)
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
            result = execute_tool(self.lease, call_id, name, args, self.remote, self._recheck,
                                  outcome=outcome, staged=self.staged_outputs)
            self.local_call = None
            self.completed.add(call_id)
            return {"result": result}
        match message:
            case {"op": "continue", "finalOutput": str(output)} if len(message) == 2:
                return self._continue(output)
            case {"op": "reserve", "fingerprint": fingerprint} if len(message) == 2:
                return self.reserve(fingerprint)
            case {"op": "reserve", "fingerprint": fingerprint, "summaryThrough": int(through)} if len(message) == 3:
                return self.reserve(fingerprint, summary_through=through)
            case {"op": "contextExceeded"} if len(message) == 1 and not self.pending and not self.final_output:
                if self.failure != "provider_outcome_unknown":
                    self.failure = "context_length_exceeded"
                self.retries.blocked = True
            case {"op": "settle", "status": _, "usage": _, "error": _} if self.pending:
                self._settle(message)
            case {"op": "text", "text": str(text)} if len(message) == 2 and text:
                if not self.pending or self.pending.request.summary_through:
                    with guard_workspace_run(self.lease):
                        raise ValueError("chat_worker_message_invalid")
                append_text(self.lease, text)
                self.pending.sent_text = True
            case {"op": "beginTool", "callId": str(call_id), "name": str(name), "arguments": dict() as args} if (
                len(message) == 4 and self.calls.get(call_id) == (name, args)
            ):
                # Execute the accepted arguments, never a worker-supplied replacement.
                _, accepted = self.calls[call_id]
                try:
                    if name in CITABLE_TOOLS:
                        result = self.materials.execute(self.lease, call_id, name, accepted)
                    else:
                        result = execute_tool(self.lease, call_id, name, accepted, self.remote, self._recheck,
                                              staged=self.staged_outputs)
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
            settle_model_attempt(self.pending.attempt, status="error", error=self.failure)
            self.pending = None
            success = False
        finish_chat(self.lease, success and self.final_output is not None and self.calls.keys() == self.completed, self.failure)
