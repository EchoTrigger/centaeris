"""A pre-retry child keeps its original admission without obtaining replay permission."""
from django.db import connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .migration_testing import isolated_migration_database


class ChatChildMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_preserves_original_admission(self):
        previous = [("app_core", "0115_chat_child")]
        target = [("app_core", "0116_chat_child_retry_attempt")]
        with isolated_migration_database(previous) as db:
            alias = db.alias
            old = MigrationExecutor(db).loader.project_state(previous).apps
            user = old.get_model("auth", "User").objects.create(username="child-upgrade")
            workspace = old.get_model("app_core", "Workspace").objects.create(name="Existing", createdBy_id=user.pk)
            member = old.get_model("app_core", "WorkspaceMembership").objects.create(
                workspace_id=workspace.pk, user_id=user.pk,
            )
            model = old.get_model("app_core", "ModelConfig").objects.create()
            sessions = old.get_model("app_core", "Session").objects
            with transaction.atomic(using=alias):
                session = sessions.create(workspace_id=workspace.pk, owner_id=user.pk)
                environment = old.get_model("app_core", "SessionEnvironment").objects.create(session_id=session.pk)
                sessions.filter(pk=session.pk).update(current_environment_id=environment.pk)
            run = old.get_model("app_core", "AgentRun").objects.create(
                workspace_id=workspace.pk, user_id=user.pk, membership_ref=member.pk, session_id=session.pk,
                environment_id=environment.pk, modelConfig_id=model.pk, prompt="test", status="completed",
            )
            children = old.get_model("app_core", "ChatChild").objects
            child = children.create(id="child", parent_id=run.pk, call_id="call", agent_id="agent", prompt="task",
                                    description="test", route_digest="f" * 64, attempt_id="original", status="failed")
            before = children.values().get(pk=child.pk)
            current = MigrationExecutor(db).migrate(target).apps
            after = current.get_model("app_core", "ChatChild").objects.values().get(pk=child.pk)
            self.assertEqual(after, {**before, "rejected_attempt_id": None})

            current.get_model("app_core", "ChatChild").objects.filter(pk=child.pk).update(rejected_attempt_id="denied")
            merged = [("app_core", "0118_merge_chat_retry_identity_rules")]
            apps = MigrationExecutor(db).migrate(merged).apps
            upgraded = apps.get_model("app_core", "ChatChild").objects.values().get(pk=child.pk)
            self.assertEqual(upgraded, {**before, "rejected_attempt_id": "denied"})
            self.assertFalse(apps.get_model("app_core", "IdentityGroupRuleDefinition").objects.exists())
            executor = MigrationExecutor(db)
            self.assertEqual(len(executor.loader.graph.leaf_nodes("app_core")), 1)
            self.assertEqual(executor.migration_plan(merged), [])
        with connection.cursor() as cursor:
            cursor.execute("SELECT 1 FROM pg_database WHERE datname = %s", [alias])
            self.assertIsNone(cursor.fetchone())
