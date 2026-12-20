"""Authorize at the Source API before calling import and retry writes."""

from contextlib import contextmanager
from dataclasses import dataclass
import hashlib
import logging
from pathlib import PurePosixPath
import re
import unicodedata
import uuid

from django.core.files.uploadedfile import UploadedFile
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from .assets import (
    delete_stored_object_for_gc,
    normalize_display_path,
    safe_filename,
    store_upload,
    tombstone_superseded_derived_resources,
)
from .material_contract import KnowledgeError
from .material_dispatch import dispatch_after_commit
from .material_identity import representation_id
from .material_task_source import enqueue_platform_task, platform_task
from .models import (
    DerivedRepresentation,
    MaterialProcessor,
    MaterialProcessingTask,
    SourceObject,
    SourceObjectRevision,
    StorageCleanupRetry,
)
from .note_content import content_source
from .source_word_upload_cleanup import COLLECTOR, reclaim_source_word_key, reserve_source_word_keys


logger = logging.getLogger(__name__)

MAX_SOURCE_IMPORT_FILES = 50
SOURCE_INDEX_PAGE_SIZE = 100
SOURCE_IMPORT_CONTENT_TYPES = {
    ".doc": "application/msword",
    ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    ".pdf": "application/pdf",
    ".txt": "text/plain",
    ".md": "text/markdown",
}
PUBLIC_INDEX_ERRORS = {
    "material_office_conversion_failed",
    "material_processing_attempts_exhausted",
    "material_processor_attempt_failed",
    "material_processor_failed",
    "material_processor_interrupted",
    "material_source_identity_changed",
    "material_source_integrity_mismatch",
    "material_source_unavailable",
}


@dataclass(frozen=True)
class SourceImportPart:
    path: str
    upload: UploadedFile
    content_type: str


def _matching_import_content_type(path: str, name: str) -> str | None:
    suffix = PurePosixPath(path).suffix.lower()
    if PurePosixPath(name).suffix.lower() == suffix:
        return SOURCE_IMPORT_CONTENT_TYPES.get(suffix)
    return None


def source_import_parts(uploads, paths):
    if not uploads or len(uploads) != len(paths):
        raise KnowledgeError("source_import_file_mapping_invalid", 400)
    if len(uploads) > MAX_SOURCE_IMPORT_FILES:
        raise KnowledgeError("source_import_batch_too_large", 400)
    parts = []
    seen = set()
    for upload, value in zip(uploads, paths, strict=True):
        path = unicodedata.normalize("NFC", value)
        try:
            cleaned_path = normalize_display_path(path)
        except ValueError:
            raise KnowledgeError("source_import_path_invalid", 400) from None
        if (
            cleaned_path != path
            or len(path) > 1000
            or re.match(r"^[A-Za-z]:", path)
            or any(unicodedata.category(character).startswith("C") for character in path)
        ):
            raise KnowledgeError("source_import_path_invalid", 400)
        content_type = _matching_import_content_type(path, upload.name)
        if content_type is None:
            raise KnowledgeError("source_import_unsupported_type", 400)
        if path in seen:
            raise KnowledgeError("source_import_duplicate_path", 400)
        seen.add(path)
        parts.append(SourceImportPart(path, upload, content_type))
    return parts


def document_specification():
    processor = MaterialProcessor.objects.select_related("specification").filter(name="document").first()
    return processor.specification if processor is not None else None


