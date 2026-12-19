from django.db import transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase

from .migration_testing import isolated_migration_database


class AnswerCitationMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_only_new_runs_require_explicit_references(self):
        previous = [("app_core", "0079_workspace_material_ranking")]
        target = [("app_core", "0080_explicit_answer_citations")]
        with isolated_migration_database(previous) as database:
            alias = database.alias
            old = MigrationExecutor(database).loader.project_state(previous).apps
            user = old.get_model("auth", "User").objects.using(alias).create(username="citation-upgrade")
            workspace = old.get_model("app_core", "Workspace").objects.using(alias).create(
                name="Existing", createdBy_id=user.pk)
            member = old.get_model("app_core", "WorkspaceMembership").objects.using(alias).create(
                workspace_id=workspace.pk, user_id=user.pk, role="owner")
            model = old.get_model("app_core", "ModelConfig").objects.using(alias).create(
                id="citation-model", displayName="Citation")
            sessions = old.get_model("app_core", "Session").objects.using(alias)
            with transaction.atomic(using=alias):
                session = sessions.create(workspace_id=workspace.pk, owner_id=user.pk)
                environment = old.get_model("app_core", "SessionEnvironment").objects.using(alias).create(
                    session_id=session.pk)
                sessions.filter(pk=session.pk).update(current_environment_id=environment.pk)
            fields = dict(workspace_id=workspace.pk, user_id=user.pk, membership_ref=member.pk,
                          session_id=session.pk, environment_id=environment.pk, modelConfig_id=model.pk,
                          prompt="test", status="completed")
            historic = old.get_model("app_core", "AgentRun").objects.using(alias).create(**fields)
            MigrationExecutor(database).migrate(target)
            new = MigrationExecutor(database).loader.project_state(target).apps
            runs = new.get_model("app_core", "AgentRun").objects.using(alias)
            self.assertFalse(runs.get(pk=historic.pk).explicit_answer_citations)
            self.assertTrue(runs.create(**fields).explicit_answer_citations)
