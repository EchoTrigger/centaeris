"""Remote plugin tools for Web runs. Only identity and contract data cross a replay."""
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
import json
import re
import unicodedata
from urllib.parse import urlsplit

from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from . import model_background
from .credentials import decrypt_credential_secret, validate_bearer_token, validate_lower_kebab
from .model_adapter.common import ModelProviderError, model_database_operation, release_model_connection
from .models import McpBearerCredential, McpCredentialAuditEvent
from .plugin_catalog import _verified_mcp_documents
from .workspace_resources import credential_for_workspace
from .workspace_run_lease import guard_workspace_run


class McpToolError(ValueError):
    """A safe, operation-specific failure for the tool receipt."""


def _contract_digest(server_id, tools):
    contract = {"schema": "mcp_model_contract_v1", "serverId": server_id,
                "tools": [{k: t[k] for k in ("sourceName", "name", "description", "inputSchema")} for t in tools]}
    encoded = json.dumps(contract, ensure_ascii=False, allow_nan=False, sort_keys=True, separators=(",", ":"))
    return "sha256:" + sha256(b"centaeris.mcp_model_contract.v1\0" + encoded.encode()).hexdigest()


def _validate_policy(policy):
    scopes = policy["scopes"]
    if (not isinstance(policy["concurrencySafe"], bool) or not isinstance(scopes, list)
            or any(not isinstance(s, str) or not 1 <= len(s) <= 128 or s.strip() != s
                   or not unicodedata.is_normalized("NFC", s)
                   or any(unicodedata.category(char) == "Cc" for char in s) for s in scopes)
            or scopes != sorted(set(scopes))):
        raise ValueError("mcp_directory_invalid")


def _validate_tools(tools):
    if not isinstance(tools, list) or not 0 < len(tools) <= 128:
        raise ValueError("mcp_directory_invalid")
    previous = ""
    names = set()
    for tool in tools:
        if (set(tool) != {"name", "sourceName", "description", "inputSchema", "concurrencySafe", "scopes"}
                or not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", tool["name"])
                or len(tool["name"]) > 64 or tool["name"] in names
                or not previous < tool["sourceName"] or len(tool["sourceName"]) > 128
                or not isinstance(tool["description"], str) or not tool["description"].strip()):
            raise ValueError("mcp_directory_invalid")
        _validate_policy(tool)
        schema = tool["inputSchema"]
        if (not isinstance(schema, dict) or schema.get("type") != "object"
                or not isinstance(schema.get("properties", {}), dict)
                or not all(isinstance(v, dict) for v in schema.get("properties", {}).values())
                or len(json.dumps(schema, ensure_ascii=False).encode()) > 65536):
            raise ValueError("mcp_tool_schema_invalid")
        # Never follow references to remote schemas when validating tool arguments.
        _check_refs(schema)
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError:
            raise ValueError("mcp_tool_schema_invalid") from None
        previous = tool["sourceName"]
        names.add(tool["name"])


def _check_refs(value):
    if isinstance(value, dict):
        for key, item in value.items():
            if key in ("$ref", "$dynamicRef") and (not isinstance(item, str) or not item.startswith("#")):
                raise ValueError("mcp_tool_schema_invalid")
            _check_refs(item)
    elif isinstance(value, list):
        for item in value:
            _check_refs(item)


