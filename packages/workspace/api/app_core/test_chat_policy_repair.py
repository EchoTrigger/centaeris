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
        self.assertEqual(self.client.get(self.effective).json(), locked | {
            "thinkingMode": "low", "sourceIds": [], "allowSourceSwitch": True,
        })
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

    def test_clear_inherited_and_explicit_source_locks_after_archiving(self):
        source, replacement = self.source(self.everyone), self.source(self.everyone)
        self.review.members.add(self.member)
        fixed = {"sourceIds": [source.pk], "allowSourceSwitch": False}
        model = {"modelConfigRef": self.a.pk, "thinkingMode": "high", "allowModelSwitch": False, "priority": 2}
        self.save(self.everyone, **fixed)
        self.save(self.team, allowSourceSwitch=False)
        self.save(self.review, **model, **fixed)
        self.assertEqual(self.manager.delete(f"{self.base}/sources/{source.pk}").status_code, 200)
        self.assertEqual(self.client.get(self.effective).status_code, 409)
        self.save(self.team, revision=1, expect=409, allowSourceSwitch=False)
        for change in ({"priority": 3}, {"modelConfigRef": self.b.pk}, {"thinkingMode": "low"},
                       {"allowModelSwitch": None}, {"allowSourceSwitch": True},
                       {"sourceIds": []}, {"sourceIds": [replacement.pk]}):
            with self.subTest(change=change):
                rejected = self.save(self.review, revision=1, expect=409, **(model | change))
                self.assertEqual(rejected["error"], "chat_policy_invalid")
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 3)
        expected = [{"code": "source_unavailable", "groupIds": [self.everyone.pk]}]
        for group, values in ((self.team, {}), (self.review, model | {"allowSourceSwitch": False})):
            draft = EMPTY | values | {"revision": 1}
            preview = self.manager.post(self.path(group) + "/preview", draft, content_type=JSON)
            self.assertEqual(preview.json()["issues"], expected)
            saved = self.save(group, **draft)
            self.assertEqual(saved["issues"], expected)
            self.assertEqual(saved["policy"], draft | {"revision": 2})
            self.assertEqual(self.client.get(self.effective).status_code, 409)
        self.assertEqual(self.submit("repair", modelConfigRef=self.b.pk).json(), {"error": "chat_policy_unavailable"})
        self.save(self.everyone, revision=1, sourceIds=[replacement.pk], allowSourceSwitch=False)
        effective = self.client.get(self.effective).json()
        self.assertEqual(effective["sourceIds"], [replacement.pk])
        self.assertFalse(effective["allowSourceSwitch"])
        self.assertEqual(effective["modelConfigRef"], self.a.pk)
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 6)

    def test_valid_locked_sources_cannot_be_cleared_to_inherit_an_archived_default(self):
        source, available = self.source(self.everyone), self.source(self.team)
        self.save(self.everyone, sourceIds=[source.pk])
        self.save(self.team, sourceIds=[available.pk], allowSourceSwitch=False)
        self.assertEqual(self.manager.delete(f"{self.base}/sources/{source.pk}").status_code, 200)
        for switch in (None, False):
            rejected = self.save(self.team, revision=1, expect=409, allowSourceSwitch=switch)
            self.assertEqual(rejected["issues"], [{"code": "source_unavailable", "groupIds": [self.everyone.pk]}])
        self.assertEqual(self.client.get(self.effective).json()["sourceIds"], [available.pk])

    def test_clearing_a_source_does_not_bypass_overlapping_model_locks(self):
        source = self.source(self.everyone)
        self.save(self.everyone, sourceIds=[source.pk], allowSourceSwitch=False)
        model = {"modelConfigRef": self.a.pk, "allowModelSwitch": False}
        self.save(self.team, **model, sourceIds=[source.pk], allowSourceSwitch=False)
        self.save(self.review, modelConfigRef=self.b.pk, allowModelSwitch=False)
        self.review.members.add(self.member)
        self.assertEqual(self.manager.delete(f"{self.base}/sources/{source.pk}").status_code, 200)
        rejected = self.save(self.team, revision=1, expect=409, **model)
        self.assertIn("lock_conflict", {issue["code"] for issue in rejected["issues"]})
        self.assertEqual(self.manager.get(self.path(self.team)).json()["policy"]["revision"], 1)

    def test_unavailable_mode_and_source_can_be_cleared_one_at_a_time(self):
        source, replacement = self.source(self.everyone), self.source(self.everyone)
        fixed = {"sourceIds": [source.pk], "allowSourceSwitch": False}
        for group in (self.everyone, self.team):
            self.save(group, modelConfigRef=self.a.pk, thinkingMode="high", allowModelSwitch=False, **fixed)
        locked = {"modelConfigRef": self.remove_high_mode(), "allowModelSwitch": False}
        self.assertEqual(self.manager.delete(f"{self.base}/sources/{source.pk}").status_code, 200)
        for change in ({"priority": 1}, {"allowModelSwitch": True}, {"allowSourceSwitch": True},
                       {"modelConfigRef": self.b.pk}, {"sourceIds": [replacement.pk]}):
            rejected = self.save(self.team, revision=1, expect=409, **(locked | fixed | change))
            self.assertEqual(rejected["error"], "chat_policy_invalid")
        for revision, sources in ((1, fixed), (2, {"allowSourceSwitch": False})):
            result = self.save(self.team, revision=revision, **locked, **sources)
            self.assertEqual(result["issues"], [
                {"code": "source_unavailable", "groupIds": [self.everyone.pk]},
                {"code": "thinking_mode_unsupported", "groupIds": [self.everyone.pk]},
            ])
            self.assertEqual(self.client.get(self.effective).status_code, 409)
            self.assertEqual(self.submit("repair", modelConfigRef=self.b.pk).json(), {"error": "chat_policy_unavailable"})
        self.save(self.everyone, revision=1, **locked, sourceIds=[replacement.pk], allowSourceSwitch=False)
        self.assertEqual(self.client.get(self.effective).json(), locked | {
            "thinkingMode": "low", "sourceIds": [replacement.pk], "allowSourceSwitch": False,
        })
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 5)

    def test_overlapping_groups_can_repair_locked_sources_and_mode_without_workspace_defaults(self):
        lost, keep, other = [self.source(self.everyone) for _ in range(3)]
        self.review.members.add(self.member)
        self.team.members.add(self.admin_member)
        original = {"sourceIds": [keep.pk, lost.pk], "allowSourceSwitch": False}
        for group in (self.team, self.review):
            self.save(group, modelConfigRef=self.a.pk, allowModelSwitch=False, thinkingMode="high", **original)
        locked = {"modelConfigRef": self.remove_high_mode(), "allowModelSwitch": False, "allowSourceSwitch": False}
        self.assertEqual(self.manager.delete(f"{self.base}/sources/{lost.pk}").status_code, 200)
        for change in ({"sourceIds": []}, {"sourceIds": [other.pk]}, {"priority": 1},
                       {"allowModelSwitch": None}, {"allowSourceSwitch": None}):
            self.save(self.team, revision=1, expect=409, **(locked | original | change))
        self.save(self.team, revision=1, **(locked | original))
        self.assertEqual(self.manager.get(self.effective).status_code, 409)
        self.assertEqual(self.client.get(self.effective).status_code, 409)
        for ids in ([], [other.pk], [keep.pk, other.pk]):
            self.save(self.team, revision=2, expect=409, sourceIds=ids, **locked)
        self.save(self.team, revision=2, sourceIds=[keep.pk], **locked)
        expected = locked | {"sourceIds": [keep.pk], "thinkingMode": "low"}
        self.assertEqual(self.manager.get(self.effective).json(), expected)
        self.assertEqual(self.client.get(self.effective).status_code, 409)
        self.save(self.review, revision=1, thinkingMode="high", sourceIds=[keep.pk], **locked)
        self.assertEqual(self.client.get(self.effective).status_code, 409)
        self.assertFalse(self.save(self.review, revision=2, sourceIds=[keep.pk], **locked)["issues"])
        self.assertEqual(self.client.get(self.effective).json(), expected)
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 6)

    def test_clearing_a_mode_cannot_bypass_distinct_archived_source_locks(self):
        first, second = self.source(self.everyone), self.source(self.everyone)
        for group, source in ((self.team, first), (self.review, second)):
            self.save(group, modelConfigRef=self.a.pk, allowModelSwitch=False, thinkingMode="high",
                      sourceIds=[source.pk], allowSourceSwitch=False)
        self.review.members.add(self.member)
        current = self.remove_high_mode()
        for source in (first, second):
            self.assertEqual(self.manager.delete(f"{self.base}/sources/{source.pk}").status_code, 200)
        result = self.save(self.team, revision=1, expect=409, modelConfigRef=current, allowModelSwitch=False,
                           sourceIds=[first.pk], allowSourceSwitch=False)
        self.assertIn("source_lock_conflict", {issue["code"] for issue in result["issues"]})
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 2)

    def test_three_groups_can_alternate_removing_the_same_archived_source_and_mode(self):
        source = self.source(self.everyone)
        third = self.group("Third")
        for group in (self.team, self.review, third):
            group.members.add(self.member)
            self.save(group, modelConfigRef=self.a.pk, allowModelSwitch=False, thinkingMode="high",
                      sourceIds=[source.pk], allowSourceSwitch=False)
        locked = {"modelConfigRef": self.remove_high_mode(), "allowModelSwitch": False, "allowSourceSwitch": False}
        self.assertEqual(self.manager.delete(f"{self.base}/sources/{source.pk}").status_code, 200)
        for group, revision, mode, ids in (
            (self.team, 1, "high", []), (self.review, 1, None, [source.pk]), (third, 1, "high", []),
            (self.team, 2, None, []), (self.review, 2, None, []),
        ):
            result = self.save(group, revision=revision, thinkingMode=mode, sourceIds=ids, **locked)
            self.assertEqual(result["policy"], EMPTY | locked | {
                "revision": revision + 1, "thinkingMode": mode, "sourceIds": ids,
            })
            self.assertEqual(self.client.get(self.effective).status_code, 409)
        self.assertFalse(self.save(third, revision=2, sourceIds=[], **locked)["issues"])
        self.assertEqual(self.client.get(self.effective).json(), locked | {"thinkingMode": "low", "sourceIds": []})
        self.assertEqual(WorkspaceChatPolicyEvent.objects.count(), 9)
