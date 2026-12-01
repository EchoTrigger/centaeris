"""Open and erase Artifact bytes by their persisted storage identity."""

import base64
import hashlib
import os
from dataclasses import dataclass
from functools import lru_cache

from django.conf import settings
from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.db.models import Q

from .models import Artifact, ArtifactStorageBackend
from .resource_commit import require_durable_commit


ARTIFACT_WRITE_METADATA_KEY = "centaeris-artifact-id"
ARTIFACT_CHUNK_BYTES = 64 * 1024
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024


class ArtifactStorageError(RuntimeError):
    pass


class ArtifactStorageIntegrityError(ArtifactStorageError):
    pass


class ArtifactObjectMissing(ArtifactStorageError):
    pass


class ArtifactWriteRejected(ArtifactStorageError):
    pass


class ArtifactWriteUnresolved(ArtifactStorageError):
    pass


class _ConditionalWriteConflict(ArtifactStorageError):
    pass


def _require_version(version):
    if not isinstance(version, str) or not version or version == "null":
        raise ArtifactStorageError("artifact_storage_version_missing")
    return version


@dataclass(frozen=True)
class ArtifactLocator:
    backend: ArtifactStorageBackend
    key: str
    version_id: str | None = None

    @classmethod
    def from_artifact(cls, artifact: Artifact):
        backend = ArtifactStorageBackend(artifact.storageBackendId)
        version = _require_version(artifact.storageVersionId) if backend == ArtifactStorageBackend.RUSTFS_PRIMARY else None
        return cls(backend, artifact.storageKey, version)

    def open(self, size_bytes: int):
        if self.backend == ArtifactStorageBackend.LOCAL:
            try:
                return default_storage.open(self.key, "rb")
            except FileNotFoundError as error:
                raise ArtifactObjectMissing("artifact_storage_missing") from error
        return rustfs_store().open(self, size_bytes)

    def delete(self):
        if self.backend == ArtifactStorageBackend.LOCAL:
            from .assets import delete_stored_object_for_gc
            delete_stored_object_for_gc(self.key)
        else:
            rustfs_store().delete(self)


class _S3Body:
    """Keep botocore's length-checked read when used as a context manager."""

    def __init__(self, body):
        self._body = body

    def read(self, size=-1):
        from botocore.exceptions import BotoCoreError

        try:
            return self._body.read(size)
        except (BotoCoreError, OSError) as error:
            raise ArtifactStorageError("artifact_storage_read_failed") from error

    def close(self):
        self._body.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class RustFSArtifactStore:
    def __init__(self, client, bucket):
        self.client = client
        self.bucket = bucket

    def _call(self, method, **fields):
        from botocore.exceptions import (
            BotoCoreError, ClientError, ConnectTimeoutError, EndpointConnectionError,
            NoCredentialsError, ParamValidationError,
        )

        try:
            return getattr(self.client, method)(Bucket=self.bucket, **fields)
        except ClientError as error:
            http_status = error.response["ResponseMetadata"]["HTTPStatusCode"]
            code = error.response["Error"]["Code"]
            if http_status == 404 and code in {"NoSuchKey", "NoSuchVersion"}:
                raise ArtifactObjectMissing("artifact_storage_missing") from error
            if method == "put_object" and http_status in {409, 412}:
                raise _ConditionalWriteConflict("artifact_storage_create_conflict") from error
            if http_status in {401, 403}:
                raise ArtifactStorageError("artifact_storage_denied") from error
            if (method == "put_object" and http_status == 400
                    and code in {"BadDigest", "EntityTooLarge", "InvalidDigest"}):
                raise ArtifactWriteRejected("artifact_storage_write_rejected") from error
            raise ArtifactStorageError("artifact_storage_unavailable") from error
        except (ConnectTimeoutError, EndpointConnectionError, NoCredentialsError, ParamValidationError) as error:
            if method == "put_object":
                raise ArtifactWriteRejected("artifact_storage_unavailable") from error
            raise ArtifactStorageError("artifact_storage_unavailable") from error
        except (BotoCoreError, OSError) as error:
            raise ArtifactStorageError("artifact_storage_unavailable") from error

    def put(self, artifact: Artifact, source):
        checksum = base64.b64encode(bytes.fromhex(artifact.sha256.removeprefix("sha256:"))).decode("ascii")
        try:
            result = self._call(
                "put_object", Key=artifact.storageKey, Body=source, ContentLength=artifact.sizeBytes,
                IfNoneMatch="*", ChecksumSHA256=checksum,
                Metadata={ARTIFACT_WRITE_METADATA_KEY: artifact.pk},
            )
        except _ConditionalWriteConflict:
            # The request was rejected, so this caller can verify its candidate.
            result = self._call("head_object", Key=artifact.storageKey)
        return self._locator(artifact.storageKey, result)

    def find_version(self, artifact: Artifact):
        try:
            result = self._call("head_object", Key=artifact.storageKey)
        except ArtifactObjectMissing as error:
            # Even a confirmed absent object can be followed by a late PUT.
            raise ArtifactWriteUnresolved("artifact_storage_write_unresolved") from error
        # The marker identifies which dispatch created the candidate. Its bytes
        # still require independent verification against the Artifact identity.
        if result.get("Metadata", {}).get(ARTIFACT_WRITE_METADATA_KEY) != artifact.pk:
            raise ArtifactWriteUnresolved("artifact_storage_write_unresolved")
        return self._locator(artifact.storageKey, result)

    def _locator(self, key, result):
        return ArtifactLocator(ArtifactStorageBackend.RUSTFS_PRIMARY, key, _require_version(result.get("VersionId")))

    def open(self, locator, size_bytes):
        result = self._call("get_object", Key=locator.key, VersionId=_require_version(locator.version_id))
        body = result["Body"]
        if result.get("VersionId") != locator.version_id or result.get("ContentLength") != size_bytes:
            body.close()
            raise ArtifactStorageIntegrityError("artifact_storage_integrity_mismatch")
        return _S3Body(body)

    def delete(self, locator):
        try:
            self._call("delete_object", Key=locator.key, VersionId=_require_version(locator.version_id))
        except ArtifactObjectMissing:
            # Only an explicit missing object/version response confirms absence.
            pass


