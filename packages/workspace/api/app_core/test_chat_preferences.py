"""Exercise preference reads and writes through authenticated browser requests."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.db import connections
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from jsonschema import Draft202012Validator

from api.ninja_api import api
from .migration_testing import isolated_migration_database
from .models import AgentRun, ModelConfig, SourceGrant, Workspace, WorkspaceChatPreference, WorkspaceModelAccess
from .test_workspace_chat_policy import JSON, PolicyFixture


EMPTY = {"revision": 0, "modelConfigRef": None, "thinkingMode": None, "sourceIds": None}


class PreferenceFixture(PolicyFixture):
    def setUp(self):
        super().setUp()
        self.url = self.base + "/chat-preferences"

    def change(self, status=200, **values):
        result = self.client.patch(self.url, EMPTY | values, content_type=JSON)
        self.assertEqual(result.status_code, status, result.content)
        return result.json()


class ChatPreferenceTests(PreferenceFixture, TestCase):
    def test_wire_authority_and_csrf(self):
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.user)
        token = csrf.get("/api/csrf").json()["csrfToken"]
        anon = Client()
        self.assertEqual(anon.get(self.url).status_code, 401)
        self.assertEqual(anon.patch(self.url, EMPTY, content_type=JSON).status_code, 401)
        self.assertEqual(self.client.get(self.url + "?other=1").status_code, 400)
        denied = csrf.patch(self.url, EMPTY, content_type=JSON)
        self.assertEqual(denied.status_code, 403)
        other = Workspace.objects.create(name="Other", createdBy=self.admin)
        path = f"/api/workspaces/{other.pk}/chat-preferences"
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.patch(path, EMPTY, content_type=JSON).status_code, 404)
        source = self.source(self.team)
        for bad in ({"source_ids": []}, {"sourceIds": "wrong"}, {"sourceIds": [source.pk, source.pk]},
                    {"revision": True}, {"revision": "0"}, {"revision": -1}, {"revision": 2**53},
                    {"thinkingMode": " "}, {"membershipId": self.admin_member.pk}, {"allowModelSwitch": False}):
            with self.subTest(fields=list(bad)):
                invalid = self.client.patch(self.url, EMPTY | bad, content_type=JSON)
                self.assertEqual(invalid.status_code, 400, invalid.content)
        for payload in ({"revision": 0}, {"revision": 0, "modelConfigRef": self.a.pk},
                        {"revision": 0, "thinkingMode": None}, {"sourceIds": []}):
            self.assertEqual(self.client.patch(self.url, payload, content_type=JSON).status_code, 400)
        self.assertFalse(WorkspaceChatPreference.objects.exists())
        saved = csrf.patch(self.url, EMPTY, content_type=JSON, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(saved.status_code, 200)
        read = self.client.get(self.url)
        self.assertEqual(read.json(), saved.json())
        self.assertIn("no-store", read["Cache-Control"])
        stale = self.client.patch(self.url, EMPTY, content_type=JSON)
        self.assertEqual(stale.status_code, 409)
        schema = api.get_openapi_schema()
        operations = schema["paths"]["/api/workspaces/{workspace_id}/chat-preferences"]
        wire = schema["components"]["schemas"]["ChatPreferenceChange"]
        self.assertEqual(set(wire["required"]), {"revision"})
        self.assertFalse(wire["additionalProperties"])
        for response in (read, saved, denied, invalid, stale):
            method = response.request["REQUEST_METHOD"].lower()
            description = operations[method]["responses"][response.status_code]["content"][JSON]["schema"]
            Draft202012Validator({**description, "components": schema["components"]}).validate(response.json())

    def test_distinguishes_cleared_and_inherited_across_devices_and_workspaces(self):
        source = self.source(self.team)
        self.save(self.team, modelConfigRef=self.a.pk, thinkingMode="high", sourceIds=[source.pk])
        inherited = self.client.get(self.url).json()
        self.assertEqual(inherited, EMPTY | {
            "effective": self.client.get(self.effective).json(), "unavailableSourceCount": 0, "modelUnavailable": False,
        })
        self.assertFalse(WorkspaceChatPreference.objects.exists())
        first = self.change(modelConfigRef=self.b.pk, sourceIds=[])
        self.assertEqual(first["effective"], {
            "modelConfigRef": self.b.pk, "thinkingMode": "low", "allowModelSwitch": True,
            "allowSourceSwitch": True, "sourceIds": [],
        })
        device = Client()
        device.force_login(self.user)
        self.assertEqual(device.get(self.url).json(), first)
        self.assertEqual(self.manager.get(self.url).json()["revision"], 0)
        other = Workspace.objects.create(name="Other", createdBy=self.user)
        other.members.add(self.user)
        self.assertEqual(self.client.get(f"/api/workspaces/{other.pk}/chat-preferences").json()["revision"], 0)
        self.assertEqual(self.change(409), {"error": "chat_preferences_changed"})
        restored = device.patch(self.url, EMPTY | {"revision": 1}, content_type=JSON)
        self.assertEqual(restored.json(), inherited | {"revision": 2})
        self.assertEqual(self.change(409, revision=1, sourceIds=[]), {"error": "chat_preferences_changed"})
        self.assertEqual(self.client.get(self.url).json(), restored.json())
        self.member.delete()
        self.assertFalse(WorkspaceChatPreference.objects.exists())
        self.assertEqual(self.client.get(self.url).status_code, 404)
        self.workspace.members.add(self.user)
        self.assertEqual(self.client.get(self.url).json()["revision"], 0)

    def test_locked_policy_ignores_personal_model_while_allowing_source_changes(self):
        self.change(modelConfigRef=self.b.pk, thinkingMode="high")
        self.save(self.team, modelConfigRef=self.a.pk, allowModelSwitch=False)
        locked = self.client.get(self.url).json()
        self.assertIsNone(locked["modelConfigRef"])
        self.assertIsNone(locked["thinkingMode"])
        self.assertEqual(locked["effective"], self.client.get(self.effective).json())
        self.assertFalse(locked["modelUnavailable"])
        for args in ({"modelConfigRef": self.a.pk}, {"modelConfigRef": self.b.pk}, {"thinkingMode": "high"}):
            self.assertEqual(self.change(409, revision=1, **args), {"error": "chat_preferences_invalid"})
        cleared = self.client.patch(self.url, {"revision": 1, "sourceIds": []}, content_type=JSON).json()
        self.assertEqual(cleared["effective"]["modelConfigRef"], self.a.pk)
        self.save(self.team, revision=1, modelConfigRef=self.a.pk, allowModelSwitch=True)
        self.assertEqual(self.client.get(self.url).json()["effective"], {
            "modelConfigRef": self.b.pk, "thinkingMode": "high", "allowModelSwitch": True,
            "allowSourceSwitch": True, "sourceIds": [],
        })

    def test_revoked_sources_are_counted_without_disclosing_ids(self):
        first, second = self.source(self.team), self.source(self.everyone)
        self.save(self.team, sourceIds=[first.pk, second.pk])
        self.change(sourceIds=[first.pk])
        SourceGrant.objects.filter(source=first).delete()
        explicit = self.client.get(self.url)
        self.assertNotIn(first.pk.encode(), explicit.content)
        self.assertEqual(explicit.json()["unavailableSourceCount"], 1)
        self.assertEqual(explicit.json()["sourceIds"], [])
        self.assertEqual(explicit.json()["effective"]["sourceIds"], [])
        self.change(409, revision=1, sourceIds=[first.pk, second.pk])
        inherited = self.change(revision=1)
        self.assertEqual(inherited["unavailableSourceCount"], 1)
        self.assertEqual(inherited["effective"]["sourceIds"], [second.pk])
        self.assertEqual(self.change(revision=2, sourceIds=[])["unavailableSourceCount"], 0)

    def test_interactive_submission_and_preferences_share_the_only_authorized_model(self):
        self.assertIsNone(self.client.get(self.url).json()["effective"]["modelConfigRef"])
        self.assertEqual(self.submit("ambiguous").json(), {"error": "request_invalid"})
        WorkspaceModelAccess.objects.filter(family_id=self.b.familyId).update(chat_all_members=False)
        inherited = self.client.get(self.url).json()
        self.assertIsNone(inherited["modelConfigRef"])
        self.assertEqual(inherited["effective"]["modelConfigRef"], self.a.pk)
        accepted = self.submit("sole", useDefaultSources=True)
        self.assertEqual(accepted.status_code, 202, accepted.content)
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.assertEqual((run.modelConfig_id, run.thinkingMode), (self.a.pk, "low"))

    def test_diagnostic_model_requires_explicit_selection_and_remains_subject_to_locks(self):
        WorkspaceModelAccess.objects.filter(workspace=self.workspace).update(chat_all_members=False)
        catalog = self.client.get(f"/api/models?workspaceId={self.workspace.pk}").json()
        self.assertEqual([item["id"] for item in catalog["models"]], [self.model.pk])
        self.assertIsNone(self.client.get(self.url).json()["effective"]["modelConfigRef"])
        self.assertEqual(self.submit("implicit-diagnostic").json(), {"error": "request_invalid"})
        self.save(self.team, expect=409, modelConfigRef=self.model.pk)
        self.change(409, modelConfigRef=self.a.pk)

        choice = {"modelConfigRef": self.model.pk, "thinkingMode": None}
        saved = self.client.patch(self.url, {"revision": 0, **choice}, content_type=JSON)
        self.assertEqual(saved.status_code, 200, saved.content)
        restored = self.client.get(self.url).json()
        self.assertEqual(restored["modelConfigRef"], self.model.pk)
        self.assertEqual(restored["effective"]["modelConfigRef"], self.model.pk)
        submitted = self.submit("diagnostic", **choice)
        self.assertEqual(submitted.status_code, 202, submitted.content)
        self.assertEqual(AgentRun.objects.get(pk=submitted.json()["agentRunId"]).modelConfig_id, self.model.pk)

        WorkspaceModelAccess.objects.filter(family_id=self.a.familyId).update(chat_all_members=True)
        self.save(self.team, modelConfigRef=self.a.pk, allowModelSwitch=False)
        self.assertEqual(self.client.get(self.url).json()["effective"]["modelConfigRef"], self.a.pk)
        self.change(409, revision=1, **choice)
        self.assertEqual(self.submit("locked", **choice).json(), {"error": "chat_policy_locked"})

        self.save(self.team, revision=1)
        ModelConfig.objects.filter(pk=self.model.pk).update(enabled=False)
        unavailable = self.client.get(self.url).json()
        self.assertTrue(unavailable["modelUnavailable"])
        self.assertIsNone(unavailable["effective"]["modelConfigRef"])
        self.change(409, revision=1, **choice)

    def test_model_permissions_cannot_be_extended_or_silently_replaced(self):
        self.assertIsNone(self.client.get(self.url).json()["effective"]["modelConfigRef"])
        self.change(409, modelConfigRef="missing")
        self.change(409, modelConfigRef=self.a.pk, thinkingMode="unsupported")
        self.change(409, thinkingMode="high")
        self.change(modelConfigRef=self.a.pk, thinkingMode="high")
        WorkspaceModelAccess.objects.filter(family_id=self.a.familyId).update(chat_all_members=False)
        self.save(self.team, modelConfigRef=self.b.pk)
        stale = self.client.get(self.url)
        self.assertNotIn(self.a.pk.encode(), stale.content)
        self.assertTrue(stale.json()["modelUnavailable"])
        self.assertIsNone(stale.json()["effective"]["modelConfigRef"])
        self.assertIsNone(stale.json()["effective"]["thinkingMode"])
        self.change(409, revision=1, modelConfigRef=self.a.pk)
        for revision, ids in ((1, []), (2, None)):
            response = self.client.patch(self.url, {"revision": revision, "sourceIds": ids}, content_type=JSON)
            self.assertTrue(response.json()["modelUnavailable"])
            self.assertIsNone(response.json()["effective"]["modelConfigRef"])
        self.assertEqual(self.change(revision=3)["effective"]["modelConfigRef"], self.b.pk)
        self.save(self.team, revision=1)
        sole = self.client.get(self.url).json()
        self.assertEqual(sole["effective"]["modelConfigRef"], self.b.pk)
        self.assertIsNone(sole["modelConfigRef"])

    def test_current_model_family_and_mode_survive_only_compatible_revisions(self):
        self.change(modelConfigRef=self.a.pk, thinkingMode="high")
        ModelConfig.objects.filter(pk=self.a.pk).update(isCurrent=False, enabled=False)
        current = ModelConfig.objects.create(
            provider=self.provider, familyId=self.a.familyId, revision=2, modelName=self.a.modelName,
            thinkingModes=["low"], thinkingMode="low",
        )
        changed = self.client.get(self.url).json()
        self.assertEqual(changed["modelConfigRef"], current.pk)
        self.assertIsNone(changed["thinkingMode"])
        self.assertEqual(changed["effective"]["thinkingMode"], "low")
        ModelConfig.objects.filter(pk=current.pk).update(isCurrent=False, enabled=False)
        ModelConfig.objects.create(provider=self.provider, modelName=self.a.modelName)
        self.assertTrue(self.client.get(self.url).json()["modelUnavailable"])

    def test_broken_adjustable_target_can_be_replaced_but_lock_blocks(self):
        self.save(self.team, modelConfigRef=self.a.pk)
        ModelConfig.objects.filter(pk=self.a.pk).update(enabled=False)
        self.assertTrue(self.client.get(self.url).json()["modelUnavailable"])
        self.assertFalse(self.change(modelConfigRef=self.b.pk)["modelUnavailable"])
        self.save(self.team, revision=1, modelConfigRef=self.b.pk, allowModelSwitch=False)
        ModelConfig.objects.filter(pk=self.b.pk).update(enabled=False)
        self.assertEqual(self.client.get(self.url).status_code, 409)
        self.assertEqual(self.change(409, revision=1), {"error": "chat_policy_unavailable"})


    def test_source_lock_overrides_private_choices_without_losing_them(self):
        source = self.source(self.team)
        self.change(sourceIds=[])
        self.save(self.team, sourceIds=[source.pk], allowSourceSwitch=False)
        locked = self.client.get(self.url).json()
        self.assertIsNone(locked["sourceIds"])
        self.assertEqual(locked["effective"]["sourceIds"], [source.pk])
        self.assertFalse(locked["effective"]["allowSourceSwitch"])
        self.assertTrue(locked["effective"]["allowModelSwitch"])
        for ids in ([], None, [source.pk]):
            blocked = self.client.patch(self.url, {"revision": 1, "sourceIds": ids}, content_type=JSON)
            self.assertEqual(blocked.status_code, 409)
            self.assertEqual(blocked.json(), {"error": "chat_preferences_invalid"})
        model = self.client.patch(self.url, {
            "revision": 1, "modelConfigRef": self.a.pk, "thinkingMode": "high",
        }, content_type=JSON)
        self.assertEqual(model.status_code, 200)
        self.assertEqual(model.json()["effective"]["sourceIds"], [source.pk])
        self.save(self.team, revision=1, sourceIds=[source.pk], allowSourceSwitch=True)
        restored = self.client.get(self.url).json()
        self.assertEqual((restored["revision"], restored["effective"]["sourceIds"]), (2, []))
        self.assertEqual(restored["effective"]["modelConfigRef"], self.a.pk)

    def test_workspace_lock_inheritance_and_overlap_conflicts(self):
        first, other = self.source(self.everyone), self.source(self.review)
        self.assertEqual(self.save(self.team, expect=409, allowSourceSwitch=False)["issues"][0]["code"], "sources_required")
        self.save(self.everyone, sourceIds=[first.pk])
        self.save(self.team, allowSourceSwitch=False)
        self.review.members.add(self.member)
        conflict = self.save(self.review, expect=409, sourceIds=[other.pk], allowSourceSwitch=False)
        self.assertEqual(conflict["issues"][0]["code"], "source_lock_conflict")
        self.save(self.review, sourceIds=[other.pk], allowSourceSwitch=True, priority=8)
        effective = self.client.get(self.url).json()["effective"]
        self.assertEqual(effective["sourceIds"], [first.pk])
        self.assertFalse(effective["allowSourceSwitch"])
        self.save(self.review, revision=1)
        self.save(self.everyone, revision=1, sourceIds=[first.pk], allowSourceSwitch=False)
        for values in ({"allowSourceSwitch": True}, {"sourceIds": []}):
            self.save(self.team, revision=1, expect=409, **values)


class ChatPreferenceRaceTests(PreferenceFixture, TransactionTestCase):
    serialized_rollback = True

    def test_only_one_device_can_write_each_revision(self):
        devices = [Client(), Client()]
        for device in devices:
            device.force_login(self.user)
        for revision in (0, 1):
            barrier = Barrier(2)

            def write(device):
                try:
                    barrier.wait(timeout=10)
                    result = device.patch(self.url, EMPTY | {"revision": revision}, content_type=JSON)
                    return result.status_code
                finally:
                    connections.close_all()

            with ThreadPoolExecutor(max_workers=2) as pool:
                self.assertCountEqual(pool.map(write, devices), [200, 409])
            self.assertEqual(self.client.get(self.url).json()["revision"], revision + 1)


class ChatPreferenceMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_upgrade_preserves_membership_and_policy_without_importing_preferences(self):
        previous = [("app_core", "0091_workspace_chat_policy")]
        current = [("app_core", "0093_chat_source_switch")]
        with isolated_migration_database(previous) as db:
            alias = db.alias
            old = MigrationExecutor(db).loader.project_state(previous).apps
            user = old.get_model("auth", "User").objects.using(alias).create(username="member")
            space = old.get_model("app_core", "Workspace").objects.using(alias).create(name="Team", createdBy_id=user.pk)
            member = old.get_model("app_core", "WorkspaceMembership").objects.using(alias).create(
                workspace_id=space.pk, user_id=user.pk, role="member")
            group = old.get_model("app_core", "WorkspaceGroup").objects.using(alias).create(
                workspace_id=space.pk, createdBy_id=user.pk, name="All", kind="all_members")
            old.get_model("app_core", "WorkspaceChatPolicy").objects.using(alias).create(
                group_id=group.pk, revision=3, source_ids=[])
            MigrationExecutor(db).migrate(current)
            new = MigrationExecutor(db).loader.project_state(current).apps
            self.assertFalse(new.get_model("app_core", "WorkspaceChatPreference").objects.using(alias).exists())
            self.assertTrue(new.get_model("app_core", "WorkspaceMembership").objects.using(alias).filter(pk=member.pk).exists())
            policy = new.get_model("app_core", "WorkspaceChatPolicy").objects.using(alias).get(pk=group.pk)
            self.assertEqual((policy.revision, policy.source_ids, policy.allow_source_switch), (3, [], None))
