"""Local asset storage and authorization at the Artifact publication boundary."""
import hashlib
import json
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
import tempfile
from unittest.mock import Mock

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import SimpleTestCase, TransactionTestCase, override_settings

from .agent_run_authorization_factory import create_agent_run_authorization
from .artifact_publish import ArtifactPublishError, _HashingReader, publish_artifact
from .artifact_storage_test_fixtures import install_artifact_client
from .assets import store_immutable_bytes_at_key
from .models import AgentRun, Artifact, ArtifactPublication, ModelConfig, UserLibraryObject, Workspace, WorkspaceMembership
from .testing import create_session


class LocalImmutableStorageContractTests(SimpleTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="immutable-local-contract-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        settings = override_settings(MEDIA_ROOT=directory.name)
        settings.enable()
        self.addCleanup(settings.disable)

    def test_same_content_converges_without_overwrite_or_temporary_files(self):
        data = bytes(range(256)) * 300
        def upload(_):
            return store_immutable_bytes_at_key(data, "snapshots/immutable.bin")
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(upload, range(4)))
        self.assertEqual(sum(item["created"] for item in results), 1)
        self.assertEqual({item["storageKey"] for item in results}, {"snapshots/immutable.bin"})
        self.assertEqual(list(self.root.rglob("*.tmp")), [])
        self.assertEqual((self.root / "snapshots/immutable.bin").read_bytes(), data)

    def test_conflicting_content_does_not_delete_the_winner(self):
        store_immutable_bytes_at_key(b"AAA", "snapshots/fixed.bin")
        with self.assertRaisesRegex(RuntimeError, "identity_conflict"):
            store_immutable_bytes_at_key(b"BBB", "snapshots/fixed.bin")
        self.assertEqual((self.root / "snapshots/fixed.bin").read_bytes(), b"AAA")

    def test_library_save_never_overwrites_existing_bytes(self):
        first = default_storage.save("library/result.bin", ContentFile(b"AAA"))
        second = default_storage.save("library/result.bin", ContentFile(b"BBB"))
        self.assertNotEqual(first, second)
        self.assertEqual((self.root / first).read_bytes(), b"AAA")
        self.assertEqual((self.root / second).read_bytes(), b"BBB")


class ArtifactUploadBoundsTests(SimpleTestCase):
    def test_truncated_upload_and_wrong_digest_cannot_verify(self):
        reader = _HashingReader(BytesIO(b"ab"), 3)
        self.assertEqual(reader.read(3), b"ab")
        with self.assertRaisesRegex(ArtifactPublishError, "body_truncated"):
            reader.read(1)
        reader = _HashingReader(BytesIO(b"abc"), 3)
        self.assertEqual(reader.read(3), b"abc")
        with self.assertRaisesRegex(ArtifactPublishError, "integrity_mismatch"):
            reader.require_complete("sha256:" + "0" * 64)


class ArtifactPublicationAuthorityTests(TransactionTestCase):
    serialized_rollback = True

    def test_membership_revocation_during_upload_leaves_only_staging_reservation(self):
        client = install_artifact_client(self, Mock())
        directory = self.enterContext(tempfile.TemporaryDirectory(prefix="artifact-publication-authority-"))
        self.enterContext(override_settings(MEDIA_ROOT=directory))
        user = get_user_model().objects.create_user(username="artifact-publisher")
        workspace = Workspace.objects.create(name="Publication", createdBy=user)
        membership = WorkspaceMembership.objects.create(workspace=workspace, user=user, role="owner")
        session = create_session(workspace=workspace, owner=user)
        run = AgentRun.objects.create(workspace=workspace, session=session, user=user,
                                      modelConfig=ModelConfig.objects.create(), prompt="Publish")
        grant = create_agent_run_authorization(run, image_digest="sha256:" + "a" * 64)
        data = b"verified bytes"
        call = "publish-call"
        identity = "pub_" + hashlib.sha256(json.dumps([run.pk, call], separators=(",", ":")).encode()).hexdigest()
        metadata = json.dumps({
            "schema": "artifact.publication.v1", "publicationId": identity, "agentRunId": run.pk,
            "authorizationDigest": grant.digest, "toolCallId": call, "filename": "file.bin",
            "sizeBytes": len(data), "sha256": "sha256:" + hashlib.sha256(data).hexdigest(),
        }).encode()
        wire = len(metadata).to_bytes(4, "big") + metadata + data

        class RevokingUpload(BytesIO):
            META = {"CONTENT_LENGTH": str(len(wire))}

            def read(self, size=-1):
                at_body = self.tell() == len(wire) - len(data)
                chunk = super().read(size)
                if at_body:
                    membership.delete()
                return chunk

        with self.assertRaisesMessage(ArtifactPublishError, "artifact_scope_mismatch"):
            publish_artifact(RevokingUpload(wire))
        artifact = Artifact.objects.get(agent_run=run)
        self.assertEqual(artifact.status, "staging")
        self.assertEqual(ArtifactPublication.objects.get(artifact=artifact).status, "staging")
        self.assertFalse(artifact.storageWriteStarted)
        client.put_object.assert_not_called()
        self.assertFalse(UserLibraryObject.objects.filter(owner=user).exists())
        self.assertEqual(list(Path(directory).iterdir()), [])
