"""Bounded metadata discovery; does not process or search document bodies."""
from django.core import signing
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from .assets import MAX_DIRECT_INPUT_BYTES, DeferredInputResolutionError, resolved_input_for_link, allocated_virtual_paths
from .library_materials import library_descriptor, personal_library_allowed, resolve_library_input, input_identity
from .material_access import declared_inputs_for_run
from .material_contract import MATERIAL_SCOPES, KnowledgeError
from .models import UserLibraryObject, SessionAssetLink
from .shared_materials import (current_shared_source_ids, shared_descriptor, shared_material_objects,
                               shared_materials_changed, shared_source_digest, is_unavailable_attachment_from_selected_source)


def _attached_metadata(run, ref, declared):
    try:
        library = resolve_library_input(run, ref, include_content=False)
        if library is not None:
            resolved, _source, owner = library
        else:
            link = SessionAssetLink.objects.select_related("sourceObject__source", "userLibraryObject", "artifact").get(
                id=ref, session_id=run.session_id, workspace_id=run.workspace_id, attachedBy_id=run.user_id)
            resolved = resolved_input_for_link(run, link, allocated_virtual_paths(run)[ref])
            owner = link.sourceObject or link.userLibraryObject or link.artifact
        if input_identity(resolved) != declared["inputIdentity"] or resolved["sizeBytes"] != declared["sizeBytes"]:
            raise KnowledgeError("knowledge_input_binding_invalid", 409)
        return resolved, owner
    except SessionAssetLink.DoesNotExist:
        raise KnowledgeError("knowledge_input_not_authorized", 403) from None
    except DeferredInputResolutionError as error:
        raise KnowledgeError(error.errorCode, 409) from error