def _end_put_attempt(response, caught_exception, **kwargs):
    # S3 has a region-redirect handler independent of standard SDK retries.
    # End the exact write attempt before that handler can resend it.
    if caught_exception is not None:
        raise caught_exception
    if response is not None and response[0].status_code >= 300:
        from botocore.exceptions import ClientError
        raise ClientError(response[1], "PutObject")


@lru_cache
def _s3_client(endpoint, region, access_key, secret_key):
    import boto3
    from botocore.config import Config

    client = boto3.session.Session().client(
        "s3", endpoint_url=endpoint, region_name=region,
        aws_access_key_id=access_key, aws_secret_access_key=secret_key,
        config=Config(
            signature_version="s3v4",
            connect_timeout=2,
            read_timeout=5,
            retries={"total_max_attempts": 1},
            proxies={},
            s3={"addressing_style": "path"},
        ),
    )
    client.meta.events.register_first("needs-retry.s3.PutObject", _end_put_attempt)
    return client


def rustfs_store():
    if not settings.ARTIFACT_S3_BUCKET:
        raise ArtifactStorageError("artifact_storage_unconfigured")
    return RustFSArtifactStore(
        _s3_client(
            settings.ARTIFACT_S3_ENDPOINT_URL, settings.ARTIFACT_S3_REGION,
            settings.ARTIFACT_S3_ACCESS_KEY_ID, settings.ARTIFACT_S3_SECRET_ACCESS_KEY,
        ),
        settings.ARTIFACT_S3_BUCKET,
    )


def verify_artifact_bytes(locator, expected_size, expected_hash, *, copy_to=None, durable=False):
    """Check bounded bytes at the storage boundary and optionally capture them."""

    if durable:
        # Local recovery fsyncs the existing inode before publication.
        try:
            source = default_storage.open(locator.key, "r+b")
        except FileNotFoundError as error:
            raise ArtifactObjectMissing("artifact_storage_missing") from error
    else:
        source = locator.open(expected_size)
    digest = hashlib.sha256()
    size = 0
    with source:
        while chunk := source.read(ARTIFACT_CHUNK_BYTES):
            size += len(chunk)
            if size > min(expected_size, MAX_ARTIFACT_BYTES):
                raise ArtifactStorageIntegrityError("artifact_storage_integrity_mismatch")
            digest.update(chunk)
            if copy_to is not None:
                copy_to.write(chunk)
        if size != expected_size or f"sha256:{digest.hexdigest()}" != expected_hash:
            raise ArtifactStorageIntegrityError("artifact_storage_integrity_mismatch")
        if durable:
            os.fsync(source.fileno())
    if copy_to is not None:
        copy_to.seek(0)



def bind_verified_version(artifact: Artifact, locator: ArtifactLocator) -> bool:
    """Keep the verified version recoverable even if publication later rolls back."""
    with transaction.atomic(durable=True):
        require_durable_commit(connection, ArtifactStorageError("artifact_storage_durability_required"))
        return Artifact.objects.filter(
            pk=artifact.pk,
            storageBackendId=locator.backend,
            storageKey=locator.key,
            storageWriteStarted=True,
            contentGeneration=artifact.contentGeneration,
        ).filter(
            Q(storageVersionId__isnull=True) | Q(storageVersionId=locator.version_id)
        ).update(storageVersionId=_require_version(locator.version_id)) == 1


def reconcile_artifact_write(artifact: Artifact) -> ArtifactLocator:
    """Resolve a durable PUT intent before GC can discard its owner."""
    locator = rustfs_store().find_version(artifact)
    verify_artifact_bytes(locator, artifact.sizeBytes, artifact.sha256)
    if not bind_verified_version(artifact, locator):
        raise ArtifactWriteUnresolved("artifact_storage_write_unresolved")
    return locator
