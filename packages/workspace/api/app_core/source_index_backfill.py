"""Reprocess shared files previously published under a different processor."""

from collections import defaultdict
import logging

from django.db import transaction
from django.db.models import Exists, F, OuterRef

from .material_contract import KnowledgeError
from .material_identity import representation_id
from .models import DerivedRepresentation, MaterialProcessingTask, Source, SourceObject
from .source_material_ingestion import _input_identity, retry_source_index_batch


logger = logging.getLogger(__name__)
SCAN_SIZE = 100
ADMISSION_LIMIT = 20


def _eligible_files(specification):
    published = DerivedRepresentation.objects.filter(
        ownerKind="sourceObject", ownerId=OuterRef("pk"),
        ownerContentGeneration=OuterRef("contentGeneration"), ownerSha256=OuterRef("sha256"),
    )
    return SourceObject.objects.filter(
        Exists(published), ~Exists(published.filter(processingSpecification=specification)),
        status="ready", deletedAt__isnull=True, purgedAt__isnull=True, objectType="file",
        workspace__status="active", source__workspace_id=F("workspace_id"), source__status="ready",
        sizeBytes__gt=0, sizeBytes__lte=specification.payload["options"]["maxInputBytes"],
        sha256__regex=r"^sha256:[0-9a-f]{64}$",
    ).exclude(storageKey="")


@transaction.atomic
def _admit(source_id, candidates, specification):
    # Match publication's task -> parent -> file lock order. A skipped task
    # is treated as occupied by the shared batch admission check.
    tasks = {task.pk: task for task in MaterialProcessingTask.objects.select_for_update(
        skip_locked=True,
    ).filter(pk__in=candidates, status="completed").order_by("pk")}
    source = Source.objects.select_related("workspace").select_for_update(skip_locked=True).filter(
        pk=source_id, workspace__status="active", status="ready",
    ).first()
    if not source:
        return
    ids = [item.pk for item in candidates.values()]
    current = _eligible_files(specification).select_for_update(skip_locked=True, of=("self",)).filter(
        pk__in=ids, source=source,
    ).order_by("pk")
    versions = {}
    for item in current:
        previous = candidates.get(representation_id(_input_identity(item), specification.pk))
        if previous and item.workspace_id == previous.workspace_id and item.sourceVersion == previous.sourceVersion:
            versions[item.pk] = item.sourceVersion
    if versions:
        retry_source_index_batch(source, versions, specification.pk, tasks)


def backfill_source_indexes(specification, after=""):
    """Return the next scan position. Losing it is safe: tasks have stable keys."""
    # Limit the underlying scan even when every document is already current.
    ids = list(SourceObject.objects.filter(pk__gt=after).order_by("pk").values_list("pk", flat=True)[:SCAN_SIZE])
    candidates = {
        representation_id(_input_identity(item), specification.pk): item
        for item in _eligible_files(specification).filter(pk__in=ids).order_by("pk")
    }
    # Leave failed tasks for explicit user retries. A rolled-back processor
    # may have a completed task whose old representation was already retired.
    existing = set(MaterialProcessingTask.objects.filter(pk__in=candidates).exclude(
        status="completed",
    ).values_list("pk", flat=True))
    missing = [(key, item) for key, item in candidates.items() if key not in existing][:ADMISSION_LIMIT]
    groups = defaultdict(dict)
    for identity, item in missing:
        groups[item.source_id][identity] = item
    for source_id, group in groups.items():
        try:
            _admit(source_id, group, specification)
        except KnowledgeError as error:
            logger.warning("Shared source index admission failed: %s", error.code)
    if len(missing) == ADMISSION_LIMIT:
        return missing[-1][1].pk
    return ids[-1] if len(ids) == SCAN_SIZE else ""
