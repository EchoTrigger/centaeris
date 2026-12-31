"""Resolve signed local tools and hooks to arguments for the restricted guest."""
from hashlib import sha256
import json
import re
import unicodedata

from jsonschema import Draft202012Validator

from .chat_mcp import McpToolError, _servers
from .plugin_catalog import (
    MAX_PLUGIN_METADATA_BYTES, _read_plugin_metadata, _require_resource_path, plugin_package_root,
)
from .plugin_install_source import (
    MAX_PLUGIN_ARCHIVE_ENTRIES, MAX_PLUGIN_ARCHIVE_EXPANDED_BYTES, MAX_PLUGIN_ARCHIVE_FILE_BYTES,
)


def _installed(run, kind, name=None):
    signed = {p["name"]: p for p in run.authorization.payload["pluginActivation"]["packages"]
              if p[kind] and (name is None or name == p["name"])}
    if not signed:
        return
    enabled = run.workspace.pluginEnablements.filter(pluginName__in=signed).values("pluginName")
    installed = dict(run.workspace.plugin_installations.filter(plugin_name__in=enabled)
                     .values_list("plugin_name", "package"))
    for plugin, package in signed.items():
        if installed.get(plugin) == package:
            yield package
        elif kind == "hooks":
            raise McpToolError("chat_tool_denied")


def _declarations(run, plugin=None):
    for package in _installed(run, "mcpServers", plugin):
        for digest, server in _servers(package):
            if server["transport"]["type"] != "stdio":
                continue
            # Discovering a dynamic directory would allocate compute during a plain chat.
            if "toolDiscovery" in server:
                continue
            for tool in server["tools"]:
                yield {**tool, "plugin": package["name"], "resourceDigest": digest,
                       "server": server["id"], "local": True, "timeout": server["toolTimeoutMs"]}, package, server


def local_plugins(run):
    tools = {}
    try:
        for tool, _, _ in _declarations(run):
            if tool["name"] in tools:
                raise McpToolError("chat_tool_denied")
            tools[tool["name"]] = tool
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise McpToolError("chat_tool_denied") from exc
    return tools


def _hash_file(digest, name, data):
    for field in (name.encode(), data):
        digest.update(len(field).to_bytes(8, "big"))
        digest.update(field)


def _scripts(package, paths):
    # Match Core's sorted tree digest. Only the bytes actually hashed may be executed.
    root = plugin_package_root(package)
    files = {}
    for path in root.rglob("*"):
        if path.is_symlink() or not path.resolve(strict=True).is_relative_to(root):
            raise ValueError("invalid plugin path")
        if path.is_dir():
            continue
        if not path.is_file() or len(files) >= MAX_PLUGIN_ARCHIVE_ENTRIES:
            raise ValueError("invalid plugin tree")
        name = path.relative_to(root).as_posix()
        _require_resource_path(name)
        files[name] = path
    digest = sha256(b"centaeris.plugin.tree.v1\0")
    budget = MAX_PLUGIN_ARCHIVE_EXPANDED_BYTES
    scripts = {}
    for name, path in sorted(files.items()):
        data = _read_plugin_metadata(path, min(budget, MAX_PLUGIN_ARCHIVE_FILE_BYTES))
        budget -= len(data)
        _hash_file(digest, name, data)
        if name in paths:
            if not data or len(data) > 65536 or b"\0" in data:
                raise ValueError("invalid plugin script")
            scripts[name] = data.decode()
    if "sha256:" + digest.hexdigest() != package["packageDigest"]:
        raise ValueError("plugin package changed")
    return scripts


def _path(declaration):
    program, args = declaration["program"], declaration.get("args", [])
    if (not isinstance(args, list) or len(args) > 32 or any(
            not isinstance(a, str) or len(a.encode()) > 4096 or not unicodedata.is_normalized("NFC", a)
            or any(unicodedata.category(c) == "Cc" for c in a) for a in args)):
        raise ValueError("invalid plugin argv")
    if program in ("python3", "bash", "sh") and args:
        program = args[0]
    _require_resource_path(program)
    return program


