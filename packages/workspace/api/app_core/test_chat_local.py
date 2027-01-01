"""Local execution is a one-use grant from the accepted Web call."""
from base64 import b64decode, b64encode
import json
from tempfile import TemporaryDirectory

from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.models import F
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .artifact_storage_test_fixtures import install_artifact_client
from .chat_dispatch import ChatDispatch
from .models import AgentRun, Artifact, WorkspaceModelAccess
from .session_event import published_artifact_links
from .test_chat_compaction import success
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import WorkspaceLeaseLost, cancel_workspace_run, claim_workspace_run


_ROOT = "/opt/centaeris/local"


class LocalDispatchFixture(WebRunFixture):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.model.resolvedApi = self.model.apiOverride = "openai-completions"
        self.model.save()
        self.start(self.submit())

    def start(self, run):
        self.run_record = run
        self.dispatch = ChatDispatch(claim_workspace_run(run.pk))
        self.initial = self.dispatch.start(True)
        self.args = {"cmd": "echo hi", "input_ref": "", "output_file": ""}

    def accept(self, *calls):
        self.dispatch.reserve("f" * 64)
        self.dispatch.receive({
            "op": "settle", "status": "success", "error": "", "usage": {"total_tokens": 12},
            "response": {"output": [
                {"type": "function_call", "callId": key, "name": "exec_command", "arguments": json.dumps(self.args)}
                for key in calls
            ]},
        })

    def begin(self, key="local"):
        return self.dispatch.receive({
            "op": "beginTool", "callId": key, "name": "exec_command", "arguments": self.args,
        })

    def authorize(self, key="local"):
        return self.dispatch.receive({"op": "authorizeLocal", "callId": key})["authorized"]

    def finish(self, status, *, key="local", **extra):
        return self.dispatch.receive({
            "op": "finishLocal", "callId": key, "outcome": {"status": status, "text": "hi", **extra},
        })

    def takeover(self):
        AgentRun.objects.filter(pk=self.run_record.pk).update(lease_expires_at=timezone.now())
        self.dispatch = ChatDispatch(claim_workspace_run(self.run_record.pk))
        resumed = self.dispatch.start(True)
        self.assertEqual(len(resumed["replay"]), 1)
        self.assertEqual(resumed["messages"], self.initial["messages"])


