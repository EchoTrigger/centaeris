"""An absent legacy workspace descriptor does not prove an empty workspace."""
from types import SimpleNamespace

from django.test import SimpleTestCase, TestCase

from .agent_run_authorization_factory import create_agent_run_authorization
from .models import AgentRun, Session
from .test_hosted_operations import OperationFixture
from .runtime_contract import session_workspace_for_session


class SessionWorkspaceAuthorityContractTests(SimpleTestCase):
    def test_unknown_baseline_cannot_be_projected_into_signed_empty_authority(self):
        from .runtime_contract import build_agent_run_authorization_payload
        from .test_agent_run_authorization import fixture
        wire = fixture()
        run = SimpleNamespace(
            session=SimpleNamespace(purpose="interactive", workspaceBaselineKnown=False,
                workspaceGeneration=0, workspaceSnapshotSha256="", workspaceSnapshotSizeBytes=0,
                workspaceExpandedSizeBytes=0, workspaceFileCount=0),
            workspace_id=wire["workspaceId"], user_id=wire["userId"], session_id=wire["sessionId"],
            id=wire["agentRunId"], modelConfig_id=wire["modelConfigRef"], thinkingMode=wire["thinkingMode"],
            environment=SimpleNamespace(environment_profile=wire["environmentProfile"],
                environment_profile_digest=wire["environmentProfileDigest"]),
            workspace=SimpleNamespace())
        with self.assertRaisesMessage(ValueError, "session_workspace_baseline_unavailable"):
            build_agent_run_authorization_payload(run, wire["id"], image_digest="sha256:" + "b" * 64,
                declared_inputs=[])


class SessionWorkspaceAuthorityTests(OperationFixture, TestCase):
    def test_new_session_has_authoritative_empty_baseline(self):
        session = Session.objects.get(pk=self.create().json()["sessionId"])
        self.assertTrue(session.workspaceBaselineKnown)

    def test_unknown_legacy_baseline_cannot_authorize_an_empty_new_instance(self):
        session = Session.objects.get(pk=self.create().json()["sessionId"])
        Session.objects.filter(pk=session.pk).update(workspaceBaselineKnown=False)
        session.refresh_from_db()
        run = AgentRun.objects.create(session=session, workspace=self.workspace, user=self.user,
            modelConfig=self.model, prompt="continue original session",
            agent_instructions="Session instructions")
        with self.assertRaisesMessage(ValueError, "session_workspace_baseline_unavailable"):
            create_agent_run_authorization(run, image_digest="sha256:" + "a" * 64)
        self.assertFalse(hasattr(run, "authorization"))
        self.assertEqual(session.workspaceGeneration, 0)

    def test_explicit_empty_generation_remains_distinct_from_a_new_session(self):
        session = Session.objects.get(pk=self.create().json()["sessionId"])
        run = AgentRun.objects.create(session=session, workspace=self.workspace, user=self.user,
                                     modelConfig=self.model, prompt="prior commit")
        Session.objects.filter(pk=session.pk).update(
            workspaceBaselineKnown=True, workspaceGeneration=1, workspaceLastAdvancedAgentRun=run,
        )
        session.refresh_from_db()
        expected = {"generation": 1, "snapshotSha256": "", "snapshotSizeBytes": 0,
                    "expandedSizeBytes": 0, "fileCount": 0}
        self.assertEqual(session_workspace_for_session(session), expected)
        session.refresh_from_db()
        self.assertEqual(session_workspace_for_session(session), expected)
        self.assertEqual(session.workspaceLastAdvancedAgentRun_id, run.pk)
