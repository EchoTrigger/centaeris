"""Run the Runtime's dispatch query against the migrated Workspace schema."""

from datetime import timedelta
from pathlib import Path
import re

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TestCase
from django.utils import timezone

from .agent_run_authorization_factory import create_agent_run_authorization
from .credentials import encrypt_credential_secret
from .models import (
    AgentRun, AgentRunApiCredential, AgentRunApiOperation, ModelConfig, ModelProvider,
    ProviderCredential, Workspace, WorkspaceGroup,
    WorkspaceMaterialRanking, WorkspaceMembership, WorkspaceModelAccess,
)
from .testing import create_session
from .test_material_rerank import BASE, GOAT, MODEL


SQL = re.sub(r"\$\d+", "%s", Path(__file__).with_name("material_rerank_authority.sql").read_text(encoding="utf-8"))
DEDICATED = dict(credentialId=None, credentialVersion=None, credentialTemplateId=None, credentialApiBase=None)


class MaterialRerankAuthorityTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.actor = get_user_model().objects.create_user(username="ranking-dispatch")
        cls.workspace = Workspace.objects.create(name="Ranking dispatch", createdBy=cls.actor)
        cls.member = WorkspaceMembership.objects.create(workspace=cls.workspace, user=cls.actor)
        cls.chat = ModelProvider.objects.create(
            workspace=cls.workspace, displayName="Writer", api="openai-completions", apiBase="https://writer.invalid",
        )
        cls.model = ModelConfig.objects.create(provider=cls.chat, modelName="writer")
        cls.access = WorkspaceModelAccess.objects.get(workspace=cls.workspace, family_id=cls.model.familyId)
        cls.agent_run = AgentRun.objects.create(
            workspace=cls.workspace, session=create_session(workspace=cls.workspace, owner=cls.actor),
            user=cls.actor, modelConfig=cls.model, prompt="fixture", status="running",
        )
        cls.linked = ModelProvider.objects.create(
            workspace=cls.workspace, displayName="Decision", template_id="command_code_goat",
            api="openai-completions", apiBase=BASE,
        )
        cls.credential = ProviderCredential.objects.create(
            provider=cls.linked, displayName="Rank", encryptedSecret=encrypt_credential_secret("synthetic"),
            createdBy=cls.actor, updatedBy=cls.actor,
        )
        cls.ranking = WorkspaceMaterialRanking.objects.create(
            workspace=cls.workspace, enabled=True, providerId=GOAT, model=MODEL,
            endpoint=BASE + "/systemone", credentialProvider=cls.linked,
        )
        cls.permit = dict(
            kind="run", workspaceId=cls.workspace.pk, membershipId=cls.member.pk,
            agentRunId=cls.agent_run.pk, revision=cls.ranking.revision, providerId=GOAT,
            endpoint=cls.ranking.endpoint, model=MODEL, credentialId=cls.credential.pk,
            credentialVersion=cls.credential.version, credentialTemplateId=cls.linked.template_id,
            credentialApiBase=BASE,
        )

    def allowed(self, **changes):
        with connection.cursor() as cursor:
            cursor.execute(SQL, list((self.permit | changes).values()))
            return cursor.fetchone()[0]

    def test_current_run_loses_dispatch_on_revocation_or_route_change(self):
        self.assertTrue(self.allowed())
        for row, values in (
            (self.workspace, {"status": "archived"}), (self.actor, {"is_active": False}),
            (self.agent_run, {"status": "cancelled"}), (self.model, {"enabled": False}),
            (self.model, {"isCurrent": False}), (self.chat, {"enabled": False}),
            (self.access, {"requires_review": True}), (self.access, {"chat_all_members": False}),
            (self.ranking, {"enabled": False}), (self.ranking, {"requires_review": True}),
            (self.ranking, {"all_members": False}), (self.ranking, {"revision": 2}),
            (self.ranking, {"providerId": "other"}), (self.ranking, {"model": "other"}),
            (self.ranking, {"endpoint": "https://changed.invalid"}),
            (self.linked, {"enabled": False}), (self.linked, {"apiBase": "https://changed.invalid"}),
            (self.linked, {"template_id": "other"}), (self.credential, {"version": 2}),
        ):
            with self.subTest(model=row._meta.label, changes=values), transaction.atomic():
                type(row).objects.filter(pk=row.pk).update(**values)
                self.assertFalse(self.allowed())
                transaction.set_rollback(True)
        self.member.delete()
        replacement = WorkspaceMembership.objects.create(workspace=self.workspace, user=self.actor)
        self.assertFalse(self.allowed())
        self.assertFalse(self.allowed(membershipId=replacement.pk))

    def test_api_run_requires_current_admin_and_live_execution_authority(self):
        self.member.role = "admin"
        self.member.save(update_fields=["role"])
        run = AgentRun.objects.create(
            workspace=self.workspace, user=self.actor, modelConfig=self.model, prompt="fixture", status="running",
            session=create_session(workspace=self.workspace, owner=self.actor, purpose="agentRunApi"),
        )
        sponsor = AgentRunApiCredential.objects.create(
            workspace=self.workspace, user=self.actor, membership_ref=self.member.pk,
            name="Ranking API fixture", modelConfig=self.model, secretDigest="1" * 64,
        )
        deadline = timezone.now() + timedelta(minutes=10)
        operation = AgentRunApiOperation.objects.create(
            credential=sponsor, operationId="fixture", requestDigest="2" * 64,
            agentRunId=run.pk, sessionId=run.session_id, deadlineAt=deadline, expiresAt=deadline + timedelta(hours=1),
        )
        self.assertFalse(self.allowed(agentRunId=run.pk))
        policy = {"purpose": "agentRunApi", "deadlineAtMs": int(deadline.timestamp() * 1000)}
        grant = create_agent_run_authorization(run, image_digest="sha256:" + "0" * 64, execution_policy=policy)
        self.assertTrue(self.allowed(agentRunId=run.pk))
        for row, values in (
            (self.member, {"role": "member"}),
            (sponsor, {"membership_ref": "another-member"}),
            (operation, {"sessionId": "another-session"}),
            (grant, {"payload": grant.payload | {"executionPolicy": policy | {"deadlineAtMs": 1}}}),
        ):
            with self.subTest(model=row._meta.label), transaction.atomic():
                type(row).objects.filter(pk=row.pk).update(**values)
                self.assertFalse(self.allowed(agentRunId=run.pk))
                transaction.set_rollback(True)
        sponsor.delete()
        operation.refresh_from_db()
        self.assertIsNone(operation.credential_id)
        self.assertFalse(self.allowed(agentRunId=run.pk))

    def test_both_audiences_apply_to_accepted_child_after_parent_completion(self):
        AgentRun.objects.filter(pk=self.agent_run.pk).update(status="completed")
        WorkspaceModelAccess.objects.filter(pk=self.access.pk).update(chat_all_members=False, title_all_members=False)
        WorkspaceMaterialRanking.objects.filter(pk=self.ranking.pk).update(all_members=False)
        group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Authorized", createdBy=self.actor)
        group.members.add(self.member)
        self.access.chat_groups.add(group)
        self.assertFalse(self.allowed())
        self.ranking.groups.add(group)
        self.assertTrue(self.allowed())
        self.access.chat_groups.clear()
        self.assertFalse(self.allowed())
        self.access.chat_groups.add(group)
        group.members.remove(self.member)
        self.assertFalse(self.allowed())

    def test_diagnostic_chat_model_still_requires_matching_ranking_credential_source(self):
        run = AgentRun.objects.create(
            workspace=self.workspace, session=self.agent_run.session, user=self.actor,
            modelConfig=ModelConfig.objects.create(enabled=False), prompt="fixture", status="running",
        )
        self.assertTrue(self.allowed(agentRunId=run.pk))
        self.assertFalse(self.allowed(agentRunId=run.pk, **DEDICATED))
        WorkspaceMaterialRanking.objects.filter(pk=self.ranking.pk).update(
            credentialProvider=None, encryptedSecret=encrypt_credential_secret("dedicated"),
        )
        self.assertFalse(self.allowed(agentRunId=run.pk))
        self.assertTrue(self.allowed(agentRunId=run.pk, **DEDICATED))

    def test_probe_requires_a_current_admin_matching_revision_and_reviewed_destination(self):
        probe = dict(kind="probe", agentRunId=None)
        self.assertFalse(self.allowed(**probe))
        WorkspaceMembership.objects.filter(pk=self.member.pk).update(role="admin")
        self.assertTrue(self.allowed(**probe))
        self.assertTrue(self.allowed(**probe, **DEDICATED))
        self.assertFalse(self.allowed(**probe, credentialVersion=2))
        self.assertFalse(self.allowed(**probe, endpoint="https://changed.invalid"))
        self.assertFalse(self.allowed(**probe, revision=0))
        WorkspaceMaterialRanking.objects.filter(pk=self.ranking.pk).update(requires_review=True)
        self.assertFalse(self.allowed(**probe))
        self.ranking.delete()
        self.assertFalse(self.allowed(**probe))
        self.assertTrue(self.allowed(**probe, revision=0))
        self.assertTrue(self.allowed(**probe, revision=0, **DEDICATED))
        WorkspaceMembership.objects.filter(pk=self.member.pk).update(role="member")
        self.assertFalse(self.allowed(**probe, revision=0))
