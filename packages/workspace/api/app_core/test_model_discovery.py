"""Workspace discovery from the browser through the sealed Runtime request."""

from base64 import urlsafe_b64decode
from concurrent.futures import ThreadPoolExecutor
import hmac
from io import BytesIO
import json
from threading import Barrier
import time
from unittest.mock import patch
from urllib.error import HTTPError

from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase

from api.ninja_api import api

from .credentials import encrypt_credential_secret
from .model_access import selectable_models
from .models import (
    BrowserLoginSession, ModelAccessEvent, ModelConfig, ModelProvider, ProviderCredential,
    Workspace, WorkspaceGroup, WorkspaceMembership, WorkspaceModelAccess, WorkspaceModelDefaults,
)


SECRET = "discovery-fixture-private-key"
BASE = "https://models.invalid/v1"
JSON = "application/json"
NONE = {"allMembers": False, "groupIds": []}
KNOWN = {
    "model": "chat", "displayName": "Chat", "contextTokens": 128_000, "maxOutputTokens": 8_192,
    "thinkingMode": "medium", "thinkingModes": ["low", "medium"], "supportsVision": True,
}
NEW = {
    "model": "text/next", "displayName": "Text", "contextTokens": None, "maxOutputTokens": None,
    "thinkingMode": None, "thinkingModes": [], "supportsVision": False,
}


def result(*models):
    return {"schema": "runtime.model_discovery.result.v1", "models": list(models)}


def selected(row, **limits):
    return {"modelName": row["modelName"], "snapshot": row["snapshot"], **limits}


def open_request(body):
    aad = b"workspace.model_discovery.sealed.v1"
    key = hmac.digest(
        settings.AGENT_RUN_AUTHORIZATION_SIGNING_KEY.encode(), b"workspace:model-discovery:v1\0" + aad, "sha256"
    )
    nonce, ciphertext = (urlsafe_b64decode(body[name] + "==") for name in ("nonce", "ciphertext"))
    return json.loads(AESGCM(key).decrypt(nonce, ciphertext, aad))


class DiscoveryFixture:
    def setUp(self):
        super().setUp()
        self.owner = get_user_model().objects.create_user(username="owner")
        self.space = Workspace.objects.create(name="Workspace", createdBy=self.owner)
        self.membership = WorkspaceMembership.objects.create(workspace=self.space, user=self.owner, role="owner")
        self.base = f"/api/workspaces/{self.space.pk}"
        self.client.force_login(self.owner)
        self.provider = ModelProvider.objects.create(
            workspace=self.space, displayName="Custom", api="openai-responses", apiBase=BASE,
        )
        self.credential = ProviderCredential.objects.create(
            provider=self.provider, encryptedSecret=encrypt_credential_secret(SECRET), displayName="Custom",
            createdBy=self.owner, updatedBy=self.owner,
        )
        self.url = f"{self.base}/model-providers/{self.provider.pk}"
        self.runtime = self.enterContext(patch("app_core.runtime_http.request_json"))
        self.runtime.return_value = result(KNOWN, NEW)

    def post(self, action, payload, expected=200):
        response = self.client.post(self.url + "/" + action, payload, content_type=JSON)
        self.assertEqual(response.status_code, expected, response.content)
        self.assertNotIn(SECRET.encode(), response.content)
        return response.json()

    def preview(self):
        return self.post("discover", {})["models"]


