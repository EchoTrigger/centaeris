"""Retire only replaced document indexes for still-live shared files."""

from datetime import timedelta
import logging

from django.conf import settings
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from .material_contract import KnowledgeError
from .material_identity import representation_id
from .material_storage import _validate_stored
from .material_task_source import resolve_task_source
from .models import (
    AgentRun, DerivedRepresentation, DerivedResource, MaterialEvidenceReceipt,
    MaterialProcessingTask, MaterialProcessor, MaterialResultSnapshot,
    MaterialStagedObject, SessionCitationProjection, SourceObject,
)


logger = logging.getLogger(__name__)
REPLACEMENT_GRACE = timedelta(days=30)


def _candidates(digest, cutoff):
    live = SourceObject.objects.filter(
        pk=OuterRef("ownerId"), contentGeneration=OuterRef("ownerContentGeneration"),
        sha256=OuterRef("ownerSha256"), status="ready", source__status="ready",
        deletedAt__isnull=True, purgedAt__isnull=True,
    )
    replacement = DerivedRepresentation.objects.filter(
        ownerKind="sourceObject", ownerId=OuterRef("ownerId"),
        ownerContentGeneration=OuterRef("ownerContentGeneration"), ownerSha256=OuterRef("ownerSha256"),
        processingSpecification_id=digest, searchChunkedAt__lte=cutoff,
        createdAt__gt=OuterRef("createdAt"),
    )
    citations = SessionCitationProjection.objects.filter(representationId=OuterRef("pk"))
    return DerivedRepresentation.objects.filter(
        Exists(live), Exists(replacement), ~Exists(citations), ownerKind="sourceObject",
    ).exclude(processingSpecification_id=digest)


def _files(row):
    yield row.canonicalTextKey, row.canonicalTextSizeBytes, row.canonicalTextSha256, "canonical.md"
    if row.previewPdfKey:
        yield row.previewPdfKey, row.previewPdfSizeBytes, row.previewPdfSha256, "preview.pdf"
    if row.workbookPreviewKey:
        yield row.workbookPreviewKey, row.workbookPreviewSizeBytes, row.workbookPreviewSha256, "workbook.json"


def _in_use(row, workspace_id):
    if AgentRun.objects.filter(workspace_id=workspace_id, status__in=("queued", "running")).exists():
        return True
    if SessionCitationProjection.objects.filter(representationId=row.pk).exists():
        return True
    # Receipts can predate citation projection. Read snapshots need the exact
    # canonical bytes for pagination and replay even without a selected citation.
    ref = [{"representationId": row.pk}]
    return (MaterialEvidenceReceipt.objects.filter(evidence__contains=ref).exists()
            or MaterialResultSnapshot.objects.filter(payload__response__items__contains=ref).exists())


@transaction.atomic
def _retire(identity, digest, cutoff, dry_run):
    task = MaterialProcessingTask.objects.select_for_update(skip_locked=True).filter(
        pk=identity, status="completed", executionBackend="platform",
    ).first()
    if not task or MaterialStagedObject.objects.filter(task=task).exists():
        return False
    # Match the worker's task -> source -> file order. A processor switch or
    # concurrent restore must not change the replacement underneath us.
    source = resolve_task_source(task, lock=True)
    if source.input_identity["ownerKind"] != "sourceObject":
        return False
    if not MaterialProcessor.objects.select_for_update(skip_locked=True).filter(
        name="document", specification_id=digest,
    ).exists():
        return False
    old = _candidates(digest, cutoff).select_for_update().filter(pk=identity).first()
    if not old or old.ownerId != source.owner.pk or _in_use(old, source.owner.workspace_id):
        return False
    current = DerivedRepresentation.objects.select_for_update().filter(
        pk=representation_id(source.input_identity, digest), processingSpecification_id=digest,
        ownerKind=old.ownerKind, ownerId=old.ownerId, ownerContentGeneration=old.ownerContentGeneration,
        ownerSha256=old.ownerSha256, searchChunkedAt__lte=cutoff, createdAt__gt=old.createdAt,
    ).first()
    if not current or not current.segments.exists():
        return False
    if settings.MATERIAL_BM25_ENABLED:
        from .material_term_index import pending_representations
        if pending_representations().filter(pk=current.pk).exists():
            return False
    for key, size, checksum, _ in _files(current):
        _validate_stored(key, size, checksum)

    # Only platform-generated keys are eligible. The worker already owns
    # crash-safe recovery of unpublished files in this exact namespace.
    staged = []
    for key, size, checksum, filename in _files(old):
        if key != f"materials/{identity.split(':')[-1]}/{checksum[7:]}/{filename}":
            return False
        staged.append(MaterialStagedObject(storageKey=key, sizeBytes=size, sha256=checksum, task=task))
    keys = [stage.pk for stage in staged]
    resources = DerivedResource.objects.select_for_update().filter(resourceKey__in=keys)
    registered = list(resources)
    if len(registered) != len(keys) or {r.resourceKey for r in registered} != set(keys) or any(
        r.ownerKind != old.ownerKind or r.ownerId != old.ownerId or r.ownerContentGeneration != old.ownerContentGeneration
        or r.resourceKind != "storageObject" or r.state != "active" or r.tombstonedAt is not None
        for r in registered
    ):
        return False
    if DerivedRepresentation.objects.exclude(pk=identity).filter(
        Q(canonicalTextKey__in=keys) | Q(previewPdfKey__in=keys) | Q(workbookPreviewKey__in=keys)
    ).exists():
        return False
    if dry_run:
        return True
    MaterialStagedObject.objects.bulk_create(staged)
    DerivedResource.objects.filter(pk__in=[r.pk for r in registered]).delete()
    old.delete()
    return True


def collect_superseded_indexes(dry_run):
    digest = MaterialProcessor.objects.filter(name="document").values_list("specification_id", flat=True).first()
    if not digest:
        return 0, 0
    cutoff = timezone.now() - REPLACEMENT_GRACE
    count = failures = 0
    for identity in _candidates(digest, cutoff).order_by("pk").values_list("pk", flat=True).iterator(chunk_size=100):
        try:
            count += _retire(identity, digest, cutoff, dry_run)
        except (KnowledgeError, OSError) as error:
            logger.warning("Retaining old material index %s: %s", identity, getattr(error, "code", type(error).__name__))
            failures += 1
    return count, failures