@override_settings(WORKSPACE_LOCAL_ROOT=_ROOT)
class LocalDispatchTests(LocalDispatchFixture, TransactionTestCase):
    def elapsed(self):
        self.run_record.events.filter(payload__type="tool_call").update(createdAtMs=F("createdAtMs") - 120)
        return self.run_record.events.filter(payload__type="tool_result")

    def test_command_replay_uses_one_receipt_and_signed_limits(self):
        self.assertNotIn(_ROOT, str(self.initial))
        self.accept("local")
        grant = self.begin()["local"]
        resources = self.run_record.authorization.payload["environmentPolicy"]["resources"]
        self.assertEqual(set(grant), {"limits", "inputs", "action", "hooks"})
        self.assertNotIn(_ROOT, str(grant))
        self.assertEqual(grant["limits"]["cpuMillis"], resources["cpuMilli"])
        self.assertEqual(grant["action"], {"kind": "command", "cmd": "echo hi", "outputFile": ""})
        self.assertEqual(grant["inputs"], [])
        self.assertTrue(self.authorize())
        rows = self.elapsed()
        self.assertEqual(self.finish("success"), {"result": "hi"})
        self.assertGreaterEqual(rows.get().payload["payload"]["latencyMs"], 120)
        self.takeover()
        self.assertEqual(self.begin(), {"result": "hi"})
        self.assertEqual(rows.count(), 1)

    def test_lost_command_receipt_never_allows_another_dispatch(self):
        self.accept("local", "different_id")
        self.begin()
        self.assertTrue(self.authorize())
        stale = self.dispatch
        self.takeover()
        with self.assertRaises(WorkspaceLeaseLost):
            stale.receive({"op": "finishLocal", "callId": "local", "outcome": {"status": "success", "text": "late"}})
        self.assertIn("unknown", self.begin()["result"])
        self.assertIn("unknown", self.begin("different_id")["result"])
        self.assertEqual(self.dispatch.reserve("e" * 64), {"apiKey": "synthetic"})

    def test_refuses_changed_arguments_and_unsolicited_results(self):
        self.accept("local")
        with self.assertRaises(ValueError):
            self.finish("success")
        self.args["cmd"] = "different"
        with self.assertRaises(ValueError):
            self.begin()
        self.args["cmd"] = "echo hi"
        self.begin()
        with self.assertRaises(ValueError):
            self.begin()
        with self.assertRaises(ValueError):
            self.finish("success")
        self.assertTrue(self.authorize())
        with self.assertRaises(ValueError):
            self.finish("success", output="unexpected")
        self.assertIn("failed", self.finish("failed")["result"])

    def test_explicit_disable_during_execution_denies_without_finishing_run(self):
        self.accept("local")
        self.begin()
        with override_settings(WORKSPACE_LOCAL_ROOT=""):
            self.assertFalse(self.authorize())
            self.assertIn("denied", self.finish("denied")["result"])
        self.assertEqual(self.dispatch.reserve("e" * 64), {"apiKey": "synthetic"})

    def test_revoke_model_at_dispatch_fences_worker(self):
        self.accept("local")
        self.begin()
        WorkspaceModelAccess.objects.filter(family_id=self.model.familyId).update(chat_all_members=False)
        with self.assertRaises(WorkspaceLeaseLost):
            self.authorize()

    def test_cancel_owns_final_latency_and_blocks_late_result(self):
        self.accept("local")
        self.begin()
        self.assertTrue(self.authorize())
        rows = self.elapsed()
        cancel_workspace_run(self.run_record)
        with self.assertRaises(WorkspaceLeaseLost):
            self.finish("success")
        payload = rows.get().payload["payload"]
        self.assertGreaterEqual(payload["latencyMs"], 120)
        self.assertEqual(payload["summary"], "cancelled")

    def test_rejected_output_name_does_not_start_execution(self):
        self.args["output_file"] = "../outside"
        self.accept("local")
        self.assertIn("failed", self.begin()["result"])

    @override_settings(WORKSPACE_LOCAL_ROOT="")
    def test_disabled_backend_never_offers_a_local_tool(self):
        disabled = ChatDispatch(self.dispatch.lease)
        self.assertEqual(disabled.start(True)["workspaceTools"], [])
        self.assertNotIn("exec_command", disabled.remote)


