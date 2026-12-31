import unicodedata
from typing import Literal

from django.db import transaction
from django.db.models import F
from django.http import HttpResponse
from django.utils import timezone
from ninja import Router, Status
from pydantic import Field, field_validator

from app_core.assets import (
    delete_stored_object,
    granted_source_objects,
    normalize_display_path,
    store_upload,
    tombstone_stored_resources,
)
from app_core.chat_policy import member_policy, member_sources
from app_core.feature_access import feature_allowed
from app_core.identity_groups import retained_only_groups
from app_core.material_contract import KnowledgeError
from app_core.models import (
    DerivedResource,
    Source,
    SourceGrant,
    SourceObject,
    WORKSPACE_ROLES,
    WorkspaceGroup,
    WorkspaceMembership,
)
from app_core.source_material_ingestion import (
    MAX_SOURCE_IMPORT_FILES,
    document_specification,
    import_source_objects,
    lock_source_index_batch,
    lock_source_index_task,
    restore_source_index,
    retry_source_index,
    retry_source_index_batch,
    source_import_parts,
    source_index_objects,
    source_index_page,
    staged_source_uploads,
    verify_source_original,
)
from app_core.trash_retention import trash_cutoff, trash_is_restorable
from app_core.workspace_access import (
    WORKSPACE_ADMIN_ROLES,
    locked_workspace_membership_for,
    readable_sources_for_memberships,
    shared_submission_membership_for,
    source_access_is_at_least,
    source_access_map_for_workspace_member,
    workspace_membership_for,
)

from .response_schema import (
    COMMON_ERROR_RESPONSES,
    SourceEnvelope,
    SourceGrantEnvelope,
    SourceGrantsEnvelope,
    SourceImportEnvelope,
    SourceIndexEnvelope,
    SourceIndexRetryEnvelope,
    SourceObjectEnvelope,
    SourceObjectsEnvelope,
    SourcesEnvelope,
)
from .schema import OkResponse, StrictSchema
from .security import session_auth
from .serialization import (
    serialize_source,
    serialize_source_object,
)


router = Router(tags=["sources"], by_alias=True)


def _normalize_source_name(value: str) -> str:
    normalized = unicodedata.normalize("NFC", value.strip())
    if not normalized:
        raise ValueError("source_name_required")
    return normalized


class CreateSourceRequest(StrictSchema):
    source_type: str
    name: str = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        return _normalize_source_name(value)


class UpdateSourceRequest(StrictSchema):
    name: str = Field(min_length=1, max_length=255)

    @field_validator("name")
    @classmethod
    def normalize_name(cls, value: str) -> str:
        return _normalize_source_name(value)


class CreateSourceGrantRequest(StrictSchema):
    workspace_group_id: str
    access_level: Literal["read", "write", "control"]


class UpdateSourceGrantRequest(StrictSchema):
    access_level: Literal["read", "write", "control"]


class SourceFileSelection(StrictSchema):
    id: str = Field(min_length=1, max_length=64)
    source_version: str = Field(min_length=1, max_length=160)


class SourceFileBatch(StrictSchema):
    objects: list[SourceFileSelection] = Field(min_length=1, max_length=1000)

    @field_validator("objects")
    @classmethod
    def unique_objects(cls, objects):
        if any("\0" in item.id or "\0" in item.source_version for item in objects):
            raise ValueError("invalid_source_object")
        if len({item.id for item in objects}) != len(objects):
            raise ValueError("duplicate_source_object")
        return objects


class TrashSourceFilesRequest(SourceFileBatch):
    pass


class RetrySourceFilesRequest(SourceFileBatch):
    processing_spec_digest: str = Field(pattern=r"^sha256:[0-9a-f]{64}$")


class RetrySourceFilesResponse(StrictSchema):
    accepted_ids: list[str]
    failed_ids: list[str]


class TrashSourceFilesResponse(StrictSchema):
    deleted_ids: list[str]
    failed_ids: list[str]


class RestoreSourceFileRequest(StrictSchema):
    deletion_generation: int = Field(ge=1)


