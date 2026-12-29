from django.contrib.auth import get_user_model
from django.db.migrations.executor import MigrationExecutor
from django.test import Client, SimpleTestCase, TestCase, TransactionTestCase

from .migration_testing import isolated_migration_database
from .feature_access import feature_allowed
from .models import Workspace, WorkspaceFeaturePolicy, WorkspaceGroup, WorkspaceMembership


class WorkspaceNavigationSchemaTests(SimpleTestCase):
    def test_group_feature_contract_replaces_the_sidebar_editor(self):
        from api.ninja_api import api

        schema = api.get_openapi_schema()
        self.assertNotIn("/api/workspaces/{workspace_id}/navigation", schema["paths"])
        path = schema["paths"]["/api/workspaces/{workspace_id}/groups/{group_id}/features"]
        ref = "#/components/schemas/GroupFeatures"
        self.assertEqual(path["put"]["requestBody"]["content"]["application/json"]["schema"]["$ref"], ref)
        for method in ("get", "put"):
            responses = path[method]["responses"]
            self.assertEqual(responses[200]["content"]["application/json"]["schema"]["$ref"], ref)
            for status in (400, 401, 403, 404, 409):
                self.assertEqual(responses[status]["content"]["application/json"]["schema"]["$ref"],
                                 "#/components/schemas/ErrorResponse")
        components = schema["components"]["schemas"]
        policy = components["GroupFeatures"]
        self.assertFalse(policy["additionalProperties"])
        self.assertCountEqual(policy["required"], ["items", "revision"])
        variants = policy["properties"]["items"]["anyOf"]
        items = next(item for item in variants if item["type"] == "array")
        self.assertTrue(items["uniqueItems"])
        self.assertCountEqual(items["items"]["enum"], ["agent", "library", "extensions"])
        self.assertIn({"type": "null"}, variants)
        workspace = components["WorkspaceResponse"]
        for field in ("navigationItems", "featureItems"):
            self.assertIn(field, workspace["required"])
            self.assertEqual(workspace["properties"][field]["anyOf"], variants)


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
        cls.membership = WorkspaceMembership.objects.get(workspace=cls.workspace, user=cls.member)
        WorkspaceMembership.objects.create(workspace=cls.other, user=cls.owner, role="owner")
        WorkspaceMembership.objects.create(workspace=cls.other, user=cls.admin, role="member")
        cls.everyone = WorkspaceGroup.objects.create(
            workspace=cls.workspace, createdBy=cls.owner, kind="all_members", name="Everyone",
        )
        cls.a, cls.b = [WorkspaceGroup.objects.create(
            workspace=cls.workspace, createdBy=cls.owner, name=name,
        ) for name in ("A", "B")]
        cls.other_group = WorkspaceGroup.objects.create(workspace=cls.other, createdBy=cls.owner, name="Other")

    def path(self, group):
        return f"/api/workspaces/{self.workspace.pk}/groups/{group.pk}/features"

    def save(self, group, items, revision=0, *, client=None, **headers):
        return (client or self.client).put(self.path(group), {"items": items, "revision": revision},
                                           content_type="application/json", **headers)

    def summary(self, client):
        response = client.get("/api/workspaces")
        self.assertEqual(response.status_code, 200, response.content)
        return next(item for item in response.json()["workspaces"] if item["id"] == self.workspace.pk)

    def test_untouched_sidebar_is_not_an_access_policy(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.client.get(self.path(self.everyone)).json(), {
            "items": ["agent", "library"], "revision": 0,
        })
        self.assertEqual(self.client.get(self.path(self.a)).json(), {"items": None, "revision": 0})
        browser = Client()
        browser.force_login(self.member)
        for menu, expected in (
            (None, None), ([], ["agent"]), (["inbox", "teamIssues", "favorites", "library"], ["agent", "library"]),
        ):
            Workspace.objects.filter(pk=self.workspace.pk).update(navigation_items=menu)
            summary = self.summary(browser)
            self.assertEqual(summary["navigationItems"], expected)
            self.assertIsNone(summary["featureItems"])
            group = self.client.get(self.path(self.everyone)).json()
            self.assertEqual(group["items"], ["agent", "library"] if menu is None else expected)
            self.assertTrue(feature_allowed(self.membership, "extensions"))
        self.assertEqual(self.client.get(self.path(self.everyone)).json(),
                         {"items": ["agent", "library"], "revision": 0})
        self.assertFalse(WorkspaceFeaturePolicy.objects.exists())
        self.assertFalse(feature_allowed(self.membership, "unknown"))

    def test_only_explicit_custom_sets_intersect_and_membership_changes_are_live(self):
        self.client.force_login(self.admin)
        browser = Client()
        browser.force_login(self.member)
        self.a.members.add(self.membership)
        self.b.members.add(self.membership)
        defaults = ["agent", "library", "extensions"]
        self.assertEqual(self.save(self.everyone, defaults).status_code, 200)
        self.assertEqual(self.summary(browser)["featureItems"], defaults)
        self.assertEqual(self.save(self.a, ["agent", "library"]).status_code, 200)
        self.assertFalse(feature_allowed(self.membership, "extensions"))
        self.assertTrue(feature_allowed(self.membership, "library"))
        self.assertEqual(self.save(self.b, ["agent", "extensions"]).status_code, 200)
        summary = self.summary(browser)
        self.assertEqual(summary["navigationItems"], ["agent"])
        self.assertEqual(summary["featureItems"], ["agent"])
        self.assertFalse(feature_allowed(self.membership, "extensions"))
        self.assertFalse(feature_allowed(self.membership, "library"))
        self.a.members.remove(self.membership)
        self.assertTrue(feature_allowed(self.membership, "extensions"))
        self.assertEqual(self.summary(browser)["featureItems"], ["agent", "extensions"])
        self.assertEqual(self.save(self.b, None, 1).json(), {"revision": 2, "items": None})
        self.assertEqual(self.summary(browser)["featureItems"], defaults)
        self.assertTrue(feature_allowed(self.membership, "library"))
        stale = self.save(self.b, ["agent"])
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json(), {"error": "feature_policy_changed"})
        self.assertEqual(self.client.get(self.path(self.b)).json(), {"revision": 2, "items": None})
        self.assertIsNone(self.summary(self.client)["featureItems"])
        self.assertTrue(feature_allowed(WorkspaceMembership.objects.get(
            workspace=self.workspace, user=self.admin), "library"))

    def test_access_requires_a_current_admin_in_the_same_workspace_and_writes_require_csrf(self):
        self.assertEqual(self.save(self.a, ["agent"]).status_code, 401)
        self.assertEqual(self.client.get(self.path(self.a)).status_code, 401)
        for actor in (self.member, self.outsider):
            self.client.force_login(actor)
            self.assertEqual(self.save(self.a, ["agent"]).status_code, 404)
            self.assertEqual(self.client.get(self.path(self.a)).status_code, 404)
        self.client.force_login(self.owner)
        self.assertEqual(self.save(self.other_group, ["agent"]).status_code, 404)
        self.assertEqual(self.client.get(self.path(self.other_group)).status_code, 404)
        self.assertEqual(self.client.get(self.path(self.a) + "?extra=1").status_code, 400)
        csrf = Client(enforce_csrf_checks=True)
        csrf.force_login(self.admin)
        self.assertEqual(self.save(self.a, ["agent"], client=csrf).status_code, 403)
        self.assertFalse(WorkspaceFeaturePolicy.objects.exists())
        token = csrf.get("/api/csrf").json()["csrfToken"]
        self.assertEqual(self.save(self.a, ["agent"], client=csrf, HTTP_X_CSRFTOKEN=token).status_code, 200)
        WorkspaceMembership.objects.filter(workspace=self.workspace, user=self.admin).update(role="member")
        self.assertEqual(self.save(self.a, ["agent"], 1, client=csrf, HTTP_X_CSRFTOKEN=token).status_code, 404)

    def test_invalid_payloads_leave_the_previous_selection_intact(self):
        self.client.force_login(self.owner)
        self.assertEqual(self.save(self.everyone, ["agent"]).status_code, 200)
        for invalid in (None, [], [None], [True], "agent", ["library"], ["agent", "inbox"], ["agent", "settings"], ["agent", "agent"]):
            with self.subTest(items=invalid):
                self.assertEqual(self.save(self.everyone, invalid, 1).status_code, 400)
        for payload in ({}, {"items": ["agent"]}, {"navigationItems": ["agent"], "revision": 1},
                        {"items": ["agent"], "revision": 1, "role": "owner"},
                        {"items": ["agent"], "revision": True}, {"items": ["agent"], "revision": -1}):
            with self.subTest(payload=payload):
                response = self.client.put(self.path(self.everyone), payload, content_type="application/json")
                self.assertEqual(response.status_code, 400, response.content)
                self.assertEqual(response.json()["error"], "feature_policy_invalid")
        self.assertEqual(self.client.get(self.path(self.everyone)).json(), {"items": ["agent"], "revision": 1})


class WorkspaceNavigationMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_upgrade_preserves_hidden_items_without_restricting_legacy_access(self):
        before = [("app_core", "0102_retire_login_proofs")]
        after = [("app_core", "0103_workspace_feature_access")]
        with isolated_migration_database(before) as database:
            apps = MigrationExecutor(database).loader.project_state(before).apps
            owner = apps.get_model("auth", "User").objects.using(database.alias).create(username="legacy-owner")
            for i, items in enumerate((None, [], ["inbox"])):
                workspace = apps.get_model("app_core", "Workspace").objects.using(database.alias).create(
                    name=f"Existing {i}", createdBy_id=owner.pk, navigation_items=items,
                )
                apps.get_model("app_core", "WorkspaceGroup").objects.using(database.alias).create(
                    workspace_id=workspace.pk, createdBy_id=owner.pk, name="Everyone", kind="all_members",
                )
            MigrationExecutor(database).migrate(after)
            apps = MigrationExecutor(database).loader.project_state(after).apps
            workspaces = apps.get_model("app_core", "Workspace").objects.using(database.alias)
            self.assertEqual(list(workspaces.order_by("name").values_list("navigation_items", flat=True)),
                             [None, [], ["inbox"]])
            self.assertFalse(apps.get_model("app_core", "WorkspaceFeaturePolicy").objects.using(database.alias).exists())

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
