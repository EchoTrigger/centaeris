"""Server evidence is not a citation until a matching durable tool success exists.

No model text or external MCP metadata can create receipts. Projection reads
committed Session rows; a crash between response and commit leaves inert evidence.
"""

import hashlib
import json

from django.db import transaction

from .answer_citations import answer_refs
from .material_citation_refs import number_passages, page_maps
from .material_contract import MAX_READ_BYTES
from .models import MaterialEvidenceReceipt, SessionCitationProjection, SessionEvent, SubagentMaterialCall


PROVIDER_ID = "workspace.materials"
CITABLE_TOOLS = {"read_material", "search_materials"}
HISTORICAL_CITABLE_TOOLS = CITABLE_TOOLS | {"read_material_result"}
EVIDENCE_FIELDS = ("inputRef", "ownerRef", "ownerKind", "displayName", "evidenceKind",
                   "ownerSha256", "ownerGeneration", "representationId", "specDigest",
                   "evidenceSha256", "locator")


def _identity(prefix, value):
    return prefix + hashlib.sha256(value.encode("utf-8")).hexdigest()


def call_origin(call, *, parent_field="call"):
    if isinstance(call, SubagentMaterialCall):
        return {"child_call": call}
    return {parent_field: call}


def authorize_call(access, call_id, name, arguments):
    if not isinstance(call_id, str) or not 0 < len(call_id) <= 160:
        raise ValueError("material_call_binding_invalid")
    child = getattr(access, "child", None)
    if child:
        run = access.agent_run
        actual = child.committed_arguments(run, call_id, PROVIDER_ID, name)
        if actual != arguments:
            raise ValueError("material_call_binding_invalid")
        identity = _identity("subagent.material:", json.dumps([run.pk, child.job_id, call_id]))
        origin, _ = SubagentMaterialCall.objects.get_or_create(
            pk=identity, agent_run=run, job_id=child.job_id, call_id=call_id)
        return origin
    calls = list(SessionEvent.objects.filter(agent_run=access.agent_run,
        payload__type="tool_call", payload__payload__callId=call_id)[:2])
    if len(calls) != 1:
        raise ValueError("material_call_binding_invalid")
    call = calls[0]
    payload = call.payload["payload"]
    if (call.session_id != access.agent_run.session_id or call.workspace_id != access.agent_run.workspace_id
        or payload.get("providerId") != PROVIDER_ID or payload.get("toolName") != name
        or payload.get("normalizedInput") != arguments):
        raise ValueError("material_call_binding_invalid")
    return call


def replay_receipt(access, call):
    """Reuse immutable numbering after the saved response has been reauthorized."""
    receipt = MaterialEvidenceReceipt.objects.filter(**call_origin(call)).first()
    if receipt is None:
        return None
    if (receipt.authorizationDigest != access.authorization_digest
            or json.loads(receipt.responseText) != receipt.modelProjection):
        raise ValueError("material_receipt_replay_conflict")
    return receipt.modelProjection