def _serialize_source_grant(grant: SourceGrant) -> dict:
    return {
        "id": grant.id,
        "sourceId": grant.source_id,
        "workspaceGroupId": grant.workspaceGroup_id,
        "accessLevel": grant.accessLevel,
    }


class ChatSource(StrictSchema):
    id: str
    name: str
    status: Literal["ready"]


class ChatSourceList(StrictSchema):
    sources: list[ChatSource]


@router.get("/workspaces/{workspace_id}/chat-sources", auth=session_auth,
            response={200: ChatSourceList} | COMMON_ERROR_RESPONSES)
@transaction.atomic
def list_chat_sources(request, response: HttpResponse, workspace_id: str):
    """Offer only names and IDs selectable in chat, independent of the library directory."""
    response["Cache-Control"] = "private, no-store"
    if request.GET:
        return Status(400, {"error": "request_invalid"})
    member = shared_submission_membership_for(request.user, workspace_id)
    if member is None:
        return Status(404, {"error": "workspace_not_found"})
    policy = member_policy(workspace_id, member.user_id)
    if policy and not policy.allow_source_switch:
        return {"sources": []}
    sources = member_sources(workspace_id, member.user_id).order_by("name", "id")
    return {"sources": list(sources.values("id", "name", "status"))}


@router.get(
    "/workspaces/{workspace_id}/sources",
    auth=session_auth,
    response={200: SourcesEnvelope} | COMMON_ERROR_RESPONSES,
)
def list_sources(request, workspace_id: str):
    if not feature_allowed(workspace_membership_for(request.user, workspace_id), "library"):
        return Status(404, {"error": "workspace_not_found"})
    access_by_source = source_access_map_for_workspace_member(
        request.user,
        workspace_id,
    )
    if access_by_source is None:
        return Status(404, {"error": "workspace_not_found"})
    sources = (
        Source.objects.filter(id__in=access_by_source)
        .exclude(status="deleted")
        .order_by("name")
    )
    return {
        "sources": [
            serialize_source(source, access_by_source[source.id]) for source in sources
        ]
    }


@router.post(
    "/workspaces/{workspace_id}/sources",
    auth=session_auth,
    response={201: SourceEnvelope} | COMMON_ERROR_RESPONSES,
)
def create_source(
    request,
    workspace_id: str,
    payload: CreateSourceRequest,
):
    with transaction.atomic():
        membership = locked_workspace_membership_for(request.user, workspace_id)
        if membership is None or membership.role not in WORKSPACE_ADMIN_ROLES:
            return Status(404, {"error": "workspace_not_found"})
        source_type = payload.source_type.strip()
        if source_type not in {"uploadedFile", "fileTree"}:
            return Status(400, {"error": "invalid_source"})
        source = Source.objects.create(
            workspace_id=workspace_id,
            sourceType=source_type,
            name=payload.name,
            createdBy=request.user,
        )
    return Status(201, {"source": serialize_source(source, "control")})


@router.patch(
    "/workspaces/{workspace_id}/sources/{source_id}",
    auth=session_auth,
    response={200: SourceEnvelope} | COMMON_ERROR_RESPONSES,
)
def update_source(
    request,
    workspace_id: str,
    source_id: str,
    payload: UpdateSourceRequest,
):
    with transaction.atomic():
        locked = _locked_source_for_access(
            request.user,
            workspace_id,
            source_id,
            "control",
        )
        if locked is None:
            return Status(404, {"error": "source_not_found"})
        _membership, source = locked
        if source.status == "deleted":
            return Status(410, {"error": "source_deleted"})
        if source.name == payload.name:
            return Status(409, {"error": "source_name_unchanged"})
        source.name = payload.name
        source.save(update_fields=["name", "updatedAt"])
    return {"source": serialize_source(source, "control")}


@router.post(
    "/workspaces/{workspace_id}/sources/{source_id}/restore",
    auth=session_auth,
    response={200: SourceEnvelope} | COMMON_ERROR_RESPONSES,
)
def restore_source(request, workspace_id: str, source_id: str):
    return _restore_source(request, workspace_id, source_id)