class ModelDiscoveryTests(DiscoveryFixture, TestCase):
    def test_saved_connection_encrypted_preview_and_private_selective_import(self):
        response = self.client.post(self.url + "/discover", {}, content_type=JSON)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response["Cache-Control"], "no-store")
        known, new = response.json()["models"]
        self.assertFalse(known["configured"])
        self.assertEqual(set(known), {
            "modelName", "displayName", "contextTokens", "maxOutputTokens",
            "thinkingMode", "thinkingModes", "configured", "snapshot",
        })
        self.assertIsNone(new["contextTokens"])
        self.assertFalse(self.provider.models.exists())
        path, envelope = self.runtime.call_args.args
        self.assertEqual(path, "/internal/model-discovery")
        self.assertEqual(self.runtime.call_args.kwargs, {"timeout": 20})
        self.assertEqual(set(envelope), {"schema", "nonce", "ciphertext"})
        self.assertEqual(envelope["schema"], "workspace.model_discovery.sealed.v1")
        self.assertNotIn(SECRET, json.dumps(envelope))
        grant = open_request(envelope)
        self.assertIs(type(grant["issuedAt"]), int)
        self.assertAlmostEqual(grant.pop("issuedAt"), time.time(), delta=30)
        self.assertEqual(grant, {"catalogId": None, "api": self.provider.api, "apiBase": BASE, "apiKey": SECRET})

        selection = selected(new, contextTokens=64_000, maxOutputTokens=4_096)
        self.assertEqual(self.post("import", {"models": [selection]}), {"added": ["text/next"], "existing": []})
        model = self.provider.models.get()
        self.assertEqual((model.modelName, model.resolvedApi, model.resolvedApiBase),
                         ("text/next", self.provider.api, BASE))
        self.assertEqual((model.contextTokens, model.maxOutputTokens), (64_000, 4_096))
        self.assertEqual(ModelAccessEvent.objects.get(resource_id=model.familyId).audience, {"chat": NONE, "title": NONE})
        self.assertFalse(selectable_models(self.space.pk, self.owner.pk).filter(pk=model.pk).exists())
        self.assertFalse(WorkspaceModelDefaults.objects.filter(workspace=self.space).exists())
        self.runtime.assert_called_once()

    def test_template_connection_does_not_borrow_capabilities_from_another_route(self):
        source = {
            "catalogId": "preset", "displayName": "Preset", "api": "openai-responses", "apiBase": BASE,
            "models": [KNOWN | {"apiOverride": "anthropic-messages", "apiBaseOverride": "https://chat.invalid"}],
        }
        catalog = self.enterContext(patch("app_core.http.model_management.request_model_catalog"))
        catalog.return_value = {"providers": [source]}
        created = self.client.post(
            self.base + "/model-provider-templates/preset/instantiate",
            {"secret": SECRET, "importModels": False}, content_type=JSON,
        )
        self.assertEqual(created.status_code, 201, created.content)
        provider = ModelProvider.objects.get(pk=created.json()["provider"]["id"])
        self.assertFalse(provider.models.exists())
        original = self.url
        self.url = f"{self.base}/model-providers/{provider.pk}"
        self.runtime.return_value = result(
            KNOWN | {"contextTokens": 64_000, "thinkingMode": "low", "thinkingModes": ["low"]}, NEW,
        )
        known, new = self.preview()
        self.assertEqual(open_request(self.runtime.call_args.args[1])["catalogId"], "preset")
        team = WorkspaceGroup.objects.create(workspace=self.space, name="Team", createdBy=self.owner)
        team.members.add(self.membership)
        access = {"chat": {"allMembers": False, "groupIds": [team.pk]}, "title": NONE}
        imported = self.post("import", {"access": access, "models": [
            selected(known), selected(new, contextTokens=32_000, maxOutputTokens=4_096),
        ]})
        self.assertEqual(imported, {"added": ["chat", "text/next"], "existing": []})
        chat = provider.models.get(modelName="chat")
        self.assertEqual((chat.resolvedApi, chat.resolvedApiBase), ("openai-responses", BASE))
        self.assertEqual((chat.thinkingMode, chat.thinkingModes, chat.contextTokens), ("low", ["low"], 64_000))
        self.assertTrue(selectable_models(self.space.pk, self.owner.pk).filter(pk=chat.pk).exists())
        other = provider.models.get(modelName="text/next")
        self.assertEqual((other.resolvedApi, other.resolvedApiBase), ("openai-responses", BASE))
        self.url = original
        self.post("import", {"models": [selected(known)]}, 409)
        self.post("import", {"models": [selected(self.preview()[0])]})
        custom = self.provider.models.get()
        self.assertEqual((custom.resolvedApi, custom.resolvedApiBase), ("openai-responses", BASE))

    def test_missing_and_reappearing_models_never_change_existing_policy_or_alias(self):
        saved = self.provider.models.create(
            modelName="chat", displayName="My Alias", enabled=False, contextTokens=32_000, maxOutputTokens=2_048,
        )
        defaults = WorkspaceModelDefaults.objects.create(workspace=self.space, titleModelConfig=saved)
        self.runtime.return_value = result()
        self.assertEqual(self.preview(), [])
        self.runtime.return_value = result(KNOWN)
        item = self.preview()[0]
        self.assertTrue(item["configured"])
        self.assertEqual(self.post("import", {"models": [selected(item)]}), {"added": [], "existing": ["chat"]})
        saved.refresh_from_db()
        self.assertEqual((saved.enabled, saved.displayName, saved.contextTokens), (False, "My Alias", 32_000))
        self.assertTrue(WorkspaceModelAccess.objects.get(family_id=saved.familyId).chat_all_members)
        self.assertFalse(ModelAccessEvent.objects.filter(resource_id=saved.familyId).exists())
        defaults.refresh_from_db()
        self.assertEqual(defaults.titleModelConfig_id, saved.pk)
        saved.isCurrent = False
        saved.save()
        self.post("import", {"models": [selected(item)]}, 409)
        self.assertFalse(self.preview()[0]["configured"])
        self.post("import", {"models": [selected(self.preview()[0])]})
        self.assertNotEqual(self.provider.models.get(isCurrent=True).familyId, saved.familyId)

    def test_strict_selection_batch_rollback_and_partial_limits(self):
        self.runtime.return_value = result(KNOWN, NEW | {"contextTokens": 64_000})
        known, partial = map(selected, self.preview())
        for models in (
            [], [known, known], [known, partial], [known | {"contextTokens": 96_000}],
            [known | {"modelName": "unknown"}], [known | {"apiBase": "https://invalid.invalid"}],
            [known | {"apiOverride": "openai-completions"}], [known | {"displayName": "Alias"}],
            [known | {"max_output_tokens": 1024}], [partial | {"maxOutputTokens": True}],
            [known, partial | {"maxOutputTokens": 64_000}], [partial | {"maxOutputTokens": 2**31}],
            [partial | {"maxOutputTokens": 0}], [partial | {"maxOutputTokens": None}],
        ):
            with self.subTest(models=len(models)):
                self.post("import", {"models": models}, 400)
        other = Workspace.objects.create(name="Other", createdBy=self.owner)
        group = WorkspaceGroup.objects.create(workspace=other, name="Foreign", createdBy=self.owner)
        access = {"chat": {"allMembers": False, "groupIds": [group.pk]}, "title": NONE}
        self.assertEqual(self.post("import", {"models": [known], "access": access}, 400)["error"], "model_access_invalid")
        self.assertFalse(self.provider.models.exists())
        self.assertFalse(ModelAccessEvent.objects.filter(workspace=self.space).exists())
        self.post("import", {"models": [partial | {"maxOutputTokens": 8_192}]})
        self.assertEqual(self.provider.models.get().contextTokens, 64_000)

    def test_snapshot_is_bound_to_actor_provider_route_credential_and_time(self):
        item = selected(self.preview()[0])
        admin = get_user_model().objects.create_user(username="admin")
        WorkspaceMembership.objects.create(workspace=self.space, user=admin, role="admin")
        self.client.force_login(admin)
        self.post("import", {"models": [item]}, 409)
        self.client.force_login(self.owner)
        self.post("import", {"models": [item | {"snapshot": item["snapshot"] + "a"}]}, 409)
        with patch("django.core.signing.TimestampSigner.timestamp", return_value="1"):
            expired = selected(self.preview()[0])
        self.post("import", {"models": [expired]}, 409)
        self.provider.enabled = False
        self.provider.save()
        self.post("import", {"models": [item]}, 404)
        self.provider.enabled = True
        self.provider.save()
        self.post("import", {"models": [item]}, 409)
        item = selected(self.preview()[0])
        ModelProvider.objects.filter(pk=self.provider.pk).update(apiBase=BASE + "/changed")
        self.post("import", {"models": [item]}, 409)
        item = selected(self.preview()[0])
        self.post("credential/rotate", {"secret": "replacement-fixture-key"})
        self.assertEqual(self.post("import", {"models": [item]}, 409)["error"], "model_discovery_stale")
        self.assertFalse(self.provider.models.exists())

    def test_only_authorized_saved_provider_and_csrf_and_openapi(self):
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.owner)
        for action, body in (("discover", {}), ("import", {"models": [{"snapshot": "x", "modelName": "x"}]})):
            path = self.url + "/" + action
            self.assertEqual(Client().post(path, body, content_type=JSON).status_code, 401)
            self.assertEqual(protected.post(path, body, content_type=JSON).status_code, 403)
        for field in ("apiBase", "api", "secret", "apiKey", "catalogId", "api_base"):
            self.post("discover", {field: SECRET}, 400)
        self.post("discover?apiBase=https://other.invalid", {}, 400)
        other = Workspace.objects.create(name="Other", createdBy=self.owner)
        WorkspaceMembership.objects.create(workspace=other, user=self.owner, role="owner")
        foreign = self.url.replace(self.space.pk, other.pk)
        self.assertEqual(self.client.post(foreign + "/discover", {}, content_type=JSON).status_code, 404)
        self.provider.enabled = False
        self.provider.save()
        self.post("discover", {}, 404)
        self.provider.enabled = True
        self.provider.save()
        self.membership.role = "member"
        self.membership.save()
        self.post("discover", {}, 404)
        self.post("import", {"models": [{"modelName": "chat", "snapshot": "x"}]}, 404)
        self.runtime.assert_not_called()
        spec = api.get_openapi_schema()
        base = "/api/workspaces/{workspace_id}/model-providers/{provider_id}/"
        for action in ("discover", "import"):
            operation = spec["paths"][base + action]["post"]
            self.assertTrue({"200", "400", "401", "403", "404", "409", "502"} <= set(map(str, operation["responses"])))
        schemas = spec["components"]["schemas"]
        self.assertIn("importModels", schemas["InstantiateProviderRequest"]["properties"])
        self.assertEqual(set(schemas["ModelSelection"]["properties"]),
                         {"modelName", "snapshot", "contextTokens", "maxOutputTokens"})
        self.assertEqual(set(schemas["ImportModelsRequest"]["properties"]), {"models", "access"})

    def test_runtime_errors_and_malformed_responses_never_forward_sensitive_data(self):
        for value in (
            result(KNOWN) | {"schema": "old"}, result(KNOWN, KNOWN), result(KNOWN | {"model": SECRET}),
            result(NEW | {"unexpected": SECRET}), result(NEW | {"contextTokens": True}),
            result(KNOWN | {"thinkingMode": "unknown"}), result(KNOWN | {"apiBaseOverride": BASE}),
            result(KNOWN | {"contextTokens": 8_192}), result(NEW | {"thinkingMode": ""}), {"error": SECRET},
        ):
            self.runtime.return_value = value
            self.assertEqual(self.post("discover", {}, 502), {"error": "model_discovery_invalid_response"})
        for status, code in (
            (400, "model_discovery_invalid_provider"),
            (502, "model_discovery_unauthorized"),
            (502, "model_discovery_invalid_response"),
            (502, "model_discovery_unsupported"),
        ):
            body = {"error": code}
            self.runtime.side_effect = HTTPError(BASE, status, SECRET, {}, BytesIO(json.dumps(body).encode()))
            self.assertEqual(self.post("discover", {}, status), body)
        for status, body in (
            (400, {"error": "model_discovery_unauthorized"}),
            (401, {"error": "model_discovery_unauthorized"}),
            (503, {"error": "model_discovery_unsupported"}),
            (502, {"error": SECRET}),
            (502, {"error": "model_discovery_unauthorized", "detail": SECRET}),
        ):
            self.runtime.side_effect = HTTPError(BASE, status, SECRET, {}, BytesIO(json.dumps(body).encode()))
            self.assertEqual(self.post("discover", {}, 502), {"error": "model_discovery_unavailable"})
        self.runtime.side_effect = HTTPError(BASE, 502, SECRET, {}, BytesIO(SECRET.encode()))
        self.assertEqual(self.post("discover", {}, 502), {"error": "model_discovery_unavailable"})
        self.runtime.side_effect = TimeoutError(SECRET)
        self.assertEqual(self.post("discover", {}, 502), {"error": "model_discovery_unavailable"})


