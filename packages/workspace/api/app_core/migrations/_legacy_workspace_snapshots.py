"""Offline forward conversion of released file-manifest snapshots."""
from contextlib import contextmanager
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile

from django.db import transaction
from django.db.models import Exists, OuterRef

from app_core.assets import _sync_directory
from app_core.resource_commit import require_durable_commit
from app_core.workspace_snapshot import (
    MAX_MANIFEST_BYTES, _manifest, validate_snapshot_stream,
    write_snapshot_archive,
)
from app_core.workspace_snapshot_gc import _checked_path, _local_storage_root, _session_prefix
from app_core.workspace_snapshot_publication import key_digest


LEGACY_ENCODING = "fileManifestV1"


class LegacyWorkspaceSnapshotError(RuntimeError):
    pass


def _require_drained(database, runs, receipts, session):
    # The services must already be stopped. Observe persisted lease ownership
    # because stopping a worker alone does not release its publication lease.
    if database.vendor == "postgresql":
        with database.cursor() as cursor:
            cursor.execute("SELECT to_regclass('runtime.runtime_jobs')")
            if cursor.fetchone()[0] is None:
                raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_runtime_state_unavailable")
            cursor.execute(
                "SELECT 1 FROM runtime.runtime_jobs WHERE session_id=%s "
                "AND job_kind='agent_run.lifecycle' AND status IN ('leased','running') "
                "AND lease_expires_at_ms>(EXTRACT(EPOCH FROM clock_timestamp())*1000)::bigint LIMIT 1",
                [session.pk],
            )
            if cursor.fetchone():
                raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_requires_drained_leases")
            if receipts.filter(session_id=session.pk, snapshot_encoding=LEGACY_ENCODING).exists():
                cursor.execute(
                    "SELECT 1 FROM public.app_core_sessionworkspacepreservation p "
                    "JOIN runtime.execution_instances i ON i.execution_id=p.allocation_execution_id "
                    "AND i.allocation_execution_id=i.execution_id AND i.instance_id=p.instance_id "
                    "AND i.environment_id=p.environment_id AND i.session_id=p.session_id "
                    "AND i.profile_digest=p.profile_digest "
                    "JOIN runtime.resident_sandboxes s ON s.execution_id=i.execution_id "
                    "AND s.instance_id=i.instance_id AND s.host_id=i.host_id "
                    "AND s.environment_id=i.environment_id AND s.container_id=p.container_id "
                    "WHERE p.session_id=%s AND p.snapshot_encoding=%s AND s.workspace_id=%s LIMIT 1",
                    [session.pk, LEGACY_ENCODING, session.workspace_id],
                )
                if cursor.fetchone():
                    raise LegacyWorkspaceSnapshotError(
                        "workspace_snapshot_migration_requires_drained_preservation")
    if (session.workspaceSnapshotEncoding == LEGACY_ENCODING
            and runs.filter(session=session.pk, status__in=["queued", "running"]).exists()):
        raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_requires_drained_session_baseline")


