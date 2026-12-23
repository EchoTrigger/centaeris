import json
import logging
from pathlib import Path

from asgiref.sync import sync_to_async
from django.http import JsonResponse
from ninja import Router

from app_core.artifact_storage import ArtifactLocator
from app_core.assets import DeferredInputResolutionError
from app_core.citation_text import NATIVE_TEXT_TYPES, native_text_body_lines
from app_core.deferred_input import DeferredInputBindingError
from app_core.material_block_index import indexed_representations
from app_core.shared_materials import is_shared_citation, resolve_shared_input, visible_citations
from app_core.models import (
    Artifact,
    DerivedRepresentation,
    SessionAssetLink,
    SessionCitationProjection,
    SourceObject,
    UserLibraryObject,
)
from app_core.workspace_access import (
    source_access_is_at_least,
    workspace_membership_for,
)

from .security import usage_auth
from .storage_stream import stored_file_response


logger = logging.getLogger(__name__)
router = Router(tags=["downloads"], by_alias=True)

CITATION_PREVIEW_CONTENT_TYPES = {
    "application/pdf",
    "image/bmp",
    "image/gif",
    "image/jpeg",
    "image/png",
    "image/webp",
    "text/markdown",
    "text/plain",
}

def _load_code_preview_catalog() -> tuple[frozenset[str], frozenset[str], frozenset[str]]:
    path = Path(__file__).resolve().parents[4] / "code_preview_languages.json"
    catalog = json.loads(path.read_text(encoding="utf-8"))
    if set(catalog) != {"schema", "languages"} or catalog["schema"] != "centaeris.code_preview_languages.v1":
        raise RuntimeError("invalid code preview language catalog")
    extensions: set[str] = set()
    exact_names: set[str] = set()
    content_types: set[str] = set()
    language_ids: set[str] = set()
    for language in catalog["languages"]:
        if set(language) != {"id", "extensions", "exactNames", "contentTypes"}:
            raise RuntimeError("invalid code preview language entry")
        language_id = language["id"]
        values = [language_id, *language["extensions"], *language["exactNames"], *language["contentTypes"]]
        if not all(isinstance(value, str) and value and value == value.lower() for value in values):
            raise RuntimeError("code preview language values must be non-empty lowercase strings")
        if language_id in language_ids:
            raise RuntimeError("duplicate code preview language id")
        language_ids.add(language_id)
        extensions.update(language["extensions"])
        exact_names.update(language["exactNames"])
        content_types.update(language["contentTypes"])
    return frozenset(extensions), frozenset(exact_names), frozenset(content_types)


CODE_PREVIEW_EXTENSIONS, CODE_PREVIEW_EXACT_NAMES, CODE_PREVIEW_CONTENT_TYPES = _load_code_preview_catalog()


def _is_code_preview(filename: str, content_type: str) -> bool:
    normalized_name = filename.strip().replace("\\", "/").rsplit("/", 1)[-1].lower()
    extension = normalized_name.rsplit(".", 1)[-1] if "." in normalized_name else ""
    normalized_content_type = content_type.partition(";")[0].strip().lower()
    return (
        normalized_name in CODE_PREVIEW_EXACT_NAMES
        or extension in CODE_PREVIEW_EXTENSIONS
        or normalized_content_type in CODE_PREVIEW_CONTENT_TYPES
    )


@router.get(
    "/artifacts/{artifact_id}/download",
    auth=usage_auth("artifacts:read"),
    response=None,
)
async def artifact_download(request, artifact_id: str):
    selected = await _select_artifact_download(request.user.id, artifact_id)
    return await _stream_selected(selected)


@router.get(
    "/source-objects/{source_object_id}/download",
    auth=usage_auth("artifacts:read"),
    response=None,
)
async def source_object_download(request, source_object_id: str):
    selected = await _select_source_object_download(
        request.user.id,
        source_object_id,
    )
    return await _stream_selected(selected)


@router.get(
    "/library/{library_object_id}/download",
    auth=usage_auth("artifacts:read"),
    response=None,
)
async def library_download(request, library_object_id: str, attachmentId: str | None = None):
    if not _valid_attachment_query(request, attachmentId):
        return JsonResponse({"error": "library_attachment_query_invalid"}, status=400)
    selected = await _select_library_object(
        request.user.id,
        library_object_id,
        preview=False, attachment_id=attachmentId,
    )
    return await _stream_selected(selected)


