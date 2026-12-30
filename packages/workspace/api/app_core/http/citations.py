from django.db.models import Q
from ninja import Router, Status
from django.http import HttpResponse, JsonResponse

from app_core.citation_passage import read_passage_lines
from app_core.citation_text import NATIVE_TEXT_TYPES, native_text_body_lines, original_text_line_offset
from app_core.material_block_index import indexed_representations
from app_core.material_contract import KnowledgeError
from app_core.models import AgentRun, SessionCitationProjection, SessionEvent
from app_core.session_event import citation_snapshot
from app_core.shared_materials import is_shared_citation, visible_citations_with_shared_owners
from app_core.workspace_access import workspace_membership_for

from .downloads import resolve_citation_source
from .response_schema import (
    CitationEnvelope, CitationPassageResponse, CitationSnapshotResponse,
    TranscriptCitationsResponse, COMMON_ERROR_RESPONSES,
)
from .security import usage_auth


router = Router(tags=["citations"], by_alias=True)


@router.get("/sessions/{session_id}/agent-runs/{agent_run_id}/citations", auth=usage_auth("sessions:read"),
            response={200: CitationSnapshotResponse} | COMMON_ERROR_RESPONSES)
def run_citations(request, response: HttpResponse, session_id: str, agent_run_id: str):
    response["Cache-Control"] = "no-store"
    run = AgentRun.objects.filter(pk=agent_run_id, session_id=session_id, user=request.user, session__purpose="interactive").first()
    if run is None or workspace_membership_for(request.user, run.workspace_id) is None:
        return Status(404, {"error": "agent_run_not_found"})
    if request.GET:
        return Status(400, {"error": "citation_snapshot_query_invalid"})
    return citation_snapshot(run)


@router.get("/sessions/{session_id}/transcript/citations", auth=usage_auth("sessions:read"),
            response={200: TranscriptCitationsResponse} | COMMON_ERROR_RESPONSES)
def transcript_citations(request, response: HttpResponse, session_id: str):
    from .workspaces import _authorized_transcript_session, _canonical_waterline

    response["Cache-Control"] = "no-store"
    session = _authorized_transcript_session(request.user, session_id)
    if session is None:
        return Status(404, {"error": "session_not_found"})
    values = request.GET.getlist("sequence")
    if (set(request.GET) != {"sequence"} or not 1 <= len(values) <= 128
            or not all(_canonical_waterline(value) and int(value) <= 9_223_372_036_854_775_807 for value in values)):
        return Status(400, {"error": "transcript_citations_query_invalid"})
    # Worker blocks first appear at tool_result. Core blocks keep the original
    # tool_call sequence. Both identify the same run-bound evidence by call ID.
    records = SessionEvent.objects.filter(
        Q(payload__type="tool_call") | Q(payload__type="tool_result", agent_run__allocation_state="neverAllocated"),
        session=session, agent_run__user=request.user, sequence__in=[int(value) for value in values],
    ).select_related("agent_run").order_by("sequence")
    snapshots = {}
    bindings = []
    for record in records:
        run_id = record.agent_run_id
        if run_id not in snapshots:
            snapshots[run_id] = citation_snapshot(record.agent_run)
        snapshot = snapshots[run_id]
        call_id = record.payload["payload"]["callId"]
        sources = [c for c in snapshot["citations"] if c["sourceToolCallId"] == call_id]
        answer = snapshot["answer"]
        if answer is not None:
            ids = {c["citationId"] for c in sources}
            answer = {**answer, "references": [r for r in answer["references"] if r["citationId"] in ids]}
        bindings.append({"sourceSequence": str(record.sequence), "sourceToolCallId": call_id,
            "snapshot": {**snapshot, "citations": sources, "answer": answer}})
    return {"sessionId": session.id, "bindings": bindings}


