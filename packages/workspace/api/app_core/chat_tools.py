"""Authorize the accepted model call before crossing a tool boundary."""
from hashlib import sha256

from .chat_children import CHILD_TOOLS, child_tool, validate_child
from .chat_inputs import ask
from .chat_mcp import McpToolError, invoke_mcp, recheck_mcp
from .workspace_chat import append_locked, append_tool_result_locked
from .workspace_run_lease import guard_workspace_run


def validate_tool(name, args, remote):
    if name in CHILD_TOOLS:
        validate_child(name, args)
    elif name == "request_user_input":
        def valid(value, limit):
            return isinstance(value, str) and value.strip() and "\0" not in value and len(value) <= limit

        if (args.keys() != {"question", "options"} or not valid(args["question"], 4096)
                or not isinstance(args["options"], list) or len(args["options"]) > 8
                or not all(valid(option, 512) for option in args["options"])):
            raise ValueError("chat_tool_invalid")
    elif name not in remote:
        raise ValueError("chat_tool_invalid")


def _key(lease, call_id):
    return "workspace:" + sha256(f"{lease.run_id}:{call_id}".encode()).hexdigest()


_ERRORS = {
    "chat_tool_denied": ("denied", "Tool access denied. Continue without this tool."),
    "chat_tool_failed": ("failed", "Tool failed. Continue with the remaining work."),
    "chat_tool_outcome_unknown": ("failed", "Tool outcome unknown. Do not repeat this operation. Continue other work."),
}


def _unresolved(run, name, arguments):
    # A model may ask for the same write under a different call ID. Only a
    # definitive receipt permits another identical operation in this run.
    finished = run.events.filter(payload__type="tool_result").exclude(
        payload__payload__resultState="failed", payload__payload__summary="chat_tool_outcome_unknown",
    ).values("payload__payload__callId")
    return run.events.filter(
        payload__type="tool_call", payload__payload__toolName=name,
        payload__payload__normalizedInput=arguments,
    ).exclude(payload__payload__callId__in=finished).exists()


def execute_tool(lease, call_id, name, arguments, remote, recheck):
    key = _key(lease, call_id)
    tool = remote.get(name)
    identity = {"callId": key, "toolName": name}
    error = None
    with guard_workspace_run(lease) as run:
        recheck(run)
        prior = run.events.filter(payload__payload__callId=key)
        intent = prior.filter(payload__type="tool_call").first()
        if intent:
            payload = intent.payload["payload"]
            if payload["toolName"] != name or payload["normalizedInput"] != arguments:
                raise ValueError("chat_tool_invalid")
            saved = prior.filter(payload__type="tool_result").first()
            if saved:
                receipt = saved.payload["payload"]
                if tool and receipt["resultState"] == "successWithOutput":
                    try:
                        recheck_mcp(run, tool)
                    except McpToolError as exc:
                        return _ERRORS[str(exc)][1]
                return receipt["modelContent"]
        else:
            if tool and _unresolved(run, name, arguments):
                error = "chat_tool_outcome_unknown"
            append_locked(run, ("tool_call", {
                **identity, "normalizedInput": arguments, "displayTarget": name,
                "providerId": tool["plugin"] if tool else "workspace",
            }))

    if tool:
        if not error:
            try:
                result = invoke_mcp(lease, tool, arguments, key.removeprefix("workspace:"),
                                    recover=intent is not None, before_dispatch=recheck)
            except McpToolError as exc:
                error = "chat_tool_outcome_unknown" if intent else str(exc)
    elif name == "request_user_input":
        result = ask(lease, key, arguments)
        if result is None:
            return None
    else:
        try:
            result = child_tool(lease, key, name, arguments)
        except ValueError as exc:
            if str(exc) not in ("chat_agent_missing", "chat_task_missing"):
                raise
            error = "chat_tool_failed"

    with guard_workspace_run(lease) as run:
        recheck(run)
        if tool and not error:
            try:
                recheck_mcp(run, tool)
            except McpToolError:
                # Authority changed after dispatch. Never release the response
                # or invite a retry of a potentially committed write.
                error = "chat_tool_outcome_unknown"
        if error:
            state, result = _ERRORS[error]
            append_tool_result_locked(run, identity, result, summary=error, state=state)
        else:
            append_tool_result_locked(run, identity, result, summary=name)
    return result