def _restore_source(request, workspace_id: str, source_id: str, *, expected_deleted_at=None):
    with transaction.atomic():
        locked = _locked_source_for_access(
            request.user,
            workspace_id,
            source_id,
            "control",
        )
        if locked is None:
            return Status(404, {"error": "source_not_found"})
        _membership, source = locked
        if source.status == "deleted":
            if expected_deleted_at is not None and source.deletedAt != expected_deleted_at:
                return Status(409, {"error": "source_changed"})
            if not trash_is_restorable(source.deletedAt, source.purgedAt):
                return Status(410, {"error": "source_expired"})
            source.status = source.deletedFromStatus
            source.deletedFromStatus = ""
            source.deletedAt = None
            source.deletedBy = None
            source.purgedAt = None
            source.save(
                update_fields=[
                    "status",
                    "deletedFromStatus",
                    "deletedAt",
                    "deletedBy",
                    "purgedAt",
                    "updatedAt",
                ]
            )
        else:
            return Status(409, {"error": "source_not_restorable"})
    return {"source": serialize_source(source, "control")}


@router.delete(
    "/workspaces/{workspace_id}/sources/{source_id}",
    auth=session_auth,
    response={200: OkResponse} | COMMON_ERROR_RESPONSES,
)
def delete_source(request, workspace_id: str, source_id: str):
    with transaction.atomic():
        locked = _locked_source_for_access(
            request.user,
            workspace_id,
            source_id,
            "control",
        )
        if locked is None:
            return Status(404, {"error": "source_not_found"})
        _membership, source = locked
        if source.status == "deleted":
            return Status(410, {"error": "source_deleted"})
        source.deletedFromStatus = source.status
        source.status = "deleted"
        source.deletedAt = timezone.now()
        source.deletedBy = request.user
        source.save(
            update_fields=[
                "status",
                "deletedFromStatus",
                "deletedAt",
                "deletedBy",
                "updatedAt",
            ]
        )
    return {"ok": True}


@router.delete(
    "/workspaces/{workspace_id}/sources/{source_id}/trash",
    auth=session_auth,
    response={200: OkResponse} | COMMON_ERROR_RESPONSES,
)
def permanently_delete_source(request, workspace_id: str, source_id: str):
    return _permanently_delete_source(request, workspace_id, source_id)


def _permanently_delete_source(request, workspace_id: str, source_id: str, *, expected_deleted_at=None):
    with transaction.atomic():
        locked = _locked_source_for_access(
            request.user,
            workspace_id,
            source_id,
            "control",
        )
        if locked is None:
            return Status(404, {"error": "source_not_found"})
        _membership, source = locked
        if source.status != "deleted":
            return Status(409, {"error": "source_not_deleted"})
        if source.purgedAt is not None:
            return Status(410, {"error": "source_purged"})
        if expected_deleted_at is not None:
            if source.deletedAt != expected_deleted_at:
                return Status(409, {"error": "source_changed"})
            if not trash_is_restorable(source.deletedAt, source.purgedAt):
                return Status(410, {"error": "source_expired"})
        source.audience.all().delete()
        source.purgedAt = timezone.now()
        source.save(update_fields=["purgedAt", "updatedAt"])
    return {"ok": True}


@router.get(
    "/workspaces/{workspace_id}/sources/{source_id}/objects",
    auth=session_auth,
    response={200: SourceObjectsEnvelope} | COMMON_ERROR_RESPONSES,
)
def list_source_objects(request, workspace_id: str, source_id: str):
    selected = _source_for_access(
        request.user,
        workspace_id,
        source_id,
        "read",
    )
    if selected is None:
        return Status(404, {"error": "source_not_found"})
    _membership, source = selected
    unavailable = _source_content_unavailable(source)
    if unavailable is not None:
        return unavailable
    objects = [
        serialize_source_object(item)
        for item in granted_source_objects(request.user, source)
    ]
    return {"objects": objects}


