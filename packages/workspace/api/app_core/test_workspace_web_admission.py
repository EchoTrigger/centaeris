"""The worker path accepts Web commands before any Runtime is available."""
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.conf import settings
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings

from .chat_materials import ChatMaterials
from .material_receipts import PROVIDER_ID
from .models import AgentRun, AgentRunEnvironmentRelease, HostedOperationReceipt, Session, SessionEvent
from .runtime_client import _valid_transcript_page_content
from .session_event import project_committed_agent_run
from .test_hosted_operations import OperationFixture
from .test_workspace_snapshot_archive import canonical, compress, manifest_for, sha, tar_bytes
from .testing import deliver_chat_answer, leased_lifecycle_job_fixture
from .tests import streaming_response_bytes
from .workspace_chat import append_locked, append_text, begin_chat_locked, finish_chat
from .workspace_run_lease import claim_workspace_run, guard_workspace_run
from .workspace_snapshot_reachability_gc import _api_roots
from .workspace_snapshot_roots import WorkspaceRootsUnavailable


@override_settings(WORKSPACE_EXECUTOR="worker", RUNTIME_URL="http://127.0.0.1:1")
class WorkspaceWebAdmissionTests(OperationFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.profile.side_effect = AssertionError("unexpected execution profile lookup")
        self.schedule.side_effect = AssertionError("unexpected legacy schedule")

    def cancel(self, receipt):
        return self.client.post(
            f"/api/sessions/{receipt['sessionId']}/agent-runs/{receipt['agentRunId']}/cancel"
        )

    @patch("app_core.session_titles._publish")
    @patch("app_core.http.workspaces.request_agent_run_cancellation")
    def test_retry_claim_cancel_and_submit_again_without_compute(self, runtime_cancel, title):
        response = self.post()
        self.assertEqual(response.status_code, 202, response.content)
        first = response.json()
        self.assertEqual(self.post().json(), first)
        self.assertEqual(self.query().json(), first)
        self.assertEqual(self.post(text="different").status_code, 409)
        self.assertEqual(HostedOperationReceipt.objects.count(), 1)
        lease = claim_workspace_run()
        self.assertIsNotNone(lease)
        self.assertEqual(lease.run_id, first["agentRunId"])
        self.assertIsNone(claim_workspace_run())
        path = f"{self.create_url}/{first['sessionId']}/messages"
        self.assertEqual(self.post(path, operationId="second").status_code, 409)
        for _ in range(2):
            cancelled = self.cancel(first)
            self.assertEqual(cancelled.status_code, 200, cancelled.content)
            self.assertEqual(cancelled.json(), {
                "agentRunId": lease.run_id, "status": "cancelled", "disposition": "terminal",
            })
        self.assertEqual(self.post().json(), first)
        second = self.post(path, operationId="second")
        self.assertEqual(second.status_code, 202, second.content)
        self.assertEqual(second.json()["sessionId"], first["sessionId"])
        self.assertNotEqual(second.json()["agentRunId"], lease.run_id)
        self.assertEqual(claim_workspace_run().run_id, second.json()["agentRunId"])
        self.assertEqual(AgentRun.objects.count(), 2)
        self.profile.assert_not_called()
        self.schedule.assert_not_called()
        runtime_cancel.assert_not_called()
        title.assert_not_called()

    def test_old_reconciler_and_transitions_cannot_take_ownership(self):
        run_id = self.post().json()["agentRunId"]
        with patch("app_core.http.internal.get_runtime_job") as get_job:
            result = self.client.post(
                "/internal/agent-run-lifecycle/reconcile",
                {"schema": "runtime.agent_run_lifecycle.reconcile.v1", "limit": 100},
                content_type="application/json", HTTP_X_INTERNAL_TOKEN="test-internal-token",
            )
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()["scheduled"], 0)
        get_job.assert_not_called()
        run = AgentRun.objects.get(pk=run_id)
        with patch("app_core.http.internal.get_environment_release_receipt") as get_release:
            resolved = self.client.post(
                "/internal/agent-run-lifecycle/resolve",
                {"schema": "runtime.agent_run_lifecycle.resolve.v1", "agentRunId": run_id,
                 "jobId": f"agent_run.lifecycle:{run_id}", "leaseOwner": "legacy-worker",
                 "executionMode": "perRun", "authorizationDigest": run.authorization.digest},
                content_type="application/json", HTTP_X_INTERNAL_TOKEN="test-internal-token",
            )
        self.assertEqual(resolved.status_code, 409, resolved.content)
        self.assertEqual(resolved.json(), {"error": "agent_run_lifecycle_binding_mismatch"})
        get_release.assert_not_called()
        transition = self.client.post(
            "/internal/agent-runs/transition",
            {"schema": "runtime.agent_run.transition.v1", "agentRunId": run_id,
             "state": "running", "transitionReason": "legacy_transition"},
            content_type="application/json", HTTP_X_INTERNAL_TOKEN="test-internal-token",
        )
        self.assertEqual(transition.status_code, 409, transition.content)
        self.assertEqual(AgentRun.objects.get(pk=run_id).status, "queued")
        self.assertEqual(claim_workspace_run().run_id, run_id)

    def old_run(self):
        self.enterContext(override_settings(MEDIA_ROOT=self.enterContext(TemporaryDirectory())))
        with override_settings(WORKSPACE_EXECUTOR="runtime"):
            self.profile.side_effect = None
            self.schedule.side_effect = None
            result = self.client.post(self.submit_url, {
                "operationId": "old", "text": "read this", "modelConfigRef": self.model.pk,
                "files": SimpleUploadedFile("data.bin", b"old bytes", content_type="application/octet-stream"),
            })
            self.assertEqual(result.status_code, 202, result.content)
        self.profile.side_effect = AssertionError("unexpected execution profile lookup")
        self.schedule.side_effect = AssertionError("unexpected legacy schedule")
        return AgentRun.objects.get(pk=result.json()["agentRunId"])

    def seal(self, run, answer, *extra):
        ref, = run.authorization.payload["messageAssetRefs"]
        append_locked(run,
            ("agent_run_started", {"userObjective": run.prompt}),
            ("user_message", {"messageId": f"message:{run.turn_id}:user", "text": run.prompt,
                              "attachments": [{"inputRef": ref, "displayName": "data.bin",
                                               "contentType": "application/octet-stream"}]}),
            ("turn_supplement", {"messageId": f"message:{run.turn_id}:supplement:details",
                                 "supplementId": "details", "message": "more details"}),
            *extra,
            ("assistant_message", {"messageId": f"message:{run.turn_id}:assistant", "modelMarkdown": answer,
                                   "status": "done", "artifactRefs": []}),
            ("agent_run_completed", {"doneReason": "finalized"}),
        )
        project_committed_agent_run(run, expected_status="completed")
        AgentRunEnvironmentRelease.objects.create(
            agent_run=run, environment=run.environment, controller_epoch=1,
            controller_lease_digest="sha256:" + "0" * 64, authorization_digest=run.authorization.digest,
        )
        return ref

    def follow(self, run, prompt, refs=()):
        response = self.post(f"{self.create_url}/{run.session_id}/messages",
                             operationId=prompt, text=prompt, attachmentRefs=list(refs))
        self.assertEqual(response.status_code, 202, response.content)
        return claim_workspace_run(response.json()["agentRunId"])

    @patch("app_core.runtime_client._request_transcript_read", side_effect=AssertionError("unexpected Runtime"))
    def test_sealed_history_and_attachment_survive_two_followups_without_touching_snapshot(self, runtime):
        run = self.old_run()
        content = b"preserved"
        snapshot = compress(tar_bytes(manifest_for(content), [content]))
        metadata = canonical({
            "schema": "runtime.session_workspace.commit.v2", "snapshotEncoding": "tarZstdV1",
            "jobId": f"agent_run.lifecycle:{run.pk}", "leaseOwner": leased_lifecycle_job_fixture(self, run),
            "agentRunId": run.pk, "authorizationDigest": run.authorization.digest,
            "snapshotSha256": sha(snapshot), "snapshotSizeBytes": len(snapshot),
            "expandedSizeBytes": len(content), "fileCount": 1,
        })
        result = self.client.post("/internal/agent-runs/session-workspace/commit",
            data=len(metadata).to_bytes(4, "big") + metadata + snapshot,
            content_type="application/octet-stream", HTTP_X_INTERNAL_TOKEN=settings.INTERNAL_API_TOKEN)
        self.assertEqual(result.status_code, 201, result.content)
        answer = "历史记录" * 6500
        ref = self.seal(run, answer)
        original = list(run.events.order_by("sequence").values())
        session = run.session
        session.refresh_from_db()
        baseline = {key: value for key, value in vars(session).items() if key.startswith("workspace")}
        base = f"/api/sessions/{session.pk}"
        page = self.client.get(base + "/transcript").json()
        self.assertTrue(_valid_transcript_page_content(page))
        self.assertEqual(page["blocks"][0]["body"]["attachmentRefs"], [ref])
        self.assertEqual(page["blocks"][1]["body"]["noticeType"], "turn_supplement")
        source = page["blocks"][2]["body"]["content"]["sourceRef"]
        history = [{"role": "user", "content": "read this"}, {"role": "user", "content": "more details"},
                   {"role": "assistant", "content": answer}]
        for prompt in ("second", "third"):
            lease = self.follow(run, prompt, [ref])
            with guard_workspace_run(lease) as current:
                history.append({"role": "user", "content": prompt})
                self.assertEqual(begin_chat_locked(current), history)
            append_text(lease, prompt + " answer")
            deliver_chat_answer(lease, prompt + " answer")
            finish_chat(lease, True)
            history.append({"role": "assistant", "content": prompt + " answer"})
            reopened = self.client.get(base + "/transcript").json()
            self.assertEqual(reopened["blocks"][:3], page["blocks"])
            self.assertEqual(reopened["blocks"][-2]["body"]["attachmentRefs"], [ref])
            self.assertEqual(reopened["blocks"][-1]["body"]["content"]["inlineContent"], prompt + " answer")
        params = {**source, "offset": "0", "projectionGeneration": page["projectionGeneration"]}
        first = self.client.get(base + "/transcript/content", params).json()
        self.assertTrue(first["hasMore"])
        last = self.client.get(base + "/transcript/content", {**params, "offset": first["endOffset"]}).json()
        self.assertEqual(first["content"] + last["content"], answer)
        asset, = self.client.get(base + "/assets").json()["assets"]
        self.assertEqual(asset["id"], ref)
        download = self.client.get(f"/api/library/{asset['asset']['id']}/download", {"attachmentId": ref})
        self.assertEqual(download.status_code, 200)
        self.assertEqual(streaming_response_bytes(download), b"old bytes")
        session.refresh_from_db()
        self.assertEqual({key: getattr(session, key) for key in baseline}, baseline)
        self.assertEqual(list(run.events.order_by("sequence").values()), original)
        with default_storage.open(session.workspaceStorageKey, "rb") as stored:
            self.assertEqual(stored.read(), snapshot)

    def test_legacy_plan_replays_on_page_and_patch_without_private_output(self):
        run = self.old_run()
        plan = {"plan": [{"step": "Inspect", "status": "completed"}]}
        call = {"toolName": "update_plan", "callId": "plan"}
        result = {**call, "resultState": "successWithOutput"}
        self.seal(run, "done",
            ("tool_call", {**call, "providerId": "centaeris.builtin", "normalizedInput": plan}),
            ("tool_result", {**result, "summary": "Updated", "outputByteLength": 7, "modelContent": "private",
                             "operations": [{**result, "taskPlan": plan, "outputPreview": "private"}]}),
        )
        path = f"/api/sessions/{run.session_id}/transcript"
        page = self.client.get(path).json()
        self.assertTrue(_valid_transcript_page_content(page))
        self.assertEqual(page["blocks"][2]["presentation"]["operation"], {"taskPlan": plan})
        patch_page = self.client.get(path + "/patches", {
            "afterSourceHighWater": "0", "projectionGeneration": page["projectionGeneration"],
        }).json()
        self.assertEqual(patch_page["patches"][0]["upserts"], page["blocks"])

    def test_terminal_for_another_session_cannot_seal_history(self):
        run = self.old_run()
        self.seal(run, "original")
        terminal = run.events.get(payload__type="agent_run_completed")
        run.events.filter(pk=terminal.pk).update(payload={**terminal.payload, "sessionId": "different"})
        blocked = self.post(f"{self.create_url}/{run.session_id}/messages", operationId="continue")
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json(), {"error": "chat_history_unsupported"})
        self.assertIsNone(claim_workspace_run())

    def test_unknown_directory_never_becomes_a_signed_empty_snapshot(self):
        run = self.old_run()
        self.seal(run, "original")
        Session.objects.filter(pk=run.session_id).update(workspaceBaselineKnown=False)
        lease = self.follow(run, "continue")
        with guard_workspace_run(lease) as current:
            self.assertIsNone(current.authorization.payload["sessionWorkspace"])
            with self.assertRaises(WorkspaceRootsUnavailable):
                _api_roots(current.session, {"roots": [], "protectedAgentRunIds": [current.pk]}, None)
            self.assertEqual(begin_chat_locked(current)[-2], {"role": "assistant", "content": "original"})
        append_text(lease, "done")
        deliver_chat_answer(lease, "done")
        finish_chat(lease, True)
        run.session.refresh_from_db()
        self.assertFalse(run.session.workspaceBaselineKnown)
        self.assertEqual(run.session.workspaceGeneration, 0)

    def test_history_with_unverifiable_material_cannot_enter_later_model_requests(self):
        run = self.old_run()
        self.seal(run, "restricted", ("tool_call", {"providerId": PROVIDER_ID,
                   "toolName": "read_material", "callId": "legacy-call"}))
        lease = self.follow(run, "continue")
        with guard_workspace_run(lease) as current:
            materials = ChatMaterials.for_run(current)
            self.assertEqual(begin_chat_locked(current, history_after=materials.history_after),
                             [{"role": "user", "content": "continue"}])

    def test_worker_refuses_unsealed_history_or_an_unsupported_rewrite(self):
        with override_settings(WORKSPACE_EXECUTOR="runtime"):
            self.profile.side_effect = None
            self.schedule.side_effect = None
            accepted = self.post().json()
        run = AgentRun.objects.get(pk=accepted["agentRunId"])
        AgentRun.objects.filter(pk=run.pk).update(status="completed")
        AgentRunEnvironmentRelease.objects.create(
            agent_run=run, environment=run.environment, controller_epoch=1,
            controller_lease_digest="sha256:" + "0" * 64, authorization_digest=run.authorization.digest,
        )
        SessionEvent.objects.create(
            eventId="original", workspace=self.workspace, session=run.session, agent_run=run,
            sequence=1, agent_run_sequence=1, projects_to_agent_run_stream=True, createdAtMs=1,
            payload={"type": "user_message", "payload": {"text": "old"}},
        )
        self.assertEqual(self.post().json(), accepted)
        old = self.post(f"{self.create_url}/{run.session_id}/messages", operationId="mixed")
        self.assertEqual(old.status_code, 409)
        self.assertEqual(old.json(), {"error": "chat_history_unsupported"})
        fresh = self.create().json()["sessionId"]
        rewrite = self.post(f"{self.create_url}/{fresh}/messages", operationId="rewrite", tailAction={
            "type": "rewriteLastUser", "targetMessageId": "target", "expectedTailMessageId": "tail",
        })
        self.assertEqual(rewrite.status_code, 409)
        self.assertEqual(rewrite.json(), {"error": "chat_input_unsupported"})
        self.assertIsNone(claim_workspace_run())
        self.assertEqual(AgentRun.objects.count(), 1)

    def test_legacy_pending_files_block_next_turn(self):
        with override_settings(WORKSPACE_EXECUTOR="runtime"):
            self.profile.side_effect = None
            self.schedule.side_effect = None
            receipt = self.post().json()
        run = AgentRun.objects.get(pk=receipt["agentRunId"])
        self.assertEqual(run.allocation_state, "legacy")
        AgentRun.objects.filter(pk=run.id).update(status="completed")
        blocked = self.post(f"{self.create_url}/{run.session_id}/messages", operationId="again")
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.json()["error"], "session_workspace_preservation_pending")
        self.assertIsNone(claim_workspace_run())
