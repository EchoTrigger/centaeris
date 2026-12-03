from time import sleep

from django.core.management.base import BaseCommand, CommandError

from app_core.artifact_storage import ArtifactStorageError, ArtifactStorageUnavailable, rustfs_store


AVAILABILITY_ATTEMPTS = 4
FAILURE_MESSAGES = {
    "artifact_storage_unconfigured": "Configure the Artifact S3 endpoint, bucket, region, access key, and secret key.",
    "artifact_storage_invalid_endpoint": "ARTIFACT_S3_ENDPOINT_URL must be an HTTP or HTTPS origin.",
    "artifact_storage_invalid_configuration": "Check the Artifact S3 client configuration.",
    "artifact_storage_bucket_missing": "The configured Artifact bucket does not exist.",
    "artifact_storage_denied": "The Artifact S3 credentials must allow s3:GetBucketVersioning on the configured bucket.",
    "artifact_storage_versioning_required": "Enable versioning on the configured Artifact bucket.",
    "artifact_storage_unavailable": "The configured Artifact bucket versioning could not be checked.",
}


class Command(BaseCommand):
    help = "Verify that the configured Artifact bucket is reachable with versioning enabled."
    requires_system_checks = []

    def handle(self, *args, **options):
        try:
            store = rustfs_store()
            for attempt in range(AVAILABILITY_ATTEMPTS):
                try:
                    store.check_bucket_versioning()
                    break
                except ArtifactStorageUnavailable:
                    if attempt == AVAILABILITY_ATTEMPTS - 1:
                        raise
                    sleep(1)
        except ArtifactStorageError as error:
            message = FAILURE_MESSAGES.get(str(error), "Artifact storage preflight failed.")
            raise CommandError(message) from None

        self.stdout.write("Artifact bucket versioning is enabled.")
