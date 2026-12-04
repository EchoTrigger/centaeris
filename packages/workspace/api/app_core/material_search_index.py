"""Publish a replacement search index without replacing the material representation."""
from django.db import connection, transaction
from django.db.models.functions import Now

from .material_segments import build_search_segments
from .material_storage import read_stored
from .models import DerivedRepresentation, KnowledgeSegment


# Workspace material search index publication. Only the final swap is exclusive.
_SEARCH_INDEX_LOCK = 0x43454E544D415449


def search_snapshot_time():
    with transaction.atomic(), connection.cursor() as db:
        db.execute("SELECT pg_advisory_xact_lock_shared(%s)", [_SEARCH_INDEX_LOCK])
        db.execute("SELECT statement_timestamp()")
        return db.fetchone()[0]


def mark_search_chunks_published(identity):
    # Call last, inside the transaction that is publishing the rows.
    with connection.cursor() as db:
        db.execute("SELECT pg_advisory_xact_lock(%s)", [_SEARCH_INDEX_LOCK])
    # Now() uses PostgreSQL statement time, after obtaining the exclusive lock.
    DerivedRepresentation.objects.filter(pk=identity).update(searchChunkedAt=Now())


@transaction.atomic
def rebuild_legacy_representation(identity):
    from .material_commit import _validate_manifest

    representation = DerivedRepresentation.objects.select_for_update().filter(
        pk=identity, searchChunkedAt__isnull=True,
    ).first()
    if representation is None:
        return False
    canonical = read_stored(
        representation.canonicalTextKey,
        representation.canonicalTextSizeBytes,
        representation.canonicalTextSha256,
    )
    _validate_manifest(representation.manifest, canonical)
    segments = build_search_segments(identity, representation.manifest, canonical)
    representation.segments.all().delete()
    KnowledgeSegment.objects.bulk_create(
        [KnowledgeSegment(representation=representation, **segment) for segment in segments],
        batch_size=500,
    )
    mark_search_chunks_published(identity)
    return True