def persist_receipt(access, call, name, result, *, include_ids=True):
    if name not in CITABLE_TOOLS:
        return result
    key = "items" if "items" in result else "hits"
    items = list(result.get(key, []))
    evidence = []
    for index, item in enumerate(items):
        if item.get("citationAllowed") is not True or not item.get("content") or not item.get("locator"):
            continue
        row = {field: item[field] for field in EVIDENCE_FIELDS}
        # Parent citation numbers are assigned only to parent transcript events.
        if access.agent_run.explicit_answer_citations and not isinstance(call, SubagentMaterialCall):
            # Session sequence is stable even if two parallel tools finish out of order.
            # A search returns at most 20 passages, a read one.
            ref = f"S{call.sequence}{index + 1:02d}"
            items[index] = {**item, "citationRef": ref}
            row["citationRef"] = ref
        evidence.append(row)
    if not evidence:
        return result
    identity = _identity("material.receipt:", call.pk)
    output = {**result, key: items}
    if include_ids:
        output["receiptId"] = identity
        output["citationIds"] = [_identity("citation:", f"{identity}:{index}") for index in range(len(evidence))]
    if any("citationRef" in row for row in evidence):
        pages = page_maps(items)
        budget = MAX_READ_BYTES - len(json.dumps(output, ensure_ascii=False).encode())
        ordinal = 0
        by_ref = {row["citationRef"]: row for row in evidence}
        for index, item in enumerate(items):
            row = by_ref.get(item.get("citationRef"))
            if row is not None:
                items[index], ordinal, used = number_passages(item, row, pages, call.sequence, ordinal, budget)
                budget -= used
    text = json.dumps(output, ensure_ascii=False)
    with transaction.atomic():
        receipt, _ = MaterialEvidenceReceipt.objects.get_or_create(**call_origin(call), defaults={
            "id": identity, "authorizationDigest": access.authorization_digest,
            "responseText": text, "modelProjection": output, "evidence": evidence})
        if (receipt.authorizationDigest != access.authorization_digest
            or receipt.evidence != evidence or json.loads(receipt.responseText) != output):
            raise ValueError("material_receipt_replay_conflict")
    return json.loads(receipt.responseText)


def citation_projections(agent_run, through_sequence=None, *, final=None):
    """Rebuild from durable evidence + success, never from an MCP receipt ID alone.

The caller owns the run-level projection transaction. Repeated/restarted calls
derive identical rows, requiring no ephemeral callback or extra success RPC.
"""
    projections = []
    selected = set(answer_refs(final))
    for receipt in MaterialEvidenceReceipt.objects.filter(call__agent_run=agent_run).select_related("call"):
        call = receipt.call
        payload = call.payload["payload"]
        result_query = SessionEvent.objects.filter(agent_run=agent_run, payload__type="tool_result",
            payload__payload__callId=payload["callId"])
        if through_sequence is not None:
            result_query = result_query.filter(sequence__lte=through_sequence)
        results = list(result_query[:2])
        if len(results) != 1:
            continue
        result = results[0]
        body = result.payload["payload"]
        if (payload.get("providerId") != PROVIDER_ID or payload.get("toolName") not in HISTORICAL_CITABLE_TOOLS
            or result.session_id != call.session_id or result.workspace_id != call.workspace_id
            or result.agent_run_sequence <= call.agent_run_sequence
            or result.payload.get("turnId") != call.payload.get("turnId")
            or body.get("toolName") != payload["toolName"]
            or body.get("resultState") != "successWithOutput" or body.get("outputComplete") is not True):
            continue
        try:
            output = json.loads(receipt.responseText)
            actual = json.loads(body["modelContent"])
        except (KeyError, TypeError, ValueError):
            continue
        # The MCP adapter projects structured-only results without duplicated text.
        if actual != receipt.modelProjection or actual != output:
            continue
        for index, stored in enumerate(receipt.evidence):
            evidence = dict(stored)
            sentences = evidence.pop("sentenceRefs", {})
            base_id = _identity("citation:", f"{receipt.pk}:{index}")
            base_ref = evidence.get("citationRef")
            common = dict(workspace=agent_run.workspace, session=agent_run.session, agent_run=agent_run,
                          sequence=result.sequence, sourceToolName=payload["toolName"], sourceToolCallId=payload["callId"])
            # Do not create thousands of projections for unselected sentences.
            if final is not None and result.sequence < final.sequence:
                for ref in sentences.keys() & selected:
                    if ref == base_ref:
                        evidence.update(sentences[ref])
                    else:
                        projections.append(SessionCitationProjection(
                            citationId=_identity("citation:", f"{base_id}:{ref}"), **common,
                            **{**evidence, **sentences[ref], "citationRef": ref}))
            projections.append(SessionCitationProjection(citationId=base_id, **common, **evidence))
    return projections
