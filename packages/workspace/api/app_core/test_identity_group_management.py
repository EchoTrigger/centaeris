import json

from django.test import TestCase, override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator

from .deleted_resource_gc import expire_trash
from .identity_groups import active_group_matches
from .models import (
    IdentityAuditEvent, IdentityGroup, IdentityGroupMatch, IdentityGroupRule, Source, SourceGrant, Workspace,
    WorkspaceGroup,
)
from .test_identity_provisioning import ProvisioningFlow
from .test_managed_identity_providers import ORIGIN


@override_settings(WEB_ORIGIN=ORIGIN)
class GroupManagementTests(ProvisioningFlow, TestCase):
    def setUp(self):
        super().setUp()
        self.version = self.enable(allowedAttributes=["category"])
        self.server.claims = {"category": "student", "privateField": "private-value"}
        self.group = WorkspaceGroup.objects.create(workspace=self.workspace, name="Students", createdBy=self.user)
        self.source = Source.objects.create(
            workspace=self.workspace, name="Library", sourceType="fileTree", createdBy=self.user, status="ready",
        )
        self.prefix = f"/api/workspaces/{self.workspace.pk}"
        self.path = self.prefix + "/identity-groups"
        self.library = self.prefix + f"/sources/{self.source.pk}/audience"
        self.rules = self.path + "/rules"
        self.condition = {"kind": "basic", "match": "all", "conditions": [
            {"attribute": "category", "operator": "equals", "values": ["student"]},
        ]}
        self.rule = {
            "name": "Students", "providerId": "campus", "condition": self.condition,
            "targets": [{"groupId": self.group.pk, "exclusiveSet": "role"}], "excludedUserIds": [],
        }

    def operation(self, method, url, data=None, status=200, browser=None):
        browser = browser or self.browser
        headers = {}
        if method != "get":
            headers["HTTP_X_CSRFTOKEN"] = browser.get("/api/csrf").json()["csrfToken"]
        if data is not None:
            headers.update(data=json.dumps(data), content_type="application/json")
        response = getattr(browser, method)(url, **headers)
        self.assertEqual(response.status_code, status, response.content)
        route = url.split("?")[0].replace(self.workspace.pk, "{workspace_id}").replace(self.source.pk, "{source_id}")
        if "/rules/" in route:
            prefix, suffix = route.split("/rules/")
            route = prefix + "/rules/{rule_id}" + suffix[len(suffix.split("/")[0]):]
        responses = self.schema["paths"][route][method]["responses"]
        definition = next(v for k, v in responses.items() if str(k) == str(status))
        if status == 204:
            self.assertEqual(response.content, b"")
            return
        schema = definition["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.schema["components"]}).validate(response.json())
        self.assertNotIn(self.server.client_secret.encode(), response.content)
        self.assertNotIn(b"private-value", response.content)
        return response.json()

    def revision(self):
        return self.operation("get", self.path)["revision"]

    def create(self, **changes):
        body = {**self.rule, **changes, "revision": self.revision()}
        identity = self.operation("post", self.rules, body, 201)
        return self.rules + "/" + identity["id"]

    def change(self, path, action, status=204):
        revision = self.revision()
        if action == "delete":
            return self.operation("delete", path + "?revision=" + revision, status=status)
        return self.operation("post", path + "/" + action, {"revision": revision}, status)

    def test_mutually_exclusive_groups_cannot_share_the_same_provider_condition(self):
        other = WorkspaceGroup.objects.create(workspace=self.workspace, name="Staff", createdBy=self.user)
        targets = [*self.rule["targets"], {"groupId": other.pk, "exclusiveSet": "role"}]
        data = {**self.rule, "revision": self.revision(), "targets": targets}
        error = self.operation("post", self.rules, data, 409)
        self.assertEqual(error["error"], "identity_group_exclusive_set")
        self.assertFalse(IdentityGroup.objects.exists())
        one = self.create()
        self.change(one, "activate")
        data.update(revision=self.revision(), condition={**self.condition, "match": "any"}, targets=targets[1:])
        self.operation("post", self.rules, data, 409)
        data["targets"][0]["exclusiveSet"] = ""
        self.operation("post", self.rules, data, 201)

    def test_save_activate_rename_and_edit_revoke_only_obsolete_matches(self):
        initial = self.operation("get", self.path)
        self.assertEqual(initial["providers"], [{
            "id": "campus", "displayName": "Campus", "attributes": ["category"], "directoryGroups": [],
        }])
        sample = {"providerId": "campus", "condition": self.condition, "attributes": {"category": "student"}}
        self.assertEqual(self.operation("post", self.path + "/preview", sample), {"result": "matched"})
        self.assertFalse(IdentityGroup.objects.exists())
        path = self.create()
        saved = self.operation("get", self.path)["rules"][0]
        self.assertEqual(saved, {**self.rule, "id": path.split("/")[-1], "status": "inactive",
                                 "actions": ["edit", "activate", "delete"]})
        self.operation("post", path + "/activate", {"revision": initial["revision"]}, 409)
        self.sign_in()
        self.assertFalse(IdentityGroupMatch.objects.exists())
        self.change(path, "activate")
        self.assertFalse(IdentityGroupMatch.objects.exists())
        self.operation("put", path, {**self.rule, "revision": self.revision()}, 409)
        self.change(path, "delete", 409)
        member = self.sign_in()
        roster = self.prefix + f"/groups/{self.group.pk}/members"
        self.assertEqual(len(self.browser.get(roster).json()["members"]), 1)
        self.change(path, "deactivate")
        self.rule["name"] = "Enrolled"
        self.operation("put", path, {**self.rule, "revision": self.revision()})
        self.assertEqual(len(self.browser.get(roster).json()["members"]), 1)
        self.condition["conditions"][0]["values"] = ["staff"]
        self.operation("put", path, {**self.rule, "revision": self.revision()})
        self.assertEqual(self.browser.get(roster).json()["members"], [])
        self.assertEqual(member.get("/api/me").status_code, 200)
        self.assertEqual(IdentityAuditEvent.objects.filter(action="identity_group_rules_saved").count(), 3)

    def test_preview_is_an_isolated_boolean_condition_not_an_assignment(self):
        sample = {"providerId": "campus", "condition": {"kind": "cel", "expression": 'size(attributes["category"]) <= 8'}}
        for value, result in [("00123456", "matched"), ("001234567", "notMatched"), (12345678, "notMatched"),
                              ([], "notMatched"), (None, "notMatched"), ("", "notMatched")]:
            data = {**sample, "attributes": {"category": value}}
            self.assertEqual(self.operation("post", self.path + "/preview", data), {"result": result})
        self.assertEqual(self.operation("post", self.path + "/preview", {**sample, "attributes": {}}),
                         {"result": "notMatched"})
        for expression in ['attributes["privateField"] == "staff"', 'size(attributes["category"])', "1 +"]:
            body = {**self.rule, "condition": {"kind": "cel", "expression": expression}, "revision": self.revision()}
            self.operation("post", self.rules, body, 400)
        self.assertFalse(IdentityGroupRule.objects.exists())
        self.assertFalse(IdentityGroupMatch.objects.exists())

    def test_exclusions_apply_to_all_targets_and_removal_does_not_grant(self):
        other = WorkspaceGroup.objects.create(workspace=self.workspace, name="Library", createdBy=self.user)
        self.rule["targets"].append({"groupId": other.pk, "exclusiveSet": ""})
        path = self.create()
        self.change(path, "activate")
        self.sign_in()
        matches = active_group_matches(self.workspace.pk)
        self.assertEqual(matches.count(), 2)
        uid = str(matches.first().verification.membership.user_id)
        self.change(path, "deactivate")
        self.operation("put", path, {**self.rule, "revision": self.revision(), "excludedUserIds": [uid]})
        self.assertFalse(matches.exists())
        self.change(path, "activate")
        self.sign_in()
        self.assertFalse(matches.exists())
        self.change(path, "deactivate")
        self.operation("put", path, {**self.rule, "revision": self.revision()})
        self.change(path, "activate")
        self.assertFalse(matches.exists())
        self.sign_in()
        self.assertEqual(matches.count(), 2)
        self.change(path, "deactivate")
        self.operation("put", path, {**self.rule, "targets": self.rule["targets"][:1], "revision": self.revision()})
        self.assertEqual(matches.get().rule.target_id, self.group.pk)

    def test_recreating_a_profile_rule_does_not_reauthorize_earlier_work(self):
        path = self.create()
        self.change(path, "activate")
        self.sign_in()
        issued = timezone.now()

        def authorized(at):
            return active_group_matches(self.workspace.pk, issued_at=at).filter(rule__target_id=self.group.pk).exists()

        self.assertTrue(authorized(issued))
        self.change(path, "deactivate")
        self.assertTrue(authorized(issued))
        self.change(path, "delete")
        self.assertFalse(authorized(issued))
        self.change(self.create(), "activate")
        self.sign_in()
        self.assertFalse(authorized(issued))
        self.assertTrue(authorized(timezone.now()))

    def test_nonadmin_manual_members_cross_workspace_and_unapproved_fields(self):
        guest = self.sign_in()
        data = {**self.rule, "revision": self.revision()}
        self.operation("get", self.path, status=404, browser=guest)
        self.operation("post", self.rules, data, 404, guest)
        sample = {"providerId": "campus", "condition": self.condition, "attributes": {}}
        self.operation("post", self.path + "/preview", sample, 404, guest)
        self.operation("post", self.rules, {**data, "other": True}, 400)
        self.assertEqual(self.browser.post(self.rules, data, content_type="application/json").status_code, 403)
        second = Workspace.objects.create(name="Other", createdBy=self.user)
        foreign = WorkspaceGroup.objects.create(workspace=second, createdBy=self.user, name="Other")
        self.operation("post", self.rules, {**data, "targets": [{"groupId": foreign.pk, "exclusiveSet": ""}]}, 400)
        self.group.members.add(self.membership)
        self.operation("post", self.rules, data, 409)
        data["revision"] = self.revision()
        self.assertEqual(self.operation("post", self.rules, data, 409)["error"], "identity_group_manual_members")
        self.condition["conditions"][0]["attribute"] = "privateField"
        self.assertEqual(self.operation("post", self.rules, data, 409)["error"], "identity_group_attribute_unavailable")
        self.assertTrue(self.group.members.filter(pk=self.membership.pk).exists())
        self.assertFalse(IdentityGroupRule.objects.exists())

    def test_disabled_source_allows_deletion_but_no_new_assignments(self):
        first = self.create()
        self.change(first, "activate")
        other = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Other")
        second = self.create(targets=[{"groupId": other.pk, "exclusiveSet": ""}])
        self.toggle(self.version, False)
        self.assertEqual(self.operation("get", self.path)["providers"], [])
        self.change(second, "activate", 409)
        self.change(second, "delete")
        saved = self.operation("get", self.path)
        self.assertEqual([rule["id"] for rule in saved["rules"]], [first.split("/")[-1]])
        self.operation("post", self.rules, {**self.rule, "revision": saved["revision"]}, 409)

    def check_trash(self, *, expire):
        rule = self.create()
        self.change(rule, "activate")
        data = {"revision": self.operation("get", self.library)["revision"], "groupIds": [self.group.pk]}
        self.operation("put", self.library, data)
        path = self.prefix + f"/sources/{self.source.pk}"
        csrf = self.browser.get("/api/csrf").json()["csrfToken"]
        self.assertEqual(self.browser.delete(path, HTTP_X_CSRFTOKEN=csrf).status_code, 200)
        self.change(rule, "deactivate")
        self.change(rule, "delete", 409)
        self.assertTrue(self.source.audience.exists())
        if expire:
            expire_trash(timezone.now(), dry_run=True)
            self.assertTrue(self.source.audience.exists())
            expire_trash(timezone.now(), dry_run=False)
        else:
            self.assertEqual(self.browser.delete(path + "/trash", HTTP_X_CSRFTOKEN=csrf).status_code, 200)
        self.assertFalse(self.source.audience.exists())
        self.change(rule, "delete")

    def test_purge_releases_audience_only_after_permanent_deletion(self):
        self.check_trash(expire=False)

    def test_expired_source_no_longer_blocks_rule_removal(self):
        self.check_trash(expire=True)

    def test_restricted_library_requires_both_a_grant_and_a_group_and_blocks_rule_removal(self):
        rule = self.create()
        self.change(rule, "activate")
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
        self.change(rule, "deactivate")
        error = self.change(rule, "delete", 409)
        self.assertEqual(error, {"groupId": self.group.pk, "error": "identity_group_restricted_source"})
        self.operation("put", self.library, data)
        self.change(rule, "delete")
        self.assertEqual(guest.get(self.prefix + "/sources").json()["sources"], [])
        self.assertEqual(self.operation("get", self.path)["rules"], [])
