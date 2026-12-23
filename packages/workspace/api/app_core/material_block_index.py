"""Publish fixed byte ranges and their LF prefixes from one verified source."""

import hashlib
from io import BytesIO

from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Count, Exists, F, Max, OuterRef, Q

from .material_contract import KnowledgeError, sha256_bytes
from .material_identity import MAX_OUTPUT_BYTES
from .models import CanonicalTextBlock, DerivedRepresentation


BLOCK_BYTES = 65536


def _verified_blocks(representation, source):
    size = representation.canonicalTextSizeBytes
    if not 0 < size <= MAX_OUTPUT_BYTES:
        raise KnowledgeError("knowledge_storage_integrity_mismatch")
    content_hash = hashlib.sha256()
    rows = []
    preceding = 0
    for offset in range(0, size, BLOCK_BYTES):
        expected = min(BLOCK_BYTES, size - offset)
        chunk = source.read(expected)
        if len(chunk) != expected:
            raise KnowledgeError("knowledge_storage_integrity_mismatch")
        content_hash.update(chunk)
        rows.append((offset // BLOCK_BYTES, preceding, sha256_bytes(chunk),
                     representation.canonicalTextSha256, size))
        preceding += chunk.count(b"\n")
    if source.read(1) or "sha256:" + content_hash.hexdigest() != representation.canonicalTextSha256:
        raise KnowledgeError("knowledge_storage_integrity_mismatch")
    return rows


def _publish(representation, rows):
    # Only metadata is retained while scanning. Lock after I/O and recheck the
    # authoritative binding before inserting anything, including on retries.
    alias = representation._state.db
    fields = ("ordinal", "precedingLines", "blockSha256", "canonicalSha256", "canonicalSizeBytes")
    with transaction.atomic(using=alias):
        if not DerivedRepresentation.objects.using(alias).select_for_update().filter(
            pk=representation.pk, canonicalTextKey=representation.canonicalTextKey,
            canonicalTextSizeBytes=representation.canonicalTextSizeBytes,
            canonicalTextSha256=representation.canonicalTextSha256,
        ).exists():
            raise KnowledgeError("knowledge_representation_identity_conflict")
        blocks = CanonicalTextBlock.objects.using(alias).filter(representation_id=representation.pk)
        existing = list(blocks.order_by("ordinal").values_list(*fields))
        if existing:
            if existing != rows:
                raise KnowledgeError("knowledge_block_index_mismatch")
            return 0
        blocks.bulk_create([
            CanonicalTextBlock(representation_id=representation.pk, **dict(zip(fields, row, strict=True)))
            for row in rows
        ], batch_size=250)
        return len(rows)


def index_verified_text(representation, content: bytes):
    return _publish(representation, _verified_blocks(representation, BytesIO(content)))


def backfill_representation(representation):
    try:
        with default_storage.open(representation.canonicalTextKey, "rb") as source:
            rows = _verified_blocks(representation, source)
    except FileNotFoundError as error:
        raise KnowledgeError("knowledge_storage_missing") from error
    return _publish(representation, rows)


def pending_representations():
    stale = CanonicalTextBlock.objects.filter(representation_id=OuterRef("pk")).exclude(
        canonicalSha256=OuterRef("canonicalTextSha256"), canonicalSizeBytes=OuterRef("canonicalTextSizeBytes"),
    )
    return DerivedRepresentation.objects.alias(
        count=Count("canonicalBlocks"), last=Max("canonicalBlocks__ordinal"),
    ).filter(
        Q(count=0) | ~Q(last=F("count") - 1)
        | Q(canonicalTextSizeBytes__gt=F("count") * BLOCK_BYTES)
        | Q(canonicalTextSizeBytes__lte=(F("count") - 1) * BLOCK_BYTES)
        | Exists(stale)
    )