def _legacy_snapshot(root, session, row, runs):
    prefix = _session_prefix(session)
    key = row.storageKey
    namespace, filename = key.rsplit("/", 1)
    match = re.fullmatch(r"([0-9a-f]{64})\.snapshot", filename)
    head_directory = re.fullmatch(re.escape(prefix) + r"/snapshots/([1-9][0-9]*)", namespace)
    checkpoint_directory = re.fullmatch(re.escape(prefix) + r"/agent-runs/([^/]+)/execution-checkpoints/[0-9a-f]{64}", namespace)
    checkpoint_owned = checkpoint_directory and runs.filter(session_id=session.pk, pk=checkpoint_directory[1]).exists()
    if (match is None or row.pk != key_digest(key) or not row.registered
            or not (head_directory or checkpoint_owned)):
        raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_invalid_source_key")
    with _checked_path(root, key, directory=False).open("rb") as source:
        raw = source.read(MAX_MANIFEST_BYTES + 1)
    digest = hashlib.sha256(raw).hexdigest()
    if not 0 < len(raw) <= MAX_MANIFEST_BYTES or digest != match[1]:
        raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_invalid_manifest_identity")
    parsed = json.loads(raw)
    descriptor = {
        "snapshotSha256": f"sha256:{digest}",
        "snapshotSizeBytes": len(raw),
        "expandedSizeBytes": sum(file["sizeBytes"] for file in parsed["files"]),
        "fileCount": sum(len(parsed.get(field, [])) for field in ("files", "directories", "symlinks")),
    }
    manifest = _manifest(raw, descriptor)
    canonical = {"schema": manifest["schema"], "files": [
        {field: file[field] for field in ("path", "sizeBytes", "sha256", "executable")}
        for file in manifest["files"]
    ]}
    if manifest["schema"] == "workspace.snapshot.v2":
        canonical["directories"] = manifest["directories"]
        canonical["symlinks"] = manifest["symlinks"]
    if key == session.workspaceStorageKey:
        expected = {
            "snapshotSha256": session.workspaceSnapshotSha256,
            "snapshotSizeBytes": session.workspaceSnapshotSizeBytes,
            "expandedSizeBytes": session.workspaceExpandedSizeBytes,
            "fileCount": session.workspaceFileCount,
        }
        if (not head_directory or int(head_directory[1]) != session.workspaceGeneration
                or session.workspaceSnapshotEncoding != LEGACY_ENCODING
                or not session.workspaceBaselineKnown or descriptor != expected):
            raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_invalid_head")
    return canonical, descriptor


def _legacy_file_reader(root, session, reference_rows, manifest):
    prefix = _session_prefix(session)
    files = {}
    for reference in reference_rows.select_related("file__object", "file__pack__object").iterator():
        file = reference.file
        logical = file.object
        digest = file.sha256.removeprefix("sha256:")
        expected_key = f"{prefix}/files/{digest[:2]}/{digest}.file"
        if (logical.session_id != session.pk or logical.kind != "file" or logical.state != "live"
                or logical.storageKey != expected_key or logical.pk != key_digest(expected_key)
                or file.verifiedPublicationToken != logical.publicationToken or file.sha256 in files):
            raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_invalid_file")
        pack = file.pack
        if pack is None:
            if file.packOffset != 0:
                raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_invalid_file_offset")
            files[file.sha256] = (logical.storageKey, file.sizeBytes, 0, file.sizeBytes)
            continue
        physical = pack.object
        if (physical.session_id != session.pk or physical.kind != "filePack" or physical.state != "live"
                or not re.fullmatch(re.escape(prefix) + r"/file-packs/[0-9a-f]{32}\.pack", physical.storageKey)
                or physical.pk != key_digest(physical.storageKey)
                or pack.verifiedPublicationToken != physical.publicationToken
                or file.packOffset + file.sizeBytes > pack.sizeBytes):
            raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_invalid_pack")
        files[file.sha256] = (physical.storageKey, pack.sizeBytes, file.packOffset, file.sizeBytes)

    if set(files) != {file["sha256"] for file in manifest["files"]}:
        raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_invalid_membership")

    @contextmanager
    def open_file(entry):
        key, capacity, offset, size = files[entry["sha256"]]
        if size != entry["sizeBytes"]:
            raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_file_size_mismatch")
        with _checked_path(root, key, directory=False).open("rb") as source:
            if os.fstat(source.fileno()).st_size != capacity:
                raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_invalid_backing_size")
            source.seek(offset)
            yield source

    return open_file


