"""Public administrator contract, with real Django sessions, CSRF and PostgreSQL authority."""
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import time
from unittest.mock import patch
from uuid import uuid4

from django.db import connections
from django.test import Client, TestCase, TransactionTestCase
from django.utils import timezone

from .identity_cel_contract import CelUnavailable
from .identity_contract import SsoRejected
from .identity_group_receipts import RuleRequest
from .models import (
    IdentityAuditEvent, IdentityGroup, IdentityGroupMatch, IdentityGroupPause, IdentityGroupRevocation,
    IdentityGroupRule, IdentityGroupRuleDefinition, IdentityGroupRuleReceipt, IdentityGroupVerification,
    Workspace, WorkspaceMembership,
)
from .test_directory_groups import login_provider
from .test_identity_group_http import CONTRIBUTORS, EXCLUSIVE, ROOT, RULE
from .test_identity_group_lifecycle import PublicationFixture


class ManagementApiTests(PublicationFixture, TestCase):
    def setUp(self):
        super().setUp()
        self.profile = {**self.rule, "condition": {"mode": "basic", **self.basic["conditions"]}}
        self.expression = {**self.rule, "condition": {
            "mode": "advanced", "expression": self.advanced["conditions"]["expression"],
        }}

    def confirmation(self, action, rule_id, **options):
        revision = self.rule_request()["revision"]
        preview = self.preview_rule(action, revision=revision, ruleId=rule_id, **options)
        self.assertEqual(preview["kind"], "impact")
        self.assertTrue(preview["confirmation"])
        return {"revision": revision, "requestId": str(uuid4()), "confirmation": preview["confirmation"], **options}

    def test_reactivation_of_equivalent_basic_form_has_no_pending_changes(self):
        rule = self.publish_rule(self.profile)
        self.rule_action("deactivate", rule)
        edited = {**self.profile, "condition": {**self.profile["condition"], "match": "any"}}
        self.save_candidate(edited, rule)
        self.rule_action("activate", rule)
        detail = self.rule_request("get", RULE, rule_id=rule)
        self.assertEqual(detail["summary"]["publication"], "unchanged")
        self.assertEqual(detail["summary"]["version"], 2)
        self.assertEqual(detail["candidate"], edited)

    def test_removed_advanced_field_disables_activation_without_evaluator_on_list_or_revoke(self):
        rule = self.publish_rule(self.expression)
        self.verify(("user", "00000001"))
        with self.settings(SSO_PROVIDERS=[login_provider("main", allowedAttributes=["department"])]), patch(
            "app_core.identity_group_plan._evaluator", side_effect=AssertionError("unexpected CEL"),
        ):
            self.assertEqual(self.rule_request()["rules"][0]["source"]["status"], "attributeUnavailable")
            self.rule_action("deactivate", rule)
            self.rule_action("revoke", rule)
            self.assertFalse(IdentityGroupMatch.objects.exists())

    def test_basic_and_advanced_samples_agree_without_writes(self):
        for rule in (self.profile, self.expression):
            for attributes, expected in [
                ({"user": "00000001"}, "matched"), ({"user": "000000001"}, "not_matched"),
                ({"user": "A1234567"}, "matched"), ({}, "missing"), ({"user": 123}, "invalid_type"),
                ({"user": ["00000001"]}, "invalid_type"),
            ]:
                with self.subTest(mode=rule["condition"]["mode"], attributes=attributes):
                    preview = self.preview_rule("test", rule=rule, observation={
                        "kind": "sample", "sampleAttributes": attributes,
                    })
                    self.assertEqual(preview["kind"], "test")
                    self.assertNotIn("confirmation", preview)
                    self.assertEqual(preview["result"], {
                        "kind": "sample", "reason": expected, "matched": expected == "matched",
                    })
                    self.assertNotIn("00000001", str(preview))
        for model in (IdentityGroupRuleDefinition, IdentityGroupRuleReceipt, IdentityGroupVerification,
                      IdentityGroupMatch, IdentityGroup):
            self.assertFalse(model.objects.exists())
        self.member.refresh_from_db()
        self.assertEqual(self.member.role, "member")
        self.assertFalse(self.group.members.exists())

    def test_preview_requires_one_typed_observation_and_only_allowed_attributes(self):
        sample = {"kind": "sample", "sampleAttributes": {}}
        member = {"kind": "member", "membershipId": self.member.pk}
        for observation in [
            None, {}, {**sample, **member}, {**sample, "membershipId": None},
            {**member, "sampleAttributes": None}, {**member, "membershipId": self.member.user_id},
            {**sample, "sampleAttributes": {"privateField": "private-value"}},
            {**sample, "sampleAttributes": {"invalid key": "private-value"}},
            {**sample, "sampleAttributes": {f"a{i}": "x" for i in range(33)}},
            *({**sample, "sampleAttributes": {"user": value}} for value in (
                True, None, 1.5, {}, [1, "2"], [True], ["x"] * 257, [1] * 257, "x" * 4097, 2**53,
            )),
        ]:
            with self.subTest(observation=observation):
                self.preview_rule("test", rule=self.profile, status=400, observation=observation)
        self.preview_rule("test", rule=self.profile, status=400)
        self.preview_rule("test", rule=self.profile, sampleAttributes={}, status=400)
        self.preview_rule("test", rule=self.profile, membershipId=self.member.pk, status=400)
        self.preview_rule("test", rule=self.rule, observation=sample, status=400)
        self.preview_rule("save", rule=self.profile, observation=sample, status=400)
        other = Workspace.objects.create(createdBy=self.user, name="Other")
        foreign = WorkspaceMembership.objects.create(workspace=other, user=self.member.user)
        self.preview_rule("test", rule=self.profile, observation={**member, "membershipId": foreign.pk}, status=400)
        self.rule_request("get", CONTRIBUTORS, group_id=self.group.pk, membership_id=foreign.pk, status=404)

    def test_member_preview_uses_no_stored_login_attributes_and_reports_verified_directory_evidence(self):
        self.verify(("user", "00000001"))
        observation = {"kind": "member", "membershipId": self.member.pk}
        result = self.preview_rule("test", rule=self.profile, observation=observation)["result"]
        self.assertIsNone(result["matched"])
        self.assertEqual(result["reason"], "needs_verification")
        self.assertIsNotNone(result["verifiedAt"])
        member = {"rule": self.rule, "observation": observation}
        result = self.preview_rule("test", **member)["result"]
        self.assertTrue(result["matched"])
        self.assertFalse(result["paused"])
        self.assertFalse(result["excluded"])
        self.assertIsNotNone(result["verifiedAt"])
        excluded = {**self.rule, "excludedUserIds": [str(self.member.user_id)]}
        result = self.preview_rule("test", rule=excluded, observation=observation)["result"]
        self.assertTrue(result["matched"])
        self.assertTrue(result["excluded"])
        IdentityGroupPause.objects.create(workspace=self.workspace, user=self.member.user)
        self.assertTrue(self.preview_rule("test", **member)["result"]["paused"])
        self.assert_groups()
        self.assertFalse(IdentityGroupMatch.objects.exists())

    def test_rejects_noncanonical_and_over_limit_writes_and_whole_table_replacement(self):
        old = {"revision": self.rule_request()["revision"], "rules": []}
        csrf = self.browser.get("/api/csrf").json()["csrfToken"]
        response = self.browser.put(
            ROOT.format(workspace_id=self.workspace.pk), old, content_type="application/json", HTTP_X_CSRFTOKEN=csrf,
        )
        self.assertEqual(response.status_code, 405)
        self.assertNotIn("put", self.schema["paths"][ROOT])
        self.rule_request("post", "/preview", old, status=400)
        for changes in [
            {"provider_id": "main"}, {"ruleId": str(uuid4())}, {"targets": []}, {"name": " "},
            {"targets": self.rule["targets"] * 2},
            {"targets": [{"groupId": str(index), "exclusiveSet": ""} for index in range(101)]},
            {"targets": [{**self.rule["targets"][0], "unknown": 1}]},
            {"excludedUserIds": [self.member.user_id]}, {"excludedUserIds": [str(self.member.user_id)] * 2},
            {"excludedUserIds": [str(index + 1) for index in range(101)]},
            {"condition": {**self.expression["condition"], "policyVersion": 1}},
            {"condition": {**self.profile["condition"], "expression": "true"}},
            {"condition": {**self.profile["condition"], "conditions": [
                {"attribute": "user", "operator": "lengthAtMost", "values": ["8"]},
            ]}},
        ]:
            with self.subTest(changes=changes):
                self.save_candidate({**self.profile, **changes}, status=400)
        self.assertFalse(IdentityGroupRuleDefinition.objects.exists())
        self.assertFalse(IdentityGroupRuleReceipt.objects.exists())

    def test_invalid_expression_and_unavailable_evaluator_fail_safely_and_allow_retry(self):
        invalid = {
            **self.rule, "condition": {"mode": "advanced", "expression": 'attributes["user"] == "private-value" +'},
        }
        for result in (self.preview_rule("save", rule=invalid, status=400), self.save_candidate(invalid, status=400)):
            self.assertEqual(result, {
                "error": "identity_group_expression_invalid", "field": "rule.condition.expression",
            })
        rule_id = self.save_candidate(self.expression)["ruleId"]
        request = self.confirmation("activate", rule_id)
        with patch("app_core.identity_group_lifecycle.evaluate_batch", side_effect=CelUnavailable):
            error = self.rule_request("post", RULE + "/activate", request, rule_id=rule_id, status=503)
        self.assertEqual(error["error"], "identity_group_evaluator_unavailable")
        self.assertFalse(IdentityGroupRule.objects.exists())
        self.assertFalse(IdentityGroupRuleReceipt.objects.filter(request_id=request["requestId"]).exists())
        self.rule_request("post", RULE + "/activate", request, rule_id=rule_id)
        self.assertEqual(IdentityGroupRule.objects.get().version, 1)

    def test_admin_scope_and_csrf_cover_previews_and_every_mutation(self):
        self.rule_request(browser=Client(), status=401)
        guest = Client(enforce_csrf_checks=True)
        guest.force_login(self.member.user)
        rule_id = self.save_candidate(self.profile)["ruleId"]
        request = self.confirmation("activate", rule_id)
        self.rule_request("get", RULE, rule_id=rule_id, browser=guest, status=404)
        self.rule_request("get", RULE, rule_id=str(uuid4()), status=404)
        self.rule_request("get", CONTRIBUTORS, group_id=self.group.pk, membership_id=self.member.pk,
                          browser=guest, status=404)
        self.rule_request("post", RULE + "/activate", request, rule_id=rule_id, browser=guest, status=404)
        for method, route in [
            ("post", "/preview"), ("post", "/rules"), ("put", RULE), ("put", EXCLUSIVE),
            *(("post", RULE + "/" + intent) for intent in ("activate", "deactivate", "revoke", "delete")),
        ]:
            with self.subTest(route=route):
                self.rule_request(method, route, {}, csrf=False, status=403, rule_id=rule_id, group_id=self.group.pk)
        self.assertFalse(IdentityGroup.objects.exists())

    def test_create_retry_scopes_payload_and_resource_to_the_original_admin(self):
        self.member.role = "admin"
        self.member.save(update_fields=["role"])
        admin = Client(enforce_csrf_checks=True)
        admin.force_login(self.member.user)
        data = {"revision": self.rule_request()["revision"], "requestId": str(uuid4()), "rule": self.expression}
        saved = self.rule_request("post", "/rules", data, browser=admin, status=201)
        rule_id = saved["ruleId"]
        self.assertEqual(saved["kind"], "saved")
        self.assertEqual(saved["requestId"], data["requestId"])
        self.assertNotIn("impact", saved)
        detail = self.rule_request("get", RULE, rule_id=rule_id)
        self.assertIsNone(detail["published"])
        self.assertEqual((detail["summary"]["version"], detail["summary"]["state"]), (0, "inactive"))
        self.rule_action("activate", rule_id)
        events = IdentityAuditEvent.objects.count()
        reordered = {**data, "rule": dict(reversed(list(self.expression.items())))}
        retried = self.rule_request("post", "/rules", reordered, browser=admin, status=201)
        self.assertEqual(retried, saved)
        altered = self.rule_request("post", "/rules", {**data, "rule": self.rule}, browser=admin, status=409)
        self.assertEqual(altered, {"error": "identity_groups_conflict", "reason": "requestIdReused"})
        self.rule_request("put", RULE, data, rule_id=rule_id, browser=admin, status=409)
        self.rule_request("post", "/rules", data, status=409)
        self.member.role = "member"
        self.member.save(update_fields=["role"])
        self.rule_request("post", "/rules", data, browser=admin, status=404)
        self.assertEqual(IdentityGroupRuleDefinition.objects.count(), 1)
        self.assertEqual(IdentityAuditEvent.objects.count(), events)
        self.assertEqual(IdentityGroupRuleReceipt.objects.count(), 2)
        stored = list(IdentityGroupRuleReceipt.objects.values())
        self.assertNotIn(self.expression["condition"]["expression"], str(stored))

    def test_confirmation_binds_admin_and_current_evidence_even_when_counts_are_unchanged(self):
        self.member.role = "admin"
        self.member.save(update_fields=["role"])
        admin = Client(enforce_csrf_checks=True)
        admin.force_login(self.member.user)
        rule_id = self.save_candidate(self.rule)["ruleId"]
        self.verify()
        with patch("django.core.signing.time") as clock:
            clock.time.return_value = time() - 301
            expired = self.confirmation("activate", rule_id)
        expired_result = self.rule_request("post", RULE + "/activate", expired, rule_id=rule_id, status=409)
        self.assertEqual(expired_result["reason"], "confirmationExpired")
        request = self.confirmation("activate", rule_id)
        self.rule_request("post", RULE + "/activate", request, rule_id=rule_id, browser=admin, status=409)
        previous = self.preview_rule("activate", ruleId=rule_id)
        self.verify()
        current = self.preview_rule("activate", ruleId=rule_id)
        self.assertEqual(previous["impact"], current["impact"])
        changed = self.rule_request("post", RULE + "/activate", request, rule_id=rule_id, status=409)
        self.assertEqual(changed["reason"], "impactChanged")
        self.assertFalse(IdentityGroupRule.objects.exists())
        self.assert_groups()
        self.rule_action("activate", rule_id)
        self.assert_groups(self.group.pk)
        self.save_candidate(self.rule, rule_id, status=409)

    def test_deletion_choice_and_receipt_replay_across_retention_and_revocation(self):
        self.verify()
        rule_id = self.publish_rule(self.rule)
        self.assert_groups(self.group.pk)
        expiry = IdentityGroupMatch.objects.get().valid_until
        original = self.rule_action("deactivate", rule_id)
        self.assertEqual(original["impact"]["distribution"]["retained"], 1)
        self.assert_groups(self.group.pk)
        request = self.confirmation("delete", rule_id, removeAssignments=False)
        self.rule_request("post", RULE + "/delete", {**request, "removeAssignments": True}, rule_id=rule_id, status=409)
        for invalid in (None, 0, "false"):
            self.rule_request("post", RULE + "/delete", {**request, "removeAssignments": invalid},
                              rule_id=rule_id, status=400)
        self.assertFalse(IdentityGroupRevocation.objects.exists())
        deleted = self.rule_request("post", RULE + "/delete", request, rule_id=rule_id)
        catalog = self.rule_request()
        self.assertEqual(catalog["rules"], [])
        group = self.rule_request("get", "/groups/{group_id}/rules", group_id=self.group.pk)
        retention, = group["links"]
        self.assertEqual(retention["kind"], "deletedRetention")
        self.assertEqual(retention["ruleId"], rule_id)
        self.assertEqual(retention["name"], self.rule["name"])
        self.assertEqual(retention["retained"]["count"], 1)
        self.assertEqual(IdentityGroupMatch.objects.get().valid_until, expiry)
        self.assert_groups(self.group.pk)
        revoke = self.confirmation("revoke", rule_id)
        removed = self.rule_request("post", RULE + "/revoke", revoke, rule_id=rule_id)
        self.assertEqual(removed["impact"]["distribution"]["removed"], 1)
        self.assertEqual(removed["impact"]["effectiveMembersChanged"], 1)
        self.assertEqual(removed["impact"]["groups"][0]["effective"]["lost"], 1)
        stored = IdentityGroupRuleReceipt.objects.get(request_id=revoke["requestId"])
        self.assertEqual(stored.result_version, 2)
        self.assertEqual(stored.impact, removed["impact"])
        self.assert_groups()
        cutoff = IdentityGroupRevocation.objects.get().revoked_at
        before = IdentityAuditEvent.objects.count()
        self.assertEqual(self.rule_request("post", RULE + "/delete", request, rule_id=rule_id), deleted)
        self.assertEqual(self.rule_request("post", RULE + "/revoke", revoke, rule_id=rule_id), removed)
        self.rule_request("post", RULE + "/revoke", revoke, rule_id=str(uuid4()), status=409)
        self.assertEqual(IdentityAuditEvent.objects.count(), before)
        self.assertEqual(IdentityGroupRevocation.objects.get().revoked_at, cutoff)
        self.assertNotIn(revoke["confirmation"], str(list(IdentityGroupRuleReceipt.objects.values())))
        self.assert_groups()

    def test_failed_receipt_rolls_back_the_rule_and_audit(self):
        data = {"revision": self.rule_request()["revision"], "requestId": str(uuid4()), "rule": self.rule}
        record = RuleRequest.record

        def abort_after_write(request, result):
            record(request, result)
            raise SsoRejected("identity_groups_changed", 409)

        with patch.object(RuleRequest, "record", abort_after_write):
            self.rule_request("post", "/rules", data, status=409)
        self.assertFalse(IdentityGroupRuleReceipt.objects.exists())
        self.assertFalse(IdentityGroupRuleDefinition.objects.exists())
        self.assertFalse(IdentityAuditEvent.objects.filter(action="identity_group_rule_saved").exists())
        self.rule_request("post", "/rules", data, status=201)
        self.assertEqual(IdentityGroupRuleReceipt.objects.count(), 1)

    def test_change_exclusive_set_binds_group_and_value_then_recalculates_current_access(self):
        reader_id = self.publish_rule(self.rule)
        second = {**self.profile, "name": "Staff", "targets": [{"groupId": self.second.pk, "exclusiveSet": "role"}]}
        staff_id = self.publish_rule(second)
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk, self.second.pk)
        for target, rule_id in [(self.group, reader_id), (self.second, staff_id)]:
            result = self.rule_request("get", CONTRIBUTORS, group_id=target.pk, membership_id=self.member.pk)
            self.assertEqual([row["ruleId"] for row in result["sources"]], [rule_id])
        evidence = list(IdentityGroupMatch.objects.order_by("pk").values_list("pk", "valid_until"))
        revision = self.rule_request()["revision"]
        preview = self.preview_rule("changeExclusiveSet", groupId=self.group.pk, exclusiveSet="role")
        self.assertEqual(preview["impact"]["conflicts"], 1)
        self.assertCountEqual([g["groupId"] for g in preview["impact"]["groups"]], [self.group.pk, self.second.pk])
        data = {"revision": revision, "requestId": str(uuid4()), "exclusiveSet": "role",
                "confirmation": preview["confirmation"]}
        self.rule_request("put", EXCLUSIVE, data, group_id=self.second.pk, status=409)
        self.rule_request("put", EXCLUSIVE, {**data, "exclusiveSet": "other"}, group_id=self.group.pk, status=409)
        self.assert_groups(self.group.pk, self.second.pk)
        changed = self.rule_request("put", EXCLUSIVE, data, group_id=self.group.pk)
        self.assertEqual(changed["impact"], preview["impact"])
        self.assertIsNone(changed["impact"]["distribution"])
        self.assertEqual(changed["impact"]["assignments"], 0)
        self.assertEqual(changed["impact"]["effectiveMembersChanged"], 1)
        direct, related = changed["impact"]["groups"]
        self.assertEqual((direct["groupId"], direct["relation"]), (self.group.pk, "direct"))
        self.assertEqual((related["groupId"], related["relation"]), (self.second.pk, "related"))
        for group in (direct, related):
            self.assertIsNone(group["distribution"])
            self.assertEqual(group["effective"], {"gained": 0, "lost": 1, "unchanged": 0})
            self.assertEqual(group["conflicts"], 1)
        self.assertEqual(changed["subject"], {"kind": "group", "groupId": self.group.pk})
        self.assert_groups()
        resolved = self.set_exclusive(self.group.pk, "")
        self.assertEqual(resolved["impact"]["resolved"], 1)
        self.assertEqual(resolved["impact"]["effectiveMembersChanged"], 1)
        for group in resolved["impact"]["groups"]:
            self.assertEqual(group["effective"], {"gained": 1, "lost": 0, "unchanged": 0})
            self.assertEqual(group["resolved"], 1)
        self.assertEqual(self.rule_request("put", EXCLUSIVE, data, group_id=self.group.pk), changed)
        self.assert_groups(self.group.pk, self.second.pk)
        self.assertEqual(list(IdentityGroupMatch.objects.order_by("pk").values_list("pk", "valid_until")), evidence)

    def test_only_never_published_drafts_may_change_provider(self):
        self.enterContext(self.settings(SSO_PROVIDERS=[
            login_provider("main", allowedAttributes=["user"]),
            login_provider("alternate", allowedAttributes=["user"]),
        ]))
        alternate = {**self.profile, "providerId": "alternate"}
        rule_id = self.save_candidate(alternate)["ruleId"]
        self.save_candidate(self.profile, rule_id)
        self.rule_action("activate", rule_id)
        self.rule_action("deactivate", rule_id)
        self.save_candidate(alternate, rule_id, status=409)
        detail = self.rule_request("get", RULE, rule_id=rule_id)
        self.assertEqual(detail["candidate"], self.profile)
        self.assertEqual(detail["published"], self.profile)

    def test_edit_keeps_original_until_publication_and_old_jobs_remain_revoked_after_regrant(self):
        rule_id = self.publish_rule(self.profile)
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk)
        issued = timezone.now()
        self.rule_action("deactivate", rule_id)
        edited = {**self.profile, "excludedUserIds": [str(self.member.user_id)]}
        self.save_candidate(edited, rule_id)
        detail = self.rule_request("get", RULE, rule_id=rule_id)
        self.assertEqual(detail["published"], self.profile)
        self.assertEqual(detail["candidate"], edited)
        self.assertEqual(detail["summary"]["publication"], "changed")
        self.assertEqual(detail["summary"]["retained"]["count"], 1)
        self.assert_groups(self.group.pk)
        result = self.rule_action("activate", rule_id)
        self.assertEqual(result["impact"]["distribution"]["removed"], 1)
        self.assertEqual(result["impact"]["pending"], 0)
        self.assertEqual(result["impact"]["groups"][0]["pending"], 0)
        self.assert_groups()
        self.verify(("user", "00000001"))
        self.assert_groups()
        self.rule_action("deactivate", rule_id)
        self.save_candidate(self.profile, rule_id)
        result = self.rule_action("activate", rule_id)
        self.assertEqual(result["impact"]["pending"], 1)
        self.assert_groups()
        self.verify(("user", "00000001"))
        self.assert_groups(self.group.pk)
        self.assert_groups(issued=issued)


