"""Exercise the last pre-send gate on real accepted Web runs."""
from datetime import timedelta

from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .chat_dispatch import ChatDispatch
from .models import AgentRun, ModelRunLog, ProviderCredential, WorkspaceModelAccess
from .test_quota_dispatch import create_model
from .test_workspace_run_lease import WebRunFixture
from .workspace_run_lease import WorkspaceLeaseLost, cancel_workspace_run, claim_workspace_run


@override_settings(WORKSPACE_EXECUTOR="worker")
class ChatDispatchTests(WebRunFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.model = create_model(self.workspace)
        self.model.resolvedApi = "openai-completions"
        self.model.apiOverride = self.model.resolvedApi
        self.model.save()
        self.run_record = self.submit()
        self.dispatch = ChatDispatch(claim_workspace_run())
        self.request = self.dispatch.start(tools=True)

    def test_settlement_is_independent_of_session_authority(self):
        self.assertNotIn("apiKey", self.request)
        self.assertEqual(self.dispatch.reserve("a" * 64), {"apiKey": "synthetic"})
        cancel_workspace_run(self.run_record)
        self.dispatch.receive({
            "op": "settle", "status": "cancelled", "error": "cancelled",
            "usage": {"prompt_tokens": 8, "completion_tokens": 2, "total_tokens": 12},
        })
        row = ModelRunLog.objects.get()
        self.assertEqual((row.promptTokens, row.completionTokens, row.totalTokens), (8, 2, 12))
        self.assertEqual(row.userId, self.user.pk)
        self.assertEqual(row.agentRunId, self.run_record.pk)
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.receive({"op": "text", "text": "too late"})

    def test_credential_rotation_before_continuation_rolls_back_reservation(self):
        self.dispatch.reserve("b" * 64)
        self.dispatch.receive({"op": "settle", "status": "success", "usage": {"total_tokens": 0}, "error": ""})
        self.dispatch.receive({
            "op": "tool", "callId": "call", "name": "count_words",
            "arguments": {"text": "a b"}, "result": "2",
        })
        ProviderCredential.objects.filter(provider=self.model.provider).update(version=2)
        with self.assertRaisesRegex(ValueError, "chat_route_changed"):
            self.dispatch.reserve("c" * 64)
        self.assertEqual(ModelRunLog.objects.get().totalTokens, 0)

    def test_expired_lease_never_releases_key(self):
        AgentRun.objects.filter(pk=self.run_record.pk).update(lease_expires_at=timezone.now() - timedelta(seconds=1))
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.reserve("d" * 64)
        self.assertFalse(ModelRunLog.objects.exists())

    def test_model_access_revoked_before_retry(self):
        self.dispatch.reserve("e" * 64)
        self.dispatch.receive({
            "op": "settle", "status": "unmetered_rejection", "usage": None, "error": "rate_limited",
        })
        WorkspaceModelAccess.objects.filter(family_id=self.model.familyId).update(chat_all_members=False)
        with self.assertRaises(WorkspaceLeaseLost):
            self.dispatch.reserve("e" * 64)
        self.assertEqual(ModelRunLog.objects.get().estimatedTokens, 0)

    def test_unknown_outcome_preserves_hold_and_cannot_restart(self):
        self.dispatch.reserve("f" * 64)
        self.dispatch.finish(False)
        receipt = ModelRunLog.objects.get()
        self.assertIsNone(receipt.totalTokens)
        self.assertEqual(receipt.estimatedTokens, self.model.contextTokens)
        self.assertIsNone(claim_workspace_run())
