import hashlib
import json
import re

from django.db.models import Q

from .assets import DeferredInputResolutionError, resolved_input, _virtual_filename
from .deferred_input import DeferredInputBindingError, verify_input_run
from .models import SourceObject
from .note_content import content_source
from .shared_source_scope import authorized_shared_objects, authorized_shared_sources, shared_source_ids_for_run


SHARED_REF_PREFIX = "shared:"
_SHARED_REF = re.compile(r"shared:([^:]{1,64}):[1-9][0-9]{0,18}:[a-f0-9]{64}:(?:0|[1-9][0-9]{0,18})")


def shared_material_objects(run):
    return authorized_shared_objects(run).filter(
        contentGeneration__gt=0, sha256__regex=r"^sha256:[0-9a-f]{64}$", sizeBytes__gte=0,
    )


def current_shared_source_ids(run):
    return tuple(authorized_shared_sources(run).order_by("pk").values_list("pk", flat=True))


def shared_source_digest(source_ids):
    if source_ids:
        return hashlib.sha256(json.dumps(source_ids).encode()).hexdigest()
    return None


def shared_materials_changed(run, source_ids, as_of):
    if not source_ids:
        return False
    sources = authorized_shared_sources(run).filter(pk__in=source_ids)
    return sources.filter(updatedAt__gt=as_of).exists() or SourceObject.objects.filter(
        workspace_id=run.workspace_id, source_id__in=sources.values("pk"), objectType="file",
    ).filter(Q(updatedAt__gt=as_of) | Q(deletedAt__gt=as_of)).exists()


def is_unavailable_attachment_from_selected_source(run, declaration, error_code):
    identity = declaration["inputIdentity"]
    if identity["ownerKind"] != "sourceObject" or error_code not in {
        "access_revoked", "asset_removed", "source_deleted", "stale_generation",
    }:
        return False
    return SourceObject.objects.filter(
        pk=identity["ownerId"], workspace_id=run.workspace_id, source_id__in=shared_source_ids_for_run(run),
    ).exists()


def shared_descriptor(owner):
    digest = owner.sha256.removeprefix("sha256:")
    ref = f"{SHARED_REF_PREFIX}{owner.pk}:{owner.contentGeneration}:{digest}:{owner.sizeBytes}"
    path = f"inputs/{hashlib.sha256(ref.encode()).hexdigest()[:32]}/{_virtual_filename(owner.displayName)}"
    return resolved_input(ref, owner.displayName, owner.contentType, owner.pk, "sourceObject",
                          path, owner.sizeBytes, owner.sha256, str(owner.contentGeneration), "workspaceSource")


def resolve_shared_input(run, digest, ref, *, include_content=True):
    verify_input_run(run, digest)
    match = _SHARED_REF.fullmatch(ref)
    if match is None:
        raise DeferredInputResolutionError("asset_unavailable")
    owner = shared_material_objects(run).filter(pk=match[1]).first()
    if owner is None:
        raise DeferredInputResolutionError("asset_unavailable")
    resolved = shared_descriptor(owner)
    if resolved["inputRef"] != ref:
        raise DeferredInputResolutionError("stale_generation")
    try:
        source = content_source(owner) if include_content else None
    except FileNotFoundError:
        raise DeferredInputResolutionError("asset_unavailable") from None
    return resolved, source, owner


def is_shared_citation(citation):
    return citation.ownerKind == "sourceObject" and citation.inputRef.startswith(SHARED_REF_PREFIX)


def _shared_citation_matches(citation, owner):
    return (owner.contentGeneration == citation.ownerGeneration and owner.sha256 == citation.ownerSha256
            and (not is_shared_citation(citation) or shared_descriptor(owner)["inputRef"] == citation.inputRef))


def visible_citations(run, citations):
    return [citation for citation, _ in visible_citations_with_shared_owners(run, citations)]


def visible_citations_with_shared_owners(run, citations):
    source_citations = [citation for citation in citations if citation.ownerKind == "sourceObject"]
    shared_ids = {citation.ownerRef for citation in source_citations if is_shared_citation(citation)}
    attached_ids = {citation.ownerRef for citation in source_citations} - shared_ids
    if attached_ids and (selected_source_ids := shared_source_ids_for_run(run)):
        ordinary_attached_ids = SourceObject.objects.filter(pk__in=attached_ids, workspace_id=run.workspace_id
            ).exclude(source_id__in=selected_source_ids).values_list("pk", flat=True)
        shared_ids.update(attached_ids.difference(ordinary_attached_ids))
    owners = {}
    if shared_ids:
        try:
            verify_input_run(run, run.authorization.digest)
            owners = shared_material_objects(run).in_bulk(shared_ids)
        except (DeferredInputBindingError, DeferredInputResolutionError):
            pass
    for citation in citations:
        if citation.ownerKind != "sourceObject" or citation.ownerRef not in shared_ids:
            yield citation, None
        elif (owner := owners.get(citation.ownerRef)) is not None and _shared_citation_matches(citation, owner):
            yield citation, owner
