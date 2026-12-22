from django.db import IntegrityError, transaction
from django.db.migrations.exceptions import IrreversibleError
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase
from django.utils import timezone

from .migration_testing import isolated_migration_database


class ArtifactStorageMigrationTests(TransactionTestCase):
    serialized_rollback = True
    previous = [("app_core", "0065_self_deliverable_receipts")]
    current = [("app_core", "0066_artifact_storage_locator")]

    def owner(self, apps, alias):
        def objects(name):
            return apps.get_model("app_core", name).objects.using(alias)

        user = apps.get_model("auth", "User").objects.using(alias).create(username="artifact-storage")
        workspace = objects("Workspace").create(name="Artifact storage", createdBy_id=user.pk)
        membership = objects("WorkspaceMembership").create(workspace_id=workspace.pk, user_id=user.pk, role="owner")
        config = objects("ModelConfig").create(displayName="Fixture")
        with transaction.atomic(using=alias):
            session = objects("Session").create(workspace_id=workspace.pk, owner_id=user.pk)
            environment = objects("SessionEnvironment").create(session_id=session.pk)
            objects("Session").filter(pk=session.pk).update(current_environment_id=environment.pk)
        return objects("AgentRun").create(
            workspace_id=workspace.pk, session_id=session.pk, environment_id=environment.pk, user_id=user.pk,
            membership_ref=membership.pk, modelConfig_id=config.pk, prompt="Publish",
        )

    def artifact(self, apps, alias, run):
        return apps.get_model("app_core", "Artifact").objects.using(alias).create(
            workspace_id=run.workspace_id, session_id=run.session_id, agent_run_id=run.pk, createdBy_id=run.user_id,
            displayName="report.bin", safeFilename="report.bin", storageKey="artifacts/report.bin",
            sizeBytes=3, sha256="sha256:" + "a" * 64, status="staging",
        )

    def publication(self, apps, alias, run):
        return apps.get_model("app_core", "ArtifactPublication").objects.using(alias).create(
            publicationId="pub_fixture", agent_run_id=run.pk,
            authorizationDigest="sha256:" + "b" * 64, toolCallId="call", filename="report.bin",
            sizeBytes=3, sha256="sha256:" + "a" * 64, status="staging",
        )

    def test_delegated_tool_upgrade_keeps_parent_identities_and_receipts(self):
        old = [("app_core", "0082_segment_source_context")]
        target = [("app_core", "0083_delegated_tool_origins")]
        with isolated_migration_database(old) as database:
            alias = database.alias
            before = MigrationExecutor(database).loader.project_state(old).apps
            run = self.owner(before, alias)
            publication = self.publication(before, alias, run)
            event = before.get_model("app_core", "SessionEvent").objects.using(alias).create(
                eventId="parent-call", workspace_id=run.workspace_id, session_id=run.session_id,
                agent_run_id=run.pk, sequence=1, agent_run_sequence=1, createdAtMs=1,
                projects_to_agent_run_stream=True, payload={"type": "tool_call"})
            before.get_model("app_core", "MaterialResultSnapshot").objects.using(alias).create(
                pk="result", call_id=event.pk, payload={"items": []}, sha256=publication.sha256)
            before.get_model("app_core", "MaterialEvidenceReceipt").objects.using(alias).create(
                pk="receipt", call_id=event.pk, authorizationDigest=publication.authorizationDigest,
                responseText="{}", modelProjection={}, evidence=[])
            MigrationExecutor(database).migrate(target)
            after = MigrationExecutor(database).loader.project_state(target).apps
            upgraded = after.get_model("app_core", "ArtifactPublication").objects.using(alias).get(pk=publication.pk)
            self.assertEqual((upgraded.subagentJobId, upgraded.toolCallId), ("", publication.toolCallId))
            for name in ("MaterialEvidenceReceipt", "MaterialResultSnapshot"):
                row = after.get_model("app_core", name).objects.using(alias).get()
                self.assertEqual((row.call_id, row.child_call_id), (event.pk, None))
                with self.assertRaises(IntegrityError), transaction.atomic(using=alias):
                    after.get_model("app_core", name).objects.using(alias).update(call_id=None)

    def test_legacy_artifact_or_publication_blocks_upgrade_without_mutating_records(self):
        with isolated_migration_database(self.previous) as database:
            alias = database.alias
            old = MigrationExecutor(database).loader.project_state(self.previous).apps
            run = self.owner(old, alias)
            for name, create in (("ArtifactPublication", self.publication), ("Artifact", self.artifact)):
                with self.subTest(record=name):
                    row = create(old, alias, run)
                    rows = old.get_model("app_core", name).objects.using(alias).filter(pk=row.pk)
                    original = rows.values().get()
                    with self.assertRaisesRegex(RuntimeError, "requires a fresh development database"):
                        MigrationExecutor(database).migrate(self.current)
                    self.assertNotIn(self.current[0], MigrationExecutor(database).loader.applied_migrations)
                    self.assertEqual(rows.values().get(), original)
                    rows.delete()

    def test_empty_upgrade_enforces_exact_version_and_published_receipt_constraints(self):
        with isolated_migration_database(self.previous) as database:
            alias = database.alias
            executor = MigrationExecutor(database)
            executor.migrate(self.current)
            executor = MigrationExecutor(database)
            executor.migrate(self.previous)
            executor = MigrationExecutor(database)
            executor.migrate(self.current)
            new = executor.loader.project_state(self.current).apps
            run = self.owner(new, alias)
            publication = self.publication(new, alias, run)
            publications = new.get_model("app_core", "ArtifactPublication").objects.using(alias).filter(pk=publication.pk)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(database).migrate(self.previous)
            self.assertTrue(publications.exists())

            artifact = self.artifact(new, alias, run)
            artifacts = new.get_model("app_core", "Artifact").objects.using(alias).filter(pk=artifact.pk)
            published_at = timezone.now()
            with self.assertRaisesRegex(IntegrityError, "artifact_published_timestamp"), transaction.atomic(using=alias):
                artifacts.update(status="published", storageWriteStarted=True, storageVersionId="version-001")
            with self.assertRaisesRegex(IntegrityError, "artifact_publication_published_binding"), transaction.atomic(using=alias):
                publications.update(status="published", publishedAt=published_at)
            with self.assertRaisesRegex(IntegrityError, "artifact_publication_published_binding"), transaction.atomic(using=alias):
                publications.update(status="published", artifact_id=artifact.pk)
            with self.assertRaisesRegex(IntegrityError, "artifact_storage_locator"), transaction.atomic(using=alias):
                artifacts.update(status="published", publishedAt=published_at)
            with self.assertRaisesRegex(IntegrityError, "artifact_storage_locator"), transaction.atomic(using=alias):
                artifacts.update(storageVersionId="version-001")
            artifacts.update(storageWriteStarted=True)
            for version in ("", "null"):
                with self.assertRaisesRegex(IntegrityError, "artifact_storage_locator"), transaction.atomic(using=alias):
                    artifacts.update(storageVersionId=version)
            artifacts.update(status="published", publishedAt=published_at, storageVersionId="version-001")
            publications.update(status="published", publishedAt=published_at, artifact_id=artifact.pk)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(database).migrate(self.previous)
            self.assertEqual(artifacts.get().storageVersionId, "version-001")
            self.assertEqual(publications.get().artifact_id, artifact.pk)
