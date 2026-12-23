"""Shared Workspace read orchestration over a freshly authorized scope.

HTTP and MCP adapters must obtain MaterialAccess for each request before calling
these operations. They cannot grant access by supplying model-controlled IDs.
Transport envelopes are constructed by the caller; evidence semantics live here
and in material_evidence. Processing jobs and citation persistence are separate.
"""

from django.db.models import JSONField
from django.db.models.expressions import RawSQL

from . import material_access, material_evidence
from .material_access import MaterialAccess
from .material_contract import BoundInput, KnowledgeError, MAX_READ_LINES
from .material_identity import require_representation_input
from .material_windows import read_line_window
from .models import DerivedRepresentation


def read_materials(access: MaterialAccess, input_bindings: list, *, offset=None, limit=None, full_window=False) -> dict:
    inputs = material_access.bind_inputs(
        access.agent_run, access.authorization_digest, input_bindings, access.spec_digest, authority_only=True,
    )
    if not 1 <= len(inputs) <= 4:
        raise KnowledgeError("knowledge_read_inputs_invalid", 400)
    if len(inputs) > 1 and (offset is not None or limit is not None):
        raise KnowledgeError("knowledge_read_batch_pagination_invalid", 400)
    if offset is not None and (isinstance(offset, bool) or not isinstance(offset, int) or offset < 0):
        raise KnowledgeError("knowledge_read_offset_invalid", 400)
    if limit is not None and (
        isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_READ_LINES
    ):
        raise KnowledgeError("knowledge_read_limit_invalid", 400)
    representations, missing = _representations(inputs, access.spec_digest)
    if missing:
        return {"disposition": "pending", "missing": missing}
    items = [
        _read_representation(item, representation, offset or 0, limit or MAX_READ_LINES, full_window=full_window)
        for item, representation in zip(inputs, representations, strict=True)
    ]
    return {
        "disposition": "ready",
        "items": items,
        "processingSpecification": access.processing_specification,
    }


def _representations(inputs: list[BoundInput], spec_digest: str):
    # The manifest also holds a full copy of every page and its OCR spans.
    pages = RawSQL("""
        SELECT COALESCE(jsonb_agg(jsonb_build_array(
            page->'canonicalStartByte', page->'canonicalEndByte',
            page->'pageText'->'page', page->'pageText'->'route'
        ) ORDER BY ordinal), '[]'::jsonb)
        FROM jsonb_array_elements(manifest->'pages') WITH ORDINALITY AS entries(page, ordinal)
    """, (), output_field=JSONField())
    by_id = DerivedRepresentation.objects.filter(processingSpecification_id=spec_digest).defer(
        "manifest",
    ).annotate(read_pages=pages).in_bulk([item.representation_id for item in inputs], field_name="representationId")
    representations = []
    missing = []
    for item in inputs:
        representation = by_id.get(item.representation_id)
        if representation is None:
            missing.append(
                {"inputRef": item.resolved["inputRef"], "representationId": item.representation_id}
            )
        else:
            require_representation_input(representation, item)
        representations.append(representation)
    return representations, missing


def bind_read_window(access, binding):
    bound, = material_access.bind_inputs(
        access.agent_run, access.authorization_digest, [binding], access.spec_digest, authority_only=True,
    )
    representation, = _representations([bound], access.spec_digest)[0]
    return bound, representation


def read_bound_window(access, bound, representation, offset, limit, *, start_byte=None, through_line=None):
    through_line = through_line if through_line is not None else offset + limit
    item = _read_representation(bound, representation, offset, through_line - offset,
                                full_window=True, start_byte=start_byte)
    item["maxLines"] = limit
    window = {"item": item, "specification": access.processing_specification,
              "pageRanges": [page[:3] for page in representation.read_pages]}
    if item["truncatedBy"] == "bytes":
        window["continueThroughLine"] = through_line
    return window


def _read_representation(bound: BoundInput, representation, offset: int, limit: int, *,
                         full_window=False, start_byte=None) -> dict:
    text, start, total, partial = read_line_window(
        representation, offset, limit, start_byte=start_byte, keepends=full_window,
    )
    return material_evidence.read_evidence(
        text, bound, representation, offset, limit, full_window=full_window,
        start_byte=start, total_lines=total, partial=partial,
    )