@override_settings(WORKSPACE_LOCAL_ROOT=_ROOT)
class LocalFileContinuationTests(LocalDispatchFixture, TransactionTestCase):
    def setUp(self):
        super().setUp()
        root = self.enterContext(TemporaryDirectory())
        self.enterContext(override_settings(MEDIA_ROOT=root))
        self.store = install_artifact_client(self)
        self.first, = self.publish(b"one")

    def output(self, key, name, data, source="", expected=None):
        self.args.update(input_ref=source, output_file=name)
        self.accept(key)
        inputs = self.begin(key)["local"]["inputs"]
        files = [] if expected is None else [{"name": "input.bin", "data": b64encode(expected).decode()}]
        self.assertEqual(inputs, files)
        self.assertTrue(self.authorize(key))
        result = self.finish("success", key=key, output=b64encode(data).decode())
        self.assertIn("published", result["result"])

    def publish(self, data, *, source="", expected=None):
        self.output("local", "table.bin", data, source, expected)
        self.dispatch.reserve("b" * 64)
        self.dispatch.receive(success("done"))
        self.assertEqual(self.dispatch.receive({"op": "continue", "finalOutput": "done"}), {})
        self.run_record.refresh_from_db()
        return [link["artifactRef"] for link in published_artifact_links(self.run_record)]

    def follow(self, operation="continue", **changes):
        response = self.post(f"{self.create_url}/{self.run_record.session_id}/messages",
                             operationId=operation, text=operation, **changes)
        self.assertEqual(response.status_code, 202, response.content)
        self.start(AgentRun.objects.get(pk=response.json()["agentRunId"]))
        return self.initial["messages"][-1]["content"]

    def request_file(self, ref):
        self.args["input_ref"] = ref
        self.accept("local")
        return self.begin()

    def test_continue_without_reattaching_and_restore_earlier_same_name_after_compaction(self):
        tools = self.initial["workspaceTools"]
        versions = json.loads(self.follow().splitlines()[-1])
        self.assertEqual(self.initial["workspaceTools"], tools)
        self.assertEqual([v["input_ref"] for v in versions], [self.first])
        self.assertEqual(self.run_record.authorization.payload["messageAssetRefs"], [])
        second, = self.publish(b"two", source=versions[0]["input_ref"], expected=b"one")
        versions = json.loads(self.follow("use-first").splitlines()[-1])
        self.assertEqual([(v["filename"], v["input_ref"]) for v in versions],
                         [("table.bin", second), ("table.bin", self.first)])
        self.assertNotEqual(versions[0]["turn"], versions[1]["turn"])
        self.dispatch.reserve("a" * 64, summary_through=2)
        self.dispatch.receive(success("prior work"))
        self.args["input_ref"] = versions[1]["input_ref"]
        self.accept("local")
        self.takeover()
        self.assertEqual(self.begin()["local"]["inputs"], [{"name": "input.bin", "data": b64encode(b"one").decode()}])
        self.assertTrue(self.authorize())

    def test_latest_published_version_survives_failed_reply(self):
        self.follow("edit")
        self.output("edit", "table.bin", b"two", source=self.first, expected=b"one")
        self.dispatch.reserve("c" * 64)
        self.dispatch.receive({"op": "settle", "status": "error", "error": "provider_response_invalid", "usage": None})
        self.dispatch.finish(False)
        self.run_record.refresh_from_db()
        self.assertEqual(self.run_record.status, "failed")
        response = self.client.get(f"/api/sessions/{self.run_record.session_id}/outputs")
        self.assertEqual(response.status_code, 200)
        latest, original = [item["artifactRef"] for item in response.json()["outputs"]]
        self.assertEqual(original, self.first)
        versions = json.loads(self.follow("next").splitlines()[-1])
        self.assertEqual([v["input_ref"] for v in versions], [latest, original])
        packed, = self.request_file(latest)["local"]["inputs"]
        self.assertEqual(b64decode(packed["data"], validate=True), b"two")
        self.assertTrue(self.authorize())

    def test_published_group_survives_cancelled_reply(self):
        self.follow("edit")
        self.output("notes", "notes.bin", b"notes")
        self.output("edit", "table.bin", b"two")
        self.dispatch.reserve("c" * 64)
        self.dispatch.receive({"op": "text", "text": "unfinished reply"})
        cancel_workspace_run(self.run_record)
        versions = json.loads(self.follow("next").splitlines()[-1])
        self.assertNotIn("unfinished reply", str(self.initial["messages"]))
        self.assertCountEqual([v["filename"] for v in versions[:2]], ["table.bin", "notes.bin"])
        self.assertEqual(versions[0]["turn"], versions[1]["turn"])
        self.assertEqual(versions[2]["input_ref"], self.first)

    def publish_pair(self):
        self.follow()
        self.output("extra", "notes.bin", b"notes")
        return self.publish(b"two")

    def test_two_results_in_one_reply_are_equally_recent(self):
        latest = self.publish_pair()
        versions = json.loads(self.follow("next").splitlines()[-1])
        self.assertCountEqual([v["input_ref"] for v in versions[:2]], latest)
        self.assertEqual(versions[0]["turn"], versions[1]["turn"])
        self.assertNotEqual(versions[1]["turn"], versions[2]["turn"])
        self.assertEqual(versions[2]["input_ref"], self.first)

    def test_revoking_one_of_two_results_does_not_make_the_other_a_unique_candidate(self):
        removed, remaining = self.publish_pair()
        self.run_record.artifacts.filter(displayName="notes.bin").update(status="deleted", deletedAt=timezone.now())
        message = self.follow("next")
        for ref in (removed, remaining, self.first):
            self.assertNotIn(ref, message)
        self.assertIn("denied", self.request_file(remaining)["result"])

    def test_eight_file_limit_omits_the_whole_reply_split_at_the_boundary(self):
        _, eighth = self.publish_pair()
        self.follow("more")
        for i in range(6):
            self.output(f"extra{i}", f"notes{i}.bin", bytes([i]))
        recent = self.publish(b"three")
        versions = json.loads(self.follow("next").splitlines()[-1])
        self.assertCountEqual([v["input_ref"] for v in versions], recent)
        self.assertIn("denied", self.request_file(eighth)["result"])

    def upload(self):
        upload = self.client.post(f"/api/sessions/{self.run_record.session_id}/uploads", {
            "files": SimpleUploadedFile("table.bin", b"replacement", content_type="application/octet-stream"),
        })
        self.assertEqual(upload.status_code, 201, upload.content)
        return upload.json()["assets"][0]["id"]

    def test_explicit_attachment_replaces_the_implicit_offer(self):
        ref = self.upload()
        self.assertNotIn(self.first, self.follow(attachmentRefs=[ref]))
        self.assertIn("denied", self.request_file(self.first)["result"])
        self.args["input_ref"] = ref
        self.accept("attached")
        packed, = self.begin("attached")["local"]["inputs"]
        self.assertEqual(b64decode(packed["data"], validate=True), b"replacement")

    def supplement(self, **changes):
        run = self.run_record
        url = f"/api/sessions/{run.session_id}/agent-runs/{run.pk}/supplements"
        data = {"supplementId": "more", "message": "more", **changes}
        response = self.client.post(url, json.dumps(data), content_type="application/json")
        self.assertEqual(response.status_code, 202, response.content)
        self.dispatch.reserve("c" * 64)
        self.dispatch.receive(success("draft"))
        self.assertIn("messages", self.dispatch.receive({"op": "continue", "finalOutput": "draft"}))

    def test_republished_reference_keeps_its_first_delivery_across_a_supplement(self):
        self.follow()
        self.output("draft", "table.bin", b"two")
        self.supplement()
        self.output("extra", "notes.bin", b"notes")
        repeated, extra = self.publish(b"two")
        publications = self.run_record.events.filter(payload__type="artifact_published",
                                                     payload__payload__artifactRef=repeated)
        self.assertEqual(publications.count(), 2)
        versions = json.loads(self.follow("next").splitlines()[-1])
        self.assertEqual([v["input_ref"] for v in versions], [extra, repeated, self.first])
        self.assertNotEqual(versions[0]["turn"], versions[1]["turn"])
        packed, = self.request_file(repeated)["local"]["inputs"]
        self.assertEqual(b64decode(packed["data"], validate=True), b"two")

    def test_attachment_delivered_mid_run_revokes_the_initial_offer(self):
        self.assertIn(self.first, self.follow())
        self.supplement(attachmentRefs=[self.upload()])
        self.assertIn("denied", self.request_file(self.first)["result"])

    def test_published_reference_cannot_cross_sessions(self):
        self.start(self.submit("other"))
        self.assertNotIn(self.first, str(self.initial))
        self.assertIn("denied", self.request_file(self.first)["result"])

    def test_deleted_latest_does_not_silently_promote_an_older_version(self):
        self.follow()
        latest, = self.publish(b"two", source=self.first, expected=b"one")
        self.run_record.artifacts.update(status="deleted", deletedAt=timezone.now())
        message = self.follow("next")
        self.assertNotIn(latest, message)
        self.assertNotIn(self.first, message)
        self.assertIn("denied", self.request_file(latest)["result"])

    def delete_first(self):
        deleted = Artifact.objects.filter(pk=self.first.removeprefix("artifact:")).update(
            status="deleted", deletedAt=timezone.now(),
        )
        self.assertEqual(deleted, 1)

    def test_deleted_input_blocks_later_command_without_a_ref_in_the_same_sandbox(self):
        self.follow()
        self.assertIn("local", self.request_file(self.first))
        self.assertTrue(self.authorize())
        self.assertEqual(self.finish("success"), {"result": "hi"})
        self.delete_first()
        self.args.update(cmd="cat input.bin", input_ref="")
        self.accept("again")
        self.assertIn("denied", self.begin("again")["result"])

    def test_recheck_deletion_after_staging_before_execution(self):
        self.follow()
        self.assertIn("local", self.request_file(self.first))
        self.delete_first()
        self.assertFalse(self.authorize())
        self.assertIn("denied", self.finish("denied")["result"])

    def test_changed_bytes_cannot_fall_back_to_personal_library(self):
        self.follow()
        artifact = Artifact.objects.get()
        versions = self.store.objects[artifact.storageKey]
        _, metadata = versions[artifact.storageVersionId]
        versions[artifact.storageVersionId] = b"bad", metadata
        self.assertNotIn("local", self.request_file(self.first))
        result = self.run_record.events.get(payload__type="tool_result")
        self.assertIn(result.payload["payload"]["resultState"], {"denied", "failed"})
