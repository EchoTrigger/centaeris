from django.core.management.base import BaseCommand, CommandError

from app_core.material_block_index import backfill_representation, pending_representations
from app_core.material_contract import KnowledgeError
from app_core.models import DerivedRepresentation


class Command(BaseCommand):
    help = "Verify published canonical text and index missing blocks, one transaction per document."

    def add_arguments(self, parser):
        parser.add_argument("--representation-id", action="append", dest="representation_ids",
                            help="Verify this document even if already indexed. Repeat for multiple documents.")
        parser.add_argument("--limit", type=int, help="Process at most this many documents.")

    def handle(self, *, representation_ids, limit, **options):
        if limit is not None and limit < 1:
            raise CommandError("limit must be positive")
        if representation_ids:
            scope = DerivedRepresentation.objects.filter(pk__in=representation_ids)
            if scope.count() != len(set(representation_ids)):
                raise CommandError("Unknown representation")
        else:
            scope = pending_representations()
        documents = scope.only(
            "pk", "canonicalTextKey", "canonicalTextSha256", "canonicalTextSizeBytes",
        ).order_by("pk")[:limit]
        indexed = failed = 0
        for representation in documents.iterator(chunk_size=100):
            try:
                indexed += backfill_representation(representation)
            except KnowledgeError as error:
                failed += 1
                self.stderr.write(f"{representation.pk} {error.code}")
        self.stdout.write(f"blocks={indexed} failed={failed}")
        if failed:
            raise CommandError("Failed material verification. Affected indexes were left unchanged.")
