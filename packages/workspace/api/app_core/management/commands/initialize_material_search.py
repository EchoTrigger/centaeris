"""Prepare existing material indexes before starting BM25 readers and writers."""
from django.conf import settings
from django.core.management import call_command
from django.core.management.base import BaseCommand, CommandError

from app_core.models import DerivedRepresentation


class Command(BaseCommand):
    help = "Rebuild legacy material chunks and fill the active term index when BM25 is enabled."

    def handle(self, **options):
        if not settings.MATERIAL_BM25_ENABLED:
            return

        from app_core.material_term_index import pending_representations

        streams = {"stdout": self.stdout, "stderr": self.stderr}
        call_command("reindex_material_search", **streams)
        call_command("backfill_material_terms", **streams)
        if DerivedRepresentation.objects.filter(searchChunkedAt__isnull=True).exists() or pending_representations().exists():
            raise CommandError("Material search initialization incomplete. Pause publication and repeat initialization.")
