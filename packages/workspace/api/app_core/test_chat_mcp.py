"""Remote MCP integration fixtures. Node and PostgreSQL run in distinct CI jobs."""
import datetime as dt
from contextlib import contextmanager
from hashlib import sha256
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
import json
import os
from pathlib import Path
import ssl
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import Mock, patch

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from django.db import connection
from django.test import TransactionTestCase, override_settings

from . import model_background
from .chat_dispatch import ChatDispatch
from .chat_mcp import McpToolError, _contract_digest, catalog_servers, invoke_mcp, load_mcp_tools
from .credentials import encrypt_credential_secret
from .model_adapter.common import ModelProviderError
from .models import AgentRun, McpBearerCredential, McpCredentialAuditEvent, WorkspaceMembership, WorkspacePluginInstallation
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import claim_workspace_run


WRITE = {"name": "write", "description": "Store a note.",
         "inputSchema": {"type": "object", "properties": {"text": {"type": "string"}},
                         "required": ["text"], "additionalProperties": False}}


def install_notes(case, root, endpoint, *, dynamic=False, extra_servers=()):
    tool = {**WRITE, "name": "notes_write", "sourceName": "write", "concurrencySafe": False, "scopes": ["notes:write"]}
    server = {
        "id": "notes", "transport": {"type": "streamableHttp", "url": endpoint, "bearerCredentialRef": "writer"},
        "lifecycle": "auto", "startupTimeoutMs": 15000, "toolTimeoutMs": 15000,
    }
    if dynamic:
        server["toolDiscovery"] = {"namePrefix": "notes", "concurrencySafe": False, "scopes": ["notes:write"]}
    else:
        server.update(tools=[tool], modelContractDigest=_contract_digest("notes", [tool]))
    directory = root / "notes"
    (directory / ".centaeris-plugin").mkdir(parents=True)
    (directory / ".centaeris-plugin/plugin.json").write_text(json.dumps({
        "name": "notes", "version": "1.0.0", "paths": {}, "interface": {"displayName": "Notes"},
    }))
    raw = json.dumps({"schema": "mcp_servers_v1", "servers": [server, *extra_servers]}).encode()
    (directory / "mcp.json").write_bytes(raw)
    digest = sha256(b"centaeris.plugin.tree.v1\0")
    for item in (b"mcp.json", raw):
        digest.update(len(item).to_bytes(8, "big"))
        digest.update(item)
    package = dict(name="notes", version="1.0.0", packageDigest="sha256:" + "a" * 64, cli=[], skills=[], hooks=[],
                   mcpServers=[{"path": "mcp.json", "digest": "sha256:" + digest.hexdigest()}])
    WorkspacePluginInstallation.objects.create(workspace=case.workspace, plugin_name="notes", package=package,
                                               updated_by=case.user)
    case.workspace.pluginEnablements.create(pluginName="notes")
    McpBearerCredential.objects.create(workspace=case.workspace, plugin_name="notes", credential_ref="writer",
        display_name="Writer", encrypted_secret=encrypt_credential_secret("test-writer"),
        created_by=case.user, updated_by=case.user)
    return package


