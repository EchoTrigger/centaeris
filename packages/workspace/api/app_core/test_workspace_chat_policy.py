"""Exercise the API, conflict checks and immutable per-turn chat bindings."""
import time
import uuid
from unittest.mock import patch

from django.contrib.auth.models import User
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone
from jsonschema import Draft202012Validator

from api.ninja_api import api
from .agent_run_api_credentials import create_credential
from .credentials import encrypt_credential_secret
from .migration_testing import isolated_migration_database
from .models import (
    AgentRun, Issue, ModelConfig, ModelProvider, ProviderCredential, Session, Source, SourceGrant,
    Workspace, WorkspaceChatPolicy, WorkspaceChatPolicyEvent, WorkspaceGroup, WorkspaceMembership,
    WorkspaceModelAccess, new_source_id,
)
from .shared_source_scope import shared_source_ids_for_run
from .test_hosted_operations import OperationFixture, PROFILE
from .testing import release_simulated_run


EMPTY = {
    "revision": 0, "priority": 0, "modelConfigRef": None,
    "allowModelSwitch": None, "allowSourceSwitch": None, "thinkingMode": None, "sourceIds": None,
}
JSON = "application/json"


class PolicyFixture(OperationFixture):
    def setUp(self):
        super().setUp()
        self.admin = User.objects.create_user(username="policy-admin")
        self.admin_member = WorkspaceMembership.objects.create(workspace=self.workspace, user=self.admin, role="admin")
        self.manager = Client()
        self.manager.force_login(self.admin)
        self.member = self.workspace.memberships.get(user=self.user)
        self.everyone = self.group("All", kind="all_members")
        self.team = self.group("Team")
        self.team.members.add(self.member)
        self.review = self.group("Review")
        self.provider = ModelProvider.objects.create(
            workspace=self.workspace, displayName="Models", api="openai-responses", apiBase="https://models.invalid/v1",
        )
        ProviderCredential.objects.create(
            provider=self.provider, displayName="Key", encryptedSecret=encrypt_credential_secret("private-fixture"),
            createdBy=self.admin, updatedBy=self.admin,
        )
        self.a, self.b = [ModelConfig.objects.create(
            provider=self.provider, modelName=name, thinkingMode="low", thinkingModes=["low", "high"],
        ) for name in ("A", "B")]
        self.base = f"/api/workspaces/{self.workspace.pk}"
        self.effective = self.base + "/chat-policy"

    def group(self, name, kind="custom"):
        return WorkspaceGroup.objects.create(workspace=self.workspace, name=name, kind=kind, createdBy=self.admin)

    def path(self, group):
        return f"{self.base}/groups/{group.pk}/chat-policy"

    def source(self, group):
        source = Source.objects.create(
            workspace=self.workspace, sourceType="fileTree", name=group.name, status="ready", createdBy=self.admin,
        )
        SourceGrant.objects.create(
            workspace=self.workspace, source=source, workspaceGroup=group, accessLevel="read", createdBy=self.admin,
        )
        return source

    def save(self, group, *, expect=200, **values):
        result = self.manager.put(self.path(group), EMPTY | values, content_type=JSON)
        self.assertEqual(result.status_code, expect, result.content)
        return result.json()

    def submit(self, identity, url=None, **values):
        return self.client.post(url or self.submit_url, {"operationId": identity, "text": "hello", **values}, content_type=JSON)