@router.post(
    "/workspaces/{workspace_id}/sources/{source_id}/objects",
    auth=session_auth,
    response={201: SourceObjectEnvelope} | COMMON_ERROR_RESPONSES,
)
def upload_source_object(request, workspace_id: str, source_id: str):
    selected = _source_for_member(request.user, workspace_id, source_id)
    if selected is None:
        return Status(404, {"error": "source_not_found"})
    membership, source = selected
    try:
        upload = request.FILES.get("file")
        if upload is None:
            raise ValueError("file_required")
        display_path = normalize_display_path(
            request.POST.get("displayPath") or upload.name
        )
        if not source_access_is_at_least(
            membership,
            source,
            "write",
        ):
            return Status(404, {"error": "source_not_found"})
        unavailable = _source_content_unavailable(source)
        if unavailable is not None:
            return unavailable
        metadata = store_upload(
            upload,
            f"workspaces/{workspace_id}/sources/{source.id}",
        )
    except ValueError as error:
        return Status(400, {"error": str(error)})
    try:
        with transaction.atomic():
            locked = _locked_source_for_access(
                request.user,
                workspace_id,
                source_id,
                "write",
            )
            if locked is None:
                delete_stored_object(metadata["storageKey"])
                return Status(404, {"error": "source_not_found"})
            _membership, source = locked
            unavailable = _source_content_unavailable(source)
            if unavailable is not None:
                delete_stored_object(metadata["storageKey"])
                return unavailable
            if source.sourceObjects.exclude(status="deleted").filter(displayPath=display_path).exists():
                delete_stored_object(metadata["storageKey"])
                return Status(409, {"error": "source_import_path_conflict"})
            item = SourceObject.objects.create(
                workspace_id=source.workspace_id,
                source=source,
                objectType="file",
                displayPath=display_path,
                displayName=metadata["displayName"],
                contentType=metadata["contentType"],
                sizeBytes=metadata["sizeBytes"],
                sha256=metadata["sha256"],
                storageKey=metadata["storageKey"],
                sourceVersion=metadata["sha256"],
                status="ready",
            )
            source.status = "ready"
            source.failureReason = ""
            source.save(update_fields=["status", "failureReason", "updatedAt"])
    except Exception:
        delete_stored_object(metadata["storageKey"])
        raise
    return Status(201, {"object": serialize_source_object(item)})


@router.post(
    "/workspaces/{workspace_id}/sources/{source_id}/objects/trash",
    auth=session_auth,
    response={200: TrashSourceFilesResponse} | COMMON_ERROR_RESPONSES,
)
def trash_source_files(request, workspace_id: str, source_id: str, payload: TrashSourceFilesRequest):
    with transaction.atomic():
        locked = _locked_source_for_access(request.user, workspace_id, source_id, "write")
        if locked is None:
            return Status(404, {"error": "source_not_found"})
        _, source = locked
        if source.status == "deleted":
            return Status(410, {"error": "source_deleted"})
        selected = {entry.id: entry.source_version for entry in payload.objects}
        versions = dict(source.sourceObjects.select_for_update().filter(
            pk__in=selected, workspace_id=workspace_id, objectType="file", deletedAt__isnull=True,
        ).exclude(status="deleted").order_by("pk").values_list("pk", "sourceVersion"))
        deleted, failed = [], []
        for pk, version in selected.items():
            if versions.get(pk) == version:
                deleted.append(pk)
            else:
                failed.append(pk)
        now = timezone.now()
        source.sourceObjects.filter(pk__in=deleted).update(
            status="deleted", deletedFromStatus=F("status"), deletedAt=now,
            deletionGeneration=F("deletionGeneration") + 1, updatedAt=now,
        )
        return {"deletedIds": deleted, "failedIds": failed}


