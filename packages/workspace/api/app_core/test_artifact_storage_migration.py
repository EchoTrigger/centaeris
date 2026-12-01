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

    def test_legacy_published_and_staging_records_keep_their_identity_and_local_bytes(self):
        with isolated_migration_database(self.previous) as database:
            alias = database.alias
            old = MigrationExecutor(database).loader.project_state(self.previous).apps

            def objects(name):
                return old.get_model("app_core", name).objects.using(alias)

            user = old.get_model("auth", "User").objects.using(alias).create(username="artifact-upgrade")
            workspace = objects("Workspace").create(name="Artifact upgrade", createdBy_id=user.pk)
            membership = objects("WorkspaceMembership").create(workspace_id=workspace.pk, user_id=user.pk, role="owner")
            config = objects("ModelConfig").create(displayName="Local")
            with transaction.atomic(using=alias):
                session = objects("Session").create(workspace_id=workspace.pk, owner_id=user.pk)
                environment = objects("SessionEnvironment").create(session_id=session.pk)
                objects("Session").filter(pk=session.pk).update(current_environment_id=environment.pk)
            run = objects("AgentRun").create(
                workspace_id=workspace.pk, session_id=session.pk, environment_id=environment.pk, user_id=user.pk,
                membership_ref=membership.pk, modelConfig_id=config.pk, prompt="Legacy publication",
            )
            for status, timestamp in (("published", timezone.now()), ("staging", None)):
                filename = f"{status}.bin"
                artifact = objects("Artifact").create(
                    workspace_id=workspace.pk, session_id=session.pk, agent_run_id=run.pk, createdBy_id=user.pk,
                    displayName=filename, safeFilename=filename, storageKey=f"artifacts/{filename}",
                    sizeBytes=3, sha256="sha256:" + "a" * 64, status=status, publishedAt=timestamp,
                )
                objects("ArtifactPublication").create(
                    publicationId=f"pub_{status}", agent_run_id=run.pk, artifact_id=artifact.pk,
                    authorizationDigest="sha256:" + "b" * 64, toolCallId=f"call-{status}", filename=filename,
                    sizeBytes=artifact.sizeBytes, sha256=artifact.sha256, status=status, publishedAt=timestamp,
                )
            original_artifacts = list(objects("Artifact").order_by("pk").values())
            original_publications = list(objects("ArtifactPublication").order_by("pk").values())
            MigrationExecutor(database).migrate(self.current)
            new = MigrationExecutor(database).loader.project_state(self.current).apps
            artifacts = new.get_model("app_core", "Artifact").objects.using(alias)
            publications = new.get_model("app_core", "ArtifactPublication").objects.using(alias)

            for original, actual in zip(original_artifacts, artifacts.order_by("pk").values(), strict=True):
                self.assertEqual(actual.pop("storageBackendId"), "local")
                self.assertIsNone(actual.pop("storageVersionId"))
                self.assertFalse(actual.pop("storageWriteStarted"))
                self.assertEqual(actual, original)
            self.assertEqual(list(publications.order_by("pk").values()), original_publications)

            with self.assertRaisesRegex(IntegrityError, "artifact_published_timestamp"), transaction.atomic(using=alias):
                artifacts.filter(status="published").update(publishedAt=None)
            with self.assertRaisesRegex(IntegrityError, "artifact_publication_published_binding"), transaction.atomic(using=alias):
                publications.filter(status="published").update(artifact_id=None)
            with self.assertRaisesRegex(IntegrityError, "artifact_storage_locator"), transaction.atomic(using=alias):
                artifacts.filter(status="published").update(storageBackendId="rustfs-primary")
            for version in ("", "null"):
                with self.assertRaisesRegex(IntegrityError, "artifact_storage_locator"), transaction.atomic(using=alias):
                    artifacts.filter(status="staging").update(
                        storageBackendId="rustfs-primary", storageWriteStarted=True, storageVersionId=version,
                    )
            artifacts.filter(status="staging").update(storageBackendId="rustfs-primary", storageWriteStarted=True)
            with self.assertRaises(IrreversibleError):
                MigrationExecutor(database).migrate(self.previous)
            self.assertTrue(artifacts.filter(storageBackendId="rustfs-primary", storageWriteStarted=True).exists())
