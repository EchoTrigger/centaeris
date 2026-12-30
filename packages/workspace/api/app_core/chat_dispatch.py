"""Bind each Chat Completions request to one Web lease and one durable reservation."""
from dataclasses import dataclass

from .credentials import decrypt_credential_secret
from .model_adapter.common import credential_for_model, resolve_model_route
from .model_quota_dispatch import model_reservation, settle_model_attempt
from .model_usage import ModelAttempt, model_attempt
from .workspace_chat import append_text, begin_chat, finish_chat, record_tool
from .workspace_run_lease import WorkspaceRunLease, guard_workspace_run


@dataclass(frozen=True)
class ChatRoute:
    model_id: str
    model: str
    base_url: str
    context_tokens: int
    max_output_tokens: int
    credential_id: str
    credential_version: int


def _route(run, *, lock=False):
    model = run.modelConfig
    api, base_url = resolve_model_route(model)
    if api != "openai-completions":
        raise ValueError("chat_protocol_unsupported")
    credential = credential_for_model(model, lock=lock)
    return ChatRoute(
        model.pk, model.modelName, base_url, model.contextTokens, model.maxOutputTokens,
        credential.pk, credential.version,
    ), credential


@dataclass
class ChatDispatch:
    lease: WorkspaceRunLease
    route: ChatRoute | None = None
    pending: ModelAttempt | None = None

    def start(self, tools):
        with guard_workspace_run(self.lease) as run:
            self.route, _ = _route(run)
            instructions = run.agent_instructions
        return {
            "op": "run", "model": self.route.model, "baseUrl": self.route.base_url,
            "maxOutputTokens": self.route.max_output_tokens, "tools": tools,
            "instructions": instructions, "messages": begin_chat(self.lease),
        }

    def reserve(self, fingerprint):
        if self.pending or self.route is None:
            raise ValueError("chat_attempt_invalid")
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
                key = decrypt_credential_secret(credential.encryptedSecret)
        self.pending = admitted
        return {"apiKey": key}

    def receive(self, message):
        match message:
            case {"op": "reserve", "fingerprint": fingerprint} if len(message) == 2:
                return self.reserve(fingerprint)
            case {"op": "settle", "status": status, "usage": usage, "error": error} if (
                self.pending and len(message) == 4
            ):
                # The provider's usage belongs to the initiating user even after cancellation.
                settle_model_attempt(self.pending, status=status, usage=usage, error=error)
                self.pending = None
            case {"op": "text", "text": str(text)} if len(message) == 2 and text:
                append_text(self.lease, text)
            case {"op": "tool", "callId": str(call_id), "name": "count_words",
                  "arguments": {"text": str(text)} as args, "result": str(result)} if (
                len(message) == 5 and len(args) == 1 and call_id and result.isdecimal()
            ):
                record_tool(self.lease, call_id, "count_words", args, result)
            case _:
                raise ValueError("chat_worker_message_invalid")
        return {}

    def finish(self, success):
        if self.pending:
            # An interrupted request has unknown usage. Keep the reservation in force.
            settle_model_attempt(self.pending, status="error", error="provider_outcome_unknown")
            self.pending = None
            success = False
        finish_chat(self.lease, success)
