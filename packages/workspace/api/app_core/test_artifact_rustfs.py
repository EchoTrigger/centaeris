import base64
import hashlib
import json
import tempfile
from io import BytesIO
from types import SimpleNamespace
from unittest.mock import Mock, patch

from asgiref.sync import async_to_sync
from botocore.awsrequest import AWSResponse
from botocore.exceptions import ClientError, EndpointConnectionError, ReadTimeoutError
from botocore.response import StreamingBody
from botocore.stub import ANY, Stubber
from django.contrib.auth import get_user_model
from django.core.files.storage import default_storage
from django.db import connection
from django.test import RequestFactory, SimpleTestCase, TransactionTestCase, override_settings

from .agent_run_authorization_factory import create_agent_run_authorization
from .artifact_publish import ArtifactPublishError, publication_response, publish_artifact, published_artifact
from .artifact_storage import (
    ARTIFACT_CHUNK_BYTES, ARTIFACT_WRITE_METADATA_KEY, ArtifactLocator, ArtifactStorageError,
    ArtifactWriteRejected, ArtifactWriteUnresolved, RustFSArtifactStore, _s3_client, verify_artifact_bytes,
)
from .http.downloads import _select_artifact_download, _stream_selected
from .models import AgentRun, Artifact, ArtifactPublication, ArtifactStorageBackend, ModelConfig, UserLibraryObject, Workspace, WorkspaceMembership
from .note_content import content_source
from .testing import create_session


DATA = b"immutable artifact bytes" * 4000
DIGEST = f"sha256:{hashlib.sha256(DATA).hexdigest()}"
BUCKET = "artifact-test"
VERSION = "s3-version-1"


def _client():
    return _s3_client("http://rustfs.example.test:9000", "us-east-1", "fixture-key", "fixture-secret")


class ArtifactRustFSStoreTests(SimpleTestCase):
    def setUp(self):
        self.client = _client()
        self.store = RustFSArtifactStore(self.client, BUCKET)
        self.enterContext(patch("app_core.artifact_storage.rustfs_store", return_value=self.store))
        self.artifact = SimpleNamespace(pk="art_test", storageKey="artifacts/test.bin", sizeBytes=len(DATA), sha256=DIGEST)
        self.locator = ArtifactLocator(ArtifactStorageBackend.RUSTFS_PRIMARY, self.artifact.storageKey, VERSION)
        self.put_fields = {
            "Bucket": BUCKET, "Key": self.locator.key, "Body": ANY, "ContentLength": len(DATA),
            "IfNoneMatch": "*", "ChecksumSHA256": base64.b64encode(hashlib.sha256(DATA).digest()).decode("ascii"),
            "Metadata": {ARTIFACT_WRITE_METADATA_KEY: self.artifact.pk},
        }
        self.exact_fields = {"Bucket": BUCKET, "Key": self.locator.key, "VersionId": VERSION}

    def test_conditional_conflict_reads_and_hashes_exact_winner_in_bounded_chunks(self):
        class BoundedBody(BytesIO):
            def read(self, count=-1):
                assert 0 < count <= ARTIFACT_CHUNK_BYTES
                return super().read(count)

        winner = BoundedBody(DATA)
        with Stubber(self.client) as s3:
            s3.add_client_error("put_object", "PreconditionFailed", http_status_code=412, expected_params=self.put_fields)
            s3.add_response("head_object", {"VersionId": VERSION, "ETag": '"opaque"'}, {
                "Bucket": BUCKET, "Key": self.locator.key,
            })
            s3.add_response("get_object", {
                "Body": StreamingBody(winner, len(DATA)), "VersionId": VERSION, "ContentLength": len(DATA),
            }, self.exact_fields)
            locator = self.store.put(self.artifact, BytesIO(DATA))
            verify_artifact_bytes(locator, len(DATA), DIGEST)
            s3.assert_no_pending_responses()
        self.assertEqual(locator, self.locator)
        self.assertTrue(winner.closed)

    def test_matching_length_and_metadata_cannot_substitute_for_content_hash(self):
        with Stubber(self.client) as s3:
            s3.add_response("get_object", {
                "Body": BytesIO(b"!" * len(DATA)), "VersionId": VERSION, "ContentLength": len(DATA),
                "Metadata": {"sha256": DIGEST},
            }, self.exact_fields)
            with self.assertRaisesRegex(ArtifactStorageError, "artifact_storage_integrity_mismatch"):
                verify_artifact_bytes(self.locator, len(DATA), DIGEST)

    def test_null_version_and_unowned_recovery_are_rejected(self):
        with Stubber(self.client) as s3:
            s3.add_response("put_object", {"VersionId": "null"}, self.put_fields)
            s3.add_response("head_object", {"VersionId": VERSION}, {"Bucket": BUCKET, "Key": self.locator.key})
            with self.assertRaisesRegex(ArtifactStorageError, "artifact_storage_version_missing"):
                self.store.put(self.artifact, BytesIO(DATA))
            with self.assertRaises(ArtifactWriteUnresolved):
                self.store.find_version(self.artifact)
            s3.assert_no_pending_responses()

    def test_delete_only_uses_exact_version_and_only_accepts_proven_absence(self):
        with Stubber(self.client) as s3:
            s3.add_response("delete_object", {"VersionId": VERSION}, self.exact_fields)
            s3.add_client_error("delete_object", "NoSuchVersion", http_status_code=404, expected_params=self.exact_fields)
            for code, status in (("NoSuchBucket", 404), ("404", 404), ("AccessDenied", 403)):
                s3.add_client_error("delete_object", code, http_status_code=status, expected_params=self.exact_fields)
            self.store.delete(self.locator)
            self.store.delete(self.locator)
            for code in ("unavailable", "unavailable", "denied"):
                with self.assertRaisesRegex(ArtifactStorageError, f"artifact_storage_{code}"):
                    self.store.delete(self.locator)
            s3.assert_no_pending_responses()

    def test_s3_region_redirect_cannot_resend_put(self):
        class RawResponse:
            def stream(self):
                yield b"<Error><Code>PermanentRedirect</Code><Region>us-west-2</Region></Error>"

        response = AWSResponse("http://rustfs.example.test:9000", 301, {}, RawResponse())
        with patch.object(self.client._endpoint.http_session, "send", return_value=response) as send:
            with self.assertRaisesRegex(ArtifactStorageError, "artifact_storage_unavailable"):
                self.store.put(self.artifact, BytesIO(DATA))
        send.assert_called_once()

    def test_only_connect_failure_or_explicit_rejection_clears_write_intent(self):
        with patch.object(self.client, "put_object", side_effect=EndpointConnectionError(endpoint_url="http://rustfs")):
            with self.assertRaises(ArtifactWriteRejected):
                self.store.put(self.artifact, BytesIO(DATA))
        with Stubber(self.client) as s3:
            s3.add_client_error("put_object", "BadDigest", http_status_code=400, expected_params=self.put_fields)
            s3.add_client_error("put_object", "AccessDenied", http_status_code=403, expected_params=self.put_fields)
            with self.assertRaises(ArtifactWriteRejected):
                self.store.put(self.artifact, BytesIO(DATA))
            with self.assertRaises(ArtifactStorageError) as denied:
                self.store.put(self.artifact, BytesIO(DATA))
            self.assertNotIsInstance(denied.exception, ArtifactWriteRejected)


