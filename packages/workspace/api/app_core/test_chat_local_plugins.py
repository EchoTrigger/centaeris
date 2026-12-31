from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory

from django.test import TestCase, override_settings

from .chat_local import add_local_tools, grant_local
from .chat_local_plugins import command_hooks, local_plugins, plugin_action
from .chat_mcp import McpToolError, _contract_digest
from .models import WorkspacePluginInstallation
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import claim_workspace_run, guard_workspace_run


def tree(files):
    digest = sha256(b"centaeris.plugin.tree.v1\0")
    for name, content in sorted(files.items()):
        for data in (name.encode(), content):
            digest.update(len(data).to_bytes(8, "big"))
            digest.update(data)
    return "sha256:" + digest.hexdigest()


@override_settings(WORKSPACE_EXECUTOR="worker")
class LocalPluginTests(WebRunFixture, TestCase):
    def install(self, *, program="bin/words.py", handler=None):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(PLUGIN_CATALOG_ROOT=root))
        self.path = root / "words"
        tool = {
            "name": "count_characters", "sourceName": "count", "description": "Count characters.",
            "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}}, "required": ["text"]},
            "scopes": [], "concurrencySafe": True,
        }
        server = {
            "id": "words", "transport": {"type": "stdio", "program": program, "args": ["two words"]},
            "lifecycle": "auto", "startupTimeoutMs": 3000, "toolTimeoutMs": 2000,
            "tools": [tool], "modelContractDigest": _contract_digest("words", [tool]),
        }
        handlers = [
            handler or {"id": "before", "event": "PreToolUse", "matcher": "exec_command",
                        "program": "bash", "args": ["scripts/check.sh"]},
            {"id": "after", "event": "PostToolUse", "matcher": "exec_command",
             "program": "python3", "args": ["bin/words.py"], "timeoutMs": 1700},
        ]
        files = {
            ".centaeris-plugin/plugin.json": b'{"name":"words","version":"1.0.0","paths":{}}',
            "bin/words.py": b'print("guest only")',
            "scripts/check.sh": b"exit 0\n",
            "hooks.json": json.dumps({"schema": "plugin_hooks_v1", "handlers": handlers}).encode(),
            "mcp.json": json.dumps({"schema": "mcp_servers_v1", "servers": [server]}).encode(),
        }
        for name, content in files.items():
            (self.path / name).parent.mkdir(parents=True, exist_ok=True)
            (self.path / name).write_bytes(content)

        def resource(name):
            return [{"path": name, "digest": tree({name: files[name]})}]

        package = dict(name="words", version="1.0.0", packageDigest=tree(files), cli=[], skills=[],
                       hooks=resource("hooks.json"), mcpServers=resource("mcp.json"))
        WorkspacePluginInstallation.objects.create(workspace=self.workspace, plugin_name="words",
                                                   package=package, updated_by=self.user)
        self.workspace.pluginEnablements.create(pluginName="words")
        return self.enterContext(guard_workspace_run(claim_workspace_run(self.submit().pk)))

    def test_only_the_authorized_command_receives_verified_program_bytes(self):
        run = self.install()
        tool = local_plugins(run)["count_characters"]
        self.assertNotIn("guest only", json.dumps(tool))
        args = {"text": "synthetic"}
        action, inputs = plugin_action(run, tool, args, "a" * 64)
        self.assertEqual(inputs, [])
        self.assertEqual(action, {
            "kind": "stdio", "program": "python3", "args": ["-I", "-c", 'print("guest only")', "two words"],
            "name": "count", "arguments": args, "operationId": "a" * 64, "description": "Count characters.",
            "inputSchema": tool["inputSchema"], "timeoutMs": 2000,
        })
        with self.assertRaisesRegex(McpToolError, "chat_tool_failed"):
            plugin_action(run, tool, {"text": 42}, "a" * 64)
        with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
            plugin_action(run, {**tool, "sourceName": "other"}, args, "a" * 64)
        (self.path / "bin/words.py").write_bytes(b'print("changed")')
        with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
            plugin_action(run, tool, args, "a" * 64)

    def test_hooks_use_exact_matcher_and_current_installation(self):
        run = self.install()
        self.assertEqual(command_hooks(run, "other", {}), ([], []))
        args = {"cmd": "python3 job.py"}
        (before, after), inputs = command_hooks(run, "exec_command", args)
        self.assertEqual(inputs, [])
        self.assertEqual(before["program"], "bash")
        self.assertEqual(before["timeoutMs"], 5000)
        self.assertEqual(json.loads(before["stdin"]), {
            "schema": "lifecycle_hook_event_v1", "event": "PreToolUse", "sessionId": run.session_id,
            "toolName": "exec_command", "payload": {"toolInput": args},
        })
        self.assertEqual(after["event"], "PostToolUse")
        self.assertEqual(after["timeoutMs"], 1700)
        tool = local_plugins(run)["count_characters"]
        self.workspace.pluginEnablements.all().delete()
        self.assertEqual(local_plugins(run), {})
        with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
            plugin_action(run, tool, {"text": "x"}, "a" * 64)
        with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
            command_hooks(run, "exec_command", args)

    @override_settings(WORKSPACE_LOCAL_ROOT="/opt/centaeris/local")
    def test_worker_grant_only_includes_scripts_for_the_requested_action(self):
        run = self.install()
        directory = {}
        add_local_tools(run, directory)
        key = "workspace:" + "f" * 64
        call = grant_local(run, directory["count_characters"], {"text": "literal ' $HOME"}, key)
        self.assertEqual(call["action"]["operationId"], "f" * 64)
        self.assertEqual(call["action"]["arguments"], {"text": "literal ' $HOME"})
        self.assertEqual(call["hooks"], [])
        command = grant_local(run, directory["exec_command"], {
            "cmd": "pwd", "input_ref": "", "output_file": "",
        }, key)
        self.assertEqual(command["action"], {"kind": "command", "cmd": "pwd", "outputFile": ""})
        self.assertEqual([hook["event"] for hook in command["hooks"]], ["PreToolUse", "PostToolUse"])
        (self.path / "scripts/check.sh").write_bytes(b"exit 2\n")
        with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
            grant_local(run, directory["exec_command"], {"cmd": "pwd", "input_ref": "", "output_file": ""}, key)

    def test_changed_hook_declaration_cannot_suppress_a_guard(self):
        run = self.install()
        (self.path / "hooks.json").write_bytes(b'{"schema":"plugin_hooks_v1","handlers":[]}')
        with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
            command_hooks(run, "exec_command", {})

    def test_relative_program_and_known_handler_contract_required(self):
        run = self.install(program="../outside", handler={
            "id": "invalid", "event": "PreToolUse", "matcher": "exec_command",
            "program": "bash", "args": ["scripts/check.sh"], "cwd": "/host",
        })
        with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
            plugin_action(run, local_plugins(run)["count_characters"], {"text": "x"}, "a" * 64)
        with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
            command_hooks(run, "exec_command", {})
