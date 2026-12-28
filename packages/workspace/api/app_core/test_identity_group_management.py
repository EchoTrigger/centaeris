import json

from django.test import TestCase, override_settings
from django.utils import timezone
from jsonschema import Draft202012Validator

from .deleted_resource_gc import expire_trash
from .identity_groups import active_group_matches
from .models import (
    IdentityAuditEvent, IdentityGroup, IdentityGroupRule, Source, SourceGrant, Workspace, WorkspaceGroup,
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
        self.rule = {
            "groupId": self.group.pk, "providerId": "campus", "exclusiveSet": "role", "match": "all",
            "conditions": [{"attribute": "category", "operator": "equals", "values": ["student"]}],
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

    def initial(self):
        config = self.operation("get", self.path)
        self.assertEqual(config["providers"], [{
            "id": "campus", "displayName": "Campus", "attributes": ["category"], "directoryGroups": [],
        }])
        return {"revision": config["revision"], "rules": [self.rule]}

    def test_mutually_exclusive_groups_cannot_share_the_same_provider_condition(self):
        other = WorkspaceGroup.objects.create(workspace=self.workspace, name="Staff", createdBy=self.user)
        payload = self.initial()
        payload["rules"].append({**self.rule, "match": "any", "groupId": other.pk})
        preview = self.operation("post", self.path + "/preview", payload)
        self.assertCountEqual(preview["conflicts"], [
            {"groupId": group.pk, "reason": "exclusive_set"} for group in (self.group, other)
        ])
        self.operation("put", self.path, payload, 409)
        self.assertFalse(IdentityGroup.objects.exists())
        payload["rules"][1]["exclusiveSet"] = ""
        self.assertEqual(self.operation("post", self.path + "/preview", payload)["conflicts"], [])
        self.operation("put", self.path, payload)

    def test_preview_then_save_and_replace_revokes_old_result_without_affecting_an_unchanged_rule(self):
        payload = self.initial()
        preview = self.operation("post", self.path + "/preview", payload)
        self.assertEqual(preview, {"conflicts": [], "affectedGroupIds": [self.group.pk]})
        self.assertFalse(IdentityGroup.objects.exists())
        config = self.operation("put", self.path, payload)
        self.assertEqual(config["rules"], [self.rule])
        self.operation("put", self.path, payload, 409)
        member = self.sign_in()
        path = self.prefix + f"/groups/{self.group.pk}/members"
        self.assertEqual(len(self.browser.get(path).json()["members"]), 1)
        payload["revision"] = config["revision"]
        self.operation("put", self.path, payload)
        self.assertEqual(len(self.browser.get(path).json()["members"]), 1)
        self.rule["conditions"][0]["values"] = ["staff"]
        self.operation("put", self.path, payload)
        self.assertEqual(self.browser.get(path).json()["members"], [])
        self.assertEqual(member.get("/api/me").status_code, 200)
        self.assertEqual(IdentityAuditEvent.objects.filter(action="identity_group_rules_saved").count(), 2)

    def test_recreating_a_profile_rule_does_not_reauthorize_earlier_work(self):
        config = self.operation("put", self.path, self.initial())
        self.sign_in()
        issued = timezone.now()

        def authorized(at):
            return active_group_matches(self.workspace.pk, issued_at=at).filter(rule__target_id=self.group.pk).exists()

        self.assertTrue(authorized(issued))
        self.operation("put", self.path, {"revision": config["revision"], "rules": []})
        self.assertFalse(authorized(issued))
        self.operation("put", self.path, self.initial())
        self.sign_in()
        self.assertFalse(authorized(issued))
        self.assertTrue(authorized(timezone.now()))

    def test_nonadmin_manual_members_cross_workspace_and_unapproved_fields(self):
        guest = self.sign_in()
        data = self.initial()
        self.operation("get", self.path, status=404, browser=guest)
        self.operation("put", self.path, data, 404, guest)
        self.operation("post", self.path + "/preview", data, 404, guest)
        self.operation("put", self.path, {**data, "other": True}, 400)
        self.assertEqual(self.browser.put(self.path, json.dumps(data), content_type="application/json").status_code, 403)
        second = Workspace.objects.create(name="Other", createdBy=self.user)
        foreign = WorkspaceGroup.objects.create(workspace=second, createdBy=self.user, name="Other")
        self.operation("put", self.path, {**data, "rules": [{**self.rule, "groupId": foreign.pk}]}, 400)
        self.group.members.add(self.membership)
        self.operation("put", self.path, data, 409)
        current = self.initial()
        self.rule["conditions"][0]["attribute"] = "privateField"
        preview = self.operation("post", self.path + "/preview", current)
        self.assertEqual({c["reason"] for c in preview["conflicts"]}, {"manual_members", "attribute_unavailable"})
        self.operation("put", self.path, current, 409)
        self.assertTrue(self.group.members.filter(pk=self.membership.pk).exists())
        self.assertFalse(IdentityGroupRule.objects.exists())

    def test_disabled_source_allows_retaining_unchanged_rules_but_no_new_assignments(self):
        data = self.initial()
        other = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Other")
        data["revision"] = self.operation("get", self.path)["revision"]
        data["rules"].append({
            **self.rule, "groupId": other.pk,
            "conditions": [{"attribute": "category", "operator": "equals", "values": ["staff"]}],
        })
        self.operation("put", self.path, data)
        self.toggle(self.version, False)
        disabled = self.operation("get", self.path)
        self.assertEqual(disabled["providers"], [])
        payload = {"revision": disabled["revision"], "rules": [self.rule]}
        saved = self.operation("put", self.path, payload)
        self.assertEqual(saved["rules"], [self.rule])
        self.operation("put", self.path, {**data, "revision": saved["revision"]}, 409)

    def check_trash(self, *, expire):
        config = self.operation("put", self.path, self.initial())
        data = {"revision": self.operation("get", self.library)["revision"], "groupIds": [self.group.pk]}
        self.operation("put", self.library, data)
        path = self.prefix + f"/sources/{self.source.pk}"
        csrf = self.browser.get("/api/csrf").json()["csrfToken"]
        self.assertEqual(self.browser.delete(path, HTTP_X_CSRFTOKEN=csrf).status_code, 200)
        removal = {"revision": config["revision"], "rules": []}
        self.operation("put", self.path, removal, 409)
        self.assertTrue(self.source.audience.exists())
        if expire:
            expire_trash(timezone.now(), dry_run=True)
            self.assertTrue(self.source.audience.exists())
            expire_trash(timezone.now(), dry_run=False)
        else:
            self.assertEqual(self.browser.delete(path + "/trash", HTTP_X_CSRFTOKEN=csrf).status_code, 200)
        self.assertFalse(self.source.audience.exists())
        self.operation("put", self.path, removal)

    def test_purge_releases_audience_only_after_permanent_deletion(self):
        self.check_trash(expire=False)

    def test_expired_source_no_longer_blocks_rule_removal(self):
        self.check_trash(expire=True)

    def test_restricted_library_requires_both_a_grant_and_a_group_and_blocks_rule_removal(self):
        config = self.operation("put", self.path, self.initial())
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
        delete = {"revision": self.operation("get", self.path)["revision"], "rules": []}
        preview = self.operation("post", self.path + "/preview", delete)
        self.assertEqual(preview["conflicts"], [{"groupId": self.group.pk, "reason": "restricted_source"}])
        self.operation("put", self.path, delete, 409)
        self.operation("put", self.library, data)
        self.operation("put", self.path, delete)
        self.assertEqual(guest.get(self.prefix + "/sources").json()["sources"], [])
        self.assertEqual(config["rules"], [self.rule])
