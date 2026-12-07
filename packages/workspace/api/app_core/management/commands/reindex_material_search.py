from django.core.management.base import BaseCommand, CommandError

from app_core.material_contract import KnowledgeError
from app_core.material_search_index import rebuild_legacy_representation
from app_core.models import DerivedRepresentation


class Command(BaseCommand):
    help = "Rebuild legacy material search chunks from their immutable canonical text."

    def add_arguments(self, parser):
        parser.add_argument("--representation-id", action="append", dest="representation_ids")
        parser.add_argument("--limit", type=int, help="Process at most this many pending representations.")

    def handle(self, *, representation_ids, limit, **options):
        if limit is not None and limit < 1:
            raise CommandError("limit must be positive")
        pending = DerivedRepresentation.objects.filter(searchChunkedAt__isnull=True)
        if representation_ids:
            pending = pending.filter(pk__in=representation_ids)
        identities = pending.order_by("pk").values_list("pk", flat=True)
        if limit is not None:
            identities = identities[:limit]

        rebuilt = failed = 0
        for identity in identities.iterator(chunk_size=100):
            try:
                rebuilt += rebuild_legacy_representation(identity)
            except (KnowledgeError, OSError) as error:
                failed += 1
                reason = error.code if isinstance(error, KnowledgeError) else type(error).__name__
                self.stderr.write(f"{identity} {reason}")
        self.stdout.write(f"rebuilt={rebuilt} failed={failed} remaining={pending.count()}")
        if failed:
            raise CommandError("Some representations could not be reindexed. Their previous search chunks are intact.")