@router.get(
    "/library/{library_object_id}/preview",
    auth=usage_auth("artifacts:read"),
    response=None,
)
async def library_preview(request, library_object_id: str, attachmentId: str | None = None):
    if not _valid_attachment_query(request, attachmentId):
        return JsonResponse({"error": "library_attachment_query_invalid"}, status=400)
    selected = await _select_library_object(
        request.user.id,
        library_object_id,
        preview=True, attachment_id=attachmentId,
    )
    return await _stream_selected(selected)


@router.get(
    "/citations/{citation_id}/preview",
    auth=usage_auth("artifacts:read"),
    response=None,
)
async def citation_preview(request, citation_id: str):
    selected = await _select_citation_content(request.user.id, citation_id, download=False)
    return await _stream_selected(selected)


@router.get(
    "/citations/{citation_id}/download",
    auth=usage_auth("artifacts:read"),
    response=None,
)
async def citation_download(request, citation_id: str):
    selected = await _select_citation_content(request.user.id, citation_id, download=True)
    return await _stream_selected(selected)


async def _stream_selected(selected):
    if isinstance(selected, JsonResponse):
        return selected
    storage_key, content_type, filename, as_attachment, content_length = selected
    from app_core.note_content import content_response
    return await content_response(
        storage_key,
        content_type,
        filename,
        as_attachment=as_attachment,
        content_length=content_length,
    )


@sync_to_async(thread_sensitive=True)
def _select_artifact_download(user_id: int, artifact_id: str):
    user = _user_for_id(user_id)
    try:
        artifact = Artifact.objects.select_related("agent_run", "session").get(
            id=artifact_id,
            agent_run__user_id=user_id,
            session__owner_id=user_id,
            session__purpose="interactive",
            status="published",
        )
    except Artifact.DoesNotExist:
        return JsonResponse({"error": "artifact_not_found"}, status=404)
    if workspace_membership_for(user, artifact.workspace_id) is None:
        return JsonResponse({"error": "artifact_not_found"}, status=404)
    return (
        ArtifactLocator.from_artifact(artifact),
        artifact.contentType,
        artifact.safeFilename,
        True,
        artifact.sizeBytes,
    )


@sync_to_async(thread_sensitive=True)
def _select_source_object_download(user_id: int, source_object_id: str):
    user = _user_for_id(user_id)
    try:
        item = SourceObject.objects.select_related("source").get(
            id=source_object_id,
        )
        membership = workspace_membership_for(user, item.workspace_id)
        if membership is None:
            raise SourceObject.DoesNotExist
        if not source_access_is_at_least(
            membership,
            item.source,
            "read",
        ):
            raise SourceObject.DoesNotExist
    except SourceObject.DoesNotExist:
        return JsonResponse({"error": "source_object_not_found"}, status=404)
    if item.source.status == "deleted":
        return JsonResponse({"error": "source_deleted"}, status=410)
    if item.status not in {"processing", "ready", "failed"}:
        return JsonResponse({"error": "source_object_not_found"}, status=404)
    return item.storageKey, item.contentType, item.displayName, True, item.sizeBytes


def _valid_attachment_query(request, attachment_id):
    return not request.GET or (
        set(request.GET) == {"attachmentId"}
        and bool(attachment_id)
        and request.GET.getlist("attachmentId") == [attachment_id]
    )


def _library_version(item, generation, sha256, *, metadata_only=False):
    """Select only an identity captured by an already authorized link or citation."""
    if generation == item.contentGeneration:
        return item if item.sha256 == sha256 else None
    if (item.objectKind not in {"file", "savedArtifact"} or not item.noteHead_id
            or generation >= item.contentGeneration):
        return None
    revisions = item.noteRevisions.filter(generation=generation, sha256=sha256)
    if metadata_only:
        revisions = revisions.defer("markdown")
    revision = revisions.first()
    if revision is None:
        return None
    # This object is local to the read. content_source verifies the captured bytes.
    item.noteHead = revision
    item.contentGeneration = generation
    item.sha256 = sha256
    item.sizeBytes = revision.sizeBytes
    item.displayName = revision.displayName
    return item


