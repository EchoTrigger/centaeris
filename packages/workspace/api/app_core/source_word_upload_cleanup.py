import hashlib

from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from .assets import delete_stored_object_for_gc
from .models import SourceObject, SourceObjectRevision, StorageCleanupRetry
from .resource_commit import require_durable_commit
from .storage_gc_retry import StorageCleanupResult, claim_storage_key, clean_storage_key


COLLECTOR = "sourceWordUpload"


def reserve_source_word_keys(keys):
    rows = [StorageCleanupRetry(
        keyDigest=hashlib.sha256(key.encode("utf-8")).hexdigest(), storageKey=key, collector=COLLECTOR,
    ) for key in keys]
    with transaction.atomic():
        require_durable_commit(connection, RuntimeError("source_word_upload_durability_required"))
        StorageCleanupRetry.objects.bulk_create(rows)
    return [row.pk for row in rows]


def _is_referenced(key):
    return (SourceObject.objects.filter(storageKey=key).exists()
            or SourceObjectRevision.objects.filter(storageKey=key).exists())


def reclaim_source_word_key(key):
    claim = claim_storage_key(key, COLLECTOR, existing_only=True)
    if claim is None:
        return StorageCleanupResult("blocked")

    def delete_unowned(storage_key):
        if _is_referenced(storage_key):
            raise RuntimeError("source_word_upload_currently_referenced")
        delete_stored_object_for_gc(storage_key)

    result = clean_storage_key(key, COLLECTOR, delete_unowned, claim=claim)
    if result.state == "cleaned":
        StorageCleanupRetry.objects.filter(pk=claim.pk, collector=COLLECTOR, state="cleaned").delete()
    return result


def collect_source_word_uploads(cutoff, dry_run):
    candidates = StorageCleanupRetry.objects.filter(
        collector=COLLECTOR, createdAt__lte=cutoff, state__in=("pending", "failed", "cleaning"),
    ).filter(Q(nextCleanupAt__isnull=True) | Q(nextCleanupAt__lte=timezone.now()))
    keys = candidates.order_by("createdAt", "pk").values_list("storageKey", flat=True)[:256]
    planned = cleaned = failed = 0
    for key in keys:
        if _is_referenced(key):
            continue
        if dry_run:
            planned += 1
            continue
        outcome = reclaim_source_word_key(key)
        cleaned += outcome.state == "cleaned"
        failed += outcome.state == "failed"
    return planned, cleaned, failed
