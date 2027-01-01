"""Authorize the accepted model call before crossing a tool boundary."""
from hashlib import sha256
import re

from .artifact_publish import ArtifactPublishError, publish_input_artifact
from .chat_children import CHILD_TOOLS, child_tool, validate_child
from .chat_inputs import ask
from .chat_local import grant_local, local_actions, local_result
from .chat_mcp import McpToolError, invoke_mcp, recheck_mcp
from .local_files import checked_artifacts
from .workspace_chat import append_locked, append_tool_result_locked
from .workspace_run_lease import guard_workspace_run


def validate_tool(name, args, remote):
    if name in CHILD_TOOLS:
        validate_child(name, args)
    elif name == "count_words":
        if set(args) != {"text"} or not isinstance(args["text"], str) or "\0" in args["text"]:
            raise ValueError("chat_tool_invalid")
    elif name == "publish_artifact":
        ref = args.get("input_ref")
        if set(args) != {"input_ref"} or not isinstance(ref, str) or not 0 < len(ref) <= 1024 or "\0" in ref:
            raise ValueError("chat_tool_invalid")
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


def authorize_local(run, tool, arguments, key, staged, *, before_sequence=None):
    # Every local action, including a plugin, can read the same guest filesystem.
    # The current command's explicit input is checked by local_actions below.
    if staged:
        ref = arguments.get("input_ref") if tool["name"] == "exec_command" else None
        retained = [item for prior, item in staged.items() if prior != ref]
        if retained:
            try:
                checked_artifacts(run, retained)
            except ArtifactPublishError as exc:
                raise McpToolError("chat_tool_denied") from exc
    local_actions(run, tool, arguments, key, before_sequence=before_sequence)


def execute_tool(lease, call_id, name, arguments, remote, recheck, *, outcome=None, staged=None):
    key = f"{lease.run_id}:{call_id}" if name == "count_words" else _key(lease, call_id)
    tool = remote.get(name) if name != "count_words" else None
    local = tool and tool.get("local")
    identity = {"callId": key, "toolName": name}

    def recheck_local(current):
        recheck(current)
        authorize_local(current, tool, arguments, key, staged)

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
                        if local:
                            authorize_local(run, tool, arguments, key, staged, before_sequence=intent.sequence)
                        else:
                            recheck_mcp(run, tool)
                    except McpToolError as exc:
                        return _ERRORS[str(exc)][1]
                return receipt["modelContent"]
        else:
            if outcome is not None:
                raise ValueError("chat_worker_message_invalid")
            if (tool or name == "publish_artifact") and _unresolved(run, name, arguments):
                error = "chat_tool_outcome_unknown"
            append_locked(run, ("tool_call", {
                **identity, "normalizedInput": arguments, "displayTarget": name,
                "providerId": tool["plugin"] if tool else "workspace",
            }))

        if name == "count_words":
            if intent:
                raise ValueError("chat_tool_outcome_unknown")
            # Match ECMAScript whitespace, including BOM but excluding Python-only control separators.
            words = re.finditer(r"[^\t-\r \u00a0\u1680\u2000-\u200a\u2028\u2029\u202f\u205f\u3000\ufeff]+", arguments["text"])
            result = str(sum(1 for _ in words))
            append_tool_result_locked(run, identity, result, summary=result)
            return result

    publication = None
    if name == "publish_artifact":
        if not error:
            try:
                publication = publish_input_artifact(lease, key, arguments["input_ref"], recheck)
                result = "Attachment published. The user can download it from this conversation."
            except ArtifactPublishError as exc:
                if exc.status == 403:
                    error = "chat_tool_denied"
                elif exc.status >= 500:
                    error = "chat_tool_outcome_unknown"
                else:
                    error = "chat_tool_failed"
    elif local:
        if not error:
            try:
                if not intent:
                    # The intent is committed before any input transfer. Revalidate
                    # the lease after staging, and once more at actual dispatch.
                    grant = grant_local(run, tool, arguments, key)
                    with guard_workspace_run(lease) as current:
                        recheck_local(current)
                    if staged is not None and name == "exec_command":
                        for item in tool.get("priorOutputs", ()):
                            if item["inputRef"] == arguments["input_ref"]:
                                staged[item["inputRef"]] = item
                    return {"local": grant}
                result, publication = local_result(lease, tool, arguments, key, outcome, recheck_local)
            except McpToolError as exc:
                error = str(exc)
            except ArtifactPublishError as exc:
                if exc.status == 403:
                    error = "chat_tool_denied"
                elif exc.status >= 500 and intent:
                    # The PUT may still commit. Preserve the open intent for recovery.
                    return _ERRORS["chat_tool_outcome_unknown"][1]
                else:
                    error = "chat_tool_failed"
    elif tool:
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
                if local:
                    authorize_local(run, tool, arguments, key, staged)
                else:
                    recheck_mcp(run, tool)
            except McpToolError:
                # Authority changed after dispatch. Never release the response
                # or invite a retry of a potentially committed write.
                error = "chat_tool_outcome_unknown"
        if local or name == "publish_artifact":
            # An acknowledgement can race a replay of the same accepted call.
            saved = run.events.filter(payload__type="tool_result", payload__payload__callId=key).first()
            if saved:
                return saved.payload["payload"]["modelContent"]
            if not local and error == "chat_tool_outcome_unknown":
                # The original PUT can still commit. Leave its intent open for same-call recovery.
                return _ERRORS[error][1]
            if publication and not error:
                fields = ("publicationId", "artifactRef", "filename", "sizeBytes", "sha256")
                append_locked(run, ("artifact_published", {
                    "toolCallId": key, **{field: publication[field] for field in fields},
                }))
        if error:
            state, result = _ERRORS[error]
            append_tool_result_locked(run, identity, result, summary=error, state=state)
        else:
            append_tool_result_locked(run, identity, result, summary=name)
    return result