@sync_to_async(thread_sensitive=True)
def _select_library_object(user_id: int, library_object_id: str, *, preview: bool, attachment_id=None):
    filters = {
        "id": library_object_id,
        "owner_id": user_id,
    }
    if preview or attachment_id is not None:
        filters |= {
            "status": "ready",
            "objectKind__in": {"file", "image", "note", "savedArtifact"},
        }
    else:
        filters["status__in"] = {"processing", "ready", "failed"}
    try:
        item = UserLibraryObject.objects.select_related("noteHead").get(**filters)
    except UserLibraryObject.DoesNotExist:
        return JsonResponse({"error": "library_object_not_found"}, status=404)
    filename = item.displayName
    if attachment_id is not None:
        link = SessionAssetLink.objects.filter(
            pk=attachment_id, userLibraryObject=item, attachedBy_id=user_id,
            capturedOwnerKind="userLibraryObject", capturedOwnerId=item.id,
            session__owner_id=user_id, session__purpose="interactive",
        ).select_related("session").first()
        if (not link or link.workspace_id != link.session.workspace_id
                or workspace_membership_for(_user_for_id(user_id), link.workspace_id) is None):
            return JsonResponse({"error": "library_object_not_found"}, status=404)
        item = _library_version(item, link.capturedContentGeneration, link.capturedSha256)
        if not item or item.sizeBytes != link.capturedSizeBytes:
            return JsonResponse({"error": "attachment_source_stale"}, status=409)
        filename = link.capturedDisplayName
    content_type = item.contentType
    if preview and _is_code_preview(filename, content_type):
        content_type = "text/plain"
    from app_core.note_content import content_source
    try:
        source = content_source(item)
    except (FileNotFoundError, ValueError):
        return JsonResponse({"error": "stored_object_not_available"}, status=409)
    return (
        source,
        content_type,
        filename,
        not preview,
        item.sizeBytes,
    )


