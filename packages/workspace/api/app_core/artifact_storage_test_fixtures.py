"""Versioned S3 fixtures for application workflows that consume Artifact bytes."""

from io import BytesIO
from unittest.mock import patch
from uuid import uuid4

from botocore.exceptions import ClientError
from django.test import override_settings

from .artifact_storage import ArtifactLocator


ARTIFACT_TEST_BUCKET = "artifact-test"
ARTIFACT_TEST_SETTINGS = {
    "ARTIFACT_S3_ENDPOINT_URL": "http://rustfs.example.test:9000",
    "ARTIFACT_S3_BUCKET": ARTIFACT_TEST_BUCKET,
    "ARTIFACT_S3_REGION": "us-east-1",
    "ARTIFACT_S3_ACCESS_KEY_ID": "fixture-key",
    "ARTIFACT_S3_SECRET_ACCESS_KEY": "fixture-secret",
}


def install_artifact_client(test_case, client=None):
    if client is None:
        client = MemoryArtifactClient()
    test_case.enterContext(override_settings(**ARTIFACT_TEST_SETTINGS))
    test_case.enterContext(patch("app_core.artifact_storage._s3_client", return_value=client))
    return client


class MemoryArtifactClient:
    def __init__(self):
        self.objects = {}

    def seed(self, key, data, *, metadata=None):
        version = str(uuid4())
        self.objects.setdefault(key, {})[version] = (data, metadata or {})
        return ArtifactLocator(key, version)

    def put_object(self, *, Bucket, Key, Body, IfNoneMatch, ContentLength, ChecksumSHA256, Metadata):
        assert Bucket == ARTIFACT_TEST_BUCKET and IfNoneMatch == "*"
        if self.objects.get(Key):
            self._error("PreconditionFailed", 412, "PutObject")
        data = Body.read()
        assert len(data) == ContentLength
        return {"VersionId": self.seed(Key, data, metadata=Metadata).version_id}

    def head_object(self, *, Bucket, Key):
        assert Bucket == ARTIFACT_TEST_BUCKET
        versions = self.objects.get(Key)
        if not versions:
            self._error("NoSuchKey", 404, "HeadObject")
        version = next(reversed(versions))
        return {"VersionId": version, "Metadata": versions[version][1]}

    def get_object(self, *, Bucket, Key, VersionId):
        assert Bucket == ARTIFACT_TEST_BUCKET
        stored = self.objects.get(Key, {}).get(VersionId)
        if stored is None:
            self._error("NoSuchVersion", 404, "GetObject")
        data, metadata = stored
        return {"Body": BytesIO(data), "VersionId": VersionId, "ContentLength": len(data), "Metadata": metadata}

    def delete_object(self, *, Bucket, Key, VersionId):
        assert Bucket == ARTIFACT_TEST_BUCKET
        if self.objects.get(Key, {}).pop(VersionId, None) is None:
            self._error("NoSuchVersion", 404, "DeleteObject")
        return {"VersionId": VersionId}

    @staticmethod
    def _error(code, status, method):
        raise ClientError({"Error": {"Code": code}, "ResponseMetadata": {"HTTPStatusCode": status}}, method)