def _restorable_file(source, object_id, generation, *, lock=False):
    query = source.sourceObjects.filter(
        pk=object_id, workspace_id=source.workspace_id, objectType="file", status="deleted",
    ).exclude(deletedFromStatus="")
    item = (query.select_for_update() if lock else query).first()
    if item is None:
        raise KnowledgeError("source_object_not_found", 404)
    if not trash_is_restorable(item.deletedAt, item.purgedAt):
        raise KnowledgeError("source_object_expired", 410)
    if item.deletionGeneration != generation:
        raise KnowledgeError("source_object_changed", 409)
    return item


def purge_source_file(request, workspace_id: str, source_id: str, object_id: str, deletion_generation: int):
    with transaction.atomic():
        locked = _locked_source_for_access(request.user, workspace_id, source_id, "control")
        if locked is None:
            return Status(404, {"error": "source_not_found"})
        _, source = locked
        if source.status == "deleted" or source.purgedAt is not None:
            return Status(410, {"error": "source_deleted"})
        try:
            item = _restorable_file(source, object_id, deletion_generation, lock=True)
        except KnowledgeError as error:
            return Status(error.status, {"error": error.code})
        item.purgedAt = timezone.now()
        item.save(update_fields=["purgedAt", "updatedAt"])
        # Expiration skips purged files. Queue their resources in this same transaction.
        tombstone_stored_resources(item)
        DerivedResource.objects.filter(
            ownerKind="sourceObject", ownerId=item.pk, deletionGeneration=item.deletionGeneration,
        ).exclude(state="cleaned").update(tombstonedAt=trash_cutoff(item.purgedAt))
    return {"ok": True}


@router.post(
    "/workspaces/{workspace_id}/sources/{source_id}/objects/{object_id}/restore",
    auth=session_auth,
    response={200: OkResponse} | COMMON_ERROR_RESPONSES,
)
def restore_source_file(request, workspace_id: str, source_id: str, object_id: str, payload: RestoreSourceFileRequest):
    selected = _source_for_access(request.user, workspace_id, source_id, "write")
    if selected is None:
        return Status(404, {"error": "source_not_found"})
    _, source = selected
    if source.status == "deleted":
        return Status(410, {"error": "source_deleted"})
    try:
        item = _restorable_file(source, object_id, payload.deletion_generation)
        verify_source_original(item)
        specification = document_specification()
        with transaction.atomic():
            # Keep the same task -> source -> file lock order as index publication.
            task = lock_source_index_task(item, specification) if specification else None
            locked = _locked_source_for_access(request.user, workspace_id, source_id, "write")
            if locked is None:
                raise KnowledgeError("source_not_found", 404)
            _, source = locked
            if source.status == "deleted":
                raise KnowledgeError("source_deleted", 410)
            current = _restorable_file(source, object_id, payload.deletion_generation, lock=True)
            if (current.contentGeneration != item.contentGeneration or current.storageKey != item.storageKey
                    or current.sha256 != item.sha256 or current.sizeBytes != item.sizeBytes
                    or document_specification() != specification):
                raise KnowledgeError("source_object_changed", 409)
            if source.sourceObjects.exclude(status="deleted").filter(displayPath=current.displayPath).exists():
                raise KnowledgeError("source_import_path_conflict", 409)
            current.status, current.deletedFromStatus, current.deletedAt = current.deletedFromStatus, "", None
            current.save(update_fields=["status", "deletedFromStatus", "deletedAt", "updatedAt"])
            if current.status == "ready" and source.status == "ready" and specification:
                restore_source_index(current, specification, task)
    except KnowledgeError as error:
        return Status(error.status, {"error": error.code})
    return {"ok": True}


