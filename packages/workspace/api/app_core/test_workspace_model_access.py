"""Observable workspace model policy across the admin and member APIs."""

import json
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase

from api.ninja_api import api

from .credentials import decrypt_credential_secret, encrypt_credential_secret
from .model_access import authorized_models, selectable_models
from .models import (
    ModelAccessEvent, ModelConfig, ModelProvider, ProviderCredential, Workspace,
    WorkspaceGroup, WorkspaceMembership, WorkspaceModelAccess,
)


def audience(*groups, everyone=False):
    return {"allMembers": everyone, "groupIds": [group.pk for group in groups]}


EVERYONE = audience(everyone=True)
NOBODY = audience()


class WorkspaceModelAccessTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        users = get_user_model().objects
        cls.owner = users.create_user(username="owner")
        cls.writer = users.create_user(username="writer")
        cls.editor = users.create_user(username="editor")
        cls.space = Workspace.objects.create(name="First", createdBy=cls.owner)
        cls.other = Workspace.objects.create(name="Second", createdBy=cls.owner)
        cls.base = f"/api/workspaces/{cls.space.pk}"
        cls.path = cls.base + "/models"
        cls.catalog = "/api/models?workspaceId=" + cls.space.pk
        WorkspaceMembership.objects.create(workspace=cls.space, user=cls.owner, role="owner")
        cls.work = WorkspaceMembership.objects.create(workspace=cls.space, user=cls.writer)
        cls.edit = WorkspaceMembership.objects.create(workspace=cls.space, user=cls.editor)
        cls.team = WorkspaceGroup.objects.create(workspace=cls.space, name="Writers", createdBy=cls.owner)
        cls.team.members.add(cls.work)
        cls.review = WorkspaceGroup.objects.create(workspace=cls.space, name="Editors", createdBy=cls.owner)
        cls.review.members.add(cls.edit)
        cls.foreign = WorkspaceGroup.objects.create(workspace=cls.other, name="Writers", createdBy=cls.owner)
        cls.system = WorkspaceGroup.objects.create(
            workspace=cls.space, name="All", kind="all_members", createdBy=cls.owner,
        )
        cls.provider = cls.make_provider("First")
        cls.create_payload = {
            "providerId": cls.provider.pk, "modelName": "primary", "displayName": "Primary",
            "enabled": True, "contextTokens": 32000, "maxOutputTokens": 4096,
        }

    @classmethod
    def make_provider(cls, name):
        provider = ModelProvider.objects.create(
            workspace=cls.space, displayName=name, api="openai-responses", apiBase="https://provider.invalid/v1",
        )
        ProviderCredential.objects.create(
            provider=provider, displayName=name, encryptedSecret=encrypt_credential_secret("do-not-return"),
            createdBy=cls.owner, updatedBy=cls.owner,
        )
        return provider

    def setUp(self):
        self.client.force_login(self.owner)

    def create(self, **changes):
        result = self.client.post(self.path, self.create_payload | changes, content_type="application/json")
        self.assertEqual(result.status_code, 201, result.content)
        return result.json()["model"]

    def update(self, model, expected=200, **changes):
        result = self.client.patch(self.path + "/" + model["id"], changes, content_type="application/json")
        self.assertEqual(result.status_code, expected, result.content)
        return result.json().get("model") if expected == 200 else result.json()["error"]

    def listed(self, user):
        client = Client()
        client.force_login(user)
        result = client.get(self.catalog)
        self.assertEqual(result.status_code, 200, result.content)
        self.assertNotIn(b'"access"', result.content)
        self.assertNotIn(b'groupIds', result.content)
        return [item["id"] for item in result.json()["models"]]

    def test_default_then_single_purpose_and_immediate_loss_on_group_removal(self):
        model = self.create()
        self.assertEqual(model["access"], {
            "revision": 1, "chat": EVERYONE, "title": EVERYONE,
        })
        for user in (self.writer, self.editor, self.owner):
            self.assertIn(model["id"], self.listed(user))
        value = {"revision": 1, "chat": audience(self.team), "title": audience(self.review)}
        saved = self.update(model, access=value)
        self.assertEqual((saved["id"], saved["revision"]), (model["id"], 1))
        self.assertEqual(saved["access"], value | {"revision": 2})
        self.assertEqual(self.update(model, 409, access=value), "model_access_changed")
        self.assertIn(model["id"], self.listed(self.writer))
        self.assertNotIn(model["id"], self.listed(self.editor))
        self.assertNotIn(model["id"], self.listed(self.owner))
        for user, allowed in ((self.writer, False), (self.editor, True)):
            self.assertEqual(authorized_models(self.space.pk, user.pk, purpose="title").filter(
                pk=model["id"]).exists(), allowed)
        self.team.members.remove(self.work)
        self.assertNotIn(model["id"], self.listed(self.writer))
        self.team.members.add(self.edit)
        self.assertIn(model["id"], self.listed(self.editor))
        self.edit.delete()
        WorkspaceMembership.objects.create(workspace=self.space, user=self.editor)
        self.assertNotIn(model["id"], self.listed(self.editor))
        records = list(ModelAccessEvent.objects.order_by("revision"))
        self.assertEqual([item.action for item in records], ["created", "updated"])
        self.assertEqual(records[-1].actor_id, str(self.owner.pk))
        self.assertEqual(records[-1].audience["chat"], value["chat"])
        for private in ("do-not-return", "provider.invalid", self.writer.username):
            self.assertNotIn(private, json.dumps(records[-1].audience))

    def test_only_custom_groups_in_workspace_and_empty_is_explicit_deny(self):
        model = self.create(access={"chat": audience(self.team, self.review), "title": NOBODY})
        config = self.client.get(self.path).json()
        self.assertEqual(config["groups"], [
            {"id": self.review.pk, "name": "Editors"}, {"id": self.team.pk, "name": "Writers"},
        ])
        self.assertEqual(config["models"], [model])
        for user in (self.writer, self.editor):
            self.assertIn(model["id"], self.listed(user))
        updated = self.update(model, access={"chat": NOBODY, "title": NOBODY, "revision": 1})
        self.assertEqual(updated["access"]["chat"], NOBODY)
        self.assertNotIn(model["id"], self.listed(self.writer))
        self.assertNotIn(model["id"], self.listed(self.editor))

    def test_invalid_audience_rolls_back_model_and_credential_changes(self):
        for value in (None, {"chat": NOBODY}, {"chat": NOBODY, "title": EVERYONE, "revision": 1},
                      {"chat": NOBODY, "title": EVERYONE, "extra": 1}):
            result = self.client.post(self.path, self.create_payload | {"access": value}, content_type="application/json")
            self.assertEqual(result.status_code, 400, result.content)
        for chat in (audience(self.foreign), audience(self.system), audience(self.team, self.team),
                     audience(self.team, everyone=True), {"allMembers": False, "groupIds": ["missing"]},
                     {"allMembers": 1, "groupIds": []}, {"all_members": True, "groupIds": []}):
            result = self.client.post(self.path, self.create_payload | {
                "access": {"chat": chat, "title": NOBODY},
            }, content_type="application/json")
            self.assertEqual(result.status_code, 400, result.content)
        self.assertFalse(ModelConfig.objects.filter(provider=self.provider).exists())
        self.assertFalse(WorkspaceModelAccess.objects.exists())
        self.assertFalse(ModelAccessEvent.objects.exists())
        model = self.create()
        self.assertEqual(self.update(model, 409, displayName="stale", access={
            "revision": 2, "chat": NOBODY, "title": NOBODY,
        }), "model_access_changed")
        self.assertEqual(ModelConfig.objects.get(provider=self.provider).pk, model["id"])
        self.assertEqual(self.client.get(self.path).json()["models"], [model])

    def test_provider_and_protocol_changes_keep_the_audience_for_the_new_revision(self):
        model = self.create(access={"chat": audience(self.team), "title": NOBODY})
        other = self.make_provider("Another")
        for update in ({"providerId": other.pk}, {"displayName": "Renamed"}, {"apiOverride": "openai-completions"}):
            changed = self.update(model, **update)
            self.assertEqual(changed["access"], model["access"])
            self.assertIn(changed["id"], self.listed(self.writer))
            self.assertNotIn(changed["id"], self.listed(self.editor))
            self.assertNotIn(model["id"], self.listed(self.writer))
            model = changed
        with patch("app_core.http.model_management.test_model_config", return_value=200) as send:
            result = self.client.post(self.path + "/" + changed["id"] + "/test", {}, content_type="application/json")
            self.assertEqual(result.status_code, 200)
            self.assertTrue(result.json()["ok"])
            sent = send.call_args.args[0]
            self.assertEqual((sent.pk, sent.provider_id, sent.resolvedApi),
                             (changed["id"], other.pk, "openai-completions"))
        self.assertEqual(ModelAccessEvent.objects.get().action, "created")

    def test_address_change_retains_each_family_and_requires_a_new_key_for_another_origin(self):
        first = self.create(access={"chat": audience(self.team), "title": NOBODY})
        second = self.create(modelName="extra")
        path = self.base + "/model-providers/" + self.provider.pk
        rotated = self.client.post(path + "/credential/rotate", {"secret": "rotated"}, content_type="application/json")
        self.assertEqual(rotated.status_code, 200)
        self.assertIn(first["id"], self.listed(self.writer))
        other = {"apiBase": "https://new.invalid/v1"}
        rejected = self.client.patch(path, other, content_type="application/json")
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(rejected.json(), {"error": "provider_api_key_required"})
        self.assertEqual(decrypt_credential_secret(ProviderCredential.objects.get().encryptedSecret), "rotated")
        previous = [first, second]
        for value in ({"apiBase": "https://provider.invalid/different"}, other | {"secret": "new-key"}):
            result = self.client.patch(path, value, content_type="application/json")
            self.assertEqual(result.status_code, 200, result.content)
            rows = self.client.get(self.path).json()["models"]
            self.assertEqual({row["modelName"]: row["access"] for row in rows},
                             {"primary": first["access"], "extra": second["access"]})
            self.assertFalse({row["id"] for row in rows} & {row["id"] for row in previous})
            self.assertEqual(set(self.listed(self.writer)), {row["id"] for row in rows})
            self.assertEqual(self.listed(self.editor), [row["id"] for row in rows if row["modelName"] == "extra"])
            previous = rows
        self.assertEqual(decrypt_credential_secret(ProviderCredential.objects.get().encryptedSecret), "new-key")

    def test_delete_last_group_revisions_both_purposes_without_fallback(self):
        chosen = {"chat": audience(self.team), "title": audience(self.team)}
        model = self.create(access=chosen)
        response = self.client.delete(self.base + "/groups/" + self.team.pk)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.client.get(self.path).json()["models"][0]["access"],
                         {"revision": 2, "chat": NOBODY, "title": NOBODY})
        self.assertNotIn(model["id"], self.listed(self.writer))
        self.assertEqual(ModelAccessEvent.objects.get(action="groupRemoved").revision, 2)

    def test_missing_policy_denies_use_and_is_not_recreated_by_revision(self):
        model = self.create()
        WorkspaceModelAccess.objects.all().delete()
        self.assertNotIn(model["id"], self.listed(self.writer))
        self.assertEqual(self.client.get(self.path).status_code, 409)
        self.assertEqual(self.update(model, 409, displayName="Changed"), "model_access_missing")
        self.assertFalse(WorkspaceModelAccess.objects.exists())
        self.assertEqual(ModelConfig.objects.get(provider=self.provider).pk, model["id"])

    def test_admin_permission_csrf_and_public_contract(self):
        model = self.create()
        path = self.path + "/" + model["id"]
        payload = {"access": {"revision": 1, "chat": NOBODY, "title": NOBODY}}
        protected = Client(enforce_csrf_checks=True)
        protected.force_login(self.owner)
        self.assertEqual(protected.patch(path, payload, content_type="application/json").status_code, 403)
        self.client.force_login(self.writer)
        self.assertEqual(self.client.get(self.path).status_code, 404)
        self.assertEqual(self.client.patch(path, payload, content_type="application/json").status_code, 404)
        self.assertIn(model["id"], self.listed(self.writer))
        spec = api.get_openapi_schema()
        schemas = spec["components"]["schemas"]
        self.assertEqual(set(schemas["Audience"]["properties"]), {"allMembers", "groupIds"})
        self.assertEqual(set(schemas["ChangeModelAccess"]["properties"]),
                         {"revision", "chat", "title"})
        for suffix, verb, ok in (("", "get", "200"), ("", "post", "201"), ("/{model_id}", "patch", "200")):
            operation = spec["paths"]["/api/workspaces/{workspace_id}/models" + suffix][verb]
            self.assertTrue({ok, "400", "403", "404", "409"} <= set(map(str, operation["responses"])))

    def test_membership_and_cross_workspace_group_scope_are_required_even_on_corrupt_data(self):
        model = self.create(access={"chat": NOBODY, "title": NOBODY})
        row = WorkspaceModelAccess.objects.get()
        row.chat_groups.add(self.foreign)
        self.foreign.members.add(self.work)
        self.assertNotIn(model["id"], self.listed(self.writer))
        self.assertEqual(self.client.get(self.path).json()["models"][0]["access"]["chat"], NOBODY)
        row.chat_groups.add(self.team)
        self.writer.is_active = False
        self.writer.save(update_fields=["is_active"])
        self.assertFalse(selectable_models(self.space.pk, self.writer.pk).filter(pk=model["id"]).exists())
