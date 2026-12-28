import hashlib
import json
from datetime import datetime
from typing import Annotated, Literal

from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError
from django.db.models import Exists, OuterRef, Q, Value
from django.db.models.functions import Collate
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from ninja import Router, Status
from pydantic import AwareDatetime, Field, field_validator

from app_core.feature_access import feature_allowed
from app_core.models import Source, SourceObject, UserLibraryObject
from app_core.trash_retention import TRASH_RETENTION, trash_cutoff
from app_core.workspace_access import (
    WORKSPACE_ADMIN_ROLES,
    source_grants_for_membership,
    workspace_membership_for,
)

from . import library as library_actions
from . import sources as source_actions
from .response_schema import COMMON_ERROR_RESPONSES, TrashEnvelope
from .schema import StrictSchema
from .security import session_auth
from .serialization import user_contact
from .trash_pagination import TRASH_PAGE_SIZE, read_trash_cursor, trash_page


router = Router(tags=["trash"], by_alias=True)
LOCATION_KINDS = frozenset({"libraryRoot", "libraryFolder"})
QUERY_FIELDS = {
    "cursor",
    "query",
    "kind",
    "scope",
    "locationKind",
    "locationId",
    "deletedByUserId",
}
TRASH_ITEM_KINDS = {"library", "source", "sourceObject"}


def _query_value(request, name: str) -> str:
    return request.GET.get(name, "").strip()


def _read_filters(request) -> dict:
    query = _query_value(request, "query")
    kind = _query_value(request, "kind")
    scope = _query_value(request, "scope")
    location_kind = _query_value(request, "locationKind")
    location_id = _query_value(request, "locationId")
    deleted_by_user_id = _query_value(request, "deletedByUserId")
    if "query" in request.GET and (not query or len(query) > 200 or "\x00" in query):
        raise ValueError("trash_query_invalid")
    if kind and kind != "library":
        raise ValueError("trash_filter_invalid")
    if scope and scope != "privateLibrary":
        raise ValueError("trash_filter_invalid")
    if location_kind and location_kind not in LOCATION_KINDS:
        raise ValueError("trash_filter_invalid")
    location_requires_id = location_kind in {"libraryFolder"}
    if location_requires_id != bool(location_id):
        raise ValueError("trash_filter_invalid")
    if deleted_by_user_id:
        try:
            parsed_user_id = get_user_model()._meta.pk.to_python(deleted_by_user_id)
        except (TypeError, ValueError, ValidationError):
            raise ValueError("trash_filter_invalid") from None
        if str(parsed_user_id) != deleted_by_user_id:
            raise ValueError("trash_filter_invalid")
    return {
        "query": query,
        "kind": kind,
        "scope": scope,
        "locationKind": location_kind,
        "locationId": location_id,
        "deletedByUserId": deleted_by_user_id,
    }


