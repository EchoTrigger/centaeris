"""Local execution is a one-use grant from the accepted Web call."""
import json

from django.db.models import F
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .chat_dispatch import ChatDispatch
from .models import AgentRun, WorkspaceModelAccess
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import WorkspaceLeaseLost, cancel_workspace_run, claim_workspace_run


_ROOT = "/opt/centaeris/local"


@override_settings(WORKSPACE_EXECUTOR="worker", WORKSPACE_LOCAL_ROOT=_ROOT)
class LocalDispatchTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.model.resolvedApi = self.model.apiOverride = "openai-completions"
        self.model.save()
        self.run_record = self.submit()
        self.dispatch = ChatDispatch(claim_workspace_run())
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

    def authorize(self):
        return self.dispatch.receive({"op": "authorizeLocal", "callId": "local"})["authorized"]

    def finish(self, status, **extra):
        return self.dispatch.receive({
            "op": "finishLocal", "callId": "local", "outcome": {"status": status, "text": "hi", **extra},
        })

    def takeover(self):
        AgentRun.objects.filter(pk=self.run_record.pk).update(lease_expires_at=timezone.now())
        self.dispatch = ChatDispatch(claim_workspace_run(self.run_record.pk))
        self.assertEqual(len(self.dispatch.start(True)["replay"]), 1)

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
