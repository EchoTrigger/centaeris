"""An upgrade must not reinterpret manual memberships as verified identities."""
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .migration_testing import isolated_migration_database


class IdentityGroupMigrationTests(TransactionTestCase):
    serialized_rollback = True
    previous = [("app_core", "0095_identity_approval_time")]
    current = [("app_core", "0096_identity_group_eligibility")]

    def test_upgrade_preserves_memberships_and_grants_without_assigning_identities(self):
        with isolated_migration_database(self.previous) as db:
            executor = MigrationExecutor(db)
            apps = executor.loader.project_state(self.previous).apps

            def records(name):
                return apps.get_model("app_core", name).objects.using(db.alias)

            users = apps.get_model("auth", "User").objects.using(db.alias)
            owner = users.create(username="owner")
            member = users.create(username="member")
            workspace = records("Workspace").create(name="Existing", createdBy_id=owner.pk)
            memberships = records("WorkspaceMembership")
            memberships.create(workspace=workspace, user_id=owner.pk, role="owner")
            existing = memberships.create(workspace=workspace, user_id=member.pk, role="member")

            common = {"workspace": workspace, "createdBy_id": owner.pk}
            everyone = records("WorkspaceGroup").create(**common, name="Everyone", kind="all_members")
            manual = records("WorkspaceGroup").create(**common, name="Research", kind="custom")
            manual.members.add(existing)
            source = records("Source").create(**common, name="Library", sourceType="fileTree", status="ready")
            grants = records("SourceGrant")
            shared = grants.create(**common, source=source, workspaceGroup=everyone, accessLevel="read")
            extra = grants.create(**common, source=source, workspaceGroup=manual, accessLevel="write")

            executor.migrate(self.current)
            apps = executor.loader.project_state(self.current).apps
            self.assertCountEqual(
                records("WorkspaceMembership").filter(workspace_id=workspace.pk).values_list("user__username", "role"),
                [("owner", "owner"), ("member", "member")],
            )
            groups = records("WorkspaceGroup")
            self.assertFalse(groups.get(pk=everyone.pk, kind="all_members").members.exists())
            self.assertEqual(groups.get(pk=manual.pk, kind="custom").members.get().pk, existing.pk)
            self.assertCountEqual(
                records("SourceGrant").filter(workspace_id=workspace.pk, source_id=source.pk)
                .values_list("pk", "workspaceGroup_id", "accessLevel"),
                [(shared.pk, everyone.pk, "read"), (extra.pk, manual.pk, "write")],
            )
            for name in ("IdentityGroup", "IdentityGroupRule", "IdentityGroupVerification",
                         "IdentityGroupMatch", "IdentityGroupPause", "SourceAudience"):
                with self.subTest(model=name):
                    self.assertFalse(records(name).exists())
