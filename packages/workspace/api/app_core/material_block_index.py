"""Publish verified block digests, line offsets, and page coordinates together."""

import hashlib
from io import BytesIO

from django.core.files.storage import default_storage
from django.db import transaction
from django.db.models import Count, Exists, F, JSONField, Max, OuterRef, Q
from django.db.models.expressions import RawSQL

from .material_contract import KnowledgeError, sha256_bytes
from .material_identity import MAX_OUTPUT_BYTES
from .models import CanonicalTextBlock, CanonicalTextIndex, DerivedRepresentation


BLOCK_BYTES = 65536


def _verified_blocks(representation, source):
    size = representation.canonicalTextSizeBytes
    if not 0 < size <= MAX_OUTPUT_BYTES:
        raise KnowledgeError("knowledge_storage_integrity_mismatch")
    content_hash = hashlib.sha256()
    rows = []
    first_lines = []
    preceding = 0
    starts_line = True
    for offset in range(0, size, BLOCK_BYTES):
        expected = min(BLOCK_BYTES, size - offset)
        chunk = source.read(expected)
        if len(chunk) != expected:
            raise KnowledgeError("knowledge_storage_integrity_mismatch")
        content_hash.update(chunk)
        rows.append((offset // BLOCK_BYTES, preceding, sha256_bytes(chunk),
                     representation.canonicalTextSha256, size))
        # Zero-based offset of the first line beginning in or after this
        # block. Repeated offsets skip continuation blocks of very long lines.
        first_lines.append(preceding + int(not starts_line))
        preceding += chunk.count(b"\n")
        starts_line = chunk.endswith(b"\n")
    if source.read(1) or "sha256:" + content_hash.hexdigest() != representation.canonicalTextSha256:
        raise KnowledgeError("knowledge_storage_integrity_mismatch")
    return rows, first_lines, preceding + int(not starts_line)


def indexed_representations():
    """Use page coordinates only with the canonical revision they describe."""
    return DerivedRepresentation.objects.filter(
        canonicalIndex__canonicalSha256=F("canonicalTextSha256"),
        canonicalIndex__canonicalSizeBytes=F("canonicalTextSizeBytes"),
    )


def _locked_pages(representation, alias, line_count):
    # Project once on publication, under the identity lock. Do not transfer
    # page text and OCR spans to the backfill worker.
    pages = RawSQL("""
        SELECT COALESCE(jsonb_agg(jsonb_build_array(
            page->'canonicalStartByte', page->'canonicalEndByte',
            page->'pageText'->'page', page->'pageText'->'route',
            page->'canonicalStartLine', page->'canonicalEndLine'
        ) ORDER BY ordinal), '[]'::jsonb)
        FROM jsonb_array_elements(manifest->'pages') WITH ORDINALITY AS entries(page, ordinal)
    """, (), output_field=JSONField())
    row = DerivedRepresentation.objects.using(alias).select_for_update().filter(
        pk=representation.pk, canonicalTextKey=representation.canonicalTextKey,
        canonicalTextSizeBytes=representation.canonicalTextSizeBytes,
        canonicalTextSha256=representation.canonicalTextSha256,
    ).values_list("pageCount", pages).first()
    if row is None:
        raise KnowledgeError("knowledge_representation_identity_conflict")
    count, ranges = row
    if count != len(ranges):
        raise KnowledgeError("knowledge_manifest_page_count_invalid")
    previous_end, previous_line = 0, 1
    for expected, (start, end, page, route, first, last) in enumerate(ranges, 1):
        if (any(type(value) is not int for value in (start, end, page, first, last))
                or not previous_line <= first <= last <= line_count + 1
                or not previous_end <= start <= end <= representation.canonicalTextSizeBytes
                or page != expected or route not in ("nativeText", "pdfNative", "ppOcrV6Small", "empty")):
            raise KnowledgeError("knowledge_manifest_page_invalid")
        previous_end, previous_line = end, last
    return ranges


def _publish(representation, verified):
    rows, first_lines, line_count = verified
    # Only metadata is retained while scanning. Lock after I/O and recheck the
    # authoritative binding before inserting anything, including on retries.
    alias = representation._state.db
    fields = ("ordinal", "precedingLines", "blockSha256", "canonicalSha256", "canonicalSizeBytes")
    with transaction.atomic(using=alias):
        metadata = dict(
            canonicalSha256=representation.canonicalTextSha256,
            canonicalSizeBytes=representation.canonicalTextSizeBytes,
            lineCount=line_count, blockFirstLines=first_lines, pages=_locked_pages(representation, alias, line_count),
        )
        blocks = CanonicalTextBlock.objects.using(alias).filter(representation_id=representation.pk)
        existing = list(blocks.order_by("ordinal").values_list(*fields))
        if existing and existing != rows:
            raise KnowledgeError("knowledge_block_index_mismatch")
        index, created = CanonicalTextIndex.objects.using(alias).get_or_create(
            representation_id=representation.pk, defaults=metadata,
        )
        if not created and any(getattr(index, key) != value for key, value in metadata.items()):
            raise KnowledgeError("knowledge_block_index_mismatch")
        if existing:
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
            verified = _verified_blocks(representation, source)
    except FileNotFoundError as error:
        raise KnowledgeError("knowledge_storage_missing") from error
    return _publish(representation, verified)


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
        | Q(canonicalIndex__isnull=True)
        | ~Q(canonicalIndex__canonicalSha256=F("canonicalTextSha256"))
        | ~Q(canonicalIndex__canonicalSizeBytes=F("canonicalTextSizeBytes"))
    )