@router.post(
    "/workspaces/{workspace_id}/sources/{source_id}/objects/import",
    auth=session_auth,
    response={202: SourceImportEnvelope} | COMMON_ERROR_RESPONSES,
    openapi_extra={
        "requestBody": {
            "required": True,
            "content": {
                "multipart/form-data": {
                    "schema": {
                        "type": "object",
                        "additionalProperties": False,
                        "required": ["files", "displayPaths"],
                        "properties": {
                            "files": {
                                "type": "array", "minItems": 1, "maxItems": MAX_SOURCE_IMPORT_FILES,
                                "items": {"type": "string", "format": "binary"},
                            },
                            "displayPaths": {
                                "type": "array", "minItems": 1, "maxItems": MAX_SOURCE_IMPORT_FILES,
                                "items": {"type": "string", "maxLength": 1000},
                            },
                        },
                    },
                },
            },
        },
    },
)
def import_source_materials(request, workspace_id: str, source_id: str):
    selected = _source_for_access(request.user, workspace_id, source_id, "write")
    if selected is None:
        return Status(404, {"error": "source_not_found"})
    _, source = selected
    unavailable = _source_content_unavailable(source)
    if unavailable is not None:
        return unavailable
    try:
        if (
            request.content_type != "multipart/form-data"
            or set(request.FILES) - {"files"}
            or set(request.POST) - {"displayPaths"}
        ):
            raise KnowledgeError("source_import_fields_invalid", 400)
        parts = source_import_parts(request.FILES.getlist("files"), request.POST.getlist("displayPaths"))
        specification = document_specification()
        if specification is None:
            raise KnowledgeError("material_processor_unavailable", 503)
        with staged_source_uploads(source, parts, specification.payload["options"]["maxInputBytes"]) as stored:
            with transaction.atomic():
                locked = _locked_source_for_access(request.user, workspace_id, source_id, "write")
                if locked is None:
                    raise KnowledgeError("source_not_found", 404)
                _, source = locked
                if source.status == "deleted":
                    raise KnowledgeError("source_deleted", 410)
                specification = document_specification()
                if specification is None:
                    raise KnowledgeError("material_processor_unavailable", 503)
                objects = import_source_objects(source, stored, specification)
    except KnowledgeError as error:
        return Status(error.status, {"error": error.code})
    return Status(202, {"objects": objects, "processingSpecDigest": specification.pk})


@router.get(
    "/workspaces/{workspace_id}/sources/{source_id}/objects/index",
    auth=session_auth,
    response={200: SourceIndexEnvelope} | COMMON_ERROR_RESPONSES,
)
def list_source_object_index(request, workspace_id: str, source_id: str, cursor: str | None = None):
    selected = _source_for_access(request.user, workspace_id, source_id, "read")
    if selected is None:
        return Status(404, {"error": "source_not_found"})
    membership, source = selected
    unavailable = _source_content_unavailable(source)
    if unavailable is not None:
        return unavailable
    if cursor is not None and (not cursor or len(cursor) > 64 or "\0" in cursor):
        return Status(400, {"error": "source_index_cursor_invalid"})
    specification = document_specification()
    current_membership = WorkspaceMembership.objects.filter(
        pk=membership.pk, user=request.user, workspace_id=workspace_id,
        workspace__status="active", role__in=WORKSPACE_ROLES,
    )
    readable = readable_sources_for_memberships(workspace_id, current_membership).filter(status="ready")
    objects = source_index_objects(source).filter(source_id__in=readable.values("pk"))
    return {
        **source_index_page(objects, specification, cursor),
        "processingSpecDigest": specification.pk if specification is not None else None,
    }


@router.post(
    "/workspaces/{workspace_id}/sources/{source_id}/objects/index/retry",
    auth=session_auth,
    response={202: RetrySourceFilesResponse} | COMMON_ERROR_RESPONSES,
)
def retry_source_files(request, workspace_id: str, source_id: str, payload: RetrySourceFilesRequest):
    selected = _source_for_access(request.user, workspace_id, source_id, "write")
    if selected is None:
        return Status(404, {"error": "source_not_found"})
    _, source = selected
    if source.status == "deleted":
        return Status(410, {"error": "source_deleted"})
    versions = {entry.id: entry.source_version for entry in payload.objects}
    try:
        with transaction.atomic():
            tasks = lock_source_index_batch(source, versions, payload.processing_spec_digest)
            locked = _locked_source_for_access(request.user, workspace_id, source_id, "write")
            if locked is None:
                return Status(404, {"error": "source_not_found"})
            _, source = locked
            if source.status == "deleted":
                return Status(410, {"error": "source_deleted"})
            accepted = retry_source_index_batch(source, versions, payload.processing_spec_digest, tasks)
    except KnowledgeError as error:
        return Status(error.status, {"error": error.code})
    return Status(202, {"acceptedIds": [pk for pk in versions if pk in accepted],
                        "failedIds": [pk for pk in versions if pk not in accepted]})


