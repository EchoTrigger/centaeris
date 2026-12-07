from django.contrib.auth import get_user_model
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase

from .migration_testing import isolated_migration_database
from .models import Workspace, WorkspaceMembership


class WorkspaceNavigationSchemaTests(SimpleTestCase):
    def test_openapi_describes_visible_items_and_mutation_responses(self):
        from api.ninja_api import api

        schema = api.get_openapi_schema()
        operation = schema["paths"]["/api/workspaces/{workspace_id}/navigation"]["patch"]
        self.assertEqual(
            operation["requestBody"]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/WorkspaceNavigationRequest",
        )
        for status in (200, 400, 401, 403):
            self.assertIn(status, operation["responses"])
        self.assertEqual(
            operation["responses"][200]["content"]["application/json"]["schema"]["$ref"],
            "#/components/schemas/WorkspaceEnvelope",
        )
        for status in (400, 401, 403):
            self.assertEqual(
                operation["responses"][status]["content"]["application/json"]["schema"]["$ref"],
                "#/components/schemas/ErrorResponse",
            )
        components = schema["components"]["schemas"]
        request = components["WorkspaceNavigationRequest"]
        self.assertFalse(request["additionalProperties"])
        self.assertEqual(request["required"], ["navigationItems"])
        variants = request["properties"]["navigationItems"]["anyOf"]
        items = next(item for item in variants if item["type"] == "array")
        self.assertTrue(items["uniqueItems"])
        self.assertCountEqual(items["items"]["enum"], [
            "inbox", "myIssues", "reviews", "agent", "library", "extensions", "favorites",
            "teamHome", "teamIssues", "teamProjects", "teamViews", "teamLoops",
        ])
        self.assertIn({"type": "null"}, variants)
        response = components["WorkspaceResponse"]
        self.assertIn("navigationItems", response["required"])
        self.assertEqual(response["properties"]["navigationItems"]["anyOf"], variants)


class WorkspaceNavigationTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model().objects
        cls.owner = user.create_user("navigation-owner")
        cls.admin = user.create_user("navigation-admin")
        cls.member = user.create_user("navigation-member")
        cls.outsider = user.create_user("navigation-outsider")
        cls.workspace = Workspace.objects.create(name="Navigation", createdBy=cls.owner)
        cls.other = Workspace.objects.create(name="Other", createdBy=cls.owner)
        for actor, role in [(cls.owner, "owner"), (cls.admin, "admin"), (cls.member, "member")]:
            WorkspaceMembership.objects.create(workspace=cls.workspace, user=actor, role=role)
        WorkspaceMembership.objects.create(workspace=cls.other, user=cls.owner, role="owner")
        WorkspaceMembership.objects.create(workspace=cls.other, user=cls.admin, role="member")
        cls.url = f"/api/workspaces/{cls.workspace.pk}/navigation"

    def update(self, payload, *, client=None, url=None, **headers):
        return (client or self.client).patch(url or self.url, payload, content_type="application/json", **headers)

    def list_navigation(self):
        response = self.client.get("/api/workspaces")
        self.assertEqual(response.status_code, 200, response.content)
        return {item["id"]: item["navigationItems"] for item in response.json()["workspaces"]}

    def test_members_see_saved_preferences_and_updates_stay_in_the_workspace(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.list_navigation(), {self.workspace.pk: None, self.other.pk: None})

        updated = self.update({"navigationItems": ["library", "favorites", "teamLoops"]})
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertEqual(updated.json()["workspace"]["navigationItems"], ["library", "favorites", "teamLoops"])
        self.assertEqual(self.list_navigation(), {
            self.workspace.pk: ["library", "favorites", "teamLoops"],
            self.other.pk: None,
        })

        self.client.force_login(self.member)
        self.assertEqual(self.list_navigation(), {self.workspace.pk: ["library", "favorites", "teamLoops"]})
        self.client.force_login(self.admin)
        self.assertEqual(self.update({"navigationItems": []}).json()["workspace"]["navigationItems"], [])
        self.assertEqual(self.list_navigation()[self.workspace.pk], [])
        self.assertIsNone(self.update({"navigationItems": None}).json()["workspace"]["navigationItems"])
        self.assertIsNone(self.list_navigation()[self.workspace.pk])

    def test_writes_require_current_workspace_admin_and_csrf(self):
        payload = {"navigationItems": []}
        self.assertEqual(self.update(payload).status_code, 401)
        for actor in (self.member, self.outsider):
            self.client.force_login(actor)
            response = self.update(payload)
            self.assertEqual(response.status_code, 403)
            self.assertEqual(response.json(), {"error": "workspace_navigation_forbidden"})
        self.client.force_login(self.admin)
        self.assertEqual(
            self.update(payload, url=f"/api/workspaces/{self.other.pk}/navigation").status_code, 403,
        )
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.owner)
        self.assertEqual(self.update(payload, client=csrf).status_code, 403)
        self.assertIsNone(self.list_navigation()[self.workspace.pk])
        token = csrf.get("/api/csrf").json()["csrfToken"]
        self.assertEqual(self.update(payload, client=csrf, HTTP_X_CSRFTOKEN=token).status_code, 200)
        self.assertEqual(self.list_navigation()[self.workspace.pk], [])

    def test_invalid_payloads_leave_the_previous_selection_intact(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.update({"navigationItems": ["agent"]}).status_code, 200)
        for payload in (
            {}, {"navigation_items": []}, {"navigationItems": [], "workspaceId": self.other.pk},
            {"navigationItems": "agent"}, {"navigationItems": {"agent": True}},
            {"navigationItems": [None]}, {"navigationItems": [True]},
            {"navigationItems": ["settings"]}, {"navigationItems": ["agent", "agent"]},
        ):
            with self.subTest(payload=payload):
                response = self.update(payload)
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json(), {"error": "workspace_navigation_invalid"})
        self.assertEqual(self.list_navigation()[self.workspace.pk], ["agent"])


class WorkspaceNavigationMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_existing_workspace_starts_with_defaults(self):
        before = [("app_core", "0067_merge_agent_run_cleanup_and_artifact_storage")]
        after = [("app_core", "0068_workspace_navigation_items")]
        with isolated_migration_database(before) as database:
            apps = MigrationExecutor(database).loader.project_state(before).apps
            users = apps.get_model("auth", "User").objects.using(database.alias)
            owner = users.create(username="navigation-before-migration")
            workspaces = apps.get_model("app_core", "Workspace").objects.using(database.alias)
            workspace = workspaces.create(name="Existing Workspace", createdBy_id=owner.pk)
            MigrationExecutor(database).migrate(after)
            apps = MigrationExecutor(database).loader.project_state(after).apps
            migrated = apps.get_model("app_core", "Workspace").objects.using(database.alias).get(pk=workspace.pk)
            self.assertEqual(migrated.name, "Existing Workspace")
            self.assertIsNone(migrated.navigation_items)
