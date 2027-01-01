"""Confirm only current impact snapshots, and replay old receipts without inventing new facts."""
from hashlib import sha256
import json
from time import time
from unittest.mock import patch
from uuid import uuid4

from django.test import Client, TestCase
from jsonschema import Draft202012Validator
from pydantic import ValidationError

from .http.identity_group_schema import RuleImpact
from .identity_group_lifecycle import apply_change
from .models import IdentityAuditEvent, IdentityGroup, IdentityGroupPause, IdentityGroupRule, IdentityGroupRuleReceipt
from .test_identity_group_http import EXCLUSIVE, RULE
from .test_identity_group_lifecycle import PublicationFixture


class ImpactReceiptApiTests(PublicationFixture, TestCase):
    def activation(self, rule_id):
        revision = self.rule_request()["revision"]
        preview = self.preview_rule("activate", revision=revision, ruleId=rule_id)
        return preview["impact"], {
            "revision": revision, "requestId": str(uuid4()), "confirmation": preview["confirmation"],
        }

    def test_same_waiting_count_with_a_different_member_invalidates_confirmation(self):
        profile = {**self.rule, "condition": {"mode": "basic", **self.basic["conditions"]}}
        rule_id = self.save_candidate(profile)["ruleId"]
        first, request = self.activation(rule_id)
        self.assertEqual(first["pending"], 1)
        self.identity.user = self.user
        self.identity.save(update_fields=["user"])
        replacement, updated = self.activation(rule_id)
        self.assertEqual(first, replacement)
        self.assertEqual(request["revision"], updated["revision"])
        self.rule_request("post", RULE + "/activate", request, rule_id=rule_id, status=409)
        self.assertFalse(IdentityGroupRule.objects.exists())
        self.assertFalse(IdentityGroupRuleReceipt.objects.filter(request_id=request["requestId"]).exists())
        self.identity.provider_fingerprint = "x" * 64
        self.identity.save(update_fields=["provider_fingerprint"])
        unknown, _ = self.activation(rule_id)
        self.assertIsNone(unknown["pending"])
        self.assertIsNone(unknown["groups"][0]["pending"])

    def test_pausing_a_pending_member_invalidates_confirmation_even_with_unchanged_totals(self):
        IdentityGroup.objects.create(group=self.second)
        profile = {**self.rule, "condition": {"mode": "basic", **self.basic["conditions"]}}
        rule_id = self.save_candidate(profile)["ruleId"]
        first, request = self.activation(rule_id)
        self.assertEqual(first["pending"], 1)
        IdentityGroupPause.objects.create(workspace=self.workspace, user=self.member.user)
        current, updated = self.activation(rule_id)
        self.assertEqual(current, first)
        self.assertEqual(request["revision"], updated["revision"])
        self.rule_request("post", RULE + "/activate", request, rule_id=rule_id, status=409)
        self.assertFalse(IdentityGroupRule.objects.exists())
        self.assertFalse(IdentityGroupRuleReceipt.objects.filter(request_id=request["requestId"]).exists())

    def test_confirmation_that_expires_during_the_write_rolls_back(self):
        self.verify()
        rule_id = self.save_candidate(self.rule)["ruleId"]
        _, request = self.activation(rule_id)
        before = IdentityAuditEvent.objects.count()
        now = time()

        def apply_then_expire(*args, **kwargs):
            result = apply_change(*args, **kwargs)
            clock.time.return_value = now + 301
            return result

        with patch("django.core.signing.time") as clock, patch(
            "app_core.http.identity_groups.apply_change", side_effect=apply_then_expire,
        ):
            clock.time.return_value = now
            self.rule_request("post", RULE + "/activate", request, rule_id=rule_id, status=409)
        self.assertFalse(IdentityGroupRule.objects.exists())
        self.assertEqual(IdentityAuditEvent.objects.count(), before)
        self.assertFalse(IdentityGroupRuleReceipt.objects.filter(request_id=request["requestId"]).exists())
        self.assert_groups()

    def test_historical_exclusive_receipt_is_scoped_to_its_admin_and_exact_original_request(self):
        self.member.role = "admin"
        self.member.save(update_fields=["role"])
        admin = Client(enforce_csrf_checks=True)
        admin.force_login(self.member.user)
        request = {
            "revision": "a" * 64, "requestId": str(uuid4()), "confirmation": "old", "exclusiveSet": "readers",
        }
        action = "changeExclusiveSet"
        encoded = json.dumps([action, self.group.pk, request], sort_keys=True, separators=(",", ":"))
        counts = {"added": 0, "retained": 0, "removed": 1, "pending": 0}
        old = {
            **counts, "members": 1, "assignments": 1, "conflicts": 1, "resolved": 0, "independent": 0,
            "groups": [{"groupId": self.group.pk, **counts}],
        }
        receipt = IdentityGroupRuleReceipt.objects.create(
            workspace=self.workspace, actor=self.member.user, request_id=request["requestId"], action=action,
            request_digest=sha256(encoded.encode()).hexdigest(), revision="b" * 64, impact=old, result_version=1,
        )
        result = self.rule_request("put", EXCLUSIVE, request, group_id=self.group.pk, browser=admin)
        self.assertEqual(result, {
            "kind": "historical", "ruleId": None, "revision": receipt.revision, "action": action,
            "requestId": request["requestId"], "historicalImpact": old,
        })
        self.rule_request("put", EXCLUSIVE, request, group_id=self.second.pk, browser=admin, status=409)
        self.rule_request("put", EXCLUSIVE, {**request, "exclusiveSet": ""}, group_id=self.group.pk,
                          browser=admin, status=409)
        self.rule_request("put", EXCLUSIVE, request, group_id=self.group.pk, browser=admin, csrf=False, status=403)
        self.rule_request("put", EXCLUSIVE, request, group_id=self.group.pk, status=409)
        self.member.role = "member"
        self.member.save(update_fields=["role"])
        self.rule_request("put", EXCLUSIVE, request, group_id=self.group.pk, browser=admin, status=404)
        self.assertEqual(IdentityGroupRuleReceipt.objects.count(), 1)
        self.assertFalse(IdentityAuditEvent.objects.filter(action="identity_group_exclusive_changed").exists())

    def test_impact_schema_rejects_noncanonical_values_and_impossible_intersections(self):
        self.verify()
        impact, _ = self.activation(self.save_candidate(self.rule)["ruleId"])
        row, = impact["groups"]
        self.assertEqual((row["name"], row["groupId"]), (self.group.name, self.group.pk))
        self.assertEqual(row["effective"], {"gained": 1, "lost": 0, "unchanged": 0})
        components = self.schema["components"]
        schema = Draft202012Validator({"components": components, **components["schemas"]["RuleImpact"]})
        schema.validate(impact)
        self.assertEqual(RuleImpact.model_validate(impact).model_dump(by_alias=True), impact)
        for malformed in [
            {**impact, "members": "1"}, {**impact, "added": 1},
            {**impact, "distribution": {**impact["distribution"], "reissued": -1}},
            {**impact, "groups": [{**row, "restrictedCount": 2**53}]},
            {**impact, "groups": [{**row, "effective": {**row["effective"], "lost": True}}]},
            {**impact, "groups": [{k: v for k, v in row.items() if k != "pending"}]},
            {**impact, "groups": [{**row, "group_id": row["groupId"]}]},
        ]:
            with self.subTest(malformed=malformed):
                self.assertFalse(schema.is_valid(malformed))
                with self.assertRaises(ValidationError):
                    RuleImpact.model_validate(malformed)
        for inconsistent in [
            {**impact, "groups": [row, row]},
            {**impact, "groups": [{**row, "resolved": 2}]},
            {**impact, "groups": [{**row, "independent": 1}]},
            {**impact, "groups": [{**row, "relation": "related"}]},
            {**impact, "distribution": {**impact["distribution"], "reissued": 1}},
            {**impact, "assignments": 2},
        ]:
            with self.subTest(inconsistent=inconsistent), self.assertRaises(ValidationError):
                RuleImpact.model_validate(inconsistent)