@contextmanager
def staged_source_uploads(source, parts, maximum):
    area = f"workspaces/{source.workspace_id}/sources/{source.pk}"
    try:
        keys = [f"{area}/{uuid.uuid4().hex}/{safe_filename(unicodedata.normalize('NFC', part.upload.name))}"
                for part in parts]
    except ValueError:
        raise KnowledgeError("source_import_filename_invalid", 400) from None
    reserved_ids = reserve_source_word_keys(keys)
    try:
        # Hold exact-key locks after the durable reservation and through the
        # source/task commit so cleanup can never race an active publication.
        with transaction.atomic():
            reservations = StorageCleanupRetry.objects.filter(pk__in=reserved_ids, collector=COLLECTOR)
            states = list(reservations.select_for_update().order_by("pk").values_list("state", flat=True))
            if states != ["pending"] * len(keys):
                raise KnowledgeError("source_import_staging_expired", 409)
            stored = []
            for part, key in zip(parts, keys, strict=True):
                try:
                    metadata = store_upload(part.upload, area, storage_key=key)
                except ValueError as error:
                    code = "upload_file_too_large" if str(error) == "upload_file_too_large" else "source_import_filename_invalid"
                    raise KnowledgeError(code, 413 if code == "upload_file_too_large" else 400) from None
                if metadata["sizeBytes"] > maximum:
                    raise KnowledgeError("source_import_file_too_large", 413)
                if not metadata["sizeBytes"]:
                    raise KnowledgeError("source_import_file_empty", 400)
                stored.append((part, metadata))
            yield stored
            reservations.delete()
    except Exception:
        for key in keys:
            try:
                reclaim_source_word_key(key)
            except Exception:
                logger.warning("Source import staging cleanup deferred")
        raise


def _input_identity(item):
    return {
        "ownerKind": "sourceObject",
        "ownerId": item.pk,
        "generation": item.contentGeneration,
        "sha256": item.sha256,
    }


def _published_representations(identities, specification):
    return set(
        DerivedRepresentation.objects.filter(
            pk__in=identities, ownerKind="sourceObject", processingSpecification=specification,
        ).values_list("pk", flat=True)
    )


def _index_entry(item, *, task=None, published=False):
    if published:
        state = "indexed"
    elif task is not None and task.status in {"pending", "running", "failed"}:
        state = task.status
    else:
        state = "unindexed"
    error = task.errorCode if task is not None and state in {"pending", "running", "failed"} else ""
    if error and error not in PUBLIC_INDEX_ERRORS:
        error = "material_processor_attempt_failed"
    return {
        "objectId": item.pk,
        "displayPath": item.displayPath,
        "sourceVersion": item.sourceVersion,
        "contentGeneration": item.contentGeneration,
        "state": state,
        "attemptCount": task.attemptCount if task is not None else 0,
        "errorCode": error or None,
    }


def import_source_objects(source, uploads, specification):
    """Commit the current versions and their tasks under the caller's Source row lock."""
    if source.status != "ready":
        source.status, source.failureReason = "ready", ""
        source.save(update_fields=["status", "failureReason", "updatedAt"])

    existing = {
        item.displayPath: item
        for item in source.sourceObjects.exclude(status="deleted").filter(
            displayPath__in=[part.path for part, _ in uploads]
        )
    }
    indexed = []
    for part, metadata in uploads:
        if metadata["sizeBytes"] > specification.payload["options"]["maxInputBytes"]:
            raise KnowledgeError("source_import_file_too_large", 413)
        item = _save_source_object(source, existing.get(part.path), part, metadata)
        identity = _input_identity(item)
        key = representation_id(identity, specification.pk)
        task = enqueue_platform_task(
            key, identity, item.sizeBytes, specification.payload, specification.pk,
        )
        indexed.append((item, task))
    published = _published_representations([task.pk for _, task in indexed], specification)
    return [_index_entry(item, task=task, published=task.pk in published) for item, task in indexed]


