"""Exercise local command inputs and publication using real accepted Web attachments."""
import base64
from hashlib import sha256
from unittest.mock import patch

from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .artifact_publish import ArtifactPublishError
from .chat_inputs import recheck_inputs
from .local_files import input_file, publish_output, recover_output
from .models import AgentRun, Artifact, ArtifactPublication, SessionAssetLink, UserLibraryObject
from .test_input_publication import CALL, DATA, InputPublicationFixture
from .workspace_chat import append_locked
from .workspace_run_lease import WorkspaceLeaseLost, cancel_workspace_run, claim_workspace_run, guard_workspace_run


RESULT = DATA[::-1]


@override_settings(WORKSPACE_EXECUTOR="worker")
class LocalFileTests(InputPublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def intent(self, name="result.bin"):
        with guard_workspace_run(self.lease) as run:
            append_locked(run, ("tool_call", {
                "callId": CALL, "toolName": "exec_command", "providerId": "workspace",
                "displayTarget": "exec_command",
                "normalizedInput": {"cmd": "convert", "input_ref": self.ref, "output_file": name},
            }))

    def publish(self, data=RESULT):
        return publish_output(self.lease, CALL, "result.bin", data, recheck_inputs)

    def recover(self):
        return recover_output(self.lease, CALL, "result.bin", recheck_inputs)

    def test_only_verified_bytes_of_an_admitted_attachment_cross_the_boundary(self):
        packed = input_file(self.run_row, self.ref)
        self.assertEqual(packed["name"], "input.bin")
        self.assertEqual(base64.b64decode(packed["data"], validate=True), DATA)
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_scope_mismatch"):
            input_file(self.run_row, "unknown")
        item = SessionAssetLink.objects.get(pk=self.ref).userLibraryObject
        (self.root / item.storageKey).write_bytes(RESULT)
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_input_unavailable"):
            input_file(self.run_row, self.ref)

    def test_unaccepted_or_oversized_output_cannot_start_a_write(self):
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_scope_mismatch"):
            self.publish()
        self.intent("other.bin")
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_scope_mismatch"):
            self.publish()
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_size_invalid"):
            self.publish(b"x" * (2 * 1024 * 1024 + 1))
        self.assertFalse(ArtifactPublication.objects.exists())
        self.assertFalse(self.store.objects)

    def test_replay_checks_the_published_version_and_rejects_replacement(self):
        self.intent()
        self.assertIsNone(self.recover())
        with patch.object(self.store, "put_object", wraps=self.store.put_object) as writes:
            first = self.publish()
            self.assertEqual(self.recover(), first)
            self.assertEqual(self.publish(), first)
            with self.assertRaisesMessage(ArtifactPublishError, "artifact_publication_idempotency_conflict"):
                self.publish(DATA)
            writes.assert_called_once()
        self.assertEqual(first["sha256"], "sha256:" + sha256(RESULT).hexdigest())
        artifact = Artifact.objects.get()
        self.store.objects[artifact.storageKey][artifact.storageVersionId] = (DATA, {})
        with self.assertRaisesMessage(ArtifactPublishError, "artifact_storage_integrity_mismatch"):
            self.recover()

    def test_successor_recovers_after_put_without_the_worker_or_a_second_write(self):
        self.intent()
        put = self.store.put_object

        def expire(**kwargs):
            reply = put(**kwargs)
            AgentRun.objects.filter(pk=self.run_row.pk).update(lease_expires_at=timezone.now())
            return reply

        with patch.object(self.store, "put_object", side_effect=expire) as writes:
            with self.assertRaises(WorkspaceLeaseLost):
                self.publish()
            self.assertEqual(ArtifactPublication.objects.get().status, "staging")
            self.lease = claim_workspace_run(self.run_row.pk)
            self.assertEqual(self.recover()["sha256"], "sha256:" + sha256(RESULT).hexdigest())
            writes.assert_called_once()
        self.assertEqual(ArtifactPublication.objects.get().status, "published")
        saved = UserLibraryObject.objects.get(objectKind="savedArtifact")
        self.assertEqual((self.root / saved.storageKey).read_bytes(), RESULT)

    def test_later_turn_sees_only_the_reattached_output_version(self):
        self.intent()
        self.publish()
        cancel_workspace_run(self.run_row)
        base = f"/api/sessions/{self.run_row.session_id}"
        link = self.client.post(base + "/assets", {
            "assetKind": "artifact", "assetId": Artifact.objects.get().pk,
        }, content_type="application/json")
        self.assertEqual(link.status_code, 201, link.content)
        ref = link.json()["asset"]["id"]
        response = self.post(f"{self.create_url}/{self.run_row.session_id}/messages",
                             operationId="continue", text="Read the result", attachmentRefs=[ref])
        self.assertEqual(response.status_code, 202, response.content)
        lease = claim_workspace_run(response.json()["agentRunId"])
        with guard_workspace_run(lease) as run:
            self.assertEqual(base64.b64decode(input_file(run, ref)["data"]), RESULT)
            with self.assertRaisesMessage(ArtifactPublishError, "artifact_scope_mismatch"):
                input_file(run, self.ref)