def _command(declaration, scripts):
    name = _path(declaration)
    source = scripts[name]
    args = declaration.get("args", [])
    program = declaration["program"]
    if program != name:
        args = args[1:]
    else:
        header = source.partition("\n")[0]
        if header in ("#!/usr/bin/env python3", "#!/usr/bin/python3") or name.endswith(".py"):
            program = "python3"
        elif header in ("#!/bin/bash", "#!/bin/sh", "#!/usr/bin/env bash") or name.endswith((".sh", ".bash")):
            program = "bash"
        else:
            raise ValueError("unsupported plugin interpreter")
    # Never place a verified script at a writable path shared with earlier commands.
    if program == "python3":
        return {"program": program, "args": ["-I", "-c", source, *args]}
    return {"program": "bash", "args": ["--noprofile", "--norc", "-c", source, "hook", *args]}


def plugin_action(run, tool, args, operation_id):
    try:
        for current, package, server in _declarations(run, tool["plugin"]):
            if tool != current:
                continue
            if not Draft202012Validator(current["inputSchema"]).is_valid(args):
                raise McpToolError("chat_tool_failed")
            transport = server["transport"]
            argv = _command(transport, _scripts(package, {_path(transport)}))
            return {"kind": "stdio", **argv, "name": current["sourceName"], "arguments": args,
                    "operationId": operation_id, "description": current["description"],
                    "inputSchema": current["inputSchema"], "timeoutMs": current["timeout"]}, []
    except McpToolError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise McpToolError("chat_tool_denied") from exc
    raise McpToolError("chat_tool_denied")


def _handlers(package, tool_name):
    root = plugin_package_root(package)
    budget = MAX_PLUGIN_METADATA_BYTES
    for resource in package["hooks"]:
        path = root
        for part in resource["path"].split("/"):
            path /= part
            if path.is_symlink() or not path.resolve(strict=True).is_relative_to(root):
                raise ValueError("invalid plugin hook path")
        data = _read_plugin_metadata(path, budget)
        budget -= len(data)
        digest = sha256(b"centaeris.plugin.tree.v1\0")
        _hash_file(digest, resource["path"], data)
        if "sha256:" + digest.hexdigest() != resource["digest"]:
            raise ValueError("plugin hook changed")
        doc = json.loads(data.decode())
        if (set(doc) != {"schema", "handlers"} or doc["schema"] != "plugin_hooks_v1"
                or not isinstance(doc["handlers"], list) or len(doc["handlers"]) > 64):
            raise ValueError("invalid plugin hooks")
        ids = set()
        for h in doc["handlers"]:
            if (not isinstance(h, dict) or set(h) - {"id", "event", "matcher", "program", "args", "timeoutMs"}
                    or not isinstance(h["id"], str) or not 1 <= len(h["id"].encode()) <= 128
                    or h["id"] != h["id"].strip() or h["id"] in ids):
                raise ValueError("invalid hook handler")
            ids.add(h["id"])
            if h["event"] in ("UserPromptSubmit", "PermissionRequest", "PreCompact", "PostCompact",
                              "SubagentStart", "SubagentStop"):
                continue
            if h["event"] not in ("PreToolUse", "PostToolUse"):
                raise ValueError("invalid hook event")
            timeout = h.get("timeoutMs", 5000)
            if (not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", h["matcher"])
                    or type(timeout) is not int or not 1 <= timeout <= 10000):
                raise ValueError("invalid plugin hook")
            if h["matcher"] == tool_name:
                yield h


def command_hooks(run, tool_name, args):
    hooks = []
    try:
        for package in _installed(run, "hooks"):
            handlers = list(_handlers(package, tool_name))
            if not handlers:
                continue
            scripts = _scripts(package, {_path(h) for h in handlers})
            for h in handlers:
                event = h["event"]
                payload = {"toolInput": args} if event == "PreToolUse" else {"toolResult": None}
                stdin = {"schema": "lifecycle_hook_event_v1", "event": event, "sessionId": run.session_id,
                         "toolName": tool_name, "payload": payload}
                hooks.append({**_command(h, scripts), "event": event, "stdin": json.dumps(stdin) + "\n",
                              "timeoutMs": h.get("timeoutMs", 5000)})
    except (OSError, ValueError, KeyError, TypeError) as exc:
        raise McpToolError("chat_tool_denied") from exc
    return hooks, []
