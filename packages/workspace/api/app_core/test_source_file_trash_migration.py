from django.db import IntegrityError, transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from .migration_testing import isolated_migration_database


class SourceFileTrashMigrationTests(TransactionTestCase):
    serialized_rollback = True

    def test_legacy_tombstone_stays_final_and_only_live_paths_are_unique(self):
        previous = [("app_core", "0080_explicit_answer_citations")]
        target = [("app_core", "0081_source_file_trash")]
        with isolated_migration_database(previous) as database:
            alias = database.alias
            old = MigrationExecutor(database).loader.project_state(previous).apps
            user = old.get_model("auth", "User").objects.using(alias).create(username="trash-upgrade")
            workspace = old.get_model("app_core", "Workspace").objects.using(alias).create(
                name="Existing", createdBy_id=user.pk)
            source = old.get_model("app_core", "Source").objects.using(alias).create(
                workspace_id=workspace.pk, sourceType="fileTree", name="Files", createdBy_id=user.pk)
            files = old.get_model("app_core", "SourceObject").objects.using(alias)
            fields = dict(workspace_id=workspace.pk, source_id=source.pk, sourceVersion="v1",
                          objectType="file", displayName="report.txt")
            deleted = files.create(**fields, displayPath="old/report.txt", status="deleted",
                                   deletedAt=timezone.now(), deletionGeneration=1)
            live = files.create(**fields, displayPath="current/report.txt", status="ready")
            MigrationExecutor(database).migrate(target)
            new = MigrationExecutor(database).loader.project_state(target).apps
            files = new.get_model("app_core", "SourceObject").objects.using(alias)
            self.assertEqual(files.get(pk=deleted.pk).deletedFromStatus, "")
            self.assertEqual(files.get(pk=live.pk).status, "ready")
            files.create(**fields, displayPath=deleted.displayPath, status="ready")
            with self.assertRaises(IntegrityError), transaction.atomic(using=alias):
                files.create(**fields, displayPath=live.displayPath, status="ready")