class ChatPolicyRepairTests(PolicyFixture, TestCase):
    def repair_pair(self, first, second, **clear):
        for group in (first, second):
            self.save(group, modelConfigRef=self.a.pk, allowModelSwitch=False)
        self.assertEqual(self.manager.delete(f"{self.base}/models/{self.a.pk}").status_code, 204)
        self.save(first, expect=409, revision=1, modelConfigRef=self.b.pk, allowModelSwitch=False)
        self.save(first, expect=409, revision=1, sourceIds=[new_source_id()])
        result = self.save(first, revision=1, **clear)
        self.assertEqual(result["issues"], [{"code": "model_unavailable", "groupIds": [second.pk]}])
        self.assertEqual(result["policy"]["revision"], 2)
        self.assertEqual(self.client.get(self.effective).status_code, 409)
        self.assertEqual(self.submit("repair", modelConfigRef=self.b.pk).json(), {"error": "chat_policy_unavailable"})
        self.assertFalse(Session.objects.exists())
        self.save(second, revision=1, modelConfigRef=self.b.pk, allowModelSwitch=False)
        self.assertEqual(self.submit("repair").status_code, 202)
        self.assertEqual(AgentRun.objects.get().modelConfig_id, self.b.pk)

    def test_clear_workspace_lock_while_custom_lock_needs_repair(self):
        self.repair_pair(self.everyone, self.team, allowModelSwitch=True)

    def test_clear_custom_lock_while_workspace_lock_needs_repair(self):
        self.repair_pair(self.team, self.everyone)

    def test_clear_one_of_two_overlapping_custom_locks(self):
        self.review.members.add(self.member)
        self.repair_pair(self.team, self.review)

    def test_cannot_remove_workspace_target_while_effort_depends_on_it(self):
        self.save(self.everyone, modelConfigRef=self.a.pk)
        self.save(self.team, thinkingMode="high")
        self.assertEqual(self.manager.delete(f"{self.base}/models/{self.a.pk}").status_code, 204)
        result = self.save(self.everyone, revision=1, expect=409)
        self.assertEqual(result["issues"], [{"code": "model_required", "groupIds": [self.team.pk]}])
        self.save(self.team, revision=1)
        self.save(self.everyone, revision=1)
        self.assertEqual(self.client.get(self.effective).status_code, 200)

    def test_effort_requires_a_configured_model_even_when_one_choice_is_available(self):
        access = WorkspaceModelAccess.objects.get(family_id=self.b.familyId)
        access.chat_all_members = False
        access.save()
        access.chat_groups.add(self.team)
        for group in (self.everyone, self.review):
            path = self.path(group)
            draft = EMPTY | {"thinkingMode": "high"}
            expected = [{"code": "model_required", "groupIds": [group.pk]}]
            with self.subTest(group=group.name):
                preview = self.manager.post(path + "/preview", draft, content_type=JSON).json()
                self.assertEqual(preview["issues"], expected)
                self.assertIsNone(preview["effective"]["modelConfigRef"])
                self.assertEqual(self.save(group, expect=409, **draft)["issues"], expected)
        self.assertFalse(WorkspaceChatPolicy.objects.exists())
        self.assertEqual(self.submit("choose-a", modelConfigRef=self.a.pk).status_code, 202)
        self.assertEqual(self.submit("choose-b", modelConfigRef=self.b.pk).status_code, 202)
        self.save(self.review, modelConfigRef=self.a.pk, thinkingMode="high")
        self.assertFalse(self.save(self.everyone, allowModelSwitch=True)["issues"])

    def test_inherited_target_is_explicit_current_and_authorized(self):
        self.review.members.add(self.member)
        baseline = self.save(self.everyone, modelConfigRef=self.a.pk)
        self.assertIsNone(baseline["inheritedModelConfigRef"])
        team = self.save(self.team, thinkingMode="high")
        self.assertEqual(team["inheritedModelConfigRef"], self.a.pk)
        self.save(self.review, priority=1, modelConfigRef=self.b.pk)
        draft = EMPTY | {"revision": 1, "thinkingMode": "high", "membershipId": self.member.pk}
        preview = self.manager.post(self.path(self.team) + "/preview", draft, content_type=JSON).json()
        self.assertFalse(preview["issues"])
        self.assertEqual(preview["inheritedModelConfigRef"], self.a.pk)
        self.assertEqual(preview["effective"]["modelConfigRef"], self.b.pk)
        self.assertEqual(preview["effective"]["thinkingMode"], "high")
        self.assertEqual(self.client.get(self.effective).json(), preview["effective"])
        self.assertNotIn("inheritedModelConfigRef", self.client.get(self.effective).json())
        self.save(self.everyone, revision=1, modelConfigRef=self.a.pk, allowModelSwitch=True)
        WorkspaceModelAccess.objects.filter(family_id=self.a.familyId).update(chat_all_members=False)
        self.assertIsNone(self.manager.get(self.path(self.team)).json()["inheritedModelConfigRef"])
        response = self.manager.post(self.path(self.team) + "/preview", draft, content_type=JSON)
        self.assertIsNone(response.json()["inheritedModelConfigRef"])
        self.assertNotIn(self.a.pk.encode(), response.content)