def resolve_citation_source(user_id: int, citation_id: str, *, download: bool, passage: bool = False):
    user = _user_for_id(user_id)
    try:
        citation = SessionCitationProjection.objects.select_related("workspace", "session").get(
            citationId=citation_id, session__owner_id=user_id,
            agent_run__user_id=user_id,
            session__purpose="interactive",
        )
    except SessionCitationProjection.DoesNotExist:
        return JsonResponse({"error": "citation_not_found"}, status=404)
    membership = workspace_membership_for(user, citation.workspace_id)
    if membership is None or (download and citation.ownerKind != "userLibraryObject"):
        return JsonResponse({"error": "citation_not_found"}, status=404)

    if is_shared_citation(citation):
        run = citation.agent_run
        try:
            _, _, item = resolve_shared_input(run, run.authorization.digest, citation.inputRef, include_content=False)
        except DeferredInputResolutionError as error:
            if error.errorCode == "stale_generation":
                return JsonResponse({"error": "citation_source_stale"}, status=409)
            return JsonResponse({"error": "citation_source_not_available"}, status=404)
        except DeferredInputBindingError:
            return JsonResponse({"error": "citation_source_not_available"}, status=404)
        if item.pk != citation.ownerRef or item.contentGeneration != citation.ownerGeneration:
            return JsonResponse({"error": "citation_source_stale"}, status=409)
    elif citation.ownerKind == "sourceObject":
        try:
            item = SourceObject.objects.select_related("source").get(
                id=citation.ownerRef,
                workspace=citation.workspace,
                objectType="file",
            )
        except SourceObject.DoesNotExist:
            return JsonResponse(
                {"error": "citation_source_not_available"},
                status=404,
            )
        if not source_access_is_at_least(
            membership,
            item.source,
            "read",
        ):
            return JsonResponse(
                {"error": "citation_source_not_available"},
                status=404,
            )
        if item.source.status == "deleted":
            return JsonResponse({"error": "source_deleted"}, status=410)
        # A selected shared source may have been returned under an attachment alias.
        if item.status != "ready" or not visible_citations(citation.agent_run, [citation]):
            return JsonResponse(
                {"error": "citation_source_not_available"},
                status=404,
            )
    elif citation.ownerKind == "userLibraryObject":
        try:
            objects = UserLibraryObject.objects
            if not passage:
                objects = objects.select_related("noteHead")
            item = objects.get(
                id=citation.ownerRef,
                owner_id=user_id,
                status="ready",
                objectKind__in={"file", "image", "note", "savedArtifact"},
            )
        except UserLibraryObject.DoesNotExist:
            return JsonResponse(
                {"error": "citation_source_not_available"},
                status=404,
            )
        item = _library_version(item, citation.ownerGeneration, citation.ownerSha256, metadata_only=passage)
        if not item:
            return JsonResponse({"error": "citation_source_stale"}, status=409)
    elif citation.ownerKind == "artifact":
        try:
            item = Artifact.objects.get(
                id=citation.ownerRef,
                workspace=citation.workspace,
                session=citation.session,
                agent_run__user_id=user_id,
                status="published",
            )
        except Artifact.DoesNotExist:
            return JsonResponse(
                {"error": "citation_source_not_available"},
                status=404,
            )
    else:
        logger.error(
            "Citation projection has an unsupported owner kind",
            extra={
                "citationId": citation.citationId,
                "ownerKind": citation.ownerKind,
            },
        )
        return JsonResponse({"error": "citation_owner_kind_invalid"}, status=409)

    if item.sha256 != citation.ownerSha256:
        return JsonResponse({"error": "citation_source_stale"}, status=409)
    representation = None
    if citation.representationId and not download:
        if item.contentGeneration != citation.ownerGeneration:
            return JsonResponse({"error": "citation_source_stale"}, status=409)
        try:
            representations = DerivedRepresentation.objects
            if not passage and is_shared_citation(citation) and item.contentType in NATIVE_TEXT_TYPES:
                representations = indexed_representations().select_related("canonicalIndex")
            representation = representations.defer("manifest").get(
                representationId=citation.representationId,
                ownerKind=citation.ownerKind,
                ownerId=citation.ownerRef,
                ownerContentGeneration=citation.ownerGeneration,
                ownerSha256=citation.ownerSha256,
                processingSpecification_id=citation.specDigest,
            )
        except DerivedRepresentation.DoesNotExist:
            return JsonResponse(
                {"error": "citation_representation_not_available"}, status=404
            )
    return citation, item, representation


@sync_to_async(thread_sensitive=True)
def _select_citation_content(user_id: int, citation_id: str, *, download: bool):
    source = resolve_citation_source(user_id, citation_id, download=download)
    if isinstance(source, JsonResponse):
        return source
    citation, item, representation = source
    if representation is not None:
        if representation.previewPdfKey:
            return (
                representation.previewPdfKey,
                "application/pdf",
                item.displayName,
                False,
                representation.previewPdfSizeBytes,
            )
        content_type = item.contentType.partition(";")[0].strip().lower()
        if (is_shared_citation(citation) and item.contentType in NATIVE_TEXT_TYPES
                and native_text_body_lines(representation.canonicalIndex.pages, citation.locator) is not None):
            return item.storageKey, content_type, item.displayName, False, item.sizeBytes
        if content_type != "application/pdf" and not content_type.startswith("image/"):
            return (
                representation.canonicalTextKey,
                "text/markdown",
                f"{item.displayName}.md",
                False,
                representation.canonicalTextSizeBytes,
            )
    content_type = item.contentType.partition(";")[0].strip().lower()
    from app_core.note_content import content_source
    try:
        source = content_source(item)
    except (FileNotFoundError, ValueError):
        return JsonResponse({"error": "citation_source_not_available"}, status=404)
    if download:
        return source, content_type, citation.displayName, True, item.sizeBytes
    if content_type in CITATION_PREVIEW_CONTENT_TYPES:
        return source, content_type, item.displayName, False, item.sizeBytes
    if _is_code_preview(item.displayName, content_type):
        return source, "text/plain", item.displayName, False, item.sizeBytes
    return JsonResponse({"error": "citation_preview_unsupported"}, status=415)


def _user_for_id(user_id: int):
    from django.contrib.auth import get_user_model

    return get_user_model().objects.get(id=user_id)
