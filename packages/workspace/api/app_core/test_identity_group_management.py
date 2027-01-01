import json
from uuid import uuid4

from django.test import TestCase, override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator

from .deleted_resource_gc import expire_trash
from .identity_groups import active_group_matches
from .models import (
    IdentityAuditEvent, IdentityGroup, IdentityGroupRule, Source, SourceGrant, Workspace, WorkspaceGroup,
)
from .test_identity_group_http import RULE, RuleHttp
from .test_identity_provisioning import ProvisioningFlow
from .test_managed_identity_providers import ORIGIN


@override_settings(WEB_ORIGIN=ORIGIN)
class GroupManagementTests(RuleHttp, ProvisioningFlow, TestCase):
    def setUp(self):
        super().setUp()
        self.version = self.enable(allowedAttributes=["category"])
        self.server.claims = {"category": "student", "privateField": "private-value"}
        self.group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Students", createdBy=self.user)
        self.source = Source.objects.create(
            workspace=self.workspace, name="Library", sourceType="fileTree", createdBy=self.user, status="ready",
        )
        self.prefix = f"/api/workspaces/{self.workspace.pk}"
        self.library = self.prefix + f"/sources/{self.source.pk}/audience"
        self.rule = {
            "name": "Students", "providerId": "campus", "excludedUserIds": [],
            "targets": [{"groupId": self.group.pk, "exclusiveSet": "role"}],
            "condition": {"mode": "basic", "match": "all", "conditions": [
                {"attribute": "category", "operator": "equals", "values": ["student"]},
            ]},
        }

    def operation(self, method, url, data=None, status=200, browser=None):
        browser = browser or self.browser
        csrf = browser.get("/api/csrf").json()["csrfToken"]
        response = getattr(browser, method)(url, **({
            "data": json.dumps(data), "content_type": "application/json", "HTTP_X_CSRFTOKEN": csrf,
        } if data is not None else {}))
        self.assertEqual(response.status_code, status, response.content)
        route = url.replace(self.workspace.pk, "{workspace_id}").replace(self.source.pk, "{source_id}")
        responses = self.schema["paths"][route][method]["responses"]
        schema = next(v for k, v in responses.items() if str(k) == str(status))["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.schema["components"]}).validate(response.json())
        self.assertNotIn(self.server.client_secret.encode(), response.content)
        self.assertNotIn(b"private-value", response.content)
        return response.json()

    def test_mutually_exclusive_groups_cannot_share_the_same_provider_condition(self):
        other = WorkspaceGroup.objects.create(workspace=self.workspace, name="Staff", createdBy=self.user)
        self.publish_rule(self.rule)
        second = {
            **self.rule, "name": "Staff", "condition": {**self.rule["condition"], "match": "any"},
            "targets": [{"groupId": other.pk, "exclusiveSet": "role"}],
        }
        preview = self.preview_rule("save", rule=second)
        self.assertCountEqual(preview["issues"], [
            {"scope": "target", "groupId": group.pk, "reason": "exclusive_set"} for group in (self.group, other)
        ])
        self.save_candidate(second, status=409)
        self.assertFalse(IdentityGroup.objects.filter(group=other).exists())
        second["targets"][0]["exclusiveSet"] = ""
        self.assertEqual(self.preview_rule("save", rule=second)["kind"], "validation")
        self.publish_rule(second)

    def test_preview_then_save_and_replace_revokes_old_result_without_affecting_an_unchanged_rule(self):
        config = self.rule_request("get", "/options")
        self.assertEqual(config["providers"], [{
            "id": "campus", "displayName": "Campus", "attributes": ["category"], "directoryGroups": [],
        }])
        preview = self.preview_rule("save", rule=self.rule)
        self.assertEqual(preview["kind"], "validation")
        self.assertEqual(preview["affectedGroupIds"], [self.group.pk])
        self.assertFalse(IdentityGroup.objects.exists())
        draft = self.save_candidate(self.rule)
        rule_id = draft["ruleId"]
        self.assertEqual(self.rule_request("get", RULE, rule_id=rule_id)["candidate"], self.rule)
        self.assertFalse(IdentityGroup.objects.exists())
        self.rule_request("post", "/rules", {
            "revision": config["revision"], "requestId": str(uuid4()), "rule": self.rule,
        }, status=409)
        self.rule_action("activate", rule_id)
        member = self.sign_in()
        path = self.prefix + f"/groups/{self.group.pk}/members"
        self.assertEqual(len(self.browser.get(path).json()["members"]), 1)
        execution = IdentityGroupRule.objects.get()
        self.rule_action("deactivate", rule_id)
        self.save_candidate(self.rule, rule_id)
        self.assertEqual(IdentityGroupRule.objects.get().pk, execution.pk)
        self.assertEqual(len(self.browser.get(path).json()["members"]), 1)
        self.rule["condition"]["conditions"][0]["values"] = ["staff"]
        self.save_candidate(self.rule, rule_id)
        self.assertEqual(len(self.browser.get(path).json()["members"]), 1)
        self.rule_action("activate", rule_id)
        self.assertEqual(self.browser.get(path).json()["members"], [])
        self.assertEqual(member.get("/api/me").status_code, 200)
        self.assertEqual(IdentityAuditEvent.objects.filter(action="identity_group_rule_saved").count(), 2)

    def test_recreating_a_profile_rule_does_not_reauthorize_earlier_work(self):
        rule_id = self.publish_rule(self.rule)
        self.sign_in()
        issued = timezone.now()

        def authorized(at):
            return active_group_matches(self.workspace.pk, issued_at=at).filter(rule__target_id=self.group.pk).exists()

        self.assertTrue(authorized(issued))
        self.rule_action("deactivate", rule_id)
        self.rule_action("delete", rule_id, removeAssignments=True)
        self.assertFalse(authorized(issued))
        self.publish_rule(self.rule)
        self.sign_in()
        self.assertFalse(authorized(issued))
        self.assertTrue(authorized(timezone.now()))

    def test_nonadmin_manual_members_cross_workspace_and_unapproved_fields(self):
        guest = self.sign_in()
        data = {"revision": self.rule_request()["revision"], "requestId": str(uuid4()), "rule": self.rule}
        self.rule_request(browser=guest, status=404)
        self.rule_request("post", "/rules", data, browser=guest, status=404)
        self.rule_request("post", "/preview", {
            "revision": data["revision"], "intent": "save", "rule": self.rule,
        }, browser=guest, status=404)
        self.rule_request("post", "/rules", {**data, "other": True}, status=400)
        self.rule_request("post", "/rules", data, csrf=False, status=403)
        second = Workspace.objects.create(name="Other", createdBy=self.user)
        foreign = WorkspaceGroup.objects.create(workspace=second, createdBy=self.user, name="Other")
        self.save_candidate({**self.rule, "targets": [{"groupId": foreign.pk, "exclusiveSet": ""}]}, status=400)
        self.group.members.add(self.membership)
        self.rule_request("post", "/rules", data, status=409)
        self.rule["condition"]["conditions"][0]["attribute"] = "privateField"
        preview = self.preview_rule("save", rule=self.rule)
        self.assertCountEqual(preview["issues"], [
            {"scope": "target", "groupId": self.group.pk, "reason": "manual_members"},
            {"scope": "field", "field": "rule.condition", "reason": "attribute_unavailable"},
        ])
        self.save_candidate(self.rule, status=409)
        self.assertTrue(self.group.members.filter(pk=self.membership.pk).exists())
        self.assertFalse(IdentityGroupRule.objects.exists())

    def test_disabled_source_allows_retaining_unchanged_rules_but_no_new_assignments(self):
        other = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Other")
        self.publish_rule(self.rule)
        second = {
            **self.rule, "name": "Staff", "targets": [{"groupId": other.pk, "exclusiveSet": ""}],
            "condition": {"mode": "basic", "match": "all", "conditions": [
                {"attribute": "category", "operator": "equals", "values": ["staff"]},
            ]},
        }
        rule_id = self.publish_rule(second)
        self.toggle(self.version, False)
        disabled = self.rule_request()
        self.assertEqual(self.rule_request("get", "/options")["providers"], [])
        self.assertEqual({item["source"]["status"] for item in disabled["rules"]}, {"providerUnavailable"})
        self.rule_action("deactivate", rule_id)
        self.rule_action("delete", rule_id, removeAssignments=True)
        remaining, = self.rule_request()["rules"]
        self.assertEqual(self.rule_request("get", RULE, rule_id=remaining["ruleId"])["candidate"], self.rule)
        self.save_candidate(second, status=409)

    def check_trash(self, *, expire):
        rule_id = self.publish_rule(self.rule)
        data = {"revision": self.operation("get", self.library)["revision"], "groupIds": [self.group.pk]}
        self.operation("put", self.library, data)
        path = self.prefix + f"/sources/{self.source.pk}"
        csrf = self.browser.get("/api/csrf").json()["csrfToken"]
        self.assertEqual(self.browser.delete(path, HTTP_X_CSRFTOKEN=csrf).status_code, 200)
        self.assert_restricted_removal(rule_id, self.group.pk)
        self.assertTrue(self.source.audience.exists())
        if expire:
            expire_trash(timezone.now(), dry_run=True)
            self.assertTrue(self.source.audience.exists())
            expire_trash(timezone.now(), dry_run=False)
        else:
            self.assertEqual(self.browser.delete(path + "/trash", HTTP_X_CSRFTOKEN=csrf).status_code, 200)
        self.assertFalse(self.source.audience.exists())
        self.rule_action("delete", rule_id, removeAssignments=True)

    def test_purge_releases_audience_only_after_permanent_deletion(self):
        self.check_trash(expire=False)

    def test_expired_source_no_longer_blocks_rule_removal(self):
        self.check_trash(expire=True)

    def test_restricted_library_requires_both_a_grant_and_a_group_and_blocks_rule_removal(self):
        rule_id = self.publish_rule(self.rule)
        guest = self.sign_in()
        read = self.operation("get", self.library)
        data = {"revision": read["revision"], "groupIds": [self.group.pk]}
        everyone = WorkspaceGroup.objects.create(
            workspace=self.workspace, createdBy=self.user, name="Everyone", kind="all_members",
        )
        grant = SourceGrant.objects.create(
            workspace=self.workspace, source=self.source, workspaceGroup=everyone, createdBy=self.user,
        )
        self.operation("put", self.library, data, 409)
        data["revision"] = self.operation("get", self.library)["revision"]
        self.operation("put", self.library, data, 409)
        self.assertTrue(self.source.grants.filter(pk=grant.pk).exists())
        grant.delete()
        data["revision"] = self.operation("get", self.library)["revision"]
        self.operation("put", self.library, {**data, "groupIds": [everyone.pk]}, 400)
        self.operation("put", self.library, data)
        self.assertEqual(guest.get(self.prefix + "/sources").json()["sources"], [])
        SourceGrant.objects.create(workspace=self.workspace, source=self.source, workspaceGroup=self.group,
                                   accessLevel="control", createdBy=self.user)
        self.assertEqual(len(guest.get(self.prefix + "/sources").json()["sources"]), 1)
        self.operation("get", self.library, status=404, browser=guest)
        data = {"revision": self.operation("get", self.library)["revision"], "groupIds": []}
        self.operation("put", self.library, data, 404, guest)
        self.assertEqual(self.rule_request("get", RULE, rule_id=rule_id)["candidate"], self.rule)
        self.assert_restricted_removal(rule_id, self.group.pk)
        self.operation("put", self.library, data)
        self.rule_action("delete", rule_id, removeAssignments=True)
        self.assertEqual(guest.get(self.prefix + "/sources").json()["sources"], [])