def _filter_hash(filters: dict) -> str:
    canonical = json.dumps(filters, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _after_cursor(queryset, kind: str, position: tuple[datetime, str, str] | None):
    queryset = queryset.alias(trash_sort_id=Collate("id", "C")).order_by(
        "-deletedAt", "trash_sort_id"
    )
    if position is None:
        return queryset
    deleted_at, item_kind, item_id = position
    if kind != item_kind:
        # Ties sort by kind (library, source, sourceObject), then ID.
        lookup = "deletedAt__lte" if kind > item_kind else "deletedAt__lt"
        return queryset.filter(**{lookup: deleted_at})
    return queryset.filter(
        Q(deletedAt__lt=deleted_at)
        | Q(deletedAt=deleted_at, trash_sort_id__gt=item_id)
    )


def _actor(user) -> dict | None:
    if user is None:
        return None
    return {"userId": str(user.id), **user_contact(user)}


def _location(kind: str, identity: str | None, label: str) -> dict:
    return {"kind": kind, "id": identity, "label": label, "scope": "privateLibrary"}


def _item(item) -> dict:
    return {
        "id": item.id,
        "kind": "library",
        "title": item.displayName,
        "deletedAt": item.deletedAt.isoformat(),
        "expiresAt": (item.deletedAt + TRASH_RETENTION).isoformat(),
        "scope": "privateLibrary",
        "location": _location(
            "libraryFolder" if item.parentFolder_id else "libraryRoot",
            item.parentFolder_id,
            item.parentFolder.displayName if item.parentFolder_id else "私人",
        ),
        "deletedBy": _actor(item.deletedBy),
    }


def _filter_library(filters, library):
    if filters["query"]:
        library = library.filter(displayName__icontains=filters["query"])
    if filters["deletedByUserId"]:
        library = library.filter(deletedBy_id=filters["deletedByUserId"])
    if filters["locationKind"] == "libraryRoot":
        library = library.filter(parentFolder__isnull=True)
    elif filters["locationKind"] == "libraryFolder":
        library = library.filter(parentFolder_id=filters["locationId"])
    return library


def _source_object_items(membership, query, cutoff, position, limit):
    files = SourceObject.objects.filter(
        workspace_id=membership.workspace_id,
        source__workspace_id=membership.workspace_id,
        source__purgedAt__isnull=True,
        objectType="file",
        status="deleted",
        purgedAt__isnull=True,
        deletedAt__gt=cutoff,
    ).exclude(source__status="deleted").exclude(deletedFromStatus="")
    can_purge = Value(True)
    if membership.role not in WORKSPACE_ADMIN_ROLES:
        grants = source_grants_for_membership(membership).filter(accessLevel__in=("write", "control"))
        files = files.filter(source_id__in=grants.values("source_id"))
        can_purge = Exists(grants.filter(source_id=OuterRef("source_id"), accessLevel="control"))
    if query:
        files = files.filter(Q(displayPath__icontains=query) | Q(source__name__icontains=query))
    rows = _after_cursor(files, "sourceObject", position).values(
        "id", "displayPath", "source_id", "source__name", "deletionGeneration", "deletedAt",
        can_purge=can_purge,
    )
    for row in rows[:limit]:
        yield row["deletedAt"], {
            "id": row["id"],
            "kind": "sourceObject",
            "title": row["displayPath"],
            "sourceId": row["source_id"],
            "sourceName": row["source__name"],
            "deletionGeneration": row["deletionGeneration"],
            "canPurge": row["can_purge"],
            "deletedAt": row["deletedAt"].isoformat(),
            "expiresAt": (row["deletedAt"] + TRASH_RETENTION).isoformat(),
        }


def _filter_options(library) -> dict:
    actor_ids = library.exclude(deletedBy__isnull=True).values_list("deletedBy_id", flat=True)
    users = get_user_model().objects.filter(id__in=actor_ids).order_by("username", "id")
    locations = []
    if library.filter(parentFolder__isnull=True).exists():
        locations.append(_location("libraryRoot", None, "私人"))
    locations.extend(
        _location("libraryFolder", folder_id, name)
        for folder_id, name in library.exclude(parentFolder__isnull=True)
        .values_list("parentFolder_id", "parentFolder__displayName")
        .distinct()
    )
    locations.sort(key=lambda item: (item["label"], item["kind"], item["id"] or ""))
    return {"deletedBy": [_actor(user) for user in users], "locations": locations}


@router.get(
    "/workspaces/{workspace_id}/trash",
    auth=session_auth,
    response={200: TrashEnvelope} | COMMON_ERROR_RESPONSES,
    openapi_extra={"parameters": [
        {"in": "query", "name": name, "required": False, "schema": {"type": "string"}}
        for name in sorted(QUERY_FIELDS)
    ]},
)
def list_trash(request, workspace_id: str):
    membership = workspace_membership_for(request.user, workspace_id)
    if not feature_allowed(membership, "library"):
        return Status(404, {"error": "workspace_not_found"})
    try:
        filters = _read_filters(request)
        filter_hash = _filter_hash({"workspaceId": workspace_id, **filters})
        cursor = read_trash_cursor(
            request,
            "trash",
            {"deletedAt", "itemKind", "id", "filterHash"},
            QUERY_FIELDS,
        )
        deleted_at = parse_datetime(cursor["deletedAt"]) if cursor else None
        if cursor and (
            deleted_at is None
            or not timezone.is_aware(deleted_at)
            or not isinstance(cursor["itemKind"], str)
            or cursor["itemKind"] not in TRASH_ITEM_KINDS
            or not isinstance(cursor["id"], str)
            or not cursor["id"]
            or "\x00" in cursor["id"]
            or cursor["filterHash"] != filter_hash
        ):
            raise ValueError
    except TypeError:
        return Status(400, {"error": "trash_cursor_invalid"})
    except ValueError as error:
        code = str(error)
        if code not in {"trash_query_invalid", "trash_filter_invalid"}:
            code = "trash_cursor_invalid"
        return Status(400, {"error": code})

    cutoff = trash_cutoff()
    library = UserLibraryObject.objects.filter(
        owner=request.user,
        objectKind__in=library_actions.LIBRARY_FILE_KINDS,
        status="deleted",
        purgedAt__isnull=True,
        deletedAt__gt=cutoff,
    )
    filter_options = _filter_options(library)
    position = (deleted_at, cursor["itemKind"], cursor["id"]) if cursor else None
    library = _after_cursor(_filter_library(filters, library), "library", position).select_related(
        "parentFolder", "deletedBy"
    )
    limit = TRASH_PAGE_SIZE + 1
    items = [(item.deletedAt, _item(item)) for item in library[:limit]]
    if not any(filters[key] for key in ("kind", "scope", "locationKind", "deletedByUserId")):
        sources = Source.objects.filter(
            workspace_id=workspace_id,
            status="deleted",
            purgedAt__isnull=True,
            deletedAt__gt=cutoff,
        )
        if membership.role not in WORKSPACE_ADMIN_ROLES:
            control_grants = source_grants_for_membership(membership).filter(accessLevel="control")
            sources = sources.filter(pk__in=control_grants.values("source_id"))
        if filters["query"]:
            sources = sources.filter(name__icontains=filters["query"])
        sources = _after_cursor(sources, "source", position).values("id", "name", "deletedAt")
        items.extend((source["deletedAt"], {
            "id": source["id"],
            "kind": "source",
            "title": source["name"],
            "deletedAt": source["deletedAt"].isoformat(),
            "expiresAt": (source["deletedAt"] + TRASH_RETENTION).isoformat(),
        }) for source in sources[:limit])
        items.extend(_source_object_items(membership, filters["query"], cutoff, position, limit))
        # Stable sort retains the kind and ID order used by the cursor at ties.
        items.sort(key=lambda entry: entry[0], reverse=True)
    page, next_cursor, has_more = trash_page(
        [item for _, item in items],
        "trash",
        lambda item: {
            "deletedAt": item["deletedAt"],
            "itemKind": item["kind"],
            "id": item["id"],
            "filterHash": filter_hash,
        },
    )
    return {
        "items": page,
        "filterOptions": filter_options,
        "nextCursor": next_cursor,
        "hasMore": has_more,
    }


TrashId = Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[^\x00]+$")]


class DeletedResource(StrictSchema):
    kind: Literal["library", "source"]
    id: TrashId
    deleted_at: AwareDatetime

    @field_validator("deleted_at", mode="before")
    @classmethod
    def parse_deletion_time(cls, value):
        if not isinstance(value, str):
            raise ValueError("deletion_time_required")
        return parse_datetime(value)


class DeletedSourceFile(StrictSchema):
    kind: Literal["sourceObject"]
    id: TrashId
    source_id: TrashId
    deletion_generation: int = Field(ge=1)


class TrashBatchRequest(StrictSchema):
    items: list[DeletedResource | DeletedSourceFile] = Field(min_length=1, max_length=1000)

    @field_validator("items")
    @classmethod
    def unique_items(cls, items):
        if len({(item.kind, item.id) for item in items}) != len(items):
            raise ValueError("duplicate_trash_item")
        return items


class TrashFailure(StrictSchema):
    index: int = Field(ge=0)
    error: str


class TrashBatchResponse(StrictSchema):
    succeeded: list[int]
    failed: list[TrashFailure]


def _apply_item(request, workspace_id, item, *, purge):
    if item.kind == "library":
        action = library_actions._permanently_delete_library_object if purge else library_actions._restore_library_object
        return action(request, item.id, expected_deleted_at=item.deleted_at)
    if item.kind == "source":
        action = source_actions._permanently_delete_source if purge else source_actions._restore_source
        return action(request, workspace_id, item.id, expected_deleted_at=item.deleted_at)
    if purge:
        return source_actions.purge_source_file(
            request, workspace_id, item.source_id, item.id, item.deletion_generation,
        )
    return source_actions.restore_source_file(
        request, workspace_id, item.source_id, item.id,
        source_actions.RestoreSourceFileRequest(deletionGeneration=item.deletion_generation),
    )


def _apply_batch(request, workspace_id, payload, *, purge):
    if not feature_allowed(workspace_membership_for(request.user, workspace_id), "library"):
        return Status(404, {"error": "workspace_not_found"})
    if request.GET:
        return Status(400, {"error": "trash_query_invalid"})
    succeeded, failed = [], []
    # Each action locks and commits independently. Never hold other rows while
    # verifying a file's original bytes or waiting for the indexing worker.
    for index, item in enumerate(payload.items):
        result = _apply_item(request, workspace_id, item, purge=purge)
        if isinstance(result, Status):
            failed.append({"index": index, "error": result.value["error"]})
        else:
            succeeded.append(index)
    return {"succeeded": succeeded, "failed": failed}


@router.post(
    "/workspaces/{workspace_id}/trash/restore",
    auth=session_auth,
    response={200: TrashBatchResponse} | COMMON_ERROR_RESPONSES,
)
def restore_trash_items(request, workspace_id: str, payload: TrashBatchRequest):
    return _apply_batch(request, workspace_id, payload, purge=False)


@router.post(
    "/workspaces/{workspace_id}/trash/purge",
    auth=session_auth,
    response={200: TrashBatchResponse} | COMMON_ERROR_RESPONSES,
)
def purge_trash_items(request, workspace_id: str, payload: TrashBatchRequest):
    return _apply_batch(request, workspace_id, payload, purge=True)