class ArtifactRustFSWorkflowTests(TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="artifact-rustfs-contract-"))
        self.enterContext(override_settings(MEDIA_ROOT=directory, ARTIFACT_STORAGE_BACKEND="rustfs-primary"))
        self.user = get_user_model().objects.create_user(username="rustfs-publisher")
        self.workspace = Workspace.objects.create(name="RustFS publication", createdBy=self.user)
        self.membership = WorkspaceMembership.objects.create(workspace=self.workspace, user=self.user, role="owner")
        session = create_session(workspace=self.workspace, owner=self.user)
        self.run = AgentRun.objects.create(workspace=self.workspace, session=session, user=self.user,
                                           modelConfig=ModelConfig.objects.create(), prompt="Publish")
        authorization = create_agent_run_authorization(self.run, image_digest="sha256:" + "a" * 64)
        call_id = "rustfs-call"
        self.identity = {
            "publicationId": "pub_" + hashlib.sha256(
                json.dumps([self.run.pk, call_id], separators=(",", ":")).encode()
            ).hexdigest(),
            "agentRunId": self.run.pk, "authorizationDigest": authorization.digest, "toolCallId": call_id,
        }
        self.s3 = Mock()
        self.s3.put_object.side_effect = self.put
        self.s3.head_object.side_effect = self.head
        self.s3.get_object.side_effect = self.get
        store = RustFSArtifactStore(self.s3, BUCKET)
        self.enterContext(patch("app_core.artifact_storage.rustfs_store", return_value=store))
        self.enterContext(patch("app_core.artifact_publish.rustfs_store", return_value=store))
        self.stored = None
        self.storage_key = None
        self.lose_put_response = False

    def request(self):
        metadata = json.dumps({
            "schema": "artifact.publication.v1", **self.identity, "filename": "report.bin",
            "sizeBytes": len(DATA), "sha256": DIGEST,
        }).encode()
        return RequestFactory().post(
            "/internal/artifacts/publish", len(metadata).to_bytes(4, "big") + metadata + DATA,
            content_type="application/octet-stream",
        )

    def row(self):
        return Artifact.objects.get(agent_run=self.run)

    def put(self, **fields):
        self.assertFalse(connection.in_atomic_block)
        row = self.row()
        self.assertTrue(row.storageWriteStarted)
        self.assertEqual(row.storageKey, fields["Key"])
        self.storage_key = fields["Key"]
        self.stored = fields["Body"].read()
        self.assertEqual(self.stored, DATA)
        if self.lose_put_response:
            raise ReadTimeoutError(endpoint_url="http://rustfs")
        return {"VersionId": VERSION}

    def head(self, **fields):
        self.assertFalse(connection.in_atomic_block)
        if self.stored is None:
            raise ClientError({"Error": {"Code": "NoSuchKey"}, "ResponseMetadata": {"HTTPStatusCode": 404}}, "HeadObject")
        return {"VersionId": VERSION, "Metadata": {ARTIFACT_WRITE_METADATA_KEY: self.row().pk}}

    def get(self, **fields):
        self.assertFalse(connection.in_atomic_block)
        self.assertEqual(fields, {"Bucket": BUCKET, "Key": self.storage_key, "VersionId": VERSION})
        return {"Body": StreamingBody(BytesIO(self.stored), len(self.stored)),
                "ContentLength": len(self.stored), "VersionId": VERSION}

    def test_lost_put_response_retries_from_committed_remote_bytes_and_receipt(self):
        self.lose_put_response = True
        with self.assertRaisesRegex(ArtifactPublishError, "artifact_storage_unavailable") as unavailable:
            publish_artifact(self.request())
        self.assertEqual(unavailable.exception.status, 500)
        self.assertTrue(self.row().storageWriteStarted)
        self.assertIsNone(self.row().storageVersionId)
        self.assertIsNone(published_artifact({"schema": "artifact.publication.status.v1", **self.identity}))
        publication, artifact = publish_artifact(self.request())
        self.assertEqual(artifact.storageVersionId, VERSION)
        self.assertEqual(artifact.status, "published")
        self.assertEqual(self.s3.put_object.call_count, 1)
        self.assertEqual(self.s3.head_object.call_count, 1)
        self.assertFalse(default_storage.exists(artifact.storageKey))
        with default_storage.open(UserLibraryObject.objects.get(owner=self.user).storageKey, "rb") as saved:
            self.assertEqual(saved.read(), DATA)
        with override_settings(ARTIFACT_STORAGE_BACKEND="local"):
            receipt = published_artifact({"schema": "artifact.publication.status.v1", **self.identity})
            with content_source(artifact).open() as stored:
                self.assertEqual(stored.read(len(DATA)), DATA)
        self.assertEqual(publication_response(*receipt), publication_response(publication, artifact))
        self.assertNotIn("storageVersionId", publication_response(*receipt))

    def test_publication_rollback_keeps_exact_verified_stage_for_retry(self):
        with patch("app_core.artifact_publish._ingest_artifact_library_copy", side_effect=OSError("fixture rollback")):
            with self.assertRaisesRegex(OSError, "fixture rollback"):
                publish_artifact(self.request())
        row = self.row()
        self.assertEqual(row.status, "staging")
        self.assertEqual(row.storageVersionId, VERSION)
        self.assertEqual(ArtifactPublication.objects.get(artifact=row).status, "staging")
        publication, artifact = publish_artifact(self.request())
        self.assertEqual((publication.status, artifact.status), ("published", "published"))
        self.s3.put_object.assert_called_once()
        self.s3.head_object.assert_not_called()

    def test_connection_failure_can_retry_without_losing_artifact_or_allocating_another_key(self):
        self.s3.put_object.side_effect = EndpointConnectionError(endpoint_url="http://rustfs")
        with self.assertRaisesRegex(ArtifactPublishError, "artifact_storage_unavailable"):
            publish_artifact(self.request())
        original = self.row()
        self.assertFalse(original.storageWriteStarted)
        self.s3.put_object.side_effect = self.put
        _, published = publish_artifact(self.request())
        self.assertEqual((published.pk, published.storageKey), (original.pk, original.storageKey))
        self.assertEqual(published.storageVersionId, VERSION)
        self.s3.head_object.assert_not_called()



    def test_authorized_download_uses_historical_remote_version_after_local_writes_resume(self):
        _, artifact = publish_artifact(self.request())
        another = get_user_model().objects.create_user(username="artifact-unauthorized")

        async def download():
            denied = await _select_artifact_download(another.pk, artifact.pk)
            self.assertEqual(denied.status_code, 404)
            self.assertEqual(self.s3.get_object.call_count, 1)
            selected = await _select_artifact_download(self.user.pk, artifact.pk)
            response = await _stream_selected(selected)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(DATA), int(response["Content-Length"]))
            try:
                return b"".join([piece async for piece in response.streaming_content])
            finally:
                await response.aclose()

        with override_settings(ARTIFACT_STORAGE_BACKEND="local"):
            self.assertEqual(async_to_sync(download)(), DATA)
        self.assertEqual(self.s3.get_object.call_count, 2)
        self.s3.head_object.assert_not_called()
