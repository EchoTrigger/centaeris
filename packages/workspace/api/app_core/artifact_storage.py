"""Open and erase Artifact bytes by their persisted storage identity."""

import base64
import hashlib
from dataclasses import dataclass
from functools import lru_cache
from urllib.parse import urlsplit

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q

from .models import Artifact
from .resource_commit import require_durable_commit


ARTIFACT_WRITE_METADATA_KEY = "centaeris-artifact-id"
ARTIFACT_CHUNK_BYTES = 64 * 1024
MAX_ARTIFACT_BYTES = 64 * 1024 * 1024


class ArtifactStorageError(RuntimeError):
    pass


class ArtifactStorageUnavailable(ArtifactStorageError):
    pass


class ArtifactStorageIntegrityError(ArtifactStorageError):
    pass


class ArtifactObjectMissing(ArtifactStorageError):
    pass


class ArtifactWriteRejected(ArtifactStorageError):
    pass


class ArtifactWriteUnavailable(ArtifactWriteRejected):
    pass


class ArtifactWriteUnresolved(ArtifactStorageError):
    pass


class _ConditionalWriteConflict(ArtifactStorageError):
    pass


@dataclass(frozen=True)
class ArtifactLocator:
    key: str
    version_id: str

    def __post_init__(self):
        if not isinstance(self.version_id, str) or not self.version_id or self.version_id == "null":
            raise ArtifactStorageError("artifact_storage_version_missing")

    @classmethod
    def from_artifact(cls, artifact: Artifact):
        return cls(artifact.storageKey, artifact.storageVersionId)

    def open(self, size_bytes: int):
        return rustfs_store().open(self, size_bytes)

    def delete(self):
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
            if method == "get_bucket_versioning" and http_status == 404:
                raise ArtifactStorageError("artifact_storage_bucket_missing") from error
            if http_status in {401, 403}:
                raise ArtifactStorageError("artifact_storage_denied") from error
            if (method == "put_object" and http_status == 400
                    and code in {"BadDigest", "EntityTooLarge", "InvalidDigest"}):
                raise ArtifactWriteRejected("artifact_storage_write_rejected") from error
            raise ArtifactStorageUnavailable("artifact_storage_unavailable") from error
        except (ConnectTimeoutError, EndpointConnectionError, NoCredentialsError, ParamValidationError) as error:
            if method == "put_object":
                raise ArtifactWriteUnavailable("artifact_storage_unavailable") from error
            raise ArtifactStorageUnavailable("artifact_storage_unavailable") from error
        except (BotoCoreError, OSError) as error:
            raise ArtifactStorageUnavailable("artifact_storage_unavailable") from error

    def check_bucket_versioning(self):
        if self._call("get_bucket_versioning").get("Status") != "Enabled":
            raise ArtifactStorageError("artifact_storage_versioning_required")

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
        return ArtifactLocator(key, result.get("VersionId"))

    def open(self, locator, size_bytes):
        result = self._call("get_object", Key=locator.key, VersionId=locator.version_id)
        body = result["Body"]
        if result.get("VersionId") != locator.version_id or result.get("ContentLength") != size_bytes:
            body.close()
            raise ArtifactStorageIntegrityError("artifact_storage_integrity_mismatch")
        return _S3Body(body)

    def delete(self, locator):
        try:
            self._call("delete_object", Key=locator.key, VersionId=locator.version_id)
        except ArtifactObjectMissing:
            # Only an explicit missing object/version response confirms absence.
            pass


def _end_single_request_attempt(response, caught_exception, operation, **kwargs):
    # The S3 region redirect handler can send requests even with SDK retries disabled.
    # Keep PUT at one attempt and the startup probe limited to GetBucketVersioning.
    if caught_exception is not None:
        raise caught_exception
    if response is not None and response[0].status_code >= 300:
        from botocore.exceptions import ClientError
        raise ClientError(response[1], operation.name)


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
    for operation in ("PutObject", "GetBucketVersioning"):
        client.meta.events.register_first(f"needs-retry.s3.{operation}", _end_single_request_attempt)
    return client


def rustfs_store():
    endpoint = settings.ARTIFACT_S3_ENDPOINT_URL
    bucket = settings.ARTIFACT_S3_BUCKET
    region = settings.ARTIFACT_S3_REGION
    access_key = settings.ARTIFACT_S3_ACCESS_KEY_ID
    secret_key = settings.ARTIFACT_S3_SECRET_ACCESS_KEY
    if not all((endpoint, bucket, region, access_key, secret_key)):
        raise ArtifactStorageError("artifact_storage_unconfigured")
    try:
        parsed = urlsplit(endpoint)
        port = parsed.port
    except ValueError as error:
        raise ArtifactStorageError("artifact_storage_invalid_endpoint") from error
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or port == 0
        or parsed.username is not None
        or parsed.password is not None
        or parsed.path not in {"", "/"}
        or parsed.query
        or parsed.fragment
    ):
        raise ArtifactStorageError("artifact_storage_invalid_endpoint")
    from botocore.exceptions import BotoCoreError
    try:
        client = _s3_client(endpoint, region, access_key, secret_key)
    except (BotoCoreError, ValueError) as error:
        raise ArtifactStorageError("artifact_storage_invalid_configuration") from error
    return RustFSArtifactStore(client, bucket)


def verify_artifact_bytes(locator, expected_size, expected_hash, *, copy_to=None):
    """Check bounded bytes at the storage boundary and optionally capture them."""

    digest = hashlib.sha256()
    size = 0
    with locator.open(expected_size) as source:
        while chunk := source.read(ARTIFACT_CHUNK_BYTES):
            size += len(chunk)
            if size > min(expected_size, MAX_ARTIFACT_BYTES):
                raise ArtifactStorageIntegrityError("artifact_storage_integrity_mismatch")
            digest.update(chunk)
            if copy_to is not None:
                copy_to.write(chunk)
        if size != expected_size or f"sha256:{digest.hexdigest()}" != expected_hash:
            raise ArtifactStorageIntegrityError("artifact_storage_integrity_mismatch")
    if copy_to is not None:
        copy_to.seek(0)



def bind_verified_version(artifact: Artifact, locator: ArtifactLocator) -> bool:
    """Keep the verified version recoverable even if publication later rolls back."""
    with transaction.atomic(durable=True):
        require_durable_commit(connection, ArtifactStorageError("artifact_storage_durability_required"))
        return Artifact.objects.filter(
            pk=artifact.pk,
            storageKey=locator.key,
            storageWriteStarted=True,
            contentGeneration=artifact.contentGeneration,
        ).filter(
            Q(storageVersionId__isnull=True) | Q(storageVersionId=locator.version_id)
        ).update(storageVersionId=locator.version_id) == 1


def reconcile_artifact_write(artifact: Artifact) -> ArtifactLocator:
    """Resolve a durable PUT intent before GC can discard its owner."""
    locator = rustfs_store().find_version(artifact)
    verify_artifact_bytes(locator, artifact.sizeBytes, artifact.sha256)
    if not bind_verified_version(artifact, locator):
        raise ArtifactWriteUnresolved("artifact_storage_write_unresolved")
    return locator
