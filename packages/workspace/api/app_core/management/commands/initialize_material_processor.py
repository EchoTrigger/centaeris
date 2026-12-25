from django.core.management.base import BaseCommand, CommandError

from app_core.material_identity import processing_spec_digest
from app_core.material_processor import MaterialWorker
from app_core.source_material_ingestion import document_specification


class Command(BaseCommand):
    help = "Probe and register the document image before the first Workspace login."

    def handle(self, *args, **options):
        # Use the worker's real sandbox probe without starting a queue consumer.
        worker = MaterialWorker()
        registered = document_specification()
        if (registered is None or registered.pk != worker.digest
                or registered.payload.get("executionImageDigest") != worker.image
                or processing_spec_digest(registered.payload) != worker.digest):
            raise CommandError("Document processor registration does not match the probed image")
        return worker.digest