class _Notes(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.headers.get("Authorization") != "Bearer test-writer":
            return self.send_error(403)
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        method = body["method"]
        params = body.get("params", {})
        server = self.server
        if method == "initialize":
            result = {"protocolVersion": params["protocolVersion"], "serverInfo": {"name": "notes", "version": "1"},
                      "capabilities": {"tools": {}, "resources": {}}}
        elif method.startswith("notifications/"):
            self.send_response(202)
            self.end_headers()
            return
        elif method == "tools/list":
            result = {"tools": [WRITE]}
        elif method == "tools/call":
            operation = params["_meta"]["centaeris.dev/operationId"]
            server.calls.append(operation)
            server.writes[operation] = params["arguments"]["text"]
            if server.lose_reply:
                self.close_connection = True
                return
            result = {"content": [{"type": "text", "text": "stored"}]}
        elif method == "resources/templates/list":
            template = {"name": "operation", "uriTemplate": "centaeris://operations/{operationId}"}
            result = {"resourceTemplates": [template] if server.lookup else []}
        elif method == "resources/read":
            uri = params["uri"]
            if uri.split("/")[-1] not in server.writes:
                return self.send_error(404)
            result = {"contents": [{"uri": uri, "text": "stored"}]}
        else:
            return self.send_error(405)
        raw = json.dumps({"jsonrpc": "2.0", "id": body["id"], "result": result}).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


@contextmanager
def mcp_fixture(case, *, dynamic=False):
    """Real TLS peer for end-to-end acceptance with the built TypeScript worker."""
    with TemporaryDirectory() as temp, ThreadingHTTPServer(("127.0.0.1", 0), _Notes) as server:
        root = Path(temp)
        key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "localhost")])
        now = dt.datetime.now(dt.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - dt.timedelta(minutes=1))
                .not_valid_after(now + dt.timedelta(hours=1))
                .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), False)
                .sign(key, hashes.SHA256()))
        ca = root / "ca.pem"
        ca.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        private = root / "key.pem"
        private.write_bytes(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                                              serialization.NoEncryption()))
        tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        tls.load_cert_chain(ca, private)
        server.socket = tls.wrap_socket(server.socket, server_side=True)
        server.calls, server.writes, server.lose_reply, server.lookup = [], {}, False, True
        install_notes(case, root, f"https://127.0.0.1:{server.server_port}/mcp", dynamic=dynamic)
        model_background._shutdown()
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            with override_settings(PLUGIN_CATALOG_ROOT=root), patch.dict(os.environ, NODE_EXTRA_CA_CERTS=str(ca)):
                yield server
        finally:
            model_background._shutdown()
            server.shutdown()
            thread.join()


class WebMcpTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(override_settings(PLUGIN_CATALOG_ROOT=self.root))

    def lease(self, *, dynamic=False):
        self.package = install_notes(self, self.root, "https://notes.invalid/mcp", dynamic=dynamic)
        return claim_workspace_run(self.submit().pk)

    def test_settings_inspects_installed_contracts_without_runtime_or_remote_calls(self):
        self.lease()
        WorkspaceMembership.objects.filter(workspace=self.workspace, user=self.user).update(role="owner")
        with patch("socket.create_connection", side_effect=AssertionError("network access")), \
                patch.object(model_background, "_call", side_effect=AssertionError("remote call")):
            response = self.client.get(f"/api/workspaces/{self.workspace.pk}/plugins/notes")
        self.assertEqual(response.status_code, 200, response.content)
        server, = response.json()["plugin"]["mcpServers"]
        self.assertEqual(server["tools"][0]["name"], "notes_write")
        self.assertTrue(server["auth"]["credentialConfigured"])
        self.assertNotIn(b"test-writer", response.content)

    def test_directory_and_arguments_stay_bound_to_the_installed_plugin(self):
        lease = self.lease()
        tool = load_mcp_tools(lease)["notes_write"]
        self.assertNotIn("test-writer", str(tool))
        server, = catalog_servers({"packages": [self.package]})["notes"]
        self.assertEqual(server["auth"], {"type": "bearer", "credentialRef": "writer"})
        with patch.object(model_background, "_call", side_effect=AssertionError("unexpected dispatch")):
            with self.assertRaisesRegex(McpToolError, "chat_tool_failed"):
                invoke_mcp(lease, tool, {"text": "note", "extra": True}, "a" * 64)
        (self.root / "notes/mcp.json").write_text("{}")
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            load_mcp_tools(lease)

    @override_settings(WORKSPACE_LOCAL_ROOT="", WORKSPACE_LOCAL_SOCKET="")
    def test_discovery_is_unlocked_and_only_a_response_freezes_the_empty_directory(self):
        lease = self.lease(dynamic=True)

        def takeover():
            AgentRun.objects.filter(pk=lease.run_id).update(lease_expires_at=dt.datetime.now(dt.timezone.utc))
            return ChatDispatch(claim_workspace_run(lease.run_id))

        def discover(operation, timeout, prepare, *, before_dispatch):
            self.assertFalse(connection.in_atomic_block)
            self.assertEqual(prepare()["action"]["kind"], "list")
            self.assertFalse(connection.in_atomic_block)
            return {"tools": []}

        with patch.object(model_background, "_call", side_effect=discover) as catalog:
            self.assertEqual(ChatDispatch(lease).start(True)["workspaceTools"], [])
            resumed = takeover()
            self.assertEqual(resumed.start(True)["workspaceTools"], [])
            self.assertEqual(catalog.call_count, 2)
            resumed.reserve("a" * 64)
            response = {"output": [{"type": "message", "role": "assistant",
                                    "content": [{"type": "output_text", "text": "done"}]}]}
            resumed.receive({"op": "settle", "status": "success", "usage": {"total_tokens": 12},
                             "error": "", "response": response})
            with override_settings(WORKSPACE_LOCAL_SOCKET="/run/example.sock"):
                replay = takeover().start(True)
            self.assertEqual(replay["workspaceTools"], [])
            self.assertEqual(replay["replay"], [{"response": response}])
            self.assertEqual(catalog.call_count, 2)

    def test_recheck_after_directory_discovery_blocks_rotated_credentials(self):
        lease = self.lease(dynamic=True)
        started = Mock()

        def worker(operation, timeout, prepare, *, before_dispatch):
            started.assert_called_once_with()
            outbound = prepare()
            if outbound["action"]["kind"] == "list":
                return {"tools": [WRITE]}
            McpBearerCredential.objects.filter(workspace=self.workspace).update(version=2)
            before_dispatch()
            self.fail("rotated credential allowed")

        with patch.object(model_background, "_call", side_effect=worker):
            tool = load_mcp_tools(lease, started)["notes_write"]
            with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
                invoke_mcp(lease, tool, {"text": "private"}, "b" * 64)

    def test_disabled_plugin_denies_dispatch_without_issuing_credentials(self):
        lease = self.lease()
        tool = load_mcp_tools(lease)["notes_write"]
        self.workspace.pluginEnablements.filter(pluginName="notes").delete()
        self.assertEqual(load_mcp_tools(lease), {})
        with patch.object(model_background, "_call", side_effect=lambda op, t, prepare, **kw: prepare()):
            with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
                invoke_mcp(lease, tool, {"text": "note"}, "a" * 64)
        self.assertFalse(McpCredentialAuditEvent.objects.filter(action="resolved").exists())

    def test_only_valid_credential_delivery_is_audited(self):
        lease = self.lease()
        tool = load_mcp_tools(lease)["notes_write"]
        credential = McpBearerCredential.objects.get(workspace=self.workspace)
        deliveries = McpCredentialAuditEvent.objects.filter(credential_id=credential.pk, action="resolved")
        self.assertFalse(deliveries.exists())

        def worker(operation, timeout, prepare, *, before_dispatch):
            self.assertEqual(prepare()["apiKey"], "test-writer")
            before_dispatch()
            return {"result": "stored"}

        with patch.object(model_background, "_call", side_effect=worker):
            invoke_mcp(lease, tool, {"text": "note"}, "a" * 64)
            for invalid in ("corrupted", encrypt_credential_secret("invalid token")):
                McpBearerCredential.objects.filter(pk=credential.pk).update(encrypted_secret=invalid)
                with self.assertRaisesRegex(McpToolError, "chat_tool_denied"):
                    invoke_mcp(lease, tool, {"text": "note"}, "b" * 64)
        event = deliveries.get()
        self.assertEqual((event.actor, event.plugin_name, event.credential_ref), (self.user, "notes", "writer"))

    def test_independent_directories_overlap_and_keep_binding_order(self):
        from threading import Barrier, Event
        from unittest.mock import Mock

        lease = self.lease(dynamic=True)
        from . import chat_mcp
        names = ("first", "second")
        bindings = [
            ({"server": name}, {"startupTimeoutMs": 15000, "toolTimeoutMs": 15000,
             "toolDiscovery": {"namePrefix": name, "scopes": ["notes:write"], "concurrencySafe": False}}, None)
            for name in names
        ]
        started = Mock()
        waiting = Barrier(2, timeout=5)
        finished = Event()

        def directory(_lease, binding, action, timeout):
            started.assert_called_once()
            waiting.wait()
            if binding["server"] == "first":
                self.assertTrue(finished.wait(5))
            else:
                finished.set()
            return [WRITE]

        with patch.object(chat_mcp, "_bindings", return_value=bindings), patch.object(chat_mcp, "_request", directory):
            self.assertEqual(list(load_mcp_tools(lease, started)), ["first_write", "second_write"])
        started.assert_called_once()

    def test_dynamic_policy_is_checked_before_discovery_and_remote_errors_stay_local(self):
        policy = {"namePrefix": "other", "scopes": ["other:read"], "concurrencySafe": True}
        extra = {
            "id": "other", "transport": {"type": "streamableHttp", "url": "https://other.invalid/mcp"},
            "lifecycle": "auto", "startupTimeoutMs": 15000, "toolTimeoutMs": 15000, "toolDiscovery": policy,
        }
        install_notes(self, self.root, "https://notes.invalid/mcp", extra_servers=[extra])
        lease = claim_workspace_run(self.submit().pk)
        for response in ({"failure": "denied"}, ModelProviderError("provider_unavailable"),
                         {"tools": [{**WRITE, "inputSchema": {"type": "array"}}]}):
            with patch.object(model_background, "_call", side_effect=[response]):
                self.assertEqual(list(load_mcp_tools(lease)), ["notes_write"])
        for invalid in ({"scopes": ["bad "]}, {"scopes": ["read", "read"]}, {"concurrencySafe": 1}):
            doc = {"servers": [{**extra, "toolDiscovery": {**policy, **invalid}}]}
            with patch("app_core.chat_mcp._verified_mcp_documents", return_value=[({"digest": "test"}, doc)]), \
                    patch.object(model_background, "_call", side_effect=AssertionError("remote call")):
                with self.assertRaisesRegex(ValueError, "mcp_directory_invalid"):
                    load_mcp_tools(lease)

    def test_mcp_releases_the_database_before_every_external_wait(self):
        connection.close()
        connection.close_pool()
        self.enterContext(patch.dict(connection.settings_dict["OPTIONS"],
                                     pool={"min_size": 0, "max_size": 1, "timeout": .5}))
        self.addCleanup(connection.close_pool)
        self.addCleanup(connection.close)
        lease = self.lease(dynamic=True)
        stages = []

        def worker(operation, timeout, prepare, *, before_dispatch):
            self.assertEqual(connection.pool.get_stats()["pool_available"], 1, "waiting for the worker to start")
            action = prepare()["action"]
            self.assertEqual(connection.pool.get_stats()["pool_available"], 1, "waiting for the remote catalog")
            stages.append(action["kind"])
            if action["kind"] == "list":
                return {"tools": [WRITE]}
            before_dispatch()
            self.assertEqual(connection.pool.get_stats()["pool_available"], 1, "waiting for the tool response")
            return {"result": "stored"}

        with patch.object(model_background, "_call", side_effect=worker):
            tool = load_mcp_tools(lease)["notes_write"]
            self.assertEqual(invoke_mcp(lease, tool, {"text": "demo"}, "f" * 64), "stored")
        self.assertEqual(stages, ["list", "call"])

    def test_revoked_material_prevents_dispatch_and_lookup(self):
        lease = self.lease()
        tool = load_mcp_tools(lease)["notes_write"]
        denied = Mock(side_effect=TimeoutError("material access not confirmed"))

        def worker(operation, timeout, prepare, *, before_dispatch):
            self.assertEqual(prepare()["action"]["kind"], "call")
            before_dispatch()
            self.fail("dispatched after revocation")

        with patch.object(model_background, "_call", side_effect=worker) as client:
            with self.assertRaisesRegex(TimeoutError, "access not confirmed"):
                invoke_mcp(lease, tool, {"text": "demo"}, "e" * 64, before_dispatch=denied)
            client.assert_called_once()
        self.assertEqual(denied.call_args.args[0].pk, lease.run_id)

    def test_confirmed_outcomes_and_pre_dispatch_outages_need_no_lookup(self):
        lease = self.lease()
        tool = load_mcp_tools(lease)["notes_write"]
        for response, expected in (({"failure": "denied"}, "chat_tool_denied"),
                                   ({"failure": "failed"}, "chat_tool_failed"),
                                   (ModelProviderError("provider_unavailable"), "chat_tool_failed"),
                                   (TimeoutError(), "chat_tool_failed")):
            def worker(operation, timeout, prepare, *, before_dispatch):
                self.assertEqual(prepare()["action"]["kind"], "call")
                if isinstance(response, Exception):
                    raise response
                before_dispatch()
                return response

            with patch.object(model_background, "_call", side_effect=worker) as client:
                with self.assertRaisesRegex(McpToolError, expected):
                    invoke_mcp(lease, tool, {"text": "demo"}, "a" * 64)
                client.assert_called_once()

    def test_stale_intent_uses_only_the_original_operation_receipt(self):
        lease = self.lease()
        tool = load_mcp_tools(lease)["notes_write"]
        responses = iter([{"failure": "denied"}, {"result": "stored"}])

        def worker(operation, timeout, prepare, *, before_dispatch):
            self.assertEqual(prepare()["action"], {"kind": "lookup", "operationId": "b" * 64})
            return next(responses)

        with patch.object(model_background, "_call", side_effect=worker):
            with self.assertRaisesRegex(McpToolError, "chat_tool_outcome_unknown"):
                invoke_mcp(lease, tool, {"text": "demo"}, "b" * 64, recover=True)
            self.assertEqual(invoke_mcp(lease, tool, {"text": "demo"}, "b" * 64, recover=True), "stored")

    def test_revocation_after_lost_reply_does_not_turn_uncertainty_into_a_denial(self):
        lease = self.lease()
        tool = load_mcp_tools(lease)["notes_write"]
        outbound = []

        def worker(operation, timeout, prepare, *, before_dispatch):
            outbound.append(prepare()["action"]["kind"])
            before_dispatch()
            self.workspace.pluginEnablements.filter(pluginName="notes").delete()
            raise TimeoutError

        with patch.object(model_background, "_call", side_effect=worker):
            with self.assertRaisesRegex(McpToolError, "chat_tool_outcome_unknown"):
                invoke_mcp(lease, tool, {"text": "demo"}, "a" * 64)
        self.assertEqual(outbound, ["call"])

    def test_lost_confirmation_reconciles_by_original_id_without_reissuing(self):
        lease = self.lease()
        actions = []

        def lost(operation, timeout, prepare, *, before_dispatch):
            action = prepare()["action"]
            if action["kind"] == "call":
                before_dispatch()
            actions.append((action["kind"], action["operationId"]))
            raise TimeoutError

        with patch.object(model_background, "_call", side_effect=lost):
            tool = load_mcp_tools(lease)["notes_write"]
            with self.assertRaisesRegex(McpToolError, "chat_tool_outcome_unknown"):
                invoke_mcp(lease, tool, {"text": "demo"}, "c" * 64)
        self.assertEqual(actions, [("call", "c" * 64), ("lookup", "c" * 64)])
