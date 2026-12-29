from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .migration_testing import isolated_migration_database


class IssueMaterialMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_forward_preserves_existing_issues_without_materials(self):
        previous, target = [("app_core", "0061_issue_executions")], [("app_core", "0062_issue_materials")]
        with isolated_migration_database(previous) as database:
            alias = database.alias
            old = MigrationExecutor(database).loader.project_state(previous).apps
            user = old.get_model("auth", "User").objects.using(alias).create(username="materials-upgrade")
            workspace = old.get_model("app_core", "Workspace").objects.using(alias).create(name="Existing", createdBy_id=user.pk)
            issue = old.get_model("app_core", "Issue").objects.using(alias).create(workspace_id=workspace.pk,
                creator_id=user.pk, title="Existing issue", version=4, status="inProgress")
            MigrationExecutor(database).migrate(target)
            new = MigrationExecutor(database).loader.project_state(target).apps
            current = new.get_model("app_core", "Issue").objects.using(alias).get(pk=issue.pk)
            self.assertEqual((current.title, current.version, current.status), ("Existing issue", 4, "inProgress"))
            self.assertFalse(new.get_model("app_core", "IssueMaterial").objects.using(alias).exists())
