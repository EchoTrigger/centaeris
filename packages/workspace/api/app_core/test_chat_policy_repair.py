"""Repair unavailable chat defaults through the administrator API."""
from django.test import TestCase

from .models import WorkspaceChatPolicyEvent, WorkspaceModelAccess
from .test_workspace_chat_policy import EMPTY, JSON, PolicyFixture


class UnavailableDefaultRepairTests(PolicyFixture, TestCase):
    def retire(self, *models):
        for model in models:
            self.assertEqual(self.manager.delete(f"{self.base}/models/{model.pk}").status_code, 204)

    def repair_in_order(self, first, second):
        self.save(self.everyone, modelConfigRef=self.a.pk)
        self.save(self.team, modelConfigRef=self.b.pk)
        self.retire(self.a, self.b)
        expected = [{"code": "model_unavailable", "groupIds": [second.pk]}]
        preview = self.manager.post(self.path(first) + "/preview", EMPTY | {"revision": 1}, content_type=JSON)
        self.assertEqual(preview.json()["issues"], expected)
        result = self.save(first, revision=1)
        self.assertEqual(result["issues"], expected)
        self.assertEqual(result["policy"], EMPTY | {"revision": 2})
        self.assertEqual(self.manager.get(self.path(second)).json()["policy"]["revision"], 1)
        self.assertEqual(self.client.get(self.effective).status_code, 409)
        self.assertEqual(self.save(first, revision=1, expect=409)["error"], "chat_policy_changed")
        self.assertEqual(self.save(second, revision=1)["issues"], [])
        self.assertEqual(self.client.get(self.effective).status_code, 200)
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 4)

    def test_clear_workspace_then_group_with_different_unavailable_models(self):
        self.repair_in_order(self.everyone, self.team)

    def test_clear_group_then_workspace_with_different_unavailable_models(self):
        self.repair_in_order(self.team, self.everyone)

    def test_cannot_clear_a_valid_group_model_to_inherit_an_unavailable_default(self):
        self.save(self.everyone, modelConfigRef=self.a.pk)
        self.save(self.team, modelConfigRef=self.b.pk)
        WorkspaceModelAccess.objects.filter(family_id=self.a.familyId).update(chat_all_members=False)
        rejected = self.save(self.team, revision=1, expect=409)
        self.assertEqual(rejected["issues"], [{"code": "model_unavailable", "groupIds": [self.everyone.pk]}])
        self.assertEqual(self.client.get(self.effective).json()["modelConfigRef"], self.b.pk)

    def test_repair_cannot_change_group_priority_or_sources(self):
        source = self.source(self.team)
        self.save(self.everyone, modelConfigRef=self.a.pk)
        sources = {"sourceIds": [source.pk]}
        self.save(self.team, modelConfigRef=self.a.pk, **sources)
        self.retire(self.a)
        for change in ({"priority": 1}, {"sourceIds": []}, {"allowModelSwitch": True}):
            with self.subTest(change=change):
                rejected = self.save(self.team, revision=1, expect=409, **(sources | change))
                self.assertEqual(rejected["error"], "chat_policy_invalid")
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 2)
        self.save(self.team, revision=1, **sources)
        self.save(self.everyone, revision=1)
        effective = self.client.get(self.effective).json()
        self.assertEqual(effective["sourceIds"], [source.pk])

    def remove_high_mode(self):
        changed = self.manager.patch(f"{self.base}/models/{self.a.pk}", {"thinkingModes": ["low"]}, content_type=JSON)
        self.assertEqual(changed.status_code, 200, changed.content)
        return changed.json()["model"]["id"]

    def test_cannot_clear_a_supported_mode_to_inherit_an_unsupported_default(self):
        self.save(self.everyone, modelConfigRef=self.a.pk, thinkingMode="high")
        self.save(self.team, modelConfigRef=self.b.pk, thinkingMode="high")
        self.remove_high_mode()
        rejected = self.save(self.team, revision=1, expect=409)
        self.assertEqual(rejected["issues"], [{"code": "thinking_mode_unsupported", "groupIds": [self.everyone.pk]}])
        self.assertEqual(self.client.get(self.effective).json()["modelConfigRef"], self.b.pk)

    def test_clear_unsupported_mode_without_unlocking_the_model(self):
        for group in (self.everyone, self.team):
            self.save(group, modelConfigRef=self.a.pk, allowModelSwitch=False, thinkingMode="high")
        locked = {"modelConfigRef": self.remove_high_mode(), "allowModelSwitch": False}
        self.assertEqual(self.client.get(self.effective).status_code, 409)
        for change in ({"priority": 1}, {"sourceIds": []}, {"allowModelSwitch": True},
                       {"modelConfigRef": self.b.pk}, {"thinkingMode": "low"}):
            with self.subTest(change=change):
                rejected = self.save(self.team, revision=1, expect=409, **(locked | change))
                self.assertEqual(rejected["error"], "chat_policy_invalid")
        result = self.save(self.team, revision=1, **locked)
        self.assertEqual(result["issues"], [{"code": "thinking_mode_unsupported", "groupIds": [self.everyone.pk]}])
        self.assertEqual(result["policy"], EMPTY | locked | {"revision": 2})
        self.assertEqual(self.client.get(self.effective).status_code, 409)
        self.assertEqual(self.submit("repair", modelConfigRef=self.b.pk).json(), {"error": "chat_policy_unavailable"})
        self.assertEqual(self.save(self.everyone, revision=1, **locked)["issues"], [])
        self.assertEqual(self.client.get(self.effective).json(), locked | {"thinkingMode": "low", "sourceIds": []})
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 4)

    def test_clearing_an_unsupported_mode_preserves_single_group_members_model_lock(self):
        self.review.members.add(self.member)
        self.team.members.add(self.admin_member)
        for group in (self.team, self.review):
            self.save(group, modelConfigRef=self.a.pk, allowModelSwitch=False, thinkingMode="high")
        locked = {"modelConfigRef": self.remove_high_mode(), "allowModelSwitch": False}
        self.assertEqual(self.manager.get(self.effective).status_code, 409)
        self.save(self.team, revision=1, expect=409)
        result = self.save(self.team, revision=1, **locked)
        self.assertEqual(result["policy"], EMPTY | locked | {"revision": 2})
        self.assertIn("lock_conflict", {issue["code"] for issue in result["issues"]})
        self.assertEqual(self.client.get(self.effective).status_code, 409)
        effective = self.manager.get(self.effective).json()
        self.assertEqual(effective["modelConfigRef"], locked["modelConfigRef"])
        self.assertEqual(effective["thinkingMode"], "low")
        self.assertFalse(effective["allowModelSwitch"])
        rejected = self.manager.post(self.submit_url, {
            "operationId": "single-group", "text": "hello", "modelConfigRef": self.b.pk,
        }, content_type=JSON)
        self.assertEqual(rejected.json(), {"error": "chat_policy_locked"})
        self.assertFalse(self.save(self.review, revision=1, **locked)["issues"])
        self.assertEqual(self.client.get(self.effective).json(), effective)

    def test_clearing_an_unsupported_mode_cannot_bypass_a_different_locked_model(self):
        self.save(self.team, modelConfigRef=self.a.pk, allowModelSwitch=False, thinkingMode="high")
        self.save(self.review, modelConfigRef=self.b.pk, allowModelSwitch=False, thinkingMode="high")
        self.review.members.add(self.member)
        current = self.remove_high_mode()
        result = self.save(self.team, revision=1, expect=409, modelConfigRef=current, allowModelSwitch=False)
        self.assertIn("lock_conflict", {issue["code"] for issue in result["issues"]})
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 2)
