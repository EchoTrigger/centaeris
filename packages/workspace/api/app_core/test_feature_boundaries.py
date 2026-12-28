"""Browser access checks for members using the Agent-only feature set."""
import json

from django.contrib.auth import get_user_model
from django.test import TestCase

from .models import (
    Issue, UserLibraryObject, Workspace, WorkspaceFeaturePolicy, WorkspaceGroup, WorkspaceMembership,
)


class FeatureBoundaryTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(username="feature-member")
        self.owner = get_user_model().objects.create_user(username="feature-owner")
        self.space = Workspace.objects.create(name="School", createdBy=self.owner)
        WorkspaceMembership.objects.create(workspace=self.space, user=self.owner, role="owner")
        member = WorkspaceMembership.objects.create(workspace=self.space, user=self.user)
        group = WorkspaceGroup.objects.create(workspace=self.space, name="Students", createdBy=self.owner)
        group.members.add(member)
        self.policy = WorkspaceFeaturePolicy.objects.create(group=group, items=["agent"])
        self.url = f"/api/workspaces/{self.space.pk}"
        self.client.force_login(self.user)

    def test_agent_only_blocks_direct_navigation_and_writes_but_keeps_chat(self):
        for path in ("issues", "issue-templates", "notifications", "plugins", "skills", "trash"):
            with self.subTest(path=path):
                self.assertEqual(self.client.get(f"{self.url}/{path}").status_code, 404)
        response = self.client.post(self.url + "/issues", json.dumps({"title": "Hidden"}), content_type="application/json")
        self.assertEqual(response.status_code, 404)
        self.assertFalse(Issue.objects.filter(workspace=self.space).exists())
        self.assertEqual(self.client.get(self.url + "/sessions").status_code, 200)
        self.assertEqual(self.client.get("/api/upload-limits").status_code, 200)
        self.assertEqual(self.client.get("/api/library").status_code, 404)

    def test_live_changes_apply_without_a_new_login(self):
        self.policy.items = ["agent", "myIssues", "inbox"]
        self.policy.save()
        for path in ("issues", "notifications"):
            self.assertEqual(self.client.get(f"{self.url}/{path}").status_code, 200)
        self.policy.items = ["agent"]
        self.policy.save()
        for path in ("issues", "notifications"):
            self.assertEqual(self.client.get(f"{self.url}/{path}").status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.url + "/issues").status_code, 200)

    def test_other_workspace_keeps_personal_library_but_does_not_expand_search(self):
        other = Workspace.objects.create(name="Other", createdBy=self.owner)
        WorkspaceMembership.objects.create(workspace=other, user=self.user)
        item = UserLibraryObject.objects.create(
            owner=self.user, objectKind="file", displayName="Boundary.txt", contentType="text/plain",
            status="ready", sizeBytes=1, sha256="0" * 64, storageKey="library/boundary-test",
        )
        self.assertEqual(self.client.get("/api/library").status_code, 200)
        query = {"query": "Boundary"}
        allowed = self.client.get(f"/api/workspaces/{other.pk}/search", query).json()["matches"]
        self.assertEqual([row["title"] for row in allowed], [item.displayName])
        self.assertEqual(self.client.get(self.url + "/search", query).json()["matches"], [])
        hidden = self.url + "/search/materials/userLibraryObject/" + str(item.pk)
        self.assertEqual(self.client.get(hidden).status_code, 404)
