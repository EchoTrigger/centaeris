"""First-party, stateless material MCP transport; no plugin or runtime semantics."""

import json
from contextlib import asynccontextmanager
from contextvars import ContextVar

from asgiref.sync import sync_to_async
from django.conf import settings
from django.db import connections
from jsonschema import ValidationError
from mcp import types
from mcp.server import Server
from mcp.server.transport_security import TransportSecuritySettings
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Mount

from .material_access import binding_requests_for_refs
from .material_contract import KnowledgeError, MAX_READ_LINES
from .material_tool_catalog import TOOLS, VALIDATORS
from .material_reads import bind_read_window, read_bound_window
from .material_delivery import (
    continue_read, replay_response, save_pending_read_response, save_read_response, save_search_response,
)
from .material_operations import create_operations, operation_result
from .material_receipts import CITABLE_TOOLS, authorize_call, persist_receipt, replay_receipt
from .platform_mcp_auth import CredentialRejected, authorize_context, verify_credential


request_context = ContextVar("platform_mcp_context", default=None)
request_call_id = ContextVar("platform_mcp_call_id", default=None)


def _database_call(function, *args):
    """MCP bypasses Django's request signals; own the connection cleanup here.

    Respect a caller-owned transaction (for embedded calls) rather than closing
    its connection. HTTP service calls run outside an atomic block.
    """
    def clean_connections():
        for connection in connections.all(initialized_only=True):
            if not connection.in_atomic_block:
                connection.close_if_unusable_or_obsolete()

    clean_connections()
    try:
        return function(*args)
    finally:
        clean_connections()


def execute_tool(context, name, arguments):
    access = authorize_context(context)
    call_id = request_call_id.get()
    call = authorize_call(access, call_id, name, arguments) if call_id is not None or getattr(access, "child", None) else None
    if name in CITABLE_TOOLS and (result := replay_response(access, call)) is not None:
        receipt = replay_receipt(access, call)
        if receipt is not None:
            if getattr(access, "child", None):
                authorize_context(context)
            return receipt
    else:
        result = _dispatch_tool(context, access, call_id, call, name, arguments)
    if getattr(access, "child", None):
        authorize_context(context)
    return persist_receipt(access, call, name, result) if call is not None else result


def _dispatch_tool(context, access, call_id, call, name, arguments):
    if name in {"get_operation", "cancel_operation"}:
        return operation_result(access, arguments["operation_id"], cancel=name == "cancel_operation")
    if name == "list_materials":
        from .material_discovery import list_materials
        return list_materials(access, scope=arguments.get("scope", "all"), query=arguments.get("query"),
                              folder=arguments.get("folder"), cursor=arguments.get("cursor"), limit=arguments.get("limit", 50))
    if name == "read_material" and arguments.get("delivery") == "execution_file":
        # Only the Host can confirm installation in the execution environment.
        raise KnowledgeError("material_execution_delivery_requires_host", 409)
    if name == "search_materials":
        from .material_library_search import search_library_materials

        def refresh():
            fresh = authorize_context(context)
            if authorize_call(fresh, call_id, name, arguments).pk != call.pk:
                raise KnowledgeError("material_search_refresh_required")
            return fresh, call.pk

        search = search_library_materials(access, refresh if call is not None else None, **arguments)
        result = save_search_response(access, call, search)
    elif name == "read_material":
        result = _read_material(access, call, arguments)
    else:
        raise ValueError("unknown_tool")
    return result


def _read_material(access, call, arguments):
    if "cursor" in arguments:
        return continue_read(access, call, arguments["cursor"])
    ref = arguments["input_ref"]
    representation = arguments.get("representation_id")
    binding = ({"inputRef": ref, "representationId": representation} if representation is not None
               else binding_requests_for_refs(access, [ref])[0])
    bound, representation = bind_read_window(access, binding)
    if representation is None:
        missing = [binding]
        return save_pending_read_response(access, call, missing, create_operations(access, missing))
    window = read_bound_window(access, bound, representation, arguments.get("start_line", 1) - 1,
                               arguments.get("max_lines", MAX_READ_LINES))
    return save_read_response(access, call, window)