def _save_source_object(source, item, part, metadata):
    replacing = item is not None
    display_name = metadata["displayName"]
    if item is None:
        item = SourceObject(workspace_id=source.workspace_id, source=source, objectType="file",
                            displayPath=part.path, status="ready")
    elif item.objectType != "file" or item.status != "ready" or item.deletedAt is not None:
        raise KnowledgeError("source_import_path_conflict", 409)
    else:
        if (
            item.sha256 == metadata["sha256"]
            and _matching_import_content_type(part.path, item.displayName) == part.content_type
        ):
            if item.contentType == part.content_type:
                delete_stored_object_for_gc(metadata["storageKey"])
                return item
            display_name = item.displayName
        SourceObjectRevision.objects.create(
            sourceObject=item,
            contentGeneration=item.contentGeneration,
            storageKey=item.storageKey,
            sha256=item.sha256,
            sizeBytes=item.sizeBytes,
            displayName=item.displayName,
            contentType=item.contentType,
            sourceVersion=item.sourceVersion,
        )
        item.contentGeneration += 1

    item.storageKey, item.sha256, item.sizeBytes = metadata["storageKey"], metadata["sha256"], metadata["sizeBytes"]
    item.displayName, item.contentType = display_name, part.content_type
    item.sourceVersion = f"{item.contentGeneration}:{item.sha256}"
    item.save()
    if replacing:
        tombstone_superseded_derived_resources(item)
    return item


def source_index_objects(source):
    supported_paths = Q()
    for suffix in SOURCE_IMPORT_CONTENT_TYPES:
        supported_paths |= Q(displayPath__iendswith=suffix)
    return source.sourceObjects.filter(supported_paths, objectType="file", status="ready", deletedAt__isnull=True)


def source_index_page(query, specification, cursor):
    if cursor:
        query = query.filter(pk__gt=cursor)
    objects = list(query.order_by("pk")[:SOURCE_INDEX_PAGE_SIZE + 1])
    page = objects[:SOURCE_INDEX_PAGE_SIZE]
    next_cursor = page[-1].pk if len(objects) > SOURCE_INDEX_PAGE_SIZE else None
    if specification is None:
        return {"objects": [_index_entry(item) for item in page], "nextCursor": next_cursor}
    representations = {
        item.pk: representation_id(_input_identity(item), specification.pk)
        for item in page if item.sha256
    }
    tasks = MaterialProcessingTask.objects.filter(executionBackend="platform").in_bulk(representations.values())
    published = _published_representations(representations.values(), specification)
    return {
        "objects": [
            _index_entry(
                item, task=tasks.get(representations.get(item.pk)),
                published=representations.get(item.pk) in published,
            )
            for item in page
        ],
        "nextCursor": next_cursor,
    }


def _selected_files(source, versions):
    return source_index_objects(source).filter(
        workspace_id=source.workspace_id, pk__in=versions, purgedAt__isnull=True,
        sha256__regex=r"^sha256:[0-9a-f]{64}$",
    ).order_by("pk")


def lock_source_index_batch(source, versions, digest):
    # As in publication, take task locks before source and file locks.
    identities = [representation_id(_input_identity(item), digest) for item in _selected_files(source, versions)
                  if item.sourceVersion == versions[item.pk]]
    return {task.pk: task for task in MaterialProcessingTask.objects.select_for_update().filter(
        pk__in=identities,
    ).order_by("pk")}


