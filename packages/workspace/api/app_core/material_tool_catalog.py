"""Published first-party material tool contracts and their wire identity."""

import hashlib
import json

from jsonschema import Draft202012Validator, validators
import mcp_types as types

from .material_contract import MATERIAL_SCOPES


def _schema(properties, required=()):
    return {"type": "object", "properties": properties, "required": list(required), "additionalProperties": False}


def _variants(*variants):
    properties = {name: field for variant in variants for name, field in variant["properties"].items()}
    return {**_schema(properties), "oneOf": list(variants)}


_INPUT_REF = {"type": "string", "minLength": 1, "maxLength": 1024}
_REPRESENTATION_ID = {"type": "string", "pattern": "^representation:sha256:[0-9a-f]{64}$"}
_CURSOR = {"type": "string", "minLength": 1, "maxLength": 32768}
_CITATION_GUIDANCE = (
    "Place [[cite:S201]] or [[cite:S201,S305]] immediately after each supported claim in prose. "
    "In numberedContent each [S...] labels the following sentence. For example [S100100] means "
    "cite that sentence with [[cite:S100100]]. Never cite [context] text. For plain content use its citationRef. "
    "Select only the sentences supporting that claim, including any restrictions. "
    "Use only citationRef values or sentence references returned this run. Never invent refs, "
    "expose internal IDs or put citations in code."
)


TOOLS = (
    types.Tool(name="list_materials", description=(
        "List authorized material metadata. The default scope (all) includes attachments, personal library items "
        "and readable files from shared sources selected for this run. Omit folder to discover shared files. "
        "Use scope=shared, scope=library or scope=attached to narrow the list. query filters names only. "
        "Pass nextCursor as cursor with the same filters to continue."
    ), inputSchema=_schema({
        "scope": {"enum": list(MATERIAL_SCOPES)},
        "query": {"type": "string", "minLength": 1, "maxLength": 2048},
        "folder": {"type": "string", "maxLength": 64},
        "cursor": {"type": "string", "minLength": 1, "maxLength": 4096},
        "limit": {"type": "integer", "minimum": 1, "maximum": 100},
    })),
    types.Tool(name="read_material", description=(
        "Read canonical text from one authorized input_ref. Optionally pin representation_id and choose "
        "start_line (1-based) and max_lines. Continue with the returned page.nextCursor as cursor. "
        "If preparation is pending, check the operation and retry. To install the original into the execution "
        "environment, use only input_ref and delivery=execution_file. "
        f"{_CITATION_GUIDANCE}"
    ), inputSchema=_variants(
        _schema({"input_ref": _INPUT_REF, "representation_id": _REPRESENTATION_ID,
                 "start_line": {"type": "integer", "minimum": 1},
                 "max_lines": {"type": "integer", "minimum": 1, "maximum": 2000}}, ("input_ref",)),
        _schema({"cursor": _CURSOR}, ("cursor",)),
        _schema({"input_ref": _INPUT_REF, "delivery": {"const": "execution_file"}}, ("input_ref", "delivery")),
    )),
    types.Tool(name="search_materials", description=(
        "Search authorized canonical text. Omit scope for all authorized materials, choose library, attached, or "
        "shared, or select exact input_refs. Check coverage before interpreting an empty page. Continue ranked hits "
        "with only cursor from page.nextCursor. Continue material preparation with only processing_cursor from "
        "preparation.nextCursor. Optional contextSpans locate preceding headings and table headers. "
        "Use a hit's readMaterial arguments "
        f"only if you need more context. {_CITATION_GUIDANCE}"
    ), inputSchema=_variants(
        {**_schema({
            "query": {"type": "string", "minLength": 1, "maxLength": 2048},
            "scope": {"enum": list(MATERIAL_SCOPES)},
            "input_refs": {"type": "array", "items": _INPUT_REF, "uniqueItems": True, "maxItems": 128},
            "ranking": {"enum": ["relevance", "recent"]},
            "limit": {"type": "integer", "minimum": 1, "maximum": 20},
        }, ("query",)), "not": {"required": ["scope", "input_refs"]}},
        _schema({"cursor": _CURSOR}, ("cursor",)),
        _schema({"processing_cursor": _CURSOR}, ("processing_cursor",)),
    )),
    types.Tool(name="get_operation", description="Get the durable status of a material operation owned by this run. Completed means read/search can be retried.", inputSchema=_schema({"operation_id": {"type": "string", "minLength": 1, "maxLength": 96}}, ("operation_id",))),
    types.Tool(name="cancel_operation", description="Cancel this run's material operation. This detaches its wait and does not stop shared background processing or delete its result.", inputSchema=_schema({"operation_id": {"type": "string", "minLength": 1, "maxLength": 96}}, ("operation_id",))),
)
_ToolValidator = validators.extend(Draft202012Validator, type_checker=Draft202012Validator.TYPE_CHECKER.redefine(
    "integer", lambda _checker, value: type(value) is int,
))
VALIDATORS = {tool.name: _ToolValidator(tool.input_schema) for tool in TOOLS}

MATERIAL_TOOL_CATALOG_HEADER = "X-Workspace-Material-Catalog"
MATERIAL_TOOL_CATALOG_DIGEST = "sha256:" + hashlib.sha256(json.dumps(
    [tool.model_dump(mode="json", by_alias=True, exclude_none=True) for tool in TOOLS],
    ensure_ascii=False, sort_keys=True, separators=(",", ":"),
).encode("utf-8")).hexdigest()
