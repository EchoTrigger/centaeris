"""Semantic controls do not acquire physical execution authority."""
from .chat_inputs import supplement
from .workspace_run_lease import cancel_workspace_run

from django.test import TestCase

from .models import AgentRun
from .test_hosted_operations import OperationFixture


class AgentRunControlTests(OperationFixture, TestCase):
    def run_fixture(self):
        result = self.post()
        self.assertEqual(result.status_code, 202, result.content)
        return AgentRun.objects.get(pk=result.json()['agentRunId'])

    def expected(self, run):
        return {'agentRunId': run.pk, 'authorizationDigest': run.authorization.digest,
            'authorizationSignature': run.authorization.signature, 'authorization': run.authorization.payload}

    def test_queued_cancellation_uses_only_the_original_grant_without_a_controller(self):
        run = self.run_fixture()
        proof = self.expected(run)
        cancel_workspace_run(run)
        run.refresh_from_db()
        self.assertEqual(run.status, "cancelled")
        self.assertEqual(self.expected(run), proof)
        run.environment.refresh_from_db()
        self.assertEqual(run.environment.controller_epoch, 0)
        self.assertIsNone(run.environment.controller_run_id)

    def test_queued_supplement_uses_only_the_original_grant_without_a_controller(self):
        run = self.run_fixture()
        proof = self.expected(run)
        for disposition in ("accepted", "duplicate"):
            result = supplement(run, "supplement-one", "continue", [])
            self.assertEqual(result, {"disposition": disposition, "queuedCount": 1})
        run.refresh_from_db()
        self.assertEqual(self.expected(run), proof)
        run.environment.refresh_from_db()
        self.assertEqual(run.environment.controller_epoch, 0)