def _publish_archive(root, row, manifest, original, open_file):
    source_directory = row.storageKey.rsplit("/", 1)[0]
    parent = _checked_path(root, source_directory, directory=True)
    fd, path = tempfile.mkstemp(dir=parent, prefix=".centaeris-immutable-", suffix=".tmp")
    temporary = Path(path)
    try:
        with os.fdopen(fd, "w+b") as spool:
            encoded_manifest = json.dumps(manifest, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            descriptor = write_snapshot_archive(spool, encoded_manifest, original, open_file)
            spool.flush()
            spool.seek(0)
            if validate_snapshot_stream(spool, descriptor) != manifest:
                raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_archive_manifest_mismatch")
            os.fsync(spool.fileno())
        final_key = source_directory + "/" + descriptor["snapshotSha256"][7:] + ".snapshot"
        try:
            os.link(temporary, root / final_key)
        except FileExistsError:
            with _checked_path(root, final_key, directory=False).open("rb") as existing:
                if validate_snapshot_stream(existing, descriptor) != manifest:
                    raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_archive_collision")
        _sync_directory(parent)
        return final_key, descriptor
    finally:
        temporary.unlink(missing_ok=True)


def convert_legacy_workspace_snapshots(apps, schema_editor):
    database = schema_editor.connection
    alias = database.alias

    def rows(name):
        return apps.get_model("app_core", name).objects.using(alias)

    sessions = rows("Session").filter(purgedAt__isnull=True)
    objects = rows("WorkspaceSnapshotObject")
    migrations = rows("WorkspaceSnapshotMigration")
    runs = rows("AgentRun")
    references = rows("WorkspaceSnapshotFileReference")
    receipts = rows("SessionWorkspacePreservation")
    legacy = objects.filter(kind="snapshot", state="live", snapshotEncoding=LEGACY_ENCODING)
    pending = legacy.filter(~Exists(migrations.filter(source_id=OuterRef("pk"))))
    owners = sessions.filter(Exists(pending.filter(session_id=OuterRef("pk")))
                            | Exists(sessions.filter(pk=OuterRef("pk"), workspaceSnapshotEncoding=LEGACY_ENCODING)))
    owner_ids = list(owners.order_by("pk").values_list("pk", flat=True))
    if not owner_ids:
        return
    root = _local_storage_root()
    if root is None:
        raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_storage_unavailable")

    for session_id in owner_ids:
        with transaction.atomic(using=alias):
            require_durable_commit(database, LegacyWorkspaceSnapshotError("workspace_snapshot_migration_requires_fsync"))
            session = sessions.select_for_update().get(pk=session_id)
            _require_drained(database, runs, receipts, session)
            if (session.workspaceSnapshotEncoding == LEGACY_ENCODING
                    and not pending.filter(session=session, storageKey=session.workspaceStorageKey).exists()):
                raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_legacy_head_missing")
            for row in pending.filter(session=session).order_by("storageKey").iterator():
                try:
                    manifest, original = _legacy_snapshot(root, session, row, runs)
                    open_file = _legacy_file_reader(root, session, references.filter(snapshot_id=row.pk), manifest)
                    key, descriptor = _publish_archive(root, row, manifest, original, open_file)
                except (KeyError, TypeError, OSError, ValueError) as error:
                    raise LegacyWorkspaceSnapshotError(
                        f"workspace_snapshot_migration_invalid_source for {session.pk}/{row.pk}"
                    ) from error
                archive, _ = objects.get_or_create(keyDigest=key_digest(key), defaults={
                    "storageKey": key, "session_id": session.pk, "kind": "snapshot",
                    "snapshotEncoding": "tarZstdV1", "registered": True,
                })
                if (archive.storageKey != key or archive.session_id != session.pk or archive.kind != "snapshot"
                        or archive.snapshotEncoding != "tarZstdV1" or archive.state != "live" or not archive.registered):
                    raise LegacyWorkspaceSnapshotError("workspace_snapshot_migration_archive_identity_conflict")
                migrations.create(source_id=row.pk, archive_id=archive.pk,
                    sourceSizeBytes=original["snapshotSizeBytes"], archiveSizeBytes=descriptor["snapshotSizeBytes"],
                    expandedSizeBytes=descriptor["expandedSizeBytes"], fileCount=descriptor["fileCount"])
                if row.storageKey == session.workspaceStorageKey:
                    sessions.filter(pk=session.pk).update(workspaceStorageKey=key,
                        workspaceSnapshotSha256=descriptor["snapshotSha256"],
                        workspaceSnapshotSizeBytes=descriptor["snapshotSizeBytes"], workspaceSnapshotEncoding="tarZstdV1")
