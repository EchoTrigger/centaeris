"""Validate Workspace transcript wire data independently of its transport."""
import json

from .transcript_contract import valid_transcript_block_structure, valid_transcript_structure


class TranscriptRuntimeError(RuntimeError):
    def __init__(self, payload: dict):
        super().__init__(payload.get("error", "transcript_runtime_request_failed"))
        self.payload = payload


TRANSCRIPT_PAGE_MAX_BLOCKS = 128


TRANSCRIPT_PAGE_MAX_INLINE_BYTES = 64 * 1024


TRANSCRIPT_PAGE_MAX_SERIALIZED_BYTES = 4 * TRANSCRIPT_PAGE_MAX_INLINE_BYTES


TRANSCRIPT_PATCH_PAGE_MAX_PATCHES = TRANSCRIPT_PAGE_MAX_BLOCKS


TRANSCRIPT_PATCH_MAX_CHANGES = TRANSCRIPT_PAGE_MAX_BLOCKS


TRANSCRIPT_PATCH_MAX_SERIALIZED_BYTES = TRANSCRIPT_PAGE_MAX_SERIALIZED_BYTES


TRANSCRIPT_PATCH_PAGE_MAX_SERIALIZED_BYTES = 2 * TRANSCRIPT_PATCH_MAX_SERIALIZED_BYTES


WORKSPACE_TRANSCRIPT_STREAM_ID = "workspace-transcript.v1"


def validate_transcript_content_range(result: dict, body: dict) -> dict:
    if (not valid_transcript_structure("content", result)
        or result.get("schema") != "transcript.content.range.v1"
        or any(result.get(key) != body.get(key) for key in
               ("sessionId", "projectionVersion", "projectionGeneration", "refId", "revision", "byteLength"))
        or result.get("startOffset") != body.get("offset")
        or not _canonical_decimal_u64(result.get("endOffset"))
    ):
        raise RuntimeError("transcript_content_response_invalid")
    start, end, length = int(result["startOffset"]), int(result["endOffset"]), int(result["byteLength"])
    if (not start <= end <= length
        or end - start != len(result["content"].encode("utf-8"))
        or end - start > body["maxBytes"]
        or (end == start and end < length)
        or result["hasMore"] != (end < length)):
        raise RuntimeError("transcript_content_response_invalid")
    return result


def validate_transcript_page(result: dict, body: dict) -> dict:
    if (
        not valid_transcript_structure("page", result)
        or result.get("schema") != "transcript.page.v1"
        or result.get("sessionId") != body.get("sessionId")
        or result.get("projectionVersion") != body.get("projectionVersion")
        or (
            body.get("projectionGeneration") is not None
            and result.get("projectionGeneration") != body.get("projectionGeneration")
        )
        or result.get("sourceHighWater") != body.get("sourceHighWater")
        or not _valid_transcript_page_content(result)
    ):
        raise RuntimeError("transcript_page_response_invalid")
    return result


def validate_transcript_patches(result: dict, body: dict) -> dict:
    if (
        not valid_transcript_structure("patches", result)
        or result.get("schema") != "transcript.patch.page.v1"
        or result.get("sessionId") != body.get("sessionId")
        or result.get("projectionVersion") != body.get("projectionVersion")
        or result.get("projectionGeneration") != body.get("projectionGeneration")
        or result.get("throughSourceHighWater") != body.get("throughSourceHighWater")
        or not _valid_transcript_patch_content(result, body)
    ):
        raise RuntimeError("transcript_patch_response_invalid")
    return result


def _validate_transcript_conflict(payload: dict, request_body: dict) -> dict | None:
    if valid_transcript_structure("error", payload) and payload["error"] in {
        "transcript_content_unavailable", "transcript_view_invalidated"
    }:
        return payload
    if (not valid_transcript_structure("projectionNotReady", payload)
        or payload["error"] != "transcript_projection_not_ready"):
        return None
    generation = payload.get("projectionGeneration")
    requested_generation = request_body.get("projectionGeneration")
    source_high_water = payload.get("sourceHighWater")
    projected_high_water = payload.get("projectedHighWater")
    if (
        not generation
        or (
            requested_generation is not None
            and generation != requested_generation
        )
        or source_high_water
        not in {
            request_body.get("sourceHighWater"),
            request_body.get("throughSourceHighWater"),
        }
        or not _canonical_decimal_u64(source_high_water)
        or not _canonical_decimal_u64(projected_high_water)
        or int(projected_high_water) >= int(source_high_water)
    ):
        return None
    return payload


def _canonical_decimal_u64(value: object) -> bool:
    return (
        isinstance(value, str)
        and value.isascii()
        and value.isdigit()
        and (value == "0" or not value.startswith("0"))
        and len(value) <= 20
        and int(value) <= 18_446_744_073_709_551_615
    )


def _valid_transcript_page_content(page: dict) -> bool:
    if (
        len(json.dumps(page, separators=(",", ":")).encode())
        > TRANSCRIPT_PAGE_MAX_SERIALIZED_BYTES
    ):
        return False
    high_water = page.get("sourceHighWater")
    if not _canonical_decimal_u64(high_water):
        return False
    blocks = page.get("blocks")
    if len(blocks) > TRANSCRIPT_PAGE_MAX_BLOCKS or not all(
        _valid_transcript_block(block) for block in blocks
    ):
        return False
    orders = [_transcript_block_order(block) for block in blocks]
    if any(order is None or order[0] > int(high_water) for order in orders):
        return False
    if any(left >= right for left, right in zip(orders, orders[1:])):
        return False
    if len({block["blockId"] for block in blocks}) != len(blocks):
        return False
    if (
        sum(_transcript_inline_bytes(block) for block in blocks)
        > TRANSCRIPT_PAGE_MAX_INLINE_BYTES
    ):
        return False
    if page.get("hasOlder") != (page.get("olderCursor") is not None):
        return False
    cursors = page.get("resumeCursors")
    if high_water == "0":
        return cursors == []
    return (
        len(cursors) == 1
        and cursors[0].get("streamId") == WORKSPACE_TRANSCRIPT_STREAM_ID
        and _canonical_decimal_u64(cursors[0].get("cursor"))
        and int(cursors[0]["cursor"]) <= int(high_water)
    )


