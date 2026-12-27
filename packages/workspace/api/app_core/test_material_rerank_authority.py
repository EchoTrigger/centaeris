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
from .decision_models import decision_routes, dispatch_authority
from .delegated_execution import EXECUTION_AUTHORITY, parse_child
from .material_access import MaterialAccess
from .models import (
    AgentRun, AgentRunApiCredential, AgentRunApiOperation, ModelConfig, ModelProvider,
    ProviderCredential, SessionEvent, SubagentMaterialCall, Workspace, WorkspaceGroup,
    WorkspaceMaterialRanking, WorkspaceMembership, WorkspaceModelAccess,
)
from .testing import create_session, leased_model_execution_fixture, leased_subagent_job_fixture
from .test_material_rerank import BASE, CATALOG, GOAT, MODEL


SQL = re.sub(
    r"\$\d+", "%s",
    Path(__file__).with_name("material_rerank_authority.sql").read_text(encoding="utf-8").replace(
        "/* model_execution_authority */", EXECUTION_AUTHORITY,
    ),
)
NO_EXECUTION = dict(
    authorizationDigest=None, leaseOwner=None, subagentJobId=None, subagentLeaseOwner=None, materialCallRef=None,
)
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
            credentialApiBase=BASE, **NO_EXECUTION,
        )

    def start(self, run, policy=None):
        grant = create_agent_run_authorization(run, image_digest="sha256:" + "0" * 64, execution_policy=policy)
        owner = leased_model_execution_fixture(self, run)
        call = SessionEvent.objects.create(
            eventId="search", workspace=self.workspace, session=run.session, agent_run=run,
            sequence=1, agent_run_sequence=1, projects_to_agent_run_stream=True, createdAtMs=1,
            payload={"type": "tool_call", "turnId": run.turn_id, "payload": {
                "callId": "ranking", "providerId": "workspace.materials", "toolName": "search_materials",
                "normalizedInput": {"query": "fixture"},
            }},
        )
        self.permit.update(agentRunId=run.pk, authorizationDigest=grant.digest,
                           leaseOwner=owner, materialCallRef=call.pk)
        return grant

    def child(self, name):
        child = leased_subagent_job_fixture(self.agent_run, job_id="subagent.run:" + name, child_session=name)
        call = SubagentMaterialCall.objects.create(
            id="subagent.material:" + name, agent_run=self.agent_run, job_id=child["subagentJobId"], call_id="search",
        )
        access = MaterialAccess(self.agent_run, {}, "", self.permit["authorizationDigest"], parse_child(child))
        route = next(r for r in decision_routes(CATALOG) if r.provider_id == GOAT and r.model == MODEL)
        return dispatch_authority(
            workspace_id=self.workspace.pk, membership_id=self.member.pk, revision=self.ranking.revision,
            route=route, credential=self.credential, access=access,
            lease_owner=self.permit["leaseOwner"], call_ref=call.pk,
        )

    def allowed(self, **changes):
        with connection.cursor() as cursor:
            cursor.execute(SQL, list((self.permit | changes).values()))
            return cursor.fetchone()[0]

    def test_final_check_rejects_removed_replaced_and_cancelled_execution_leases(self):
        run = self.agent_run
        self.start(run)
        self.assertTrue(self.allowed())
        for change, args in (
            ("DELETE FROM runtime.runtime_jobs", []),
            ("UPDATE runtime.runtime_jobs SET lease_expires_at_ms=0", []),
            ("UPDATE runtime.runtime_jobs SET lease_purpose='control'", []),
            ("INSERT INTO runtime.runtime_events VALUES (%s, %s)",
             [f"agent_run_cancel_requested:{run.pk}", "runtime.agent_run.cancel_requested.v1"]),
        ):
            with self.subTest(change=change), transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(change, args)
                self.assertFalse(self.allowed())
                transaction.set_rollback(True)

    def test_new_parent_lease_and_unrelated_child_cannot_inherit_an_issued_permit(self):
        self.start(self.agent_run)
        child, other = self.child("worker"), self.child("other")
        self.assertTrue(self.allowed(**child))
        self.assertTrue(self.allowed(**other))
        self.assertFalse(self.allowed(**(other | {"materialCallRef": child["materialCallRef"]})))
        self.assertFalse(self.allowed(**(child | {"materialCallRef": self.permit["materialCallRef"]})))
        self.assertFalse(self.allowed(materialCallRef=child["materialCallRef"]))
        self.assertFalse(self.allowed(authorizationDigest="other"))
        self.assertFalse(self.allowed(leaseOwner=None))
        self.assertFalse(self.allowed(**(child | {"subagentLeaseOwner": None})))
        self.assertFalse(self.allowed(**(child | {"subagentJobId": None})))
        with connection.cursor() as cursor:
            cursor.execute("UPDATE runtime.runtime_jobs SET lease_owner='replacement:worker' "
                           "WHERE job_kind='agent_run.lifecycle'")
            cursor.execute("UPDATE app_core_sessionenvironment SET controller_lease_owner='replacement:worker' "
                           "WHERE id=%s", [self.agent_run.environment_id])
        self.assertFalse(self.allowed())
        self.assertFalse(self.allowed(**child))
        self.assertTrue(self.allowed(**(child | {"leaseOwner": "replacement:worker"})))

    def test_stop_or_loss_of_the_original_child_blocks_dispatch_but_not_its_sibling(self):
        self.start(self.agent_run)
        child, sibling = self.child("worker"), self.child("sibling")
        job = child["subagentJobId"]
        self.assertTrue(self.allowed(**child))
        for change, args in (
            ("UPDATE runtime.runtime_jobs SET lease_owner='replacement:worker' WHERE job_id=%s", [job]),
            ("UPDATE runtime.runtime_jobs SET lease_expires_at_ms=0 WHERE job_id=%s", [job]),
            ("DELETE FROM runtime.subagent_job_bindings WHERE job_id=%s", [job]),
            ("DELETE FROM app_core_subagentmaterialcall WHERE job_id=%s", [job]),
            ("INSERT INTO runtime.runtime_events VALUES (%s, %s)",
             [f"subagent_cancel_requested:{job}", "subagent.cancel_requested.v1"]),
        ):
            with self.subTest(change=change), transaction.atomic(), connection.cursor() as cursor:
                cursor.execute(change, args)
                self.assertFalse(self.allowed(**child))
                self.assertTrue(self.allowed(**sibling))
                transaction.set_rollback(True)

    def test_current_run_loses_dispatch_on_revocation_or_route_change(self):
        self.start(self.agent_run)
        self.assertTrue(self.allowed())
        for row, values in (
            (self.workspace, {"status": "archived"}), (self.actor, {"is_active": False}),
            (self.agent_run, {"status": "cancelled"}), (self.model, {"enabled": False}),
            (self.model, {"isCurrent": False}), (self.chat, {"enabled": False}),
            (self.access, {"chat_all_members": False}),
            (self.ranking, {"enabled": False}),
            (self.ranking, {"revision": 2}),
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

    def test_final_check_rejects_database_mismatch_with_signed_chat_model(self):
        self.start(self.agent_run)
        self.assertTrue(self.allowed())
        other = ModelConfig.objects.create(provider=self.chat, modelName="writer-next")
        # AgentRun.save forbids this change. Simulate a storage mismatch directly.
        AgentRun.objects.filter(pk=self.agent_run.pk).update(modelConfig=other)
        self.assertFalse(self.allowed())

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
        policy = {"purpose": "agentRunApi", "deadlineAtMs": int(deadline.timestamp() * 1000)}
        grant = self.start(run, policy)
        self.assertFalse(self.allowed(authorizationDigest=None))
        self.assertTrue(self.allowed())
        for row, values in (
            (self.member, {"role": "member"}),
            (sponsor, {"membership_ref": "another-member"}),
            (operation, {"sessionId": "another-session"}),
            (grant, {"payload": grant.payload | {"executionPolicy": policy | {"deadlineAtMs": 1}}}),
        ):
            with self.subTest(model=row._meta.label), transaction.atomic():
                type(row).objects.filter(pk=row.pk).update(**values)
                self.assertFalse(self.allowed())
                transaction.set_rollback(True)
        sponsor.delete()
        operation.refresh_from_db()
        self.assertIsNone(operation.credential_id)
        self.assertFalse(self.allowed())

    def test_workspace_reranking_is_independent_of_unrelated_groups(self):
        self.start(self.agent_run)
        group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Project", createdBy=self.actor)
        self.assertTrue(self.allowed())
        group.members.add(self.member)
        self.assertTrue(self.allowed())
        group.members.remove(self.member)
        self.assertTrue(self.allowed())
        WorkspaceMaterialRanking.objects.filter(pk=self.ranking.pk).update(enabled=False)
        self.assertFalse(self.allowed())

    def test_chat_access_applies_to_accepted_child_after_parent_completion(self):
        self.start(self.agent_run)
        child = self.child("worker")
        SessionEvent.objects.create(
            eventId="terminal", workspace=self.workspace, session=self.agent_run.session, agent_run=self.agent_run,
            sequence=2, agent_run_sequence=2, projects_to_agent_run_stream=False,
            createdAtMs=2, payload={"type": "agent_run_completed"},
        )
        self.assertFalse(self.allowed())
        self.assertTrue(self.allowed(**child))
        AgentRun.objects.filter(pk=self.agent_run.pk).update(status="completed")
        self.assertFalse(self.allowed())
        self.permit.update(child)
        WorkspaceModelAccess.objects.filter(pk=self.access.pk).update(chat_all_members=False, title_all_members=False)
        self.assertFalse(self.allowed())
        group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Authorized", createdBy=self.actor)
        group.members.add(self.member)
        self.access.chat_groups.add(group)
        self.assertTrue(self.allowed())
        self.access.chat_groups.clear()
        self.assertFalse(self.allowed())
        self.access.chat_groups.add(group)
        group.members.remove(self.member)
        self.assertFalse(self.allowed())

    def test_diagnostic_chat_model_still_requires_matching_ranking_credential_source(self):
        run = AgentRun.objects.create(
            workspace=self.workspace, session=create_session(workspace=self.workspace, owner=self.actor), user=self.actor,
            modelConfig=ModelConfig.objects.create(enabled=False), prompt="fixture", status="running",
        )
        self.start(run)
        self.assertTrue(self.allowed())
        self.assertFalse(self.allowed(**DEDICATED))
        WorkspaceMaterialRanking.objects.filter(pk=self.ranking.pk).update(
            credentialProvider=None, encryptedSecret=encrypt_credential_secret("dedicated"),
        )
        self.assertFalse(self.allowed())
        self.assertTrue(self.allowed(**DEDICATED))

    def test_catalog_probe_requires_a_current_admin_and_matching_revision_without_an_execution(self):
        self.start(self.agent_run)
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM runtime.runtime_jobs")
        probe = dict(kind="probe", agentRunId=None, **NO_EXECUTION)
        self.assertFalse(self.allowed(**probe))
        WorkspaceMembership.objects.filter(pk=self.member.pk).update(role="admin")
        self.assertTrue(self.allowed(**probe))
        self.assertTrue(self.allowed(**probe, **DEDICATED))
        self.assertFalse(self.allowed(**(probe | {"leaseOwner": self.permit["leaseOwner"]})))
        self.assertFalse(self.allowed(**probe, credentialVersion=2))
        self.assertFalse(self.allowed(**probe, endpoint="https://changed.invalid"))
        self.assertFalse(self.allowed(**probe, model="other"))
        self.assertFalse(self.allowed(**probe, providerId="other"))
        self.assertFalse(self.allowed(**probe, revision=0))
        WorkspaceMaterialRanking.objects.filter(pk=self.ranking.pk).update(revision=2)
        self.assertFalse(self.allowed(**probe))
        self.ranking.delete()
        self.assertFalse(self.allowed(**probe))
        self.assertTrue(self.allowed(**probe, revision=0))
        self.assertTrue(self.allowed(**probe, revision=0, **DEDICATED))
        WorkspaceMembership.objects.filter(pk=self.member.pk).update(role="member")
        self.assertFalse(self.allowed(**probe, revision=0))
