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

    def test_repair_cannot_change_group_priority_or_source_lock(self):
        source = self.source(self.team)
        self.save(self.everyone, modelConfigRef=self.a.pk)
        locked = {"sourceIds": [source.pk], "allowSourceSwitch": False}
        self.save(self.team, modelConfigRef=self.a.pk, **locked)
        self.retire(self.a)
        for change in ({"priority": 1}, {"sourceIds": []}, {"allowSourceSwitch": True}, {"allowModelSwitch": True}):
            with self.subTest(change=change):
                rejected = self.save(self.team, revision=1, expect=409, **(locked | change))
                self.assertEqual(rejected["error"], "chat_policy_invalid")
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 2)
        self.save(self.team, revision=1, **locked)
        self.save(self.everyone, revision=1)
        effective = self.client.get(self.effective).json()
        self.assertFalse(effective["allowSourceSwitch"])
        self.assertEqual(effective["sourceIds"], [source.pk])

    def test_clearing_a_model_does_not_bypass_overlapping_source_locks(self):
        locked = {"sourceIds": [self.source(self.team).pk], "allowSourceSwitch": False}
        self.save(self.team, modelConfigRef=self.a.pk, **locked)
        self.save(self.review, modelConfigRef=self.b.pk, sourceIds=[], allowSourceSwitch=False)
        self.review.members.add(self.member)
        self.retire(self.a, self.b)
        rejected = self.save(self.team, revision=1, expect=409, **locked)
        self.assertEqual({issue["code"] for issue in rejected["issues"]}, {"source_lock_conflict", "model_unavailable"})
        self.assertEqual(self.manager.get(self.path(self.team)).json()["policy"]["revision"], 1)
        self.assertEqual(self.client.get(self.effective).status_code, 409)