class ConcurrentRuleApiTests(PublicationFixture, TransactionTestCase):
    serialized_rollback = True

    def test_concurrent_identical_create_requests_share_a_single_committed_receipt(self):
        request = {"revision": self.rule_request()["revision"], "requestId": str(uuid4()), "rule": self.rule}
        clients = [Client(enforce_csrf_checks=True) for _ in range(2)]
        for client in clients:
            client.force_login(self.user)
        both_missed = Barrier(2, timeout=10)
        replay = RuleRequest.replay

        def simultaneous_preflight(operation, *, locked=False):
            result = replay(operation, locked=locked)
            if not locked and result is None:
                both_missed.wait()
            return result

        def create(client):
            try:
                return self.rule_request("post", "/rules", request, browser=client, status=201)
            finally:
                connections.close_all()

        with patch.object(RuleRequest, "replay", simultaneous_preflight), ThreadPoolExecutor(2) as pool:
            first, second = pool.map(create, clients)
        self.assertEqual(first, second)
        self.assertEqual(IdentityGroupRuleDefinition.objects.count(), 1)
        self.assertEqual(IdentityGroupRuleReceipt.objects.count(), 1)
        self.assertEqual(IdentityAuditEvent.objects.filter(action="identity_group_rule_saved").count(), 1)