class DiscoveryConcurrencyTests(DiscoveryFixture, TransactionTestCase):
    serialized_rollback = True

    def test_no_network_under_lock_and_changing_authority_or_route_invalidates_preview(self):
        def mutate_during_request(change):
            def dispatch(*args, **kwargs):
                self.assertFalse(connection.in_atomic_block)
                change()
                return result(KNOWN)
            self.runtime.side_effect = dispatch

        mutate_during_request(lambda: ProviderCredential.objects.filter(pk=self.credential.pk).update(
            encryptedSecret=encrypt_credential_secret("other-key"), version=2,
        ))
        self.post("discover", {}, 409)
        mutate_during_request(lambda: ModelProvider.objects.filter(pk=self.provider.pk).update(apiBase=BASE + "/alt"))
        self.post("discover", {}, 409)
        mutate_during_request(lambda: WorkspaceMembership.objects.filter(pk=self.membership.pk).update(role="member"))
        self.post("discover", {}, 404)
        WorkspaceMembership.objects.filter(pk=self.membership.pk).update(role="owner")
        mutate_during_request(lambda: BrowserLoginSession.objects.filter(user_id=self.owner.pk).delete())
        self.post("discover", {}, 401)
        self.assertFalse(self.provider.models.exists())

    def test_concurrent_imports_preserve_one_family_and_one_initial_audience(self):
        item = selected(self.preview()[0])
        clients = [Client(), Client()]
        for client in clients:
            client.force_login(self.owner)
        barrier = Barrier(2)

        def submit(browser):
            try:
                barrier.wait(timeout=10)
                response = browser.post(self.url + "/import", {"models": [item]}, content_type=JSON)
                return response.status_code, response.json()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(list(pool.map(submit, clients)), [
                (200, {"added": ["chat"], "existing": []}),
                (200, {"added": [], "existing": ["chat"]}),
            ])
        model = self.provider.models.get()
        self.assertEqual(ModelAccessEvent.objects.filter(resource_id=model.familyId).count(), 1)
        self.runtime.assert_called_once()