def list_materials(access, *, scope="all", query=None, folder=None, cursor=None, limit=50):
    if (scope not in MATERIAL_SCOPES or type(limit) is not int or not 1 <= limit <= 100
            or (scope == "shared" and folder is not None)):
        raise KnowledgeError("material_list_arguments_invalid", 400)
    run = access.agent_run
    personal = personal_library_allowed(run)
    if scope == "library" and not personal:
        raise KnowledgeError("knowledge_input_not_authorized", 403)
    selection = {"run": run.pk, "scope": scope, "query": query, "folder": folder}
    after = ""
    as_of = timezone.now()
    shared_enabled = scope in {"all", "shared"} and not folder
    source_ids = current_shared_source_ids(run) if shared_enabled else ()
    shared_digest = shared_source_digest(source_ids)
    if cursor is not None:
        try:
            decoded = signing.loads(cursor, salt="workspace.material.list.v1", fallback_keys=[])
            fields = {"selection", "after"}
            if (not isinstance(decoded, dict) or set(decoded) not in (fields, fields | {"sharedScope", "asOf"})
                    or decoded["selection"] != selection or not isinstance(decoded["after"], str)):
                raise ValueError
            after = decoded["after"]
            as_of = parse_datetime(decoded["asOf"]) if "asOf" in decoded else as_of
            if as_of is None or as_of.utcoffset() is None:
                raise ValueError
        except (signing.BadSignature, ValueError, TypeError):
            raise KnowledgeError("material_list_cursor_invalid", 400) from None
        if decoded.get("sharedScope") != shared_digest or shared_materials_changed(run, source_ids, as_of):
            raise KnowledgeError("material_list_refresh_required", 409)

    items = {}
    declared = declared_inputs_for_run(run)
    shared = shared_material_objects(run).filter(source_id__in=source_ids) if source_ids else None
    captured_source_versions = {
        (identity["ownerId"], identity["generation"], identity["sha256"], item["sizeBytes"])
        for item in declared.values() if (identity := item["inputIdentity"])["ownerKind"] == "sourceObject"
    }
    shared_attachments = set()
    if shared is not None and captured_source_versions:
        captured_ids = {version[0] for version in captured_source_versions}
        shared_attachments = {version[0] for version in shared.filter(pk__in=captured_ids).values_list(
            "pk", "contentGeneration", "sha256", "sizeBytes") if version in captured_source_versions}
    if scope in {"attached", "all", "shared"}:
        for ref, item in declared.items():
            identity = item["inputIdentity"]
            if scope == "shared" and (identity["ownerKind"] != "sourceObject" or identity["ownerId"] not in shared_attachments):
                continue
            if query and query.casefold() not in item["displayName"].casefold():
                continue
            try:
                _resolved, owner = _attached_metadata(run, ref, item)
            except KnowledgeError as error:
                if scope in {"all", "shared"} and is_unavailable_attachment_from_selected_source(run, item, error.code):
                    continue
                raise
            if folder is not None and getattr(owner, "parentFolder_id", None) != (folder or None):
                continue
            sources = ["attached", "library"] if scope == "all" and personal and item["inputIdentity"]["ownerKind"] == "userLibraryObject" else ["attached"]
            if identity["ownerKind"] == "sourceObject" and identity["ownerId"] in shared_attachments:
                sources.append("shared")
            items[ref] = {"inputRef": ref, "displayName": item["displayName"], "contentType": item["contentType"],
                          "sizeBytes": item["sizeBytes"], "objectRef": item["inputIdentity"]["ownerId"],
                          "ownerKind": item["inputIdentity"]["ownerKind"], "sources": sources,
                          "canFetchOriginal": item["sizeBytes"] <= MAX_DIRECT_INPUT_BYTES, "contentState": "unknown"}
    if scope in {"library", "all"} and personal:
        library = UserLibraryObject.objects.filter(owner_id=run.user_id, status="ready")
        if query:
            library = library.filter(displayName__icontains=query)
        if folder is not None:
            if folder and not UserLibraryObject.objects.filter(pk=folder, owner_id=run.user_id, status="ready", objectKind="folder").exists():
                raise KnowledgeError("library_folder_not_found", 404)
            library = library.filter(parentFolder_id=folder or None)
        # The stable cursor is an object/ref key, not an offset into mutable names.
        # Query only one bounded page past the key; attached entries are at most 64.
        library = library.order_by("id")
        library_after = after.split("|", 1)[1] if after.startswith("library|") else ""
        if library_after:
            library = library.filter(id__gt=library_after)
        for owner in library[:limit + 1]:
            if owner.objectKind == "folder":
                ref = "folder:" + owner.pk
                resolved = {"inputRef": ref, "displayName": owner.displayName,
                            "contentType": owner.contentType, "sizeBytes": 0}
            else:
                resolved = library_descriptor(run, owner)
                ref = resolved["inputRef"]
            sources = list(dict.fromkeys(items.get(ref, {}).get("sources", []) + ["library"]))
            items[ref] = {**{key: resolved[key] for key in ("inputRef", "displayName", "contentType", "sizeBytes")},
                "objectRef": owner.pk, "ownerKind": "userLibraryObject", "objectKind": owner.objectKind,
                "parentFolderId": owner.parentFolder_id, "sources": sources,
                "canFetchOriginal": owner.objectKind != "folder" and (owner.sizeBytes or 0) <= MAX_DIRECT_INPUT_BYTES,
                "contentState": "not_applicable" if owner.objectKind == "folder" else "unknown"}
    if shared is not None:
        shared = shared.exclude(pk__in=shared_attachments)
        if query:
            shared = shared.filter(displayName__icontains=query)
        if after.startswith("shared|"):
            shared = shared.filter(pk__gt=after.split("|", 1)[1])
        for owner in shared.order_by("pk")[:limit + 1]:
            resolved = shared_descriptor(owner)
            items[resolved["inputRef"]] = {
                **{key: resolved[key] for key in ("inputRef", "displayName", "contentType", "sizeBytes")},
                "objectRef": owner.pk, "ownerKind": "sourceObject", "objectKind": "file",
                "sources": ["shared"], "canFetchOriginal": False, "contentState": "unknown",
            }
        if current_shared_source_ids(run) != source_ids:
            raise KnowledgeError("material_list_refresh_required", 409)

    def position(item):
        if "library" in item["sources"]:
            return "library|" + item["objectRef"]
        if "attached" in item["sources"]:
            return "attached|" + item["inputRef"]
        return "shared|" + item["objectRef"]

    remaining = sorted((position(item), item) for item in items.values() if position(item) > after)
    page = remaining[:limit]
    next_cursor = None
    if len(remaining) > limit:
        payload = {"selection": selection, "after": page[-1][0]}
        if shared_digest is not None:
            payload.update(sharedScope=shared_digest, asOf=as_of.isoformat())
        next_cursor = signing.dumps(payload, salt="workspace.material.list.v1")
    return {"scope": scope, "items": [item for _key, item in page], "nextCursor": next_cursor}