async def _list_tools(context, params):
    return types.ListToolsResult(tools=list(TOOLS))


def _argument_error(error):
    # Only the published schema may supply field names and choices.
    path = error.absolute_schema_path
    if len(path) == 3 and path[0] == "properties":
        if path[2] == "enum":
            return f"{path[1]} must be one of {', '.join(error.validator_value)}."
        if path[2] == "const":
            return f"{path[1]} must be {error.validator_value}."
    return "platform_mcp_tool_rejected"


async def _call_tool(context, params):
    try:
        validator = VALIDATORS.get(params.name)
        if validator is None:
            raise ValueError("unknown_tool")
        arguments = params.arguments if params.arguments is not None else {}
        try:
            validator.validate(arguments)
        except ValidationError as error:
            return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=_argument_error(error))])
        trusted = request_context.get()
        if trusted is None:
            raise CredentialRejected()
        # A provider wait must not block the shared thread-sensitive MCP executor.
        external = params.name == "search_materials" and settings.MATERIAL_BM25_ENABLED
        result = await sync_to_async(_database_call, thread_sensitive=not external)(
            execute_tool, trusted, params.name, arguments)
        return types.CallToolResult(content=[], structuredContent=result)
    except (ValidationError, ValueError, KnowledgeError) as error:
        # Never serialize validator instances, token claims, paths or model values.
        code = error.code if isinstance(error, KnowledgeError) else "platform_mcp_tool_rejected"
        return types.CallToolResult(isError=True, content=[types.TextContent(type="text", text=code)])


class ScopedAuthentication:
    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        headers = scope.get("headers", [])
        tokens = [value for key, value in headers if key.lower() == b"authorization"]
        call_ids = [value for key, value in headers if key.lower() == b"x-workspace-tool-call-id"]
        try:
            if len(call_ids) > 1 or (call_ids and not 0 < len(call_ids[0]) <= 160):
                raise CredentialRejected()
            call_id = call_ids[0].decode("ascii") if call_ids else None
            if len(tokens) != 1 or any(key.lower() == b"origin" for key, _ in headers) or not tokens[0].startswith(b"Bearer "):
                raise CredentialRejected()
            context = await sync_to_async(_database_call, thread_sensitive=True)(verify_credential, tokens[0][7:].decode("ascii"))
        except (CredentialRejected, UnicodeDecodeError):
            return await JSONResponse({"error": "unauthorized"}, status_code=401, headers={"Cache-Control": "no-store", "WWW-Authenticate": "Bearer"})(scope, receive, send)
        marker = request_context.set(context)
        call_marker = request_call_id.set(call_id)
        async def send_private(message):
            if message["type"] == "http.response.start":
                message = {**message, "headers": [(key, value) for key, value in message.get("headers", []) if key.lower() != b"cache-control"] + [(b"cache-control", b"no-store")]}
            await send(message)
        try:
            await self.app(scope, receive, send_private)
        finally:
            request_call_id.reset(call_marker)
            request_context.reset(marker)


def create_mcp_app():
    server = Server("centaeris-workspace", version="0.1.0", on_list_tools=_list_tools, on_call_tool=_call_tool)
    # Separate explicit allowlist: never inherit Django's possible wildcard.
    hosts = getattr(settings, "PLATFORM_MCP_ALLOWED_HOSTS", ["localhost", "127.0.0.1"])
    if not hosts or any(not host or "*" in host or "/" in host for host in hosts):
        raise ValueError("PLATFORM_MCP_ALLOWED_HOSTS requires exact hostnames")
    transport = server.streamable_http_app(
        streamable_http_path="/internal/mcp", stateless_http=True, json_response=True,
        max_request_body_size=64 * 1024,
        transport_security=TransportSecuritySettings(allowed_hosts=[value for host in hosts for value in (host, f"{host}:*")], allowed_origins=[]),
    )

    @asynccontextmanager
    async def lifespan(app):
        async with transport.router.lifespan_context(transport):
            yield

    return Starlette(routes=[Mount("/", app=ScopedAuthentication(transport))], lifespan=lifespan)
