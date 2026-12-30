"""Canonical material search and read shared by MCP and Web tool callers."""

from .material_access import binding_requests_for_refs
from .material_contract import KnowledgeError, MAX_READ_LINES
from .material_delivery import continue_read, save_pending_read_response, save_read_response, save_search_response
from .material_operations import create_operations
from .material_reads import bind_read_window, read_bound_window
from .material_receipts import authorize_call


def dispatch_material(authorize, access, call_id, call, name, arguments):
    if name == "read_material" and arguments.get("delivery") == "execution_file":
        # Only the Host can confirm installation in the execution environment.
        raise KnowledgeError("material_execution_delivery_requires_host", 409)
    if name == "search_materials":
        from .material_library_search import search_library_materials

        def refresh():
            fresh = authorize()
            if authorize_call(fresh, call_id, name, arguments).pk != call.pk:
                raise KnowledgeError("material_search_refresh_required")
            return fresh, call.pk

        search = search_library_materials(access, refresh if call is not None else None, **arguments)
        return save_search_response(access, call, search)
    if name == "read_material":
        return _read_material(access, call, arguments)
    raise ValueError("unknown_tool")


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