class WorkspaceChatPolicyTests(PolicyFixture, TestCase):
    def test_authority_strict_wire_csrf_and_documented_responses(self):
        path = self.path(self.team)
        anon = Client()
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.admin)
        token = csrf.get("/api/csrf").json()["csrfToken"]
        self.assertEqual(anon.get(path).status_code, 401)
        self.assertEqual(self.client.get(path).status_code, 404)
        self.assertEqual(self.client.put(path, EMPTY, content_type=JSON).status_code, 404)
        self.assertEqual(self.client.post(path + "/preview", EMPTY, content_type=JSON).status_code, 404)
        self.assertEqual(self.manager.get(path + "?extra=1").status_code, 400)
        denied = csrf.put(path, EMPTY, content_type=JSON)
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(csrf.post(path + "/preview", EMPTY, content_type=JSON).status_code, 403)
        for changes in ({"allow_model_switch": True}, {"allowModelSwitch": 1}, {"priority": True},
                        {"revision": "0"}, {"priority": -1}, {"thinkingMode": " "}, {"membershipId": self.member.pk}):
            with self.subTest(changes=changes):
                invalid = self.manager.put(path, EMPTY | changes, content_type=JSON)
                self.assertEqual(invalid.status_code, 400, invalid.content)
        self.assertFalse(WorkspaceChatPolicy.objects.exists())
        response = csrf.put(path, EMPTY | {"modelConfigRef": self.a.pk}, content_type=JSON, HTTP_X_CSRFTOKEN=token)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn(b"models.invalid", response.content)
        self.assertNotIn(b"private-fixture", response.content)
        conflict = self.manager.put(path, EMPTY, content_type=JSON)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json(), {"error": "chat_policy_changed", "issues": []})
        schema = api.get_openapi_schema()
        base = "/api/workspaces/{workspace_id}/groups/{group_id}/chat-policy"
        operation = schema["paths"][base]["put"]
        for result in (response, denied, invalid, conflict):
            description = operation["responses"][result.status_code]["content"][JSON]["schema"]
            Draft202012Validator({**description, "components": schema["components"]}).validate(result.json())
        for method, suffix in (("get", ""), ("post", "/preview")):
            self.assertTrue({200, 400, 401, 403, 404} <= schema["paths"][base + suffix][method]["responses"].keys())
        wire = schema["components"]["schemas"]["ChatPolicy"]
        self.assertEqual(set(wire["required"]), set(EMPTY))
        self.assertFalse(wire["additionalProperties"])

    def test_priority_limits_apply_to_previews_and_saves_without_clamping_existing_values(self):
        path = self.path(self.team)
        WorkspaceChatPolicy.objects.create(group=self.team, revision=1, priority=125)
        self.assertEqual(self.manager.get(path).json()["policy"]["priority"], 125)
        draft = EMPTY | {"revision": 1}
        for priority in (-1, 0.5, 101):
            with self.subTest(priority=priority):
                data = draft | {"priority": priority}
                self.assertEqual(self.manager.post(path + "/preview", data, content_type=JSON).status_code, 400)
                self.assertEqual(self.manager.put(path, data, content_type=JSON).status_code, 400)
        self.assertEqual(self.manager.get(path).json()["policy"]["priority"], 125)
        for revision, priority in ((1, 100), (2, 0)):
            data = draft | {"revision": revision, "priority": priority}
            preview = self.manager.post(path + "/preview", data, content_type=JSON)
            self.assertEqual(preview.json()["policy"]["priority"], priority)
            self.assertEqual(self.save(self.team, **data)["policy"]["priority"], priority)

    def test_group_grants_not_admin_privileges_determine_choices(self):
        access = WorkspaceModelAccess.objects.get(family_id=self.a.familyId)
        access.chat_all_members = False
        access.save()
        access.chat_groups.add(self.team)
        source = self.source(self.team)
        everyone = self.manager.get(self.path(self.everyone)).json()
        self.assertEqual(everyone["policy"], EMPTY)
        self.assertEqual([item["id"] for item in everyone["models"]], [self.b.pk])
        self.assertEqual(everyone["sources"], [])
        for group in (self.everyone, self.review):
            result = self.save(group, expect=409, modelConfigRef=self.a.pk, sourceIds=[source.pk])
            self.assertEqual({issue["code"] for issue in result["issues"]}, {"model_unavailable", "source_unavailable"})
        other = Workspace.objects.create(name="Other", createdBy=self.admin)
        foreign = WorkspaceGroup.objects.create(workspace=other, name="Foreign", createdBy=self.admin)
        self.assertEqual(self.manager.get(self.path(foreign)).status_code, 404)
        self.save(self.team, expect=409, modelConfigRef=self.model.pk)
        self.save(self.team, expect=409, sourceIds=[new_source_id()])
        result = self.save(self.team, modelConfigRef=self.a.pk, sourceIds=[source.pk])
        self.assertEqual(result["policy"]["revision"], 1)
        self.assertEqual(result["effective"], self.client.get(self.effective).json())
        self.assertEqual(WorkspaceChatPolicyEvent.objects.get().policy, result["policy"])
        self.assertEqual(SourceGrant.objects.count(), 1)
        self.assertEqual(set(access.chat_groups.all()), {self.team})

    def test_inheritance_priority_preview_and_conflicts_include_only_active_overlaps(self):
        self.review.members.add(self.member)
        shared = self.source(self.everyone)
        source = self.source(self.team)
        self.save(self.everyone, modelConfigRef=self.a.pk, thinkingMode="high", sourceIds=[shared.pk])
        team = self.save(self.team, priority=5, modelConfigRef=self.b.pk, sourceIds=[source.pk])
        self.assertEqual(team["effective"], {
            "modelConfigRef": self.b.pk, "thinkingMode": "high", "allowModelSwitch": True,
            "allowSourceSwitch": True, "sourceIds": [source.pk],
        })
        draft = EMPTY | {"priority": 5, "modelConfigRef": self.a.pk, "sourceIds": []}
        path = self.path(self.review)
        preview = self.manager.post(path + "/preview", draft, content_type=JSON)
        self.assertEqual(preview.status_code, 200, preview.content)
        issues = preview.json()["issues"]
        self.assertEqual([item["code"] for item in issues], ["model_conflict", "sources_conflict"])
        for issue in issues:
            self.assertCountEqual(issue["groupIds"], [self.team.pk, self.review.pk])
        self.assertEqual(self.save(self.review, expect=409, **draft)["issues"], issues)
        self.assertEqual(self.manager.get(path).json()["policy"], EMPTY)
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 2)
        draft["priority"] = 4
        preview = self.manager.post(path + "/preview", draft | {"membershipId": self.member.pk}, content_type=JSON)
        self.assertEqual(preview.json()["effective"], team["effective"])
        self.assertEqual(preview.json()["sources"], [{"id": source.pk, "name": source.name}])
        for invalid in (self.admin_member.pk, "missing"):
            self.assertEqual(self.manager.post(path + "/preview", draft | {"membershipId": invalid}, content_type=JSON).status_code, 404)
        draft["priority"] = 6
        saved = self.save(self.review, **draft)
        self.assertEqual(self.client.get(self.effective).json(), saved["effective"])
        self.assertEqual(saved["effective"]["sourceIds"], [])
        self.user.is_active = False
        self.user.save()
        self.assertEqual(self.manager.post(path + "/preview", saved["policy"] | {
            "membershipId": self.member.pk,
        }, content_type=JSON).status_code, 404)

    def test_incompatible_locks_and_invalid_mode_keep_the_last_revision(self):
        self.review.members.add(self.member)
        self.save(self.everyone, expect=409, priority=1)
        self.save(self.team, expect=409, allowModelSwitch=False)
        self.save(self.team, expect=409, modelConfigRef=self.a.pk, thinkingMode="unsupported")
        locked = self.save(self.team, allowModelSwitch=False, modelConfigRef=self.a.pk, thinkingMode="high")
        for changes in ({"modelConfigRef": self.b.pk}, {"modelConfigRef": self.a.pk, "thinkingMode": "low"}):
            rejected = self.save(self.review, expect=409, priority=10, allowModelSwitch=False, **changes)
            self.assertEqual(rejected["issues"][0]["code"], "lock_conflict")
        self.save(self.review, priority=10, modelConfigRef=self.b.pk)
        self.assertEqual(self.client.get(self.effective).json(), locked["effective"])
        self.assertEqual(self.save(self.everyone, expect=409, allowModelSwitch=False,
                                   modelConfigRef=self.b.pk)["error"], "chat_policy_invalid")
        self.assertEqual(self.manager.get(self.path(self.team)).json()["policy"], locked["policy"])

    def test_workspace_lock_can_be_inherited_but_not_lifted_by_a_custom_group(self):
        self.save(self.everyone, modelConfigRef=self.a.pk, thinkingMode="high", allowModelSwitch=False)
        for change in ({"allowModelSwitch": True}, {"modelConfigRef": self.b.pk}, {"thinkingMode": "low"}):
            conflict = self.save(self.team, expect=409, **change)
            self.assertEqual(conflict["issues"][0]["code"], "lock_conflict")
        inherited = self.save(self.team, sourceIds=[], allowModelSwitch=False)
        self.assertEqual(inherited["effective"], {
            "modelConfigRef": self.a.pk, "allowModelSwitch": False, "allowSourceSwitch": True,
            "thinkingMode": "high", "sourceIds": [],
        })
        self.assertEqual(self.client.get(self.effective).json(), inherited["effective"])
        self.save(self.everyone, revision=1, modelConfigRef=self.a.pk, thinkingMode="high")
        self.review.members.add(self.member)
        self.save(self.team, revision=1, thinkingMode="low", allowModelSwitch=False)
        conflict = self.save(self.review, expect=409, thinkingMode="high", allowModelSwitch=True)
        self.assertEqual({issue["code"] for issue in conflict["issues"]}, {"switch_conflict", "thinking_mode_conflict"})
        deleted = self.manager.delete(f"{self.base}/groups/{self.team.pk}")
        self.assertEqual(deleted.status_code, 200, deleted.content)
        self.assertFalse(WorkspaceChatPolicy.objects.filter(group_id=self.team.pk).exists())
        self.assertEqual(WorkspaceChatPolicyEvent.objects.filter(group_id=self.team.pk).count(), 2)
        self.assertTrue(self.client.get(self.effective).json()["allowModelSwitch"])

    def test_member_added_after_publication_fails_closed_until_conflict_is_resolved(self):
        self.save(self.team, modelConfigRef=self.a.pk)
        self.save(self.review, modelConfigRef=self.b.pk)
        self.review.members.add(self.member)
        blocked = self.client.get(self.effective)
        self.assertEqual((blocked.status_code, blocked.json()), (409, {"error": "chat_policy_unavailable"}))
        self.assertEqual(self.post().json(), {"error": "chat_policy_unavailable"})
        self.assertFalse(Session.objects.exists())
        self.save(self.review, revision=1, priority=1, modelConfigRef=self.b.pk)
        self.assertEqual(self.client.get(self.effective).json()["modelConfigRef"], self.b.pk)