@router.post(
    "/workspaces/{workspace_id}/sources/{source_id}/objects/{object_id}/index/retry",
    auth=session_auth,
    response={202: SourceIndexRetryEnvelope} | COMMON_ERROR_RESPONSES,
)
def retry_source_object_index(request, workspace_id: str, source_id: str, object_id: str):
    selected = _source_for_access(request.user, workspace_id, source_id, "write")
    if selected is None:
        return Status(404, {"error": "source_not_found"})
    _, source = selected
    unavailable = _source_content_unavailable(source)
    if unavailable is not None:
        return unavailable
    item = source_index_objects(source).filter(pk=object_id).first()
    if item is None or not item.sha256:
        return Status(404, {"error": "source_object_not_found"})
    specification = document_specification()
    if specification is None:
        return Status(503, {"error": "material_processor_unavailable"})
    try:
        with transaction.atomic():
            # Platform publication locks the task before the Source and its object.
            task = lock_source_index_task(item, specification)
            locked = _locked_source_for_access(request.user, workspace_id, source_id, "write")
            if locked is None:
                raise KnowledgeError("source_not_found", 404)
            _, source = locked
            if source.status == "deleted":
                raise KnowledgeError("source_deleted", 410)
            current = source_index_objects(source).filter(pk=object_id).first()
            if current is None:
                raise KnowledgeError("source_object_not_found", 404)
            current_specification = document_specification()
            if (
                source.status != "ready"
                or current.contentGeneration != item.contentGeneration
                or current.sha256 != item.sha256
                or current_specification is None
                or current_specification.pk != specification.pk
            ):
                raise KnowledgeError("source_index_changed", 409)
            result = retry_source_index(current, specification, task)
    except KnowledgeError as error:
        return Status(error.status, {"error": error.code})
    return Status(202, {"object": result, "processingSpecDigest": specification.pk})


@router.get(
    "/workspaces/{workspace_id}/sources/{source_id}/grants",
    auth=session_auth,
    response={200: SourceGrantsEnvelope} | COMMON_ERROR_RESPONSES,
)
def list_source_grants(request, workspace_id: str, source_id: str):
    selected = _source_for_access(
        request.user,
        workspace_id,
        source_id,
        "control",
    )
    if selected is None:
        return Status(404, {"error": "source_not_found"})
    _membership, source = selected
    if source.status == "deleted":
        return Status(410, {"error": "source_deleted"})
    return {
        "grants": [
            _serialize_source_grant(grant)
            for grant in source.grants.order_by("createdAt", "id")
        ]
    }


@router.post(
    "/workspaces/{workspace_id}/sources/{source_id}/grants",
    auth=session_auth,
    response={201: SourceGrantEnvelope} | COMMON_ERROR_RESPONSES,
)
def create_source_grant(
    request,
    workspace_id: str,
    source_id: str,
    payload: CreateSourceGrantRequest,
):
    with transaction.atomic():
        locked = _locked_source_for_access(
            request.user,
            workspace_id,
            source_id,
            "control",
        )
        if locked is None:
            return Status(404, {"error": "source_not_found"})
        membership, source = locked
        if source.status == "deleted":
            return Status(410, {"error": "source_deleted"})
        workspace_group_id = payload.workspace_group_id.strip()
        if not workspace_group_id:
            return Status(400, {"error": "invalid_source_grant"})
        workspace_group = WorkspaceGroup.objects.select_for_update().filter(
            id=workspace_group_id,
            workspace_id=membership.workspace_id,
        ).first()
        if workspace_group is None or retained_only_groups(workspace_id).filter(pk=workspace_group_id).exists() or (
            source.audience.exists() and not source.audience.filter(group_id=workspace_group_id).exists()
        ):
            return Status(400, {"error": "invalid_source_grant"})
        if SourceGrant.objects.filter(
            source=source,
            workspaceGroup=workspace_group,
        ).exists():
            return Status(409, {"error": "source_grant_exists"})
        grant = SourceGrant.objects.create(
            workspace_id=membership.workspace_id,
            source=source,
            workspaceGroup=workspace_group,
            accessLevel=payload.access_level,
            createdBy=request.user,
        )
    return Status(
        201,
        {"grant": _serialize_source_grant(grant)},
    )


