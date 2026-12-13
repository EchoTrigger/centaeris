"""Versioned word frequencies derived from immutable material search segments."""
from collections import Counter
from hashlib import file_digest
from itertools import batched
from unicodedata import unidata_version

import jieba
from django.db import transaction
from django.db.models import Exists, OuterRef

from .material_contract import KnowledgeError, sha256_bytes
from .material_query_terms import iter_terms
from .models import DerivedRepresentation, KnowledgeSegment, KnowledgeSegmentTerms


def _index_version():
    # Increment the rules version whenever the document token stream changes.
    with jieba.dt.get_dict_file() as dictionary:
        digest = file_digest(dictionary, "sha256").hexdigest()
    return sha256_bytes(f"casefold-search-v1:{unidata_version}:{jieba.__version__}:{digest}".encode())


INDEX_VERSION = _index_version()


def _term_row(segment):
    if sha256_bytes(segment.boundedText.encode("utf-8")) != segment.textSha256:
        raise KnowledgeError("material_segment_digest_mismatch")
    frequencies = Counter(iter_terms(segment.boundedText.casefold()))
    return KnowledgeSegmentTerms(
        segment_id=segment.pk, version=INDEX_VERSION, textSha256=segment.textSha256,
        length=frequencies.total(), frequencies=dict(frequencies),
    )


@transaction.atomic
def build_term_index(segments):
    """Insert a single generation alongside newly written or locked, missing segments."""
    count = 0
    for batch in batched(segments, 250):
        KnowledgeSegmentTerms.objects.bulk_create([_term_row(segment) for segment in batch])
        count += len(batch)
    return count


def _missing_segments():
    indexed = KnowledgeSegmentTerms.objects.filter(segment_id=OuterRef("pk"), version=INDEX_VERSION)
    return KnowledgeSegment.objects.filter(~Exists(indexed))


def pending_representations():
    missing = _missing_segments().filter(representation_id=OuterRef("pk"))
    return DerivedRepresentation.objects.filter(Exists(missing), searchChunkedAt__isnull=False)


@transaction.atomic
def backfill_representation(identity):
    # Serialize with replacement, deletion and concurrent backfills. Recheck after locking.
    representation = DerivedRepresentation.objects.select_for_update().filter(
        pk=identity, searchChunkedAt__isnull=False,
    ).only("pk").first()
    if representation is None:
        return 0
    missing = _missing_segments().filter(representation_id=identity).select_for_update().only(
        "segmentId", "boundedText", "textSha256",
    ).order_by("pk")
    return build_term_index(missing.iterator(chunk_size=250))