class WorkspaceChatSubmissionTests(PolicyFixture, TransactionTestCase):
    serialized_rollback = True

    def test_adjustable_inheritance_follows_current_policy_but_replay_and_explicit_choices_do_not(self):
        first_source, second_source = self.source(self.team), self.source(self.everyone)
        self.save(self.team, modelConfigRef=self.a.pk, thinkingMode="high", sourceIds=[first_source.pk])
        first = self.submit("first", useDefaultSources=True)
        self.assertEqual(first.status_code, 202, first.content)
        run = AgentRun.objects.get(pk=first.json()["agentRunId"])
        self.assertEqual((run.modelConfig_id, run.thinkingMode), (self.a.pk, "high"))
        self.save(self.team, revision=1, modelConfigRef=self.b.pk, thinkingMode="low", sourceIds=[second_source.pk])
        self.assertEqual(self.submit("first", useDefaultSources=True).json(), first.json())
        run.refresh_from_db()
        self.assertEqual((run.modelConfig_id, run.thinkingMode), (self.a.pk, "high"))
        release_simulated_run(self, run)
        url = f"{self.create_url}/{run.session_id}/messages"
        second = self.submit("second", url=url, useDefaultSources=True)
        self.assertEqual(second.status_code, 202, second.content)
        next_run = AgentRun.objects.get(pk=second.json()["agentRunId"])
        self.assertEqual((next_run.modelConfig_id, next_run.thinkingMode), (self.b.pk, "low"))
        self.assertEqual(list(shared_source_ids_for_run(next_run)), [second_source.pk])
        release_simulated_run(self, next_run)
        third = self.submit("third", url=url, modelConfigRef=self.a.pk, thinkingMode="high", sourceIds=[first_source.pk])
        self.assertEqual(third.status_code, 202, third.content)
        explicit = AgentRun.objects.get(pk=third.json()["agentRunId"])
        self.assertEqual((explicit.modelConfig_id, explicit.thinkingMode), (self.a.pk, "high"))
        self.assertEqual(list(shared_source_ids_for_run(explicit)), [first_source.pk])

    def test_locks_rechecked_at_acceptance_and_each_turn_without_rebinding_retries(self):
        self.save(self.team, modelConfigRef=self.a.pk, allowModelSwitch=False, thinkingMode="high")
        for values in ({"modelConfigRef": self.b.pk}, {"thinkingMode": "low"}):
            rejected = self.submit("first", **values)
            self.assertEqual((rejected.status_code, rejected.json()), (400, {"error": "chat_policy_locked"}))
        self.profile.assert_not_called()
        first = self.submit("first")
        self.assertEqual(first.status_code, 202, first.content)
        run = AgentRun.objects.get(pk=first.json()["agentRunId"])
        self.assertEqual((run.modelConfig_id, run.thinkingMode), (self.a.pk, "high"))
        frozen = run.authorization.payload
        self.save(self.team, revision=1, modelConfigRef=self.b.pk, allowModelSwitch=False)
        self.assertEqual(self.submit("first").json(), first.json())
        self.assertEqual(self.submit("first", modelConfigRef=self.b.pk).status_code, 409)
        release_simulated_run(self, run)
        second = self.submit("second", url=f"{self.create_url}/{run.session_id}/messages")
        self.assertEqual(second.status_code, 202, second.content)
        current = AgentRun.objects.get(pk=second.json()["agentRunId"])
        self.assertEqual((current.modelConfig_id, current.thinkingMode), (self.b.pk, "low"))
        run.refresh_from_db()
        self.assertEqual(run.authorization.payload, frozen)
        self.assertEqual(self.schedule.call_count, 2)
        WorkspaceModelAccess.objects.filter(family_id=self.a.familyId).update(chat_all_members=False)
        self.assertEqual(self.submit("first").json(), {"error": "operation_not_found"})
        self.assertEqual(self.query(operation_id="first").status_code, 404)

    def test_policy_changed_while_loading_execution_profile_cannot_be_bypassed(self):
        def lock():
            self.save(self.team, modelConfigRef=self.a.pk, allowModelSwitch=False)
            return PROFILE

        self.profile.side_effect = lock
        self.assertEqual(self.post(modelConfigRef=self.b.pk).json(), {"error": "chat_policy_locked"})
        self.assertFalse(Session.objects.exists())
        self.schedule.assert_not_called()

    def test_unlocked_defaults_and_model_revisions_never_fall_back_from_a_retired_target(self):
        self.assertEqual(self.submit("no-policy").status_code, 400)
        self.save(self.team, modelConfigRef=self.a.pk, thinkingMode="high")
        chosen = self.submit("explicit", modelConfigRef=self.b.pk)
        self.assertEqual(chosen.status_code, 202, chosen.content)
        self.assertEqual(AgentRun.objects.get().thinkingMode, "low")
        provider = ModelProvider.objects.create(
            workspace=self.workspace, displayName="New", api="openai-completions", apiBase="https://new.invalid/v1",
        )
        ProviderCredential.objects.create(
            provider=provider, displayName="New", encryptedSecret=encrypt_credential_secret("fixture"),
            createdBy=self.admin, updatedBy=self.admin,
        )
        updated = self.manager.patch(f"{self.base}/models/{self.a.pk}", {"providerId": provider.pk}, content_type=JSON)
        self.assertEqual(updated.status_code, 200, updated.content)
        newer = ModelConfig.objects.get(pk=updated.json()["model"]["id"])
        self.assertEqual((newer.familyId, newer.provider_id), (self.a.familyId, provider.pk))
        self.assertEqual(self.client.get(self.effective).json()["modelConfigRef"], newer.pk)
        self.save(self.team, expect=409, revision=1, modelConfigRef=self.a.pk)
        accepted = self.submit("current")
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.assertEqual((run.modelConfig_id, run.thinkingMode), (newer.pk, "high"))
        ModelConfig.objects.filter(pk=newer.pk).update(isCurrent=False, enabled=False)
        ModelConfig.objects.create(provider=provider, modelName="A", thinkingModes=["low", "high"])
        self.assertEqual(self.submit("stale").json(), {"error": "chat_policy_unavailable"})
        self.assertEqual(self.submit("override", modelConfigRef=self.b.pk).status_code, 202)
        self.save(self.team, revision=1, modelConfigRef=self.b.pk, allowModelSwitch=False)
        WorkspaceModelAccess.objects.filter(family_id=self.b.familyId).update(chat_all_members=False)
        self.assertEqual(self.submit("revoked").json(), {"error": "chat_policy_unavailable"})

    def test_limits_explicit_empty_and_deleted_optional_sources(self):
        choices = [self.source(self.team).pk for _ in range(16)]
        for invalid in ([choices[0]] * 2, choices + [new_source_id()]):
            self.save(self.team, expect=400, sourceIds=invalid)
        result = self.save(self.team, modelConfigRef=self.a.pk, sourceIds=choices)
        self.assertEqual(result["effective"]["sourceIds"], sorted(choices))
        for identity, data in (("old", {}), ("clear", {"sourceIds": []})):
            receipt = self.submit(identity, **data)
            self.assertEqual(shared_source_ids_for_run(AgentRun.objects.get(pk=receipt.json()["agentRunId"])), ())
        inherited = self.submit("inherit", useDefaultSources=True)
        self.assertEqual(inherited.status_code, 202, inherited.content)
        run = AgentRun.objects.get(pk=inherited.json()["agentRunId"])
        self.assertEqual(shared_source_ids_for_run(run), tuple(sorted(choices)))
        self.assertEqual(self.submit("inherit", sourceIds=[]).status_code, 409)
        for invalid in ({"useDefaultSources": True, "sourceIds": []}, {"useDefaultSources": "true"},
                        {"useDefaultSources": True, "sourceIds": choices}, {"use_default_sources": True}):
            self.assertEqual(self.submit("bad", **invalid).status_code, 400)
        SourceGrant.objects.filter(source_id=choices[0]).delete()
        Source.objects.filter(pk=choices[1]).update(status="deleted", deletedFromStatus="ready", deletedAt=timezone.now())
        self.assertEqual(self.submit("explicit", sourceIds=[choices[1]]).status_code, 404)
        self.assertEqual(self.client.get(self.effective).json()["sourceIds"], sorted(choices[2:]))
        self.assertEqual(self.manager.get(self.path(self.team)).json()["issues"][0]["code"], "source_unavailable")
        self.assertEqual(self.submit("inherit", useDefaultSources=True).json(), inherited.json())
        second = self.submit("new", useDefaultSources=True)
        current = AgentRun.objects.get(pk=second.json()["agentRunId"])
        self.assertEqual(shared_source_ids_for_run(current), tuple(sorted(choices[2:])))

    def test_multipart_defaults_have_the_same_intent_and_locked_selection(self):
        source = self.source(self.team)
        self.save(self.team, modelConfigRef=self.a.pk, allowModelSwitch=False, thinkingMode="high", sourceIds=[source.pk])

        def upload(**values):
            return self.client.post(self.submit_url, {
                "operationId": "form", "text": "Read", "useDefaultSources": "true", **values,
                "files": SimpleUploadedFile("note.txt", b"note", content_type="text/plain"),
            })

        for invalid in ({"sourceIds": [source.pk]}, {"useDefaultSources": "1"}, {"thinkingMode": "low"},
                        {"modelConfigRef": self.b.pk}, {"useDefaultSources": ["true", "false"]}):
            self.assertEqual(upload(**invalid).status_code, 400)
        response = upload()
        self.assertEqual(response.status_code, 202, response.content)
        run = AgentRun.objects.get()
        self.assertEqual((run.modelConfig_id, run.thinkingMode, shared_source_ids_for_run(run)),
                         (self.a.pk, "high", (source.pk,)))
        self.save(self.team, revision=1, modelConfigRef=self.b.pk, sourceIds=[])
        self.assertEqual(upload().json(), response.json())
        self.assertEqual(upload(useDefaultSources="false").status_code, 409)
        self.schedule.assert_called_once()
        path = "/api/workspaces/{workspace_id}/sessions/{session_id}/messages"
        content = api.get_openapi_schema()["paths"][path]["post"]["requestBody"]["content"]
        for media in (JSON, "multipart/form-data"):
            schema = content[media]["schema"]
            self.assertNotIn("modelConfigRef", schema["required"])
            candidate = {"operationId": "test", "useDefaultSources": True}
            if media != JSON:
                candidate["files"] = ["data"]
            validator = Draft202012Validator(schema)
            validator.validate(candidate)
            self.assertFalse(validator.is_valid(candidate | {"sourceIds": [source.pk]}))

    def test_issue_and_credential_submissions_cannot_choose_another_model(self):
        _, token = create_credential(self.admin, self.workspace.pk, self.b.pk, name="client")
        self.save(self.everyone, modelConfigRef=self.a.pk, allowModelSwitch=False)
        issue = Issue.objects.create(workspace=self.workspace, creator=self.user, title="Issue", description="Brief")
        result = self.client.post(f"{self.base}/issues/{issue.pk}/executions", {
            "operationId": "issue", "version": 1, "modelConfigRef": self.b.pk,
        }, content_type=JSON)
        self.assertEqual(result.json(), {"error": "chat_policy_locked"})
        with patch("app_core.agent_run_api_runs.request_execution_profile", return_value=PROFILE):
            response = Client().post("/api/v1/agent/execute", {"prompt": "Run"}, content_type=JSON,
                HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_IDEMPOTENCY_KEY=f"{int(time.time())}.{uuid.uuid4()}")
        self.assertEqual((response.status_code, response.json()), (400, {"error": "chat_policy_locked"}))
        self.assertFalse(Session.objects.exists())


    def test_locked_sources_are_bound_on_every_turn_and_explicit_overrides_are_rejected(self):
        first, second = self.source(self.team), self.source(self.everyone)
        ids = sorted([first.pk, second.pk])
        self.save(self.team, modelConfigRef=self.a.pk, allowSourceSwitch=False, sourceIds=ids)
        for selected in ([], [first.pk], ids):
            result = self.submit("override", sourceIds=selected)
            self.assertEqual((result.status_code, result.json()), (400, {"error": "chat_policy_locked"}))
        self.profile.assert_not_called()
        accepted = self.submit("legacy")
        self.assertEqual(accepted.status_code, 202)
        run = AgentRun.objects.get(pk=accepted.json()["agentRunId"])
        self.assertEqual(shared_source_ids_for_run(run), tuple(ids))
        self.assertEqual(self.submit("legacy").json(), accepted.json())
        conflict = self.submit("legacy", sourceIds=[])
        self.assertEqual((conflict.status_code, conflict.json()), (409, {"error": "operation_conflict"}))
        self.assertEqual(self.schedule.call_count, 1)
        release_simulated_run(self, run)
        url = f"{self.create_url}/{run.session_id}/messages"
        self.assertEqual(self.submit("bypass", url=url, sourceIds=[]).status_code, 400)
        self.save(self.team, revision=1, modelConfigRef=self.a.pk, allowSourceSwitch=False, sourceIds=[first.pk])
        continued = self.submit("followup", url=url, modelConfigRef=self.b.pk, useDefaultSources=True)
        self.assertEqual(continued.status_code, 202)
        current = AgentRun.objects.get(pk=continued.json()["agentRunId"])
        self.assertEqual(shared_source_ids_for_run(current), (first.pk,))
        self.assertEqual(shared_source_ids_for_run(run), tuple(ids))

    def test_revoked_locked_source_blocks_model_override_and_stale_clients(self):
        keep, lost = self.source(self.team), self.source(self.everyone)
        self.save(self.team, modelConfigRef=self.a.pk, allowSourceSwitch=False, sourceIds=[keep.pk, lost.pk])

        def revoke():
            SourceGrant.objects.filter(source=lost).delete()
            return PROFILE

        self.profile.side_effect = revoke
        refused = self.submit("late-revocation", useDefaultSources=True)
        self.assertEqual((refused.status_code, refused.json()), (400, {"error": "chat_policy_unavailable"}))
        for path in (self.effective, self.base + "/chat-preferences"):
            self.assertEqual(self.client.get(path).status_code, 409)
        self.assertEqual(self.submit("explicit", modelConfigRef=self.b.pk).status_code, 400)
        self.assertFalse(Session.objects.exists())
        self.schedule.assert_not_called()

    def test_multipart_lock_cannot_be_bypassed_and_accepts_attachments(self):
        item = self.source(self.team)
        self.save(self.team, modelConfigRef=self.a.pk, allowSourceSwitch=False, sourceIds=[item.pk])

        def send(**values):
            return self.client.post(self.submit_url, {
                "operationId": "with-file", "text": "Read", **values,
                "files": SimpleUploadedFile("note.txt", b"note", content_type="text/plain"),
            })

        self.assertEqual(send(sourceIds=[item.pk]).status_code, 400)
        self.assertEqual(send().status_code, 202)
        run = AgentRun.objects.get()
        self.assertEqual(shared_source_ids_for_run(run), (item.pk,))
        self.assertEqual(run.session.assetLinks.count(), 1)

    def test_an_unavailable_chat_library_does_not_block_an_issue_or_relax_its_model_lock(self):
        item = self.source(self.everyone)
        self.save(self.everyone, modelConfigRef=self.a.pk, allowModelSwitch=False,
                  allowSourceSwitch=False, sourceIds=[item.pk])
        Source.objects.filter(pk=item.pk).update(status="deleted", deletedFromStatus="ready", deletedAt=timezone.now())
        self.assertEqual(self.submit("chat", modelConfigRef=self.a.pk).json(), {"error": "chat_policy_unavailable"})
        issue = Issue.objects.create(workspace=self.workspace, creator=self.user, title="Issue", description="Brief")
        path = f"{self.base}/issues/{issue.pk}/executions"
        denied = self.client.post(path, {
            "operationId": "denied", "version": 1, "modelConfigRef": self.b.pk,
        }, content_type=JSON)
        self.assertEqual((denied.status_code, denied.json()), (400, {"error": "chat_policy_locked"}))
        accepted = self.client.post(path, {
            "operationId": "accepted", "version": 1, "modelConfigRef": self.a.pk,
        }, content_type=JSON)
        self.assertEqual(accepted.status_code, 202, accepted.content)
        run = AgentRun.objects.get()
        self.assertEqual((run.modelConfig_id, shared_source_ids_for_run(run)), (self.a.pk, ()))

    def test_issue_keeps_its_own_context_and_credentials_cannot_inherit_locked_chat_sources(self):
        _, token = create_credential(self.admin, self.workspace.pk, self.a.pk, name="client")
        item = self.source(self.everyone)
        self.save(self.everyone, modelConfigRef=self.a.pk, allowSourceSwitch=False, sourceIds=[item.pk])
        with patch("app_core.agent_run_api_runs.request_execution_profile", return_value=PROFILE):
            response = Client().post("/api/v1/agent/execute", {"prompt": "Run"}, content_type=JSON,
                HTTP_AUTHORIZATION=f"Bearer {token}", HTTP_IDEMPOTENCY_KEY=f"{int(time.time())}.{uuid.uuid4()}")
        self.assertEqual((response.status_code, response.json()), (403, {"error": "shared_source_scope_forbidden"}))
        self.assertFalse(Session.objects.exists())
        issue = Issue.objects.create(workspace=self.workspace, creator=self.user, title="Issue", description="Brief")
        result = self.client.post(f"{self.base}/issues/{issue.pk}/executions", {
            "operationId": "issue", "version": 1, "modelConfigRef": self.a.pk,
        }, content_type=JSON)
        self.assertEqual(result.status_code, 202, result.content)
        run = AgentRun.objects.get()
        self.assertEqual(shared_source_ids_for_run(run), ())
        self.assertEqual(run.modelConfig_id, self.a.pk)
        self.assertIn("Brief", run.prompt)
        self.assertEqual(run.session.title, issue.title)


class WorkspaceChatPolicyMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_existing_workspace_does_not_acquire_any_policy_or_change_audience(self):
        previous = [("app_core", "0090_workspace_global_material_ranking")]
        current = [("app_core", "0091_workspace_chat_policy")]
        with isolated_migration_database(previous) as database:
            alias = database.alias
            old = MigrationExecutor(database).loader.project_state(previous).apps
            user = old.get_model("auth", "User").objects.using(alias).create(username="owner")
            space = old.get_model("app_core", "Workspace").objects.using(alias).create(name="Work", createdBy_id=user.pk)
            group = old.get_model("app_core", "WorkspaceGroup").objects.using(alias).create(
                workspace_id=space.pk, createdBy_id=user.pk, name="Team",
            )
            access = old.get_model("app_core", "WorkspaceModelAccess").objects.using(alias).create(
                workspace_id=space.pk, family_id="existing", chat_all_members=False, revision=7,
            )
            access.chat_groups.add(group)
            MigrationExecutor(database).migrate(current)
            new = MigrationExecutor(database).loader.project_state(current).apps
            for name in ("WorkspaceChatPolicy", "WorkspaceChatPolicyEvent"):
                self.assertFalse(new.get_model("app_core", name).objects.using(alias).exists())
            kept = new.get_model("app_core", "WorkspaceModelAccess").objects.using(alias).get(pk=access.pk)
            self.assertEqual((kept.revision, kept.chat_all_members, kept.chat_groups.get().pk), (7, False, group.pk))
