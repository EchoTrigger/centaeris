"""Check the live Workspace lease and ranking configuration immediately before dispatch."""
import json
from unittest.mock import patch
from uuid import uuid4

from django.db import transaction
from django.test import TransactionTestCase, override_settings
from django.utils import timezone

from .credentials import encrypt_credential_secret
from .material_contract import KnowledgeError
from .models import (
    MaterialEvidenceReceipt, ModelConfig, ModelProvider, ProviderCredential,
    WorkspaceGroup, WorkspaceMaterialRanking, WorkspaceMembership, WorkspaceModelAccess,
)
from .test_chat_materials import ChatMaterialFixture
from .test_material_rerank import BASE, GOAT, MODEL
from .workspace_run_lease import WorkspaceLeaseLost


@override_settings(MATERIAL_BM25_ENABLED=True)
class MaterialRerankAuthorityTests(ChatMaterialFixture, TransactionTestCase):
    serialized_rollback = True

    def setUp(self):
        super().setUp()
        self.member = WorkspaceMembership.objects.get(workspace=self.workspace, user=self.user)
        self.linked = ModelProvider.objects.create(
            workspace=self.workspace, template_id="command_code_goat", displayName="Ranking",
            api="openai-completions", apiBase=BASE,
        )
        self.credential = ProviderCredential.objects.create(
            provider=self.linked, displayName="Rank", encryptedSecret=encrypt_credential_secret("rank-only"),
            createdBy=self.user, updatedBy=self.user,
        )
        self.ranking = WorkspaceMaterialRanking.objects.create(
            workspace=self.workspace, enabled=True, providerId=GOAT, model=MODEL,
            credentialProvider=self.linked, endpoint=BASE + "/systemone",
        )
        self.enterContext(patch("app_core.material_rerank.reserve_dispatch"))

    def check_dispatch(self, check):
        self.index(self.file("Tickets.txt", "Travel tickets."), "Travel tickets.")
        intent = self.intent()

        def send(operation, timeout, prepare):
            self.assertEqual(operation, "rerank")
            check(prepare)
            self.assertEqual(prepare()["apiKey"], "rank-only")
            return {"body": json.dumps({"model": MODEL, "answers": {
                "c0": {"type": "noul", "noul": .1}, "c1": {"type": "noul", "noul": .9},
            }})}

        with patch("app_core.model_background._call", side_effect=send) as transport:
            self.dispatch.receive(intent)
            transport.assert_called_once()

    def test_current_run_loses_dispatch_on_revocation_or_route_change(self):
        access = WorkspaceModelAccess.objects.get(workspace=self.workspace, family_id=self.model.familyId)
        other = ModelConfig.objects.create(provider=self.model.provider, modelName="writer-next")

        def check(prepare):
            for row, values in (
                (self.workspace, {"status": "archived"}), (self.user, {"is_active": False}),
                (self.run_record, {"lease_token": uuid4()}), (self.run_record, {"lease_expires_at": timezone.now()}),
                (self.run_record, {"modelConfig": other}), (self.model, {"enabled": False}),
                (self.model, {"isCurrent": False}), (self.model.provider, {"enabled": False}),
                (access, {"chat_all_members": False}), (self.member, {"revoked_at": timezone.now()}),
                (self.ranking, {"enabled": False}), (self.ranking, {"revision": self.ranking.revision + 1}),
                (self.ranking, {"providerId": "other"}), (self.ranking, {"model": "other"}),
                (self.ranking, {"endpoint": "https://changed.invalid"}),
                (self.ranking, {"credentialProvider": None, "encryptedSecret": encrypt_credential_secret("dedicated")}),
                (self.linked, {"enabled": False}), (self.linked, {"apiBase": "https://changed.invalid"}),
                (self.linked, {"template_id": "other"}), (self.credential, {"version": self.credential.version + 1}),
            ):
                with self.subTest(model=row._meta.label, changes=list(values)), transaction.atomic():
                    self.assertEqual(type(row).objects.filter(pk=row.pk).update(**values), 1)
                    with self.assertRaises((KnowledgeError, WorkspaceLeaseLost)):
                        prepare()
                    self.assertFalse(MaterialEvidenceReceipt.objects.exists())
                    transaction.set_rollback(True)

        self.check_dispatch(check)

    def test_workspace_reranking_is_independent_of_unrelated_groups(self):
        group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Project", createdBy=self.user)

        def check(prepare):
            group.members.add(self.member)
            self.assertEqual(prepare()["apiKey"], "rank-only")
            group.members.remove(self.member)

        self.check_dispatch(check)

    def test_catalog_probe_requires_a_current_admin_and_matching_revision_without_an_execution(self):
        self.member.role = "admin"
        self.member.save(update_fields=["role"])
        payload = dict(enabled=True, revision=self.ranking.revision, providerId=GOAT,
                       model=MODEL, credentialProviderId=self.linked.pk)
        endpoint = f"/api/workspaces/{self.workspace.pk}/material-ranking/test"

        def probe(change):
            def score(**kwargs):
                change()
                kwargs["authorize"]()
                self.fail("A stale probe received a credential")

            with patch("app_core.http.material_ranking.score_passages", side_effect=score) as mocked:
                response = self.client.post(endpoint, payload, content_type="application/json")
                mocked.assert_called_once()
                return response

        revoked = probe(lambda: WorkspaceMembership.objects.filter(pk=self.member.pk).update(role="member"))
        self.assertEqual(revoked.status_code, 404, revoked.content)
        self.member.save(update_fields=["role"])
        stale = probe(lambda: WorkspaceMaterialRanking.objects.filter(pk=self.ranking.pk).update(
            revision=self.ranking.revision + 1,
        ))
        self.assertEqual(stale.status_code, 409, stale.content)