def _valid_transcript_patch_content(page: dict, request: dict) -> bool:
    if (
        len(json.dumps(page, separators=(",", ":")).encode())
        > TRANSCRIPT_PATCH_PAGE_MAX_SERIALIZED_BYTES
    ):
        return False
    through = page.get("throughSourceHighWater")
    next_water = page.get("nextSourceHighWater")
    after = request.get("afterSourceHighWater")
    if (
        not _canonical_decimal_u64(through)
        or not _canonical_decimal_u64(next_water)
        or not _canonical_decimal_u64(after)
        or int(next_water) < int(after)
    ):
        return False
    patches = page.get("patches")
    if len(patches) > TRANSCRIPT_PATCH_PAGE_MAX_PATCHES:
        return False
    previous = int(after)
    for patch in patches:
        if not _valid_transcript_patch(patch, page):
            return False
        water = int(patch["sourceHighWater"])
        if water <= previous:
            return False
        previous = water
    if patches and next_water != patches[-1]["sourceHighWater"]:
        return False
    if not patches and (next_water != through or after != through):
        return False
    return (int(next_water) < int(through)) == page.get("hasMore")


def _valid_transcript_patch(patch: object, page: dict) -> bool:
    if (
        patch.get("schema") != "transcript.patch.v1"
        or patch.get("sessionId") != page.get("sessionId")
        or patch.get("projectionVersion") != page.get("projectionVersion")
        or patch.get("projectionGeneration") != page.get("projectionGeneration")
        or patch.get("streamId") != WORKSPACE_TRANSCRIPT_STREAM_ID
        or patch.get("appliedCursor") != patch.get("sourceHighWater")
        or not _canonical_decimal_u64(patch.get("sourceHighWater"))
        or int(patch["sourceHighWater"]) > int(page["throughSourceHighWater"])
        or len(patch["upserts"]) + len(patch["removals"])
        > TRANSCRIPT_PATCH_MAX_CHANGES
        or not all(_valid_transcript_block(block) for block in patch["upserts"])
        or not all(
            bool(removal["blockId"].strip())
            and _canonical_decimal_u64(removal.get("blockRevision"))
            for removal in patch["removals"]
        )
    ):
        return False
    return (
        len(json.dumps(patch, separators=(",", ":")).encode())
        <= TRANSCRIPT_PATCH_MAX_SERIALIZED_BYTES
    )


def _valid_transcript_block(block: object) -> bool:
    if not valid_transcript_block_structure(block):
        return False
    # Generated schemas own field presence and JSON types. Keep the stricter
    # numeric representation, nonblank identities and byte budgets below.
    if (
        not block["blockId"].strip()
        or not _canonical_decimal_u64(block.get("blockRevision"))
        or _transcript_block_order(block) is None
    ):
        return False
    body = block.get("body")
    kind = body["kind"]
    if kind == "tool":
        summary = body["summary"]
        summary_ref = body["summaryRef"]
        return (
            bool(body["callId"].strip() and body["toolName"].strip())
            and (
                (
                    summary is not None
                    and len(summary.encode()) <= TRANSCRIPT_PAGE_MAX_INLINE_BYTES
                    and summary_ref is None
                )
                or (summary is None and _valid_transcript_content_ref(summary_ref))
            )
            and (body["outputRef"] is None or _valid_transcript_content_ref(body["outputRef"]))
        )
    if kind == "reasoning" and not body["requestId"].strip():
        return False
    if kind == "notice" and not body["noticeType"].strip():
        return False
    if "attachmentRefs" in body:
        refs = body["attachmentRefs"]
        if (kind != "userText" and body.get("noticeType") != "turn_supplement"
                or not refs or len(set(refs)) != len(refs) or not all(ref.strip() for ref in refs)):
            return False
    return _valid_transcript_content(body.get("content"))


def _transcript_block_order(block: dict) -> tuple[int, int] | None:
    order = block.get("orderKey")
    if (
        not _canonical_decimal_u64(order["sourceSequence"])
        or type(order.get("ordinal")) is not int
        or not 0 <= order["ordinal"] <= 4_294_967_295
    ):
        return None
    return int(order["sourceSequence"]), order["ordinal"]


def _valid_transcript_content(content: object) -> bool:
    inline = content.get("inlineContent")
    reference = content.get("sourceRef")
    return (
        inline is not None
        and reference is None
        and len(inline.encode()) <= TRANSCRIPT_PAGE_MAX_INLINE_BYTES
    ) or (inline is None and _valid_transcript_content_ref(reference))


def _valid_transcript_content_ref(reference: object) -> bool:
    return (
        reference is not None
        and bool(reference["refId"].strip())
        and _canonical_decimal_u64(reference.get("revision"))
        and _canonical_decimal_u64(reference.get("byteLength"))
    )


def _transcript_inline_bytes(block: dict) -> int:
    body = block["body"]
    if body["kind"] == "tool":
        return len((body["summary"] or "").encode())
    return len((body["content"].get("inlineContent") or "").encode())
