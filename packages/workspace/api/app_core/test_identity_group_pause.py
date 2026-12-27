from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from jsonschema import Draft202012Validator

from .models import (
    IdentityAuditEvent, IdentityGroup, IdentityGroupPause, Workspace, WorkspaceGroup, WorkspaceMembership,
)
from .test_sso import BrowserFlow


class IdentityGroupPauseTests(BrowserFlow, TestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        from api.ninja_api import api
        cls.schema = api.get_openapi_schema()

    def setUp(self):
        super().setUp()
        self.admin = self.add_member("admin")
        self.reader = self.add_member("member")
        self.group = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Students")
        self.manual = WorkspaceGroup.objects.create(workspace=self.workspace, createdBy=self.user, name="Project")
        self.manual.members.add(self.reader)
        self.prefix = f"/api/workspaces/{self.workspace.pk}"

    def add_member(self, role, username=None):
        user = get_user_model().objects.create_user(username=username or role)
        return WorkspaceMembership.objects.create(workspace=self.workspace, user=user, role=role)

    def contract(self, response, path, method, status):
        self.assertEqual(response.status_code, status, response.content)
        responses = self.schema["paths"]["/api/workspaces/{workspace_id}" + path][method]["responses"]
        definition = next(value for key, value in responses.items() if str(key) == str(status))
        schema = definition["content"]["application/json"]["schema"]
        Draft202012Validator({**schema, "components": self.schema["components"]}).validate(response.json())
        return response.json()

    def patch(self, target, paused=True, *, status=200, payload=None, csrf=True, browser=None):
        client = browser or self.browser
        headers = {"HTTP_X_CSRFTOKEN": client.get("/api/csrf").json()["csrfToken"]} if csrf else {}
        response = client.patch(
            f"{self.prefix}/members/{target.pk}/identity-groups",
            {"identityGroupsPaused": paused} if payload is None else payload,
            content_type="application/json", **headers,
        )
        return self.contract(response, "/members/{membership_id}/identity-groups", "patch", status)

    def reader_row(self):
        data = self.contract(self.browser.get(self.prefix + "/members"), "/members", "get", 200)
        return next(row for row in data["members"] if row["membershipId"] == self.reader.pk)

    def test_admin_can_pause_and_resume_only_automatic_memberships(self):
        self.assertNotIn("identityGroupsPaused", self.reader_row())
        self.assertEqual(self.patch(self.reader, status=409)["error"], "workspace_identity_groups_unavailable")
        IdentityGroup.objects.create(group=self.group)
        self.browser.force_login(self.admin.user)
        groups = self.contract(self.browser.get(self.prefix + "/groups"), "/groups", "get", 200)["groups"]
        self.assertEqual({row["id"]: row["identityManaged"] for row in groups},
                         {self.group.pk: True, self.manual.pk: False})
        self.assertIs(self.reader_row()["identityGroupsPaused"], False)
        for state in (True, True, False, False):
            self.assertEqual(self.patch(self.reader, state), {"identityGroupsPaused": state})
            self.assertIs(self.reader_row()["identityGroupsPaused"], state)
            self.assertTrue(self.manual.members.filter(pk=self.reader.pk).exists())
        events = IdentityAuditEvent.objects.filter(
            workspace_id=self.workspace.pk, actor_id=self.admin.user_id, user_id=self.reader.user_id,
            resource_type="workspace_membership", resource_id=self.reader.pk,
        )
        self.assertCountEqual(events.values_list("action", flat=True), ["identity_groups_paused", "identity_groups_resumed"])

    def test_pause_rechecks_management_hierarchy_workspace_and_csrf(self):
        IdentityGroup.objects.create(group=self.group)
        self.patch(self.reader, status=401, csrf=False, browser=Client(enforce_csrf_checks=True))
        self.patch(self.reader, status=403, csrf=False)
        self.patch(self.membership, status=409)
        other = Workspace.objects.create(name="Other", createdBy=self.user)
        outside = WorkspaceMembership.objects.create(workspace=other, role="member", user=self.reader.user)
        self.patch(outside, status=404)
        self.browser.force_login(self.reader.user)
        self.patch(self.admin, status=404)
        self.browser.force_login(self.admin.user)
        self.patch(self.membership, status=403)
        self.patch(self.add_member("admin", "peer"), status=403)
        self.assertFalse(IdentityGroupPause.objects.exists())
        self.browser.force_login(self.user)
        self.patch(self.admin)
        self.assertTrue(IdentityGroupPause.objects.filter(workspace=self.workspace, user=self.admin.user).exists())

    def test_pause_rejects_unknown_fields_and_coercion(self):
        IdentityGroup.objects.create(group=self.group)
        for body in ({}, {"identity_groups_paused": True}, {"identityGroupsPaused": 1},
                     {"identityGroupsPaused": "false"}, {"identityGroupsPaused": False, "role": "owner"}):
            with self.subTest(body=body):
                result = self.patch(self.reader, payload=body, status=400)
                self.assertEqual(result, {"error": "workspace_member_identity_groups_invalid"})
        self.assertFalse(IdentityGroupPause.objects.exists())
