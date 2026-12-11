"""Upgrade stored file manifests without rewriting issued authority or recovery facts."""
import io
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.db import transaction
from django.db.migrations.executor import MigrationExecutor
from django.test import TransactionTestCase, override_settings

from .migration_authorization_fixtures import historical_digest, historical_fixture, historical_signature
from .migration_testing import isolated_migration_database
from .migrations import _legacy_workspace_snapshots as conversion
from .test_workspace_snapshot_archive import canonical, sha
from .workspace_snapshot import validate_snapshot_stream
from .workspace_snapshot_publication import key_digest


class WorkspaceSnapshotLegacyConversionTests(TransactionTestCase):
    serialized_rollback = True
    old = [("app_core", "0073_session_observation_index")]
    converted = [("app_core", "0075_convert_legacy_workspace_snapshots")]
    current = [("app_core", "0076_remove_workspace_file_objects")]

    def setUp(self):
        super().setUp()
        storage = tempfile.TemporaryDirectory(prefix="snapshot-conversion-")
        self.addCleanup(storage.cleanup)
        self.enterContext(override_settings(MEDIA_ROOT=storage.name))
        self.root = Path(storage.name)

    def historical_rows(self, database, target):
        apps = MigrationExecutor(database).loader.project_state(target).apps
        return lambda name: apps.get_model("app_core", name).objects.using(database.alias)

    def seed(self, database):
        rows = self.historical_rows(database, self.old)
        user = rows("Workspace").model._meta.apps.get_model("auth", "User").objects.using(database.alias).create(
            username="snapshot-conversion",
        )
        workspace = rows("Workspace").create(name="Snapshot conversion", createdBy_id=user.pk)
        member = rows("WorkspaceMembership").create(workspace_id=workspace.pk, user_id=user.pk, role="owner")
        config = rows("ModelConfig").create(displayName="Retained")
        with transaction.atomic(using=database.alias):
            session = rows("Session").create(workspace_id=workspace.pk, owner_id=user.pk)
            environment = rows("SessionEnvironment").create(session_id=session.pk)
            rows("Session").filter(pk=session.pk).update(current_environment_id=environment.pk)
        run = rows("AgentRun").create(workspace_id=workspace.pk, user_id=user.pk, session_id=session.pk,
            environment_id=environment.pk, membership_ref=member.pk, modelConfig_id=config.pk,
            prompt="retained", status="completed")
        prefix = f"workspaces/{workspace.pk}/sessions/{session.pk}"
        contents = [b"packed executable", b"standalone body"]
        manifest = {"schema": "workspace.snapshot.v2", "files": [
            {"path": path, "sizeBytes": len(content), "sha256": sha(content), "executable": index == 0}
            for index, (path, content) in enumerate(zip(["bin/tool", "notes.txt"], contents, strict=True))
        ], "directories": ["bin", "empty"], "symlinks": [{"path": "tool", "target": "bin/tool"}]}
        manifest_bytes = canonical(manifest)
        original = {"generation": 1, "snapshotSha256": sha(manifest_bytes),
            "snapshotSizeBytes": len(manifest_bytes), "expandedSizeBytes": sum(map(len, contents)), "fileCount": 5}

        def register(key, kind, content=None, encoding="frameV1"):
            if content is not None:
                self.assertEqual(default_storage.save(key, ContentFile(content)), key)
            return rows("WorkspaceSnapshotObject").create(keyDigest=key_digest(key), storageKey=key,
                session_id=session.pk, kind=kind, snapshotEncoding=encoding, registered=True)

        head = register(f"{prefix}/snapshots/1/{original['snapshotSha256'][7:]}.snapshot",
            "snapshot", manifest_bytes, "fileManifestV1")
        checkpoint = register(f"{prefix}/agent-runs/{run.pk}/execution-checkpoints/{'b' * 64}/"
            f"{original['snapshotSha256'][7:]}.snapshot", "snapshot", manifest_bytes, "fileManifestV1")
        rows("Session").filter(pk=session.pk).update(workspaceGeneration=original["generation"],
            workspaceStorageKey=head.storageKey, workspaceSnapshotEncoding="fileManifestV1",
            workspaceSnapshotSha256=original["snapshotSha256"], workspaceSnapshotSizeBytes=original["snapshotSizeBytes"],
            workspaceExpandedSizeBytes=original["expandedSizeBytes"], workspaceFileCount=original["fileCount"],
            workspaceLastAdvancedAgentRun_id=run.pk)
        pack_bytes = b"unrelated pack member" + contents[0]
        physical = register(f"{prefix}/file-packs/{'a' * 32}.pack", "filePack", pack_bytes)
        pack = rows("WorkspaceFilePack").create(object_id=physical.pk,
            verifiedPublicationToken=physical.publicationToken, sizeBytes=len(pack_bytes))
        for index, content in enumerate(contents):
            digest = sha(content)
            logical = register(f"{prefix}/files/{digest[7:9]}/{digest[7:]}.file", "file",
                None if index == 0 else content)
            file = rows("WorkspaceFileObject").create(object_id=logical.pk, sha256=digest, sizeBytes=len(content),
                verifiedPublicationToken=logical.publicationToken, pack_id=pack.pk if index == 0 else None,
                packOffset=len(pack_bytes) - len(content) if index == 0 else 0)
            for source in (head, checkpoint):
                rows("WorkspaceSnapshotFileReference").create(snapshot_id=source.pk, file_id=file.pk)
        baseline = {"generation": 0, "snapshotSha256": "", "snapshotSizeBytes": 0, "expandedSizeBytes": 0,
            "fileCount": 0}
        payload = historical_fixture() | {"id": "issued-" + run.pk, "workspaceId": workspace.pk,
            "userId": str(user.pk), "sessionId": session.pk,
            "agentRunId": run.pk, "modelConfigRef": config.pk, "sessionWorkspace": baseline}
        grant = rows("AgentRunAuthorization").create(id=payload["id"], agent_run_id=run.pk,
            payload=payload, digest=historical_digest(payload), signature=historical_signature(payload, "test-key"))
        receipt = rows("SessionWorkspacePreservation").create(id="sha256:" + "c" * 64,
            session_id=session.pk, agent_run_id=run.pk, origin_agent_run_id=run.pk, environment_id=environment.pk,
            authorization_digest=grant.digest, origin_authorization_digest=grant.digest,
            allocation_execution_id="execution:original", instance_id="instance_" + "d" * 64,
            container_id="e" * 64, profile_digest="sha256:" + "f" * 64, baseline=baseline, workspace=original,
            snapshot_encoding="fileManifestV1", storage_key=head.storageKey, creator_controller_epoch=1)
        payload_json = canonical({"workspaceSnapshot": {**original, "objectRef": checkpoint.storageKey}}).decode()
        self.seed_runtime(database, session, checkpoint, payload_json)
        return rows, session, run, grant, head, checkpoint, physical, receipt, manifest, payload_json

    def seed_runtime(self, database, session, checkpoint, payload_json):
        with database.cursor() as cursor:
            cursor.execute("CREATE SCHEMA IF NOT EXISTS runtime")
            cursor.execute("CREATE TABLE runtime.runtime_jobs(job_kind text, status text, "
                "session_id text, lease_expires_at_ms bigint)")
            cursor.execute("CREATE TABLE runtime.checkpoints(checkpoint_id text PRIMARY KEY, payload_json text)")
            cursor.execute("INSERT INTO runtime.checkpoints VALUES(%s,%s)", [checkpoint.pk, payload_json])
            cursor.execute("CREATE TABLE runtime.execution_instances(execution_id text, allocation_execution_id text, "
                "instance_id text, environment_id text, session_id text, profile_digest text, host_id text)")
            cursor.execute("CREATE TABLE runtime.resident_sandboxes(execution_id text, "
                "instance_id text, host_id text, environment_id text, container_id text, workspace_id text)")

    def test_forward_conversion_reads_pack_ranges_and_preserves_original_records(self):
        with isolated_migration_database(self.old) as database:
            rows, session, _, grant, head, checkpoint, physical, receipt, manifest, payload_json = self.seed(database)
            issued = rows("AgentRunAuthorization").values().get(pk=grant.pk)
            preserved = rows("SessionWorkspacePreservation").values().get(pk=receipt.pk)
            MigrationExecutor(database).migrate(self.converted)
            converted = self.historical_rows(database, self.converted)
            before = list(converted("WorkspaceSnapshotMigration").order_by("pk").values())
            # Deliberately replay before dropping the legacy schema.
            apps = MigrationExecutor(database).loader.project_state(self.converted).apps
            with database.schema_editor() as editor:
                conversion.convert_legacy_workspace_snapshots(apps, editor)
            self.assertEqual(list(converted("WorkspaceSnapshotMigration").order_by("pk").values()), before)
            MigrationExecutor(database).migrate(self.current)
            upgraded = self.historical_rows(database, self.current)
            current = upgraded("Session").get(pk=session.pk)
            self.assertEqual((current.workspaceGeneration, current.workspaceSnapshotEncoding), (1, "tarZstdV1"))
            self.assertEqual(upgraded("AgentRunAuthorization").values().get(pk=grant.pk), issued)
            self.assertEqual(upgraded("SessionWorkspacePreservation").values().get(pk=receipt.pk), preserved)
            mappings = {row.source_id: row for row in upgraded("WorkspaceSnapshotMigration").select_related("archive")}
            self.assertEqual(set(mappings), {head.pk, checkpoint.pk})
            self.assertEqual(current.workspaceStorageKey, mappings[head.pk].archive.storageKey)
            for mapping in mappings.values():
                archive = (self.root / mapping.archive.storageKey).read_bytes()
                self.assertEqual(validate_snapshot_stream(io.BytesIO(archive), {
                    "encoding": "tarZstdV1", "snapshotSha256": sha(archive),
                    "snapshotSizeBytes": mapping.archiveSizeBytes, "expandedSizeBytes": mapping.expandedSizeBytes,
                    "fileCount": mapping.fileCount,
                }), manifest)
                self.assertTrue(mapping.archive.storageKey.endswith(sha(archive)[7:] + ".snapshot"))
            with database.cursor() as cursor:
                cursor.execute("SELECT payload_json FROM runtime.checkpoints WHERE checkpoint_id=%s", [checkpoint.pk])
                self.assertEqual(cursor.fetchone()[0], payload_json)
                cursor.execute("SELECT to_regclass('public.app_core_workspacefileobject')")
                self.assertIsNone(cursor.fetchone()[0])
            self.assertTrue((self.root / physical.storageKey).exists())

    def test_corrupt_pack_and_lost_publication_transaction_leave_original_head(self):
        with isolated_migration_database(self.old) as database:
            rows, session, _, _, head, _, physical, _, _, _ = self.seed(database)
            path = self.root / physical.storageKey
            good = path.read_bytes()
            path.write_bytes(good[:-1] + b"x")
            with self.assertRaisesRegex(RuntimeError, "workspace_snapshot_migration_invalid_source"):
                MigrationExecutor(database).migrate(self.converted)
            self.assertEqual(rows("Session").get(pk=session.pk).workspaceStorageKey, head.storageKey)
            path.write_bytes(good)
            with patch.object(conversion, "_sync_directory", side_effect=OSError("publication interrupted")):
                with self.assertRaisesRegex(RuntimeError, "workspace_snapshot_migration_invalid_source"):
                    MigrationExecutor(database).migrate(self.converted)
            self.assertEqual(rows("Session").get(pk=session.pk).workspaceStorageKey, head.storageKey)
            self.assertEqual(list(self.root.rglob("*.tmp")), [])
            MigrationExecutor(database).migrate(self.current)
            upgraded = self.historical_rows(database, self.current)
            self.assertNotEqual(upgraded("Session").get(pk=session.pk).workspaceStorageKey, head.storageKey)

    def test_requires_active_lease_and_exact_legacy_preservation_to_drain(self):
        with isolated_migration_database(self.old) as database:
            rows, session, run, _, head, _, _, receipt, _, _ = self.seed(database)
            with database.cursor() as cursor:
                cursor.execute("INSERT INTO runtime.runtime_jobs VALUES('agent_run.lifecycle','running',%s,"
                    "(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint+60000)", [session.pk])
            with self.assertRaisesRegex(RuntimeError, "requires_drained_leases"):
                MigrationExecutor(database).migrate(self.converted)
            with database.cursor() as cursor:
                cursor.execute("UPDATE runtime.runtime_jobs SET status='succeeded'")
            rows("AgentRun").filter(pk=run.pk).update(status="queued")
            with self.assertRaisesRegex(RuntimeError, "requires_drained_session_baseline"):
                MigrationExecutor(database).migrate(self.converted)
            rows("AgentRun").filter(pk=run.pk).update(status="completed")
            with database.cursor() as cursor:
                cursor.execute("INSERT INTO runtime.execution_instances VALUES(%s,%s,%s,%s,%s,%s,'host')",
                    [receipt.allocation_execution_id, receipt.allocation_execution_id, receipt.instance_id,
                     receipt.environment_id, session.pk, receipt.profile_digest])
                cursor.execute("INSERT INTO runtime.resident_sandboxes VALUES(%s,%s,'host',%s,%s,%s)",
                    [receipt.allocation_execution_id, receipt.instance_id, receipt.environment_id,
                     receipt.container_id, session.workspace_id])
            with self.assertRaisesRegex(RuntimeError, "requires_drained_preservation"):
                MigrationExecutor(database).migrate(self.converted)
            self.assertEqual(rows("Session").get(pk=session.pk).workspaceStorageKey, head.storageKey)
            with database.cursor() as cursor:
                cursor.execute("DELETE FROM runtime.resident_sandboxes")
            MigrationExecutor(database).migrate(self.current)
