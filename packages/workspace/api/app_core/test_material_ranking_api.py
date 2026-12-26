import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase, override_settings

from api.ninja_api import api
from .credentials import decrypt_credential_secret, encrypt_credential_secret
from .material_contract import KnowledgeError
from .models import (
    ModelAccessEvent, ModelProvider, ProviderCredential, Workspace, WorkspaceGroup,
    WorkspaceMaterialRanking, WorkspaceMembership,
)
from .test_material_rerank import BASE, CATALOG, GOAT, MODEL


@override_settings(MATERIAL_BM25_ENABLED=True)
class MaterialRankingApiTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="ranking-owner")
        self.workspace = Workspace.objects.create(name="Test", createdBy=self.user)
        self.membership = WorkspaceMembership.objects.create(workspace=self.workspace, user=self.user, role="owner")
        self.provider = ModelProvider.objects.create(
            workspace=self.workspace, template_id="command_code_goat", displayName="GOAT",
            api="openai-completions", apiBase=BASE,
        )
        ProviderCredential.objects.create(
            provider=self.provider, displayName="Key", encryptedSecret=encrypt_credential_secret("linked-secret"),
            createdBy=self.user, updatedBy=self.user,
        )
        prefix = f"/api/workspaces/{self.workspace.pk}"
        self.path = prefix + "/material-ranking"
        self.models = prefix + "/decision-models"
        self.test_path = self.path + "/test"
        self.client.force_login(self.user)
        self.catalog = self.enterContext(patch("app_core.http.material_ranking.request_model_catalog", return_value=CATALOG))
        self.score = self.enterContext(patch("app_core.http.material_ranking.score_passages"))
        self.link = dict(enabled=True, revision=0, providerId=GOAT, model=MODEL, credentialProviderId=self.provider.pk)
        self.key = dict(enabled=True, revision=0, providerId="typesafe.default", model="jev-1.14.0", apiKey="test-key")

    def put(self, body):
        return self.client.put(self.path, json.dumps(body), content_type="application/json")

    def patch(self, body):
        return self.client.patch(self.path, json.dumps(body), content_type="application/json")

    def probe(self, body):
        return self.client.post(self.test_path, json.dumps(body), content_type="application/json")

    def test_directory_default_and_revision(self):
        result = self.client.get(self.models)
        self.assertEqual(result.status_code, 200)
        entries = {item["providerId"]: item for item in result.json()["models"]}
        self.assertEqual(set(entries), {GOAT, "opencode-go.default", "typesafe.default"})
        self.assertEqual(entries[GOAT]["credentialProviderId"], self.provider.pk)
        self.assertIsNone(entries["typesafe.default"]["credentialProviderId"])
        self.assertNotIn(b"endpoint", result.content)
        self.assertNotIn(b"linked-secret", result.content)
        self.assertFalse(self.client.get(self.path).json()["ranking"]["enabled"])
        saved = self.put(self.link).json()["ranking"]
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(saved["displayName"], "Jev 1.14.0")
        self.assertEqual(saved, self.client.get(self.path).json()["ranking"])
        self.assertEqual(self.put(self.key).status_code, 409)
        self.assertEqual(self.put(dict(enabled=False, revision=1)).status_code, 200)
        row = WorkspaceMaterialRanking.objects.get()
        self.assertFalse(row.enabled)
        self.assertEqual(row.credentialProvider, self.provider)
        self.assertEqual(row.encryptedSecret, "")
        self.score.assert_not_called()

    def test_dedicated_secret_never_returned_or_reused_on_another_route(self):
        result = self.put(self.key)
        self.assertNotIn(b"test-key", result.content)
        self.assertTrue(result.json()["ranking"]["hasApiKey"])
        row = WorkspaceMaterialRanking.objects.get()
        self.assertEqual(decrypt_credential_secret(row.encryptedSecret), "test-key")
        self.assertNotIn(row.encryptedSecret.encode(), self.client.get(self.path).content)
        self.assertEqual(self.put(dict(enabled=False, revision=1)).status_code, 200)
        self.assertEqual(self.put(dict(self.link, revision=2, credentialProviderId=None)).status_code, 400)
        self.assertEqual(self.put(dict(self.key, revision=2, apiKey=None)).status_code, 200)
        self.assertEqual(self.put(dict(self.key, revision=3, apiKey="new-secret")).status_code, 200)
        row.refresh_from_db()
        self.assertEqual(decrypt_credential_secret(row.encryptedSecret), "new-secret")
        self.assertEqual(self.put(dict(self.link, revision=4)).status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.encryptedSecret, "")

    def test_unconfigured_audience_and_route_changes_are_independent(self):
        group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Editors", createdBy=self.user)
        restricted = {"allMembers": False, "groupIds": [group.pk]}
        everyone = {"allMembers": True, "groupIds": []}
        initial = self.client.get(self.path).json()
        self.assertEqual(initial["ranking"]["audience"], everyone)
        self.assertEqual(initial["groups"], [{"id": group.pk, "name": group.name}])
        with self.settings(MATERIAL_BM25_ENABLED=False):
            saved = self.patch({"revision": 0, "audience": restricted})
            self.assertEqual(saved.status_code, 200, saved.content)
            self.assertEqual(saved.json(), self.client.get(self.path).json())
            self.assertEqual(saved.json()["ranking"], initial["ranking"] | {"revision": 1, "audience": restricted})
        self.catalog.assert_not_called()
        self.assertEqual(self.put(self.link | {"revision": 1}).json()["ranking"]["audience"], restricted)

        def score(**kwargs):
            grant = kwargs["authorize"]()
            self.assertEqual(grant.token, "test-key")
            self.assertEqual(grant.authority["providerId"], self.key["providerId"])
            return [0.8, 0.1]

        self.score.side_effect = score
        request = self.key | {"revision": 2}
        rejected = self.probe(request)
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.json(), {"error": "decision_model_invalid"})
        changed = self.put(request).json()["ranking"]
        self.assertEqual(self.probe(request | {"revision": 3, "apiKey": None}).json(), {"ok": True})
        self.assertTrue(changed["enabled"])
        self.assertEqual(changed["audience"], restricted)
        self.assertEqual(changed, self.client.get(self.path).json()["ranking"])
        row = WorkspaceMaterialRanking.objects.get()
        credentials = (row.endpoint, row.credentialProvider_id, row.encryptedSecret)
        self.catalog.reset_mock()
        stale = self.patch({"revision": 2, "audience": everyone})
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json(), {"error": "material_ranking_changed"})
        result = self.patch({"revision": 3, "audience": everyone})
        self.assertEqual(result.status_code, 200, result.content)
        self.assertNotIn(b"test-key", result.content)
        self.assertNotIn(row.encryptedSecret.encode(), result.content)
        row.refresh_from_db()
        self.assertTrue(row.enabled)
        self.assertEqual((row.endpoint, row.credentialProvider_id, row.encryptedSecret), credentials)
        self.assertEqual(self.patch({"revision": 4, "audience": restricted}).status_code, 200)
        self.catalog.assert_not_called()
        deleted = self.client.delete(f"/api/workspaces/{self.workspace.pk}/groups/{group.pk}")
        self.assertEqual(deleted.status_code, 200)
        result = self.client.get(self.path).json()["ranking"]
        self.assertEqual(result["audience"], {"allMembers": False, "groupIds": []})
        self.assertEqual(result["revision"], 6)
        events = ModelAccessEvent.objects.filter(resource_type="materialRanking").order_by("revision")
        self.assertEqual(list(events.values_list("action", flat=True)), ["created"] + ["updated"] * 4 + ["groupRemoved"])
        self.assertEqual(events.last().audience, {"ranking": result["audience"]})

    def test_catalog_endpoint_change_never_reuses_a_stored_key(self):
        self.assertEqual(self.put(self.key).status_code, 200)
        provider_id = self.key["providerId"]
        destination = "https://changed.invalid/decision"
        self.catalog.return_value = CATALOG | {"decisionModels": [
            route | {"endpoint": destination} if route["providerId"] == provider_id else route
            for route in CATALOG["decisionModels"]
        ]}
        self.assertFalse(self.client.get(self.path).json()["ranking"]["hasApiKey"])
        self.score.side_effect = lambda **kwargs: kwargs["authorize"]()
        previous = self.key | {"revision": 1, "apiKey": None}
        for call in (self.probe, self.put):
            rejected = call(previous)
            self.assertEqual(rejected.status_code, 400)
            self.assertEqual(rejected.json(), {"error": "decision_credential_required"})
        response = self.put(previous | {"apiKey": "new-value"})
        self.assertEqual(response.status_code, 200)
        stored = WorkspaceMaterialRanking.objects.get()
        self.assertEqual(stored.endpoint, destination)
        self.assertEqual(decrypt_credential_secret(stored.encryptedSecret), "new-value")

    def test_audience_patch_cannot_change_the_configuration(self):
        payload = {"revision": 0, "audience": {"allMembers": False, "groupIds": []}}
        for extra in ({"enabled": True}, {"apiKey": "ignored"}, {"revision": True},
                      {"providerId": GOAT}, {"audience": None}, {"audience": {"allMembers": True}}):
            self.assertEqual(self.patch(payload | extra).status_code, 400)
        self.assertFalse(WorkspaceMaterialRanking.objects.exists())
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        self.assertEqual(csrf.patch(self.path, payload, content_type="application/json").status_code, 403)
        self.membership.role = "member"
        self.membership.save()
        self.assertEqual(self.patch(payload).status_code, 404)
        self.assertFalse(ModelAccessEvent.objects.exists())
        self.catalog.assert_not_called()
        self.score.assert_not_called()

    def test_rejects_invalid_audiences_without_saving(self):
        local = WorkspaceGroup.objects.create(workspace=self.workspace, name="Editors", createdBy=self.user)
        other = Workspace.objects.create(name="Other", createdBy=self.user)
        foreign = WorkspaceGroup.objects.create(workspace=other, name="Editors", createdBy=self.user)
        for audience in (
            {"allMembers": True, "groupIds": [local.pk]},
            {"allMembers": False, "groupIds": [local.pk, local.pk]},
            {"allMembers": False, "groupIds": [foreign.pk]},
            {"allMembers": False, "groupIds": ["missing"]},
        ):
            with self.subTest(audience=audience):
                for response in (self.put(self.link | {"audience": audience}),
                                 self.patch({"revision": 0, "audience": audience})):
                    self.assertEqual(response.status_code, 400)
                    self.assertEqual(response.json(), {"error": "model_access_invalid"})
        self.assertFalse(WorkspaceMaterialRanking.objects.exists())
        self.assertFalse(ModelAccessEvent.objects.exists())

    def test_native_probe_is_explicit_fixed_and_does_not_save(self):
        def score(**kwargs):
            grant = kwargs["authorize"]()
            self.assertEqual(grant.token, "linked-secret")
            self.assertEqual(grant.authority["membershipId"], self.membership.pk)
            self.assertEqual(grant.authority["kind"], "probe")
            self.assertIsNone(grant.authority["agentRunId"])
            self.assertEqual(kwargs["endpoint"], BASE + "/systemone")
            self.assertEqual(kwargs["query"], "Which fruit is yellow?")
            return [0.8, 0.1]
        self.score.side_effect = score
        self.assertEqual(self.probe(self.link).json(), {"ok": True})
        self.score.side_effect = None
        self.score.return_value = None
        self.assertEqual(self.probe(self.key).json(), {"ok": False})
        self.assertFalse(WorkspaceMaterialRanking.objects.exists())

    def test_runtime_rejected_grant_prevents_success_and_disclosure(self):
        self.score.side_effect = KnowledgeError("material_search_refresh_required")
        response = self.probe(self.link)
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response.json(), {"error": "material_search_refresh_required"})
        self.assertFalse(WorkspaceMaterialRanking.objects.exists())

    def test_revoked_at_dispatch(self):
        def score(**kwargs):
            self.membership.delete()
            kwargs["authorize"]()
            self.fail("revoked caller obtained a key")
        self.score.side_effect = score
        self.assertEqual(self.probe(self.link).status_code, 404)

    def test_reject_cross_workspace_and_changed_endpoint(self):
        for updates in ({"enabled": False}, {"apiBase": "https://other.example.com/v1"},
                        {"workspace": Workspace.objects.create(name="Foreign", createdBy=self.user)}):
            ModelProvider.objects.filter(pk=self.provider.pk).update(**updates)
            self.assertEqual(self.put(self.link).status_code, 400)
            self.assertFalse(any(m["credentialProviderId"] for m in self.client.get(self.models).json()["models"]))
            self.provider.save()

    def test_schema_rejects_arbitrary_routes_and_mixed_secrets(self):
        for extra in ({"provider_id": GOAT}, {"model": "chat"}, {"apiKey": "extra"}, {"endpoint": BASE},
                      {"revision": True}, {"enabled": False}, {"credentialProviderId": None, "apiKey": "bad\nkey"}):
            self.assertEqual(self.put(dict(self.link, **extra)).status_code, 400)
        self.assertFalse(WorkspaceMaterialRanking.objects.exists())
        self.catalog.side_effect = RuntimeError
        self.assertEqual(self.client.get(self.models).status_code, 503)
        self.assertEqual(self.put(self.link).status_code, 503)
        self.assertEqual(self.put({"enabled": False, "revision": 0}).status_code, 200)

    def test_admin_and_csrf(self):
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        for method, path in ((csrf.put, self.path), (csrf.post, self.test_path)):
            self.assertEqual(method(path, json.dumps(self.link), content_type="application/json").status_code, 403)
        self.membership.role = "member"
        self.membership.save()
        for response in (self.client.get(self.models), self.client.get(self.path), self.put(self.link), self.probe(self.link)):
            self.assertEqual(response.status_code, 404)
        self.catalog.assert_not_called()
        self.score.assert_not_called()

    @override_settings(MATERIAL_BM25_ENABLED=False)
    def test_bm25_disabled(self):
        self.assertFalse(self.client.get(self.path).json()["bm25Enabled"])
        self.assertEqual(self.put(self.link).status_code, 409)
        self.assertEqual(self.probe(self.link).status_code, 409)

    def test_openapi(self):
        paths = api.get_openapi_schema()["paths"]
        for path, method in (("decision-models", "get"), ("material-ranking", "put"),
                             ("material-ranking", "get"), ("material-ranking", "patch"),
                             ("material-ranking/test", "post")):
            operation = paths["/api/workspaces/{workspace_id}/" + path][method]
            self.assertTrue({"200", "400", "403", "404", "409", "503"} <= set(map(str, operation["responses"])))
