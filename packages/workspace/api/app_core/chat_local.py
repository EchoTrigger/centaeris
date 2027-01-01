"""A local tool grant is valid only for one accepted call on the current Worker lease."""
from base64 import b64decode
from binascii import Error as EncodingError
import json
import re
import unicodedata

from django.conf import settings

from .chat_local_plugins import command_hooks, local_plugins, plugin_action
from .chat_mcp import McpToolError
from .local_files import MAX_LOCAL_FILE_BYTES, input_file, publish_output, recover_output


_COMMAND = {
    "name": "exec_command", "plugin": "workspace", "local": True,
    "description": (
        "Run a Bash command in the isolated workspace. Python is available. Provide an attachment input_ref "
        "to stage input followed by its original extension (e.g. input.xlsx), and a new, unused output_file name "
        "to deliver a generated file. Use empty strings for unused input_ref and output_file."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False, "required": ["cmd", "input_ref", "output_file"],
        "properties": {key: {"type": "string"} for key in ("cmd", "input_ref", "output_file")},
    },
}


def add_local_tools(run, tools):
    if not (settings.WORKSPACE_LOCAL_ROOT or settings.WORKSPACE_LOCAL_SOCKET):
        return
    try:
        plugins = local_plugins(run)
    except McpToolError:
        plugins = {}
    if "exec_command" in plugins or "exec_command" in tools or tools.keys() & plugins.keys():
        raise ValueError("mcp_tool_collision")
    tools.update(plugins, exec_command=_COMMAND)


def _command(args):
    if (args.keys() != {"cmd", "input_ref", "output_file"}
            or not all(isinstance(v, str) and "\0" not in v for v in args.values())
            or not args["cmd"].strip() or len(args["cmd"].encode()) > 65536 or len(args["input_ref"]) > 1024):
        raise McpToolError("chat_tool_failed")
    name = args["output_file"]
    if (len(name.encode()) > 255 or name in {".", ".."} or name.strip() != name
            or not unicodedata.is_normalized("NFC", name) or re.search(r"[/\\\x00-\x1f\x7f]", name)):
        raise McpToolError("chat_tool_failed")
    return {"kind": "command", "cmd": args["cmd"], "outputFile": name}


def local_actions(run, tool, args, key):
    if not (settings.WORKSPACE_LOCAL_ROOT or settings.WORKSPACE_LOCAL_SOCKET):
        raise McpToolError("chat_tool_denied")
    if tool == _COMMAND:
        action, inputs = _command(args), []
    else:
        action, inputs = plugin_action(run, tool, args, key.removeprefix("workspace:"))
    hooks, scripts = command_hooks(run, tool["name"], args)
    return {"action": action, "inputs": [*inputs, *scripts], "hooks": hooks}


def grant_local(run, tool, args, key):
    spec = local_actions(run, tool, args, key)
    if tool == _COMMAND and args["input_ref"]:
        spec["inputs"].append(input_file(run, args["input_ref"]))
    resources = run.authorization.payload["environmentPolicy"]["resources"]
    grant = {
        "limits": {
            "cpuMillis": resources["cpuMilli"], "memoryBytes": resources["memoryBytes"],
            "pidsLimit": resources["pidsLimit"], "workspaceBytes": min(resources["workspaceBytes"], resources["storageBytes"]),
        },
        **spec,
    }
    # Leave room for the job identity and envelope on the four MiB Worker pipe.
    if len(json.dumps(grant, ensure_ascii=False, allow_nan=False).encode()) > 4 * 1024 * 1024 - 1024:
        raise McpToolError("chat_tool_failed")
    return grant


def _output(outcome):
    encoded = outcome["output"]
    if isinstance(encoded, str) and len(encoded) <= 4 * ((MAX_LOCAL_FILE_BYTES + 2) // 3):
        try:
            data = b64decode(encoded, validate=True)
        except (EncodingError, ValueError):
            pass
        else:
            if len(data) <= MAX_LOCAL_FILE_BYTES:
                return data
    raise ValueError("chat_worker_message_invalid")


def local_result(lease, tool, args, key, outcome, recheck):
    filename = args.get("output_file") if tool == _COMMAND else None
    if outcome is None:
        # A previous owner granted execution. Only an authoritative file receipt
        # can resolve the missing acknowledgement without repeating the command.
        publication = recover_output(lease, key, filename, recheck) if filename else None
        if not publication:
            raise McpToolError("chat_tool_outcome_unknown")
        return "File published. The user can download it from this conversation.", publication

    status, text = outcome.get("status"), outcome.get("text")
    expected = {"status", "text"}
    if filename and status == "success":
        expected.add("output")
    if set(outcome) != expected or not isinstance(text, str) or "\0" in text or len(text.encode()) > 64 * 1024:
        raise ValueError("chat_worker_message_invalid")
    if status == "success":
        publication = None
        if filename:
            publication = publish_output(lease, key, filename, _output(outcome), recheck)
            text += "\nFile published. The user can download it from this conversation."
        return text, publication
    if status == "denied":
        raise McpToolError("chat_tool_denied")
    if status == "failed":
        raise McpToolError("chat_tool_failed")
    if status == "unknown":
        raise McpToolError("chat_tool_outcome_unknown")
    raise ValueError("chat_worker_message_invalid")
