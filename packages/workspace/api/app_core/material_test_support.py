"""Exercise the material domain with a persisted run and optional recorded tool call."""

from .material_access import authorize_context
from .material_delivery import replay_response
from .material_discovery import list_materials
from .material_operations import operation_result
from .material_receipts import CITABLE_TOOLS, authorize_call, persist_receipt, replay_receipt
from .material_tools import dispatch_material


def processing_specification():
    return {
        "schema": "knowledge.processing_specification.v1", "processorId": "centaeris.document.cpu",
        "processorVersion": "1.0.0", "executionImageDigest": "sha256:" + "1" * 64,
        "modelDigests": {"PP-OCRv6_small_det": "sha256:" + "2" * 64, "PP-OCRv6_small_rec": "sha256:" + "3" * 64},
        "options": {"renderDpi": 220, "maxInputBytes": 64 * 1024 * 1024, "maxRenderedPixelsPerPage": 16000000, "maxOutputBytes": 256 * 1024 * 1024},
    }


def execute_tool(context, name, arguments, call_id=None):
    access = authorize_context(context)
    call = authorize_call(access, call_id, name, arguments) if call_id is not None or access.child else None
    result = replay_response(access, call) if name in CITABLE_TOOLS else None
    if result is not None:
        receipt = replay_receipt(access, call)
        if receipt is not None:
            return receipt
    elif name in {"get_operation", "cancel_operation"}:
        result = operation_result(access, arguments["operation_id"], cancel=name == "cancel_operation")
    elif name == "list_materials":
        result = list_materials(access, scope=arguments.get("scope", "all"), query=arguments.get("query"),
                                folder=arguments.get("folder"), cursor=arguments.get("cursor"), limit=arguments.get("limit", 50))
    else:
        result = dispatch_material(lambda: authorize_context(context), access, call_id, call, name, arguments)
    if access.child:
        authorize_context(context)
    return persist_receipt(access, call, name, result) if call is not None else result
