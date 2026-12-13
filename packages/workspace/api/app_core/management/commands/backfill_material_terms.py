from django.core.management.base import BaseCommand, CommandError

from app_core.material_contract import KnowledgeError, sha256_bytes
from app_core.material_term_index import INDEX_VERSION, backfill_representation, pending_representations
from app_core.models import KnowledgeSegment, KnowledgeSegmentTerms


def check_scope(representation_ids):
    segments = KnowledgeSegment.objects.all()
    if representation_ids:
        segments = segments.filter(representation_id__in=representation_ids)
    legacy = segments.filter(representation__searchChunkedAt__isnull=True).count()
    if legacy:
        raise CommandError(f"{legacy} legacy segments require rebuilding. Run reindex_material_search first.")

    existing = KnowledgeSegmentTerms.objects.filter(version=INDEX_VERSION, segment_id__in=segments.values("pk"))
    for identity, indexed, expected, text in existing.values_list(
        "segment_id", "textSha256", "segment__textSha256", "segment__boundedText",
    ).iterator(chunk_size=250):
        if indexed != expected or expected != sha256_bytes(text.encode("utf-8")):
            raise CommandError(f"{identity} material_segment_digest_mismatch")


class Command(BaseCommand):
    help = "Add the current term index to already published material search segments."

    def add_arguments(self, parser):
        parser.add_argument("--representation-id", action="append", dest="representation_ids")
        parser.add_argument("--limit", type=int, help="Process at most this many pending representations.")

    def handle(self, *, representation_ids, limit, **options):
        if limit is not None and limit < 1:
            raise CommandError("limit must be positive")
        check_scope(representation_ids)
        pending = pending_representations()
        if representation_ids:
            pending = pending.filter(pk__in=representation_ids)
        identities = pending.order_by("pk").values_list("pk", flat=True)
        if limit is not None:
            identities = identities[:limit]

        indexed = failed = 0
        for identity in identities.iterator(chunk_size=100):
            try:
                indexed += backfill_representation(identity)
            except KnowledgeError as error:
                failed += 1
                self.stderr.write(f"{identity} {error.code}")
        self.stdout.write(f"version={INDEX_VERSION} segments={indexed} failed={failed} remaining={pending.count()}")
        if failed:
            raise CommandError("Some material segments failed verification. Their representations were left unchanged.")