def retry_source_index_batch(source, versions, digest, tasks):
    """Caller locks existing tasks, then rechecks write access under the source lock."""
    specification = document_specification()
    if specification is None:
        raise KnowledgeError("material_processor_unavailable", 503)
    if source.status != "ready" or specification.pk != digest:
        raise KnowledgeError("source_index_changed", 409)
    files = _selected_files(source, versions).select_for_update()
    candidates = {
        representation_id(_input_identity(item), digest): item for item in files
        if item.sourceVersion == versions[item.pk]
        and item.sizeBytes is not None and 0 < item.sizeBytes <= specification.payload["options"]["maxInputBytes"]
        and item.contentType == _matching_import_content_type(item.displayPath, item.displayName)
    }
    published = _published_representations(candidates, specification)
    # A concurrent retry may have inserted a new task while we waited for the source lock.
    occupied = set(MaterialProcessingTask.objects.filter(pk__in=candidates.keys() - tasks.keys())
                   .values_list("pk", flat=True))
    new, retries = [], []
    for identity, item in candidates.items():
        if identity in published or identity in occupied:
            continue
        task = tasks.get(identity)
        if task and (task.executionBackend != "platform" or task.status not in {"failed", "completed"}):
            continue
        try:
            content_source(item)
        except FileNotFoundError:
            continue
        candidate = platform_task(identity, _input_identity(item), item.sizeBytes, specification.payload, digest)
        if task is None:
            new.append(candidate)
        elif task.processingSpecification == specification.payload and task.payload == candidate.payload:
            retries.append(candidate)
    # Fence a processor switch after the file checks, before persisting any work.
    if not MaterialProcessor.objects.select_for_update().filter(name="document", specification_id=digest).exists():
        raise KnowledgeError("source_index_changed", 409)
    if new:
        try:
            with transaction.atomic():
                MaterialProcessingTask.objects.bulk_create(new)
        except IntegrityError:
            if not MaterialProcessingTask.objects.filter(pk__in=[task.pk for task in new]).exists():
                raise
            raise KnowledgeError("source_index_changed", 409) from None
    if retries:
        MaterialProcessingTask.objects.filter(pk__in=[task.pk for task in retries]).update(
            status="pending", attemptCount=0, errorCode="", leaseOwner="", leaseExpiresAt=None, updatedAt=timezone.now(),
        )
    for task in new + retries:
        dispatch_after_commit(task)
    return {candidates[task.pk].pk for task in new + retries}


def lock_source_index_task(item, specification):
    identity = representation_id(_input_identity(item), specification.pk)
    return MaterialProcessingTask.objects.select_for_update().filter(pk=identity, executionBackend="platform").first()


def verify_source_original(item):
    if item.sizeBytes is None or not item.sha256:
        raise KnowledgeError("material_source_unavailable")
    digest = hashlib.sha256()
    remaining = item.sizeBytes
    try:
        with content_source(item).open() as stream:
            while chunk := stream.read(256 * 1024):
                remaining -= len(chunk)
                if remaining < 0:
                    raise KnowledgeError("material_source_integrity_mismatch")
                digest.update(chunk)
    except OSError:
        raise KnowledgeError("material_source_unavailable") from None
    if remaining or "sha256:" + digest.hexdigest() != item.sha256:
        raise KnowledgeError("material_source_integrity_mismatch")


def restore_source_index(item, specification, task):
    if (item.contentType != _matching_import_content_type(item.displayPath, item.displayName)
            or item.sizeBytes > specification.payload["options"]["maxInputBytes"]
            or (task and task.status in {"pending", "running"})):
        return
    identity = representation_id(_input_identity(item), specification.pk)
    if not _published_representations([identity], specification):
        _schedule_index(item, specification, task, identity)


def retry_source_index(item, specification, task):
    input_identity = _input_identity(item)
    identity = representation_id(input_identity, specification.pk)
    if _published_representations([identity], specification):
        raise KnowledgeError("source_index_not_failed", 409)
    if task is not None and (task.pk != identity or task.status not in {"failed", "completed"}):
        raise KnowledgeError("source_index_not_failed", 409)
    content_type = _matching_import_content_type(item.displayPath, item.displayName)
    if content_type is None or item.contentType != content_type:
        raise KnowledgeError("source_index_unsupported_type", 409)
    return _schedule_index(item, specification, task, identity)


def _schedule_index(item, specification, task, identity):
    if task is None:
        task = enqueue_platform_task(
            identity, _input_identity(item), item.sizeBytes, specification.payload, specification.pk,
        )
        published = _published_representations([identity], specification)
        return _index_entry(item, task=task, published=identity in published)

    task.status, task.attemptCount, task.errorCode = "pending", 0, ""
    task.leaseOwner, task.leaseExpiresAt = "", None
    task.save(update_fields=["status", "attemptCount", "errorCode", "leaseOwner", "leaseExpiresAt", "updatedAt"])
    dispatch_after_commit(task)
    return _index_entry(item, task=task)
