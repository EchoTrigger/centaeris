"""Construct bounded evidence from authorized, integrity-verified materials.

This module performs no authorization, database lookup, storage read or citation
publication. Callers supply a current authorized binding and verified canonical
text and validated pagination arguments. Existing response field names remain
unchanged during the MCP migration.
"""

from datetime import UTC, datetime

from .material_context import require_context
from .material_contract import (
    BoundInput,
    KnowledgeError,
    MAX_READ_BYTES,
    sha256_bytes,
)


def read_evidence(content: str, bound: BoundInput, representation, offset: int, limit: int, *,
                  full_window: bool, start_byte: int, total_lines: int, partial: bool) -> dict:
    lines = _canonical_lines(content, keepends=full_window)
    selected = []
    output_bytes = 0
    truncated_by = "bytes" if partial else "lines"
    first_line_exceeds_limit = False
    for line in lines:
        encoded = line.encode("utf-8")
        next_bytes = output_bytes + (1 if selected else 0) + len(encoded)
        if not full_window and next_bytes > MAX_READ_BYTES:
            truncated_by = "bytes"
            first_line_exceeds_limit = not selected
            break
        selected.append(line)
        output_bytes = next_bytes
    end_offset = offset + len(selected)
    truncated = (partial and full_window) or end_offset < total_lines
    if not truncated:
        truncated_by = None
        first_line_exceeds_limit = False
    selected_text = ("" if full_window else "\n").join(selected)
    output_bytes = len(selected_text.encode("utf-8"))
    locator = None
    if selected_text:
        # Keep a terminal LF in the source span even when the caller omits it.
        end_byte = start_byte + output_bytes
        if not full_window and content[len(selected_text):].startswith("\n"):
            end_byte += 1
        locator = {
            "kind": "textSpan", "startByte": start_byte, "endByte": end_byte,
            "startLine": offset + 1, "endLine": end_offset,
        }
    ranges = (page[:3] for page in representation.canonicalIndex.pages)
    page_start, page_end = pages_for_span(ranges, locator["startByte"], locator["endByte"]) if locator else (None, None)
    if locator is not None:
        locator["pageStart"] = page_start
        locator["pageEnd"] = page_end
    return {
        "schema": "file_read_result.v1",
        "path": bound.resolved["virtualPath"],
        "startLine": offset + 1,
        "endLine": end_offset,
        "totalLines": total_lines,
        "totalBytes": representation.canonicalTextSizeBytes,
        "outputBytes": output_bytes,
        "maxLines": limit,
        "maxBytes": MAX_READ_BYTES,
        "truncated": truncated,
        "truncatedBy": truncated_by,
        "firstLineExceedsLimit": first_line_exceeds_limit,
        "nextOffset": end_offset if truncated and not first_line_exceeds_limit else None,
        "fileHash": representation.canonicalTextSha256,
        "content": selected_text,
        "inputRef": bound.resolved["inputRef"],
        "displayName": bound.resolved["displayName"],
        "ownerRef": bound.resolved["objectRef"],
        "ownerKind": bound.resolved["ownerKind"],
        "evidenceKind": bound.resolved["evidenceKind"],
        "ownerSha256": bound.resolved["sha256"],
        "ownerGeneration": bound.input_identity["generation"],
        "representationId": representation.representationId,
        "specDigest": representation.processingSpecification_id,
        "locator": locator,
        "evidenceSha256": sha256_bytes(selected_text.encode("utf-8")),
        "citationAllowed": bound.resolved["citationAllowed"] and bool(selected_text),
        "pageStart": page_start,
        "pageEnd": page_end,
        "documentRoute": "knowledgeDerived",
        "documentUsedOcr": any(page[3] == "ppOcrV6Small" for page in representation.canonicalIndex.pages),
    }


def search_evidence(segment, bound: BoundInput, representation, score: int) -> dict:
    require_context(segment)
    content = segment.canonicalSpanText if segment.canonicalSpanText is not None else segment.boundedText
    locator = dict(segment.locator)
    locator["endByte"] = locator["startByte"] + len(content.encode("utf-8"))
    locator["endLine"] = locator["startLine"] + content.count("\n") - int(content.endswith("\n"))
    if not content:
        raise KnowledgeError("material_search_evidence_unavailable")
    return {
        "segmentId": segment.segmentId,
        **({"contextSpans": segment.contextSpans} if segment.contextSpans else {}),
        "inputRef": bound.resolved["inputRef"],
        "displayName": bound.resolved["displayName"],
        "ownerRef": bound.resolved["objectRef"],
        "ownerKind": bound.resolved["ownerKind"],
        "evidenceKind": bound.resolved["evidenceKind"],
        "ownerSha256": bound.resolved["sha256"],
        "ownerGeneration": bound.input_identity["generation"],
        "representationId": segment.representation_id,
        "specDigest": representation.processingSpecification_id,
        "locator": locator,
        "evidenceSha256": sha256_bytes(content.encode("utf-8")),
        "citationAllowed": bound.resolved["citationAllowed"] and bool(content),
        "score": score,
        "content": content,
        "updatedAt": owner_updated_at(bound.owner).isoformat(),
    }


def _canonical_lines(content, *, keepends):
    if not content:
        return []
    parts = content.split("\n")
    if keepends:
        return [line + "\n" for line in parts[:-1]] + ([parts[-1]] if parts[-1] else [])
    return parts if parts[-1] else parts[:-1]


def pages_for_span(page_ranges, start_byte, end_byte):
    pages = [number for start, end, number in page_ranges if max(start, start_byte) < min(end, end_byte)]
    return (min(pages), max(pages)) if pages else (None, None)


def owner_updated_at(owner) -> datetime:
    value = getattr(owner, "updatedAt", None) or getattr(owner, "publishedAt", None) or owner.createdAt
    return value.astimezone(UTC)
