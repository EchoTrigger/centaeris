"""Validate the Runtime's presentation receipts without interpreting Agent state."""
import json
import urllib.error
from typing import Literal

from django.conf import settings
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .runtime_http import request_json


class _Receipt(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)


class _Agent(_Receipt):
    runtimeJobId: str
    callId: str
    childSessionId: str
    parentAgentRunId: str
    parentTurnId: str
    description: str
    prompt: str
    status: Literal[
        "queued", "leased", "running", "succeeded", "failed", "dead_lettered", "cancelled"
    ]
    createdAtMs: int
    updatedAtMs: int


class _ToolCall(_Receipt):
    id: str
    name: str
    argsJson: str


class _Message(_Receipt):
    messageId: str
    role: Literal["system", "user", "assistant", "tool"]
    content: str
    createdAtMs: int
    reasoningContent: str | None
    toolCalls: list[_ToolCall]
    toolCallId: str | None
    toolName: str | None
    resultState: str | None


class _Subagents(_Receipt):
    schema_version: Literal["workspace.session.subagents.v1"] = Field(alias="schema")
    sessionId: str
    agents: list[_Agent]


class _Subagent(_Receipt):
    schema_version: Literal["workspace.session.subagent.v1"] = Field(alias="schema")
    sessionId: str
    agent: _Agent
    messages: list[_Message]


def _worker_children(session, job_id):
    from .models import ChatChild
    from .retired_sessions import historical_children

    rows = ChatChild.objects.select_related("parent").filter(
        parent__session=session, parent__workspace_id=session.workspace_id, parent__user_id=session.owner_id,
    ).order_by("created_at", "pk")

    def agent(item):
        return {
            "runtimeJobId": item.pk, "callId": item.call_id, "childSessionId": item.agent_id,
            "parentAgentRunId": item.parent_id, "parentTurnId": item.parent.turn_id,
            "description": item.description, "prompt": item.prompt, "status": item.status,
            "createdAtMs": int(item.created_at.timestamp() * 1000),
            "updatedAtMs": int(item.updated_at.timestamp() * 1000),
        }

    if job_id is None:
        agents = [*historical_children(session, None), *(agent(item) for item in rows)]
        return {"schema": "workspace.session.subagents.v1", "sessionId": session.pk,
                "agents": sorted(agents, key=lambda item: (item["createdAtMs"], item["runtimeJobId"]))}
    task = rows.filter(pk=job_id).first()
    if task is None:
        previous = historical_children(session, job_id)
        if previous:
            return previous
        raise LookupError("session_subagent_not_found")
    messages = []
    for role, content, at in (("user", task.prompt, task.created_at), ("assistant", task.result, task.updated_at)):
        if content:
            messages.append({"messageId": f"{task.pk}:{role}", "role": role, "content": content,
                             "createdAtMs": int(at.timestamp() * 1000), "reasoningContent": None,
                             "toolCalls": [], "toolCallId": None, "toolName": None, "resultState": None})
    return {"schema": "workspace.session.subagent.v1", "sessionId": session.pk,
            "agent": agent(task), "messages": messages}


def read_session_subagents(session, runtime_job_id: str | None = None) -> dict:
    if settings.WORKSPACE_EXECUTOR == "worker":
        result = _worker_children(session, runtime_job_id)
        try:
            (_Subagent if runtime_job_id is not None else _Subagents).model_validate(result)
        except ValidationError as error:
            raise RuntimeError("session_subagent_response_invalid") from error
        return result
    detail = runtime_job_id is not None
    body = {
        "schema": "runtime.session.subagent.read.v1" if detail else "runtime.session.subagents.read.v1",
        "sessionId": session.id,
        "workspaceId": session.workspace_id,
        "ownerId": session.owner_id,
    }
    if detail:
        body["runtimeJobId"] = runtime_job_id
    try:
        result = request_json(
            "/internal/sessions/subagent" if detail else "/internal/sessions/subagents",
            body,
            timeout=settings.RUNTIME_CONTROL_TIMEOUT_SECONDS,
        )
    except urllib.error.HTTPError as error:
        code = error.code
        error.close()
        if code == 404:
            raise LookupError("session_subagent_not_found") from error
        raise RuntimeError("session_subagent_unavailable") from error
    except (OSError, json.JSONDecodeError) as error:
        raise RuntimeError("session_subagent_unavailable") from error
    try:
        receipt = (_Subagent if detail else _Subagents).model_validate(result)
    except ValidationError as error:
        raise RuntimeError("session_subagent_response_invalid") from error
    if receipt.sessionId != session.id or (detail and receipt.agent.runtimeJobId != runtime_job_id):
        raise RuntimeError("session_subagent_response_scope_invalid")
    return result
