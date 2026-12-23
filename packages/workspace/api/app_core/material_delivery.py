"""Persist exact material tool responses and resume verified read windows."""

import json

from django.core import signing

from .citation_sentences import sentence_spans
from .material_access import bind_inputs
from .material_contract import KnowledgeError, sha256_bytes
from .material_evidence import pages_for_span
from .material_identity import canonical_json
from .material_reads import bind_read_window, read_bound_window
from .material_receipts import call_origin
from .models import MaterialResultSnapshot
from .shared_materials import current_shared_source_ids

# Leave room for receipt and citation IDs added after projection.
PAGE_BUDGET = 48 * 1024
SNAPSHOT_SCHEMA = "workspace.material.tool_response.v1"
READ_CURSOR_SALT = "workspace.material.read.cursor.v1"


def fits_page(result):
    return len(json.dumps(result, ensure_ascii=False).encode("utf-8")) <= PAGE_BUDGET


def _result_ref(call):
    return "material.result:" + sha256_bytes(call.pk.encode()).removeprefix("sha256:")


def _save_response(access, call, result, *, read_window=None, scope=None):
    if not fits_page(result):
        raise KnowledgeError("material_result_metadata_exceeds_budget")
    if call is None:
        return result
    payload = {"schema": SNAPSHOT_SCHEMA, "specDigest": access.spec_digest,
               "authorizationDigest": access.authorization_digest, "response": result}
    if read_window is not None:
        payload["readWindow"] = read_window
    if scope is not None:
        payload["searchScope"] = scope
    digest = sha256_bytes(canonical_json(payload))
    stored, _ = MaterialResultSnapshot.objects.get_or_create(**call_origin(call), defaults={
        "id": _result_ref(call), "payload": payload, "sha256": digest,
    })
    if stored.sha256 != digest or stored.payload != payload:
        raise KnowledgeError("material_result_replay_conflict")
    return result


def _verified_response(access, stored):
    payload = stored.payload
    if not isinstance(payload, dict) or payload.get("schema") != SNAPSHOT_SCHEMA:
        raise KnowledgeError("material_result_version_unsupported")
    if sha256_bytes(canonical_json(payload)) != stored.sha256:
        raise KnowledgeError("material_result_integrity_failed")
    if (payload["specDigest"] != access.spec_digest
            or payload["authorizationDigest"] != access.authorization_digest):
        raise KnowledgeError("material_result_not_authorized", 403)
    return payload


def _evidence_bindings(access, values):
    requests = {item["inputRef"]: {"inputRef": item["inputRef"], "representationId": item["representationId"]}
                for item in values}
    # Binding rechecks live grants and source versions, including captured attachments.
    return bind_inputs(access.agent_run, access.authorization_digest, list(requests.values()), access.spec_digest)


def _verify_read_item(access, item):
    binding = {"inputRef": item["inputRef"], "representationId": item["representationId"]}
    bound, representation = bind_read_window(access, binding)
    if representation is None or representation.canonicalTextSha256 != item["fileHash"]:
        raise KnowledgeError("material_result_version_unavailable", 409)
    return bound, representation


def replay_response(access, call):
    if call is None:
        return None
    stored = MaterialResultSnapshot.objects.filter(**call_origin(call)).first()
    if stored is None:
        return None
    payload = _verified_response(access, stored)
    response = payload["response"]
    if "items" in response:
        item, = response["items"]
        _verify_read_item(access, item)
    elif response.get("disposition") == "pending":
        _evidence_bindings(access, response["missing"])
    elif "searchScope" in payload:
        scope = payload["searchScope"]
        source_ids = scope.get("sharedSourceIds")
        if source_ids is not None and list(current_shared_source_ids(access.agent_run)) != source_ids:
            raise KnowledgeError("material_result_not_authorized", 403)
        _evidence_bindings(access, [*scope["bindings"], *response.get("hits", [])])
    return response


def save_search_response(access, call, result):
    scope = result.pop("_scope")
    return _save_response(access, call, result, scope=scope)


def _read_signer():
    return signing.Signer(salt=READ_CURSOR_SALT, fallback_keys=[])


def _read_cursor(result_ref, offset):
    if result_ref is None:
        raise KnowledgeError("material_result_call_required", 400)
    return _read_signer().sign_object([result_ref, offset])