def _servers(package, *, root=None):
    if not package["mcpServers"]:
        return
    ids = set()
    for resource, doc in _verified_mcp_documents(package, package_root=root):
        for server in doc["servers"]:
            validate_lower_kebab("MCP server", server["id"])
            if (server["id"] in ids or server["lifecycle"] not in ("auto", "initialize")
                    or type(server["startupTimeoutMs"]) is not int or not 1 <= server["startupTimeoutMs"] <= 60000
                    or type(server["toolTimeoutMs"]) is not int or not 1 <= server["toolTimeoutMs"] <= 300000):
                raise ValueError("mcp_server_invalid")
            ids.add(server["id"])
            transport = server["transport"]
            if transport["type"] == "streamableHttp":
                url = transport["url"]
                parts = urlsplit(url)
                if (parts.scheme != "https" or not parts.hostname or "@" in parts.netloc or "?" in url
                        or "#" in url or "\\" in url or not url.isprintable() or url != url.strip()):
                    raise ValueError("mcp_endpoint_invalid")
            if "toolDiscovery" in server:
                discovery = server["toolDiscovery"]
                if ("tools" in server or "modelContractDigest" in server or not isinstance(discovery, dict)
                        or set(discovery) != {"namePrefix", "scopes", "concurrencySafe"}
                        or not isinstance(discovery["namePrefix"], str)
                        or not re.fullmatch(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*", discovery["namePrefix"])):
                    raise ValueError("mcp_discovery_invalid")
                _validate_policy(discovery)
            else:
                _validate_tools(server["tools"])
                if _contract_digest(server["id"], server["tools"]) != server["modelContractDigest"]:
                    raise ValueError("mcp_contract_mismatch")
            yield resource["digest"], server


def catalog_servers(catalog):
    """Inspect installation bytes only. Opening Settings never starts a plugin or contacts its server."""
    result = {}
    for package in catalog["packages"]:
        values = result[package["name"]] = []
        for _, server in _servers(package):
            transport = server["transport"]
            ref = transport.get("bearerCredentialRef")
            values.append({
                "id": server["id"], "modelContractDigest": server.get("modelContractDigest"),
                "transport": {"type": transport["type"], "endpoint": transport.get("url")},
                "auth": {"type": "bearer" if ref else "none", "credentialRef": ref},
                "startupTimeoutMs": server["startupTimeoutMs"], "toolTimeoutMs": server["toolTimeoutMs"],
                "tools": server.get("tools", []), "toolDiscovery": server.get("toolDiscovery"),
            })
    return result


def _credential(run, plugin, server):
    if ref := server["transport"].get("bearerCredentialRef"):
        return credential_for_workspace(run.workspace_id, plugin, ref, lock=True)
    return None


def _binding(plugin, digest, server, credential):
    return dict(plugin=plugin, resourceDigest=digest, server=server["id"],
                credentialId=credential.pk if credential else None,
                credentialVersion=credential.version if credential else None)


def signed_mcp_packages(run, plugin=None):
    packages = run.authorization.payload["pluginActivation"]["packages"]
    return {p["name"]: p for p in packages if p["mcpServers"] and (plugin is None or p["name"] == plugin)}


def _bindings(run, plugin=None):
    signed = signed_mcp_packages(run, plugin)
    if not signed:
        return
    # Recheck just the signed packages in use. An unrelated installation can
    # disappear without invalidating the whole run's authorization.
    enabled = run.workspace.pluginEnablements.filter(pluginName__in=signed).values("pluginName")
    current = dict(run.workspace.plugin_installations.filter(plugin_name__in=enabled)
                   .values_list("plugin_name", "package"))
    for name, package in signed.items():
        if current.get(name) != package:
            continue
        for digest, server in _servers(package):
            if server["transport"]["type"] != "streamableHttp":
                continue
            try:
                credential = _credential(run, package["name"], server)
            except McpBearerCredential.DoesNotExist:
                continue
            yield _binding(package["name"], digest, server, credential), server, credential


def _resolve(run, tool):
    for binding, server, credential in _bindings(run, tool["plugin"]):
        if binding.items() <= tool.items():
            return server, credential
    raise McpToolError("chat_tool_denied")


def recheck_mcp(run, tool):
    _resolve(run, tool)


def _request(lease, binding, action, timeout, before_dispatch=None):
    phase = "waiting"

    @model_database_operation
    def prepare():
        nonlocal phase
        phase = "checking"
        with guard_workspace_run(lease) as run:
            server, credential = _resolve(run, binding)
            if action["kind"] == "call":
                # A pinned server must still match every declaration. With an open
                # directory only the selected contract was bound to the model call.
                expected = server.get("tools") or [binding]
                action.update(pinned="toolDiscovery" not in server, directory=[
                    {"name": t["sourceName"], "inputSchema": t["inputSchema"], "description": t["description"]}
                    for t in expected
                ])
            request = {"baseUrl": server["transport"]["url"], "action": action}
            if credential:
                try:
                    request["apiKey"] = validate_bearer_token(decrypt_credential_secret(credential.encrypted_secret))
                except ValueError:
                    raise McpToolError("chat_tool_denied") from None
                McpCredentialAuditEvent.objects.create(
                    credential_id=credential.pk, plugin_name=credential.plugin_name,
                    credential_ref=credential.credential_ref, display_name=credential.display_name,
                    action="resolved", actor=run.user,
                )
        phase = "waiting"
        return request

    @model_database_operation
    def authorize():
        nonlocal phase
        phase = "checking"
        with guard_workspace_run(lease) as run:
            recheck_mcp(run, binding)
            if before_dispatch is not None:
                before_dispatch(run)
        phase = "dispatched"

    release_model_connection()
    try:
        reply = model_background._call("mcp", timeout / 1000, prepare, before_dispatch=authorize)
    except (ModelProviderError, TimeoutError):
        # A local guard failure must stop the run, even if the check timed out.
        if phase == "checking":
            raise
        reply = {}
    if action["kind"] == "lookup" and not isinstance(reply.get("result"), str):
        raise McpToolError("chat_tool_outcome_unknown")
    if reply.get("failure") == "denied":
        raise McpToolError("chat_tool_denied")
    if reply.get("failure") == "failed":
        raise McpToolError("chat_tool_failed")
    if action["kind"] == "list" and isinstance(reply.get("tools"), list):
        return reply["tools"]
    if isinstance(reply.get("result"), str):
        return reply["result"]
    if phase == "dispatched":
        raise McpToolError("chat_tool_outcome_unknown")
    raise McpToolError("chat_tool_failed")


def load_mcp_tools(lease, on_discovery=None):
    with guard_workspace_run(lease) as run:
        bindings = [(b, server) for b, server, _ in _bindings(run)]
    dynamic = [(binding, server) for binding, server in bindings if server.get("toolDiscovery")]
    if dynamic:
        if on_discovery is not None:
            on_discovery()
        release_model_connection()
    if len(dynamic) > 1:
        with ThreadPoolExecutor(max_workers=2) as pool:
            catalogs = list(pool.map(lambda pair: _discover(lease, *pair), dynamic))
    else:
        catalogs = [_discover(lease, *pair) for pair in dynamic]

    discovered = iter(catalogs)
    result = {}
    for binding, server in bindings:
        tools = next(discovered) if server.get("toolDiscovery") else server["tools"]
        for tool in tools:
            if tool["name"] in result:
                raise ValueError("mcp_tool_collision")
            result[tool["name"]] = {**binding, **tool, "timeout": server["toolTimeoutMs"]}
    return result


def _discover(lease, binding, server):
    policy = server["toolDiscovery"]
    try:
        items = _request(lease, binding, {"kind": "list"}, server["startupTimeoutMs"])
    except McpToolError:
        return []
    try:
        tools = [
            {"name": policy["namePrefix"] + "_" + item["name"], "sourceName": item["name"],
             "inputSchema": item["inputSchema"], "description": item["description"],
             "scopes": policy["scopes"], "concurrencySafe": policy["concurrencySafe"]}
            for item in sorted(items, key=lambda t: t["name"])
        ]
        _validate_tools(tools)
    except (KeyError, TypeError, ValueError):
        return []
    return tools


def invoke_mcp(lease, tool, args, operation_id, *, recover=False, before_dispatch=None):
    if not Draft202012Validator(tool["inputSchema"]).is_valid(args):
        raise McpToolError("chat_tool_failed")
    action = {"kind": "lookup", "operationId": operation_id}
    if not recover:
        action.update(kind="call", name=tool["sourceName"], arguments=args)
    try:
        return _request(lease, tool, action, tool["timeout"], before_dispatch)
    except McpToolError as error:
        if recover or str(error) != "chat_tool_outcome_unknown":
            raise
        # The original call may have committed even if authorization to read
        # its receipt has since been revoked. Never report a safe-to-retry denial.
        try:
            return invoke_mcp(lease, tool, args, operation_id, recover=True)
        except McpToolError:
            raise error from None