@router.get(
    "/citations/{citation_id}",
    auth=usage_auth("sessions:read"),
    response={200: CitationEnvelope} | COMMON_ERROR_RESPONSES,
)
def citation_detail(request, response: HttpResponse, citation_id: str):
    response["Cache-Control"] = "no-store"
    try:
        citation = SessionCitationProjection.objects.select_related("agent_run").get(
            citationId=citation_id,
            agent_run__user=request.user,
            session__purpose="interactive",
        )
    except SessionCitationProjection.DoesNotExist:
        return Status(404, {"error": "citation_not_found"})
    if workspace_membership_for(request.user, citation.workspace_id) is None:
        return Status(404, {"error": "citation_not_found"})
    visible = next(visible_citations_with_shared_owners(citation.agent_run, [citation]), None)
    if visible is None:
        return Status(404, {"error": "citation_not_found"})
    citation, shared_owner = visible
    download_path = {
        "sourceObject": "source-objects",
        "userLibraryObject": "citations",
        "artifact": "artifacts",
    }.get(citation.ownerKind)
    if download_path is None:
        return Status(409, {"error": "citation_owner_kind_invalid"})
    download_id = citation.citationId if citation.ownerKind == "userLibraryObject" else citation.ownerRef
    locator = {key: value for key, value in citation.locator.items() if key != "precision"}
    if (is_shared_citation(citation) and shared_owner.contentType in NATIVE_TEXT_TYPES
            and citation.representationId and locator.get("kind") == "textSpan"):
        pages = indexed_representations().filter(
            representationId=citation.representationId, ownerKind=citation.ownerKind,
            ownerId=citation.ownerRef, ownerContentGeneration=citation.ownerGeneration,
            ownerSha256=citation.ownerSha256, processingSpecification_id=citation.specDigest,
        ).values_list("canonicalIndex__pages", flat=True).first()
        if pages is None:
            return Status(404, {"error": "citation_representation_not_available"})
        lines = native_text_body_lines(pages, locator)
        if lines is not None:
            try:
                line_offset = original_text_line_offset(shared_owner.storageKey)
            except (FileNotFoundError, UnicodeDecodeError):
                return Status(404, {"error": "citation_source_not_available"})
            # This is the original preview's locator, not the stored evidence's
            # byte range in the canonical representation.
            locator = {"startLine": lines[0] + line_offset, "endLine": lines[1] + line_offset}
    return {
        "citation": {
            "citationId": citation.citationId,
            "inputRef": citation.inputRef,
            "displayName": citation.displayName,
            "evidenceKind": citation.evidenceKind,
            "locator": locator,
            "sourceUrl": f"/api/citations/{citation.citationId}",
            "previewUrl": f"/api/citations/{citation.citationId}/preview",
            "downloadUrl": f"/api/{download_path}/{download_id}/download",
            "originLabel": shared_owner.source.name if is_shared_citation(citation) else "库",
        }
    }


@router.get(
    "/citations/{citation_id}/passage",
    auth=usage_auth("artifacts:read"),
    response={200: CitationPassageResponse} | COMMON_ERROR_RESPONSES,
)
def citation_passage(request, response: HttpResponse, citation_id: str):
    response["Cache-Control"] = "no-store"
    if request.GET:
        return Status(400, {"error": "citation_passage_query_invalid"})
    source = resolve_citation_source(request.user.id, citation_id, download=False, passage=True)
    if isinstance(source, JsonResponse):
        source["Cache-Control"] = "no-store"
        return source
    citation, _, representation = source
    if (representation is None or citation.locator.get("kind") != "textSpan"
            or citation.locator.get("precision") != "sentence"):
        return Status(404, {"error": "citation_passage_not_available"})
    try:
        lines = read_passage_lines(citation, representation)
    except (KnowledgeError, FileNotFoundError):
        return Status(404, {"error": "citation_representation_not_available"})
    except ValueError:
        return Status(409, {"error": "citation_passage_invalid"})
    return {"citationId": citation_id, "lines": lines}