def _read_window_page(window, result_ref, offset):
    item = window["item"]
    raw = item["content"].encode("utf-8")
    if offset > len(raw) or (offset < len(raw) and raw[offset] & 0xC0 == 0x80):
        raise KnowledgeError("material_read_cursor_invalid", 400)
    prefix_lines = raw.count(b"\n", 0, offset)
    remaining = raw[offset:offset + PAGE_BUDGET].decode("utf-8", errors="ignore")

    def candidate(count):
        text = remaining[:count]
        text_bytes = text.encode("utf-8")
        end = offset + len(text_bytes)
        next_offset = end if end < len(raw) else len(raw) if item["nextOffset"] is not None else None
        next_cursor = _read_cursor(result_ref, next_offset) if next_offset is not None else None
        visible = {key: value for key, value in item.items() if key != "nextOffset"}
        visible.update(content=text, outputBytes=len(text_bytes), maxBytes=PAGE_BUDGET,
                       truncated=next_offset is not None, truncatedBy="bytes" if end < len(raw) else item["truncatedBy"])
        if text:
            locator = dict(item["locator"])
            locator["startByte"] += offset
            locator["endByte"] = locator["startByte"] + len(text_bytes)
            locator["startLine"] += prefix_lines
            locator["endLine"] = locator["startLine"] + text.count("\n") - int(text.endswith("\n"))
            if window["pageRanges"]:
                locator["pageStart"], locator["pageEnd"] = pages_for_span(
                    window["pageRanges"], locator["startByte"], locator["endByte"],
                )
            visible.update(locator=locator, evidenceSha256=sha256_bytes(text_bytes),
                           startLine=locator["startLine"], endLine=locator["endLine"],
                           pageStart=locator["pageStart"], pageEnd=locator["pageEnd"])
        else:
            for key in ("locator", "evidenceSha256", "pageStart", "pageEnd"):
                visible.pop(key, None)
            visible["citationAllowed"] = False
        return {"disposition": "ready", "items": [visible], "processingSpecification": window["specification"],
                "page": {"nextCursor": next_cursor}}

    def fits_read(count):
        result = candidate(count)
        size = len(json.dumps(result, ensure_ascii=False).encode())
        if size > PAGE_BUDGET:
            return False
        visible = result["items"][0]
        if not visible["citationAllowed"]:
            return True
        # A 10-digit call sequence plus five digits and [S...], and at
        # most one [context] separator per sentence plus a final one.
        spans = sentence_spans(visible["content"], visible["locator"], window["pageRanges"])
        for index, _ in enumerate(spans, 1):
            if index > 999 or size + index * 27 + 9 > PAGE_BUDGET:
                return False
        return True

    if len(raw) - offset <= PAGE_BUDGET and fits_read(len(remaining)):
        return candidate(len(remaining))
    if not remaining:
        raise KnowledgeError("material_result_metadata_exceeds_budget")
    # Bound the search by the wire budget even when a single line is very large.
    low, high = 0, min(len(remaining), PAGE_BUDGET)
    while low < high:
        middle = (low + high + 1) // 2
        if fits_read(middle):
            low = middle
        else:
            high = middle - 1
    if not low:
        raise KnowledgeError("material_result_metadata_exceeds_budget")
    return candidate(low)


def save_pending_read_response(access, call, missing, operations):
    return _save_response(access, call, {"disposition": "pending", "missing": missing, "operations": operations})


def save_read_response(access, call, window):
    page = _read_window_page(window, _result_ref(call) if call is not None else None, 0)
    return _save_response(access, call, page, read_window=window)


def continue_read(access, call, cursor):
    try:
        result_ref, offset = _read_signer().unsign_object(cursor)
        if not isinstance(result_ref, str) or type(offset) is not int or offset < 1:
            raise ValueError
    except (signing.BadSignature, ValueError, TypeError):
        raise KnowledgeError("material_read_cursor_invalid", 400) from None
    owner = ({"child_call__agent_run": access.agent_run, "child_call__job_id": access.child.job_id}
             if getattr(access, "child", None) else {"call__agent_run": access.agent_run})
    stored = MaterialResultSnapshot.objects.filter(pk=result_ref, **owner).first()
    if stored is None:
        raise KnowledgeError("material_result_not_authorized", 403)
    window = _verified_response(access, stored).get("readWindow")
    if window is None:
        raise KnowledgeError("material_read_cursor_invalid", 400)
    item = window["item"]
    bound, representation = _verify_read_item(access, item)
    if "continueThroughLine" in window:
        # Refill from the delivered byte boundary, including in the middle of a long line.
        raw = item["content"].encode("utf-8")
        if offset > len(raw) or (offset < len(raw) and raw[offset] & 0xC0 == 0x80):
            raise KnowledgeError("material_read_cursor_invalid", 400)
        line_offset = item["startLine"] - 1 + raw.count(b"\n", 0, offset)
        next_window = read_bound_window(
            access, bound, representation, line_offset, item["maxLines"],
            start_byte=item["locator"]["startByte"] + offset, through_line=window["continueThroughLine"],
        )
        return save_read_response(access, call, next_window)
    if offset == len(item["content"].encode("utf-8")) and item["nextOffset"] is not None:
        next_window = read_bound_window(access, bound, representation, item["nextOffset"], item["maxLines"])
        return save_read_response(access, call, next_window)
    page = _read_window_page(window, stored.pk, offset)
    return _save_response(access, call, page)