@router.patch(
    "/workspaces/{workspace_id}/sources/{source_id}/grants/{grant_id}",
    auth=session_auth,
    response={200: SourceGrantEnvelope} | COMMON_ERROR_RESPONSES,
)
def update_source_grant(
    request,
    workspace_id: str,
    source_id: str,
    grant_id: str,
    payload: UpdateSourceGrantRequest,
):
    with transaction.atomic():
        locked = _locked_source_for_access(
            request.user,
            workspace_id,
            source_id,
            "control",
        )
        if locked is None:
            return Status(404, {"error": "source_not_found"})
        membership, source = locked
        if source.status == "deleted":
            return Status(410, {"error": "source_deleted"})
        grant = SourceGrant.objects.select_for_update().filter(
            id=grant_id,
            workspace_id=membership.workspace_id,
            source=source,
        ).first()
        if grant is None:
            return Status(404, {"error": "source_grant_not_found"})
        if grant.accessLevel == payload.access_level:
            return Status(409, {"error": "source_grant_access_unchanged"})
        grant.accessLevel = payload.access_level
        grant.save(update_fields=["accessLevel"])
    return {"grant": _serialize_source_grant(grant)}


@router.delete(
    "/workspaces/{workspace_id}/sources/{source_id}/grants/{grant_id}",
    auth=session_auth,
    response={200: OkResponse} | COMMON_ERROR_RESPONSES,
)
def delete_source_grant(
    request,
    workspace_id: str,
    source_id: str,
    grant_id: str,
):
    with transaction.atomic():
        locked = _locked_source_for_access(
            request.user,
            workspace_id,
            source_id,
            "control",
        )
        if locked is None:
            return Status(404, {"error": "source_not_found"})
        membership, source = locked
        if source.status == "deleted":
            return Status(410, {"error": "source_deleted"})
        grant = SourceGrant.objects.select_for_update().filter(
            id=grant_id,
            workspace_id=membership.workspace_id,
            source=source,
        ).first()
        if grant is None:
            return Status(404, {"error": "source_grant_not_found"})
        grant.delete()
    return {"ok": True}


def _source_content_unavailable(source: Source):
    if source.status == "deleted":
        return Status(410, {"error": "source_deleted"})
    return None


def _source_for_member(user, workspace_id: str, source_id: str):
    membership = workspace_membership_for(user, workspace_id)
    if not feature_allowed(membership, "library"):
        return None
    try:
        source = Source.objects.get(id=source_id, workspace_id=workspace_id)
    except Source.DoesNotExist:
        return None
    return membership, source


def _source_for_access(
    user,
    workspace_id: str,
    source_id: str,
    required_access: str,
):
    selected = _source_for_member(user, workspace_id, source_id)
    if selected is None:
        return None
    membership, source = selected
    if not source_access_is_at_least(
        membership,
        source,
        required_access,
    ):
        return None
    return membership, source


def _locked_source_for_access(
    user,
    workspace_id: str,
    source_id: str,
    required_access: str,
):
    membership = locked_workspace_membership_for(user, workspace_id)
    if not feature_allowed(membership, "library"):
        return None
    source = Source.objects.select_for_update().filter(
        id=source_id,
        workspace_id=workspace_id,
    ).first()
    if source is None or not source_access_is_at_least(
        membership,
        source,
        required_access,
    ):
        return None
    return membership, source
