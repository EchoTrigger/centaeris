"""Exercise the wire contract, with the same receipts and temporal boundaries as the group list."""
from datetime import timedelta
from unittest.mock import patch
from uuid import uuid4

from django.test import TestCase
from jsonschema import Draft202012Validator

from .models import IdentityGroupMatch, IdentityGroupRuleDefinition, IdentityGroupRuleReceipt, WorkspaceGroup
from .test_identity_group_http import ROOT, RULE
from .test_identity_group_lifecycle import PublicationFixture


class RuleCommandTests(PublicationFixture, TestCase):
    def test_duplicate_name_is_a_field_problem_and_names_count_unicode_code_points(self):
        name = "🎓" * 100
        candidate = {**self.rule, "name": name}
        self.save_candidate({**candidate, "name": name + "a"}, status=400)
        saved = self.save_candidate(candidate)
        detail = self.rule_request("get", RULE, rule_id=saved["ruleId"])
        self.assertEqual(detail["candidate"], candidate)
        self.assertEqual(detail["summary"]["name"], name)
        duplicate = self.preview_rule("save", rule=candidate)
        self.assertEqual(duplicate, {
            "revision": saved["revision"], "kind": "conflict", "intent": "save",
            "issues": [{"scope": "field", "field": "rule.name", "reason": "duplicate_name"}],
        })
        self.save_candidate(candidate, status=409)
        self.assertEqual(IdentityGroupRuleReceipt.objects.count(), 1)

    def test_workspace_execution_limit_is_not_a_conflict_on_the_first_target(self):
        groups = WorkspaceGroup.objects.bulk_create([
            WorkspaceGroup(workspace=self.workspace, name=f"Group {i}", createdBy=self.user) for i in range(512)
        ])
        for start in range(0, len(groups), 100):
            self.publish_rule({
                **self.rule, "name": f"Rule {start}",
                "targets": [{"groupId": g.pk, "exclusiveSet": ""} for g in groups[start:start + 100]],
            })
        preview = self.preview_rule("save", rule=self.rule)
        self.assertEqual(preview["kind"], "conflict")
        self.assertEqual(preview["issues"], [{
            "scope": "workspace", "reason": "target_limit", "limit": 512, "current": 512, "requested": 1,
        }])
        self.save_candidate(self.rule, status=409)
        self.assertEqual(IdentityGroupRuleDefinition.objects.count(), 6)

    def test_rule_state_conflict_has_no_confirmation_and_cannot_be_submitted(self):
        rule_id = self.publish_rule(self.rule)
        for intent in ("save", "activate", "revoke", "delete"):
            fields = {"rule": self.rule} if intent == "save" else {"removeAssignments": True} if intent == "delete" else {}
            preview = self.preview_rule(intent, ruleId=rule_id, **fields)
            self.assertEqual(preview["kind"], "conflict")
            self.assertEqual(preview["issues"], [{"scope": "rule", "ruleId": rule_id, "reason": "invalid_state"}])
            self.assertNotIn("confirmation", preview)
        self.assertEqual(self.save_candidate(self.rule, rule_id, status=409), {
            "error": "identity_groups_conflict", "reason": "invalidState",
        })
        self.rule_action("deactivate", rule_id)
        locked = self.preview_rule("save", ruleId=rule_id, rule={**self.rule, "providerId": "other"})
        self.assertEqual(locked["issues"], [{"scope": "rule", "ruleId": rule_id, "reason": "provider_locked"}])

    def test_member_trial_and_access_share_the_same_strict_observation_instant(self):
        self.verify()
        rule_id = self.publish_rule(self.rule)
        match = IdentityGroupMatch.objects.select_related("verification").get()
        deadline = min(match.valid_until, match.verification.expires_at)
        for at, effective in ((deadline - timedelta(microseconds=1), [self.group.pk]), (deadline, [])):
            with patch("app_core.identity_group_lifecycle._database_time", return_value=at):
                preview = self.preview_rule("test", ruleId=rule_id, rule=self.rule, observation={
                    "kind": "member", "membershipId": self.member.pk,
                })
            result = preview["result"]
            self.assertEqual(result["observedAt"], at.isoformat())
            self.assertEqual(result["currentEffectiveGroupIds"], effective)
            self.assertEqual(result["currentConflictingGroupIds"], [])
            self.assertEqual(result["reason"], "matched" if effective else "directory_unavailable")
            self.assertIs(result["matched"], True if effective else None)

    def test_retention_window_uses_each_assignment_deadline_and_is_bound_to_confirmation(self):
        candidate = {**self.rule, "targets": [
            {"groupId": group.pk, "exclusiveSet": ""} for group in (self.group, self.second)
        ]}
        rule_id = self.publish_rule(candidate)
        empty = {"count": 0, "earliest": None, "latest": None}
        self.assertEqual(self.preview_rule("deactivate", ruleId=rule_id)["retention"], empty)
        self.verify()
        first, second = IdentityGroupMatch.objects.select_related("verification").order_by("pk")
        until = first.verification.expires_at
        earlier = until - timedelta(minutes=1)
        IdentityGroupMatch.objects.filter(pk=first.pk).update(valid_until=earlier)
        IdentityGroupMatch.objects.filter(pk=second.pk).update(valid_until=until + timedelta(minutes=1))
        expected = {"count": 1, "earliest": earlier.isoformat(), "latest": until.isoformat()}
        stop = self.preview_rule("deactivate", ruleId=rule_id)
        self.assertEqual(stop["retention"], expected)
        self.assertEqual(stop["impact"]["assignments"], 2)
        later = earlier + timedelta(seconds=1)
        IdentityGroupMatch.objects.filter(pk=first.pk).update(valid_until=later)
        rejected = self.rule_request("post", RULE + "/deactivate", {
            "revision": stop["revision"], "requestId": str(uuid4()), "confirmation": stop["confirmation"],
        }, rule_id=rule_id, status=409)
        self.assertEqual(rejected["reason"], "impactChanged")
        self.rule_action("deactivate", rule_id)
        expected["earliest"] = later.isoformat()
        kept = self.preview_rule("delete", ruleId=rule_id, removeAssignments=False)
        self.assertEqual(kept["retention"], expected)
        self.assertIsNone(self.preview_rule("delete", ruleId=rule_id, removeAssignments=True)["retention"])
        self.assertIsNone(self.preview_rule("revoke", ruleId=rule_id)["retention"])
        self.assertIsNone(self.preview_rule("activate", ruleId=rule_id)["retention"])
        self.rule_action("delete", rule_id, removeAssignments=False)
        self.assertEqual(IdentityGroupMatch.objects.get(pk=first.pk).valid_until, later)
        self.assertEqual(IdentityGroupMatch.objects.get(pk=second.pk).verification.expires_at, until)

    def test_openapi_rejects_unrelated_observations_and_mixed_preview_variants(self):
        operation = self.schema["paths"][ROOT + "/preview"]["post"]
        components = self.schema["components"]

        def validator(node):
            doc = node["content"]["application/json"]["schema"]
            return Draft202012Validator({"components": components, **doc})

        body = validator(operation["requestBody"])
        success = validator(next(v for k, v in operation["responses"].items() if str(k) == "200"))
        revision = self.rule_request()["revision"]
        candidate = {**self.rule, "condition": {"mode": "basic", **self.basic["conditions"]}}
        sample = {"kind": "sample", "sampleAttributes": {"user": "00000001"}}
        payload = {"intent": "test", "rule": candidate, "revision": revision, "observation": sample}
        body.validate(payload)
        for malformed in [
            {**sample, "membershipId": None}, {**sample, "sampleAttributes": {"bad key": "x"}},
            {**sample, "sampleAttributes": {"user": [1, "x"]}}, {**sample, "sampleAttributes": {"user": [0] * 257}},
            {**sample, "sampleAttributes": {"user": True}}, {**sample, "sampleAttributes": None},
        ]:
            self.assertFalse(body.is_valid({**payload, "observation": malformed}))
        result = self.rule_request("post", "/preview", payload)
        for invalid in [
            {**result, "intent": "save"}, {**result, "impact": None}, {**result, "confirmation": "forged"},
            {**result, "result": {**result["result"], "paused": False}},
            {"kind": "conflict", "intent": "test", "revision": revision, "issues": []},
        ]:
            self.assertFalse(success.is_valid(invalid))

    def test_revision_changes_require_a_new_preview_and_new_submissions_cannot_use_old_signatures(self):
        original = self.rule_request()["revision"]
        rule_id = self.save_candidate(self.rule)["ruleId"]
        self.assertEqual(self.preview_rule("activate", ruleId=rule_id, revision=original, status=409), {
            "error": "identity_groups_changed", "reason": "revisionChanged",
        })
        with patch("app_core.http.identity_groups.CONFIRMATION_SALT", "workspace.identity-groups.confirmation.v2"):
            old = self.preview_rule("activate", ruleId=rule_id)
        request = {"revision": old["revision"], "confirmation": old["confirmation"], "requestId": str(uuid4())}
        error = self.rule_request("post", RULE + "/activate", request, rule_id=rule_id, status=409)
        self.assertEqual(error, {"error": "identity_groups_changed", "reason": "impactChanged"})
        self.assertFalse(IdentityGroupRuleReceipt.objects.filter(request_id=request["requestId"]).exists())
