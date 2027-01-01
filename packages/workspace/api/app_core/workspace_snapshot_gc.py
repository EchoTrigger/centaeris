"""Reclaim only expired objects of permanently purged Session owners.

Retain every generation for surviving owners. Historical root manifests cannot
prove that a version is safe to delete. Recheck the local owner and publication
identity before unlinking, including when retrying an interrupted collection.
"""

from dataclasses import dataclass
from functools import partial
from pathlib import Path
import os
import re
import stat

from django.core.files.storage import default_storage
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from .assets import delete_stored_object_for_gc
from .deleted_resource_gc import retired_storage_key_is_referenced
from .models import AgentRun, Session, StorageCleanupRetry, WorkspaceSnapshotObject, WorkspaceSnapshotUpload
from .retired_sessions import pending_uploads, released_session, unresolved_after_drain
from .storage_gc_retry import claim_storage_key, clean_storage_key
from . import workspace_observations as protection_observations


_GENERATION = re.compile(r"[1-9][0-9]*\Z")
_DIGEST = re.compile(r"[0-9a-f]{64}\Z")
_SNAPSHOT_FILE = re.compile(r"[0-9a-f]{64}\.snapshot\Z")
_FILE_OBJECT = re.compile(r"[0-9a-f]{64}\.file\Z")
_FILE_PACK = re.compile(r"[0-9a-f]{32}\.pack\Z")
# tempfile.mkstemp currently uses eight lower-case alphanumeric/underscore
# characters. Keep unrelated temporary names outside this collector's scope.
_TEMPORARY_FILE = re.compile(r"(?:\.centaeris-immutable-[a-z0-9_]{8}\.tmp|\.workspace-portable-[a-z0-9_]{8})\Z")


class WorkspaceSnapshotGcError(RuntimeError):
    pass


@dataclass(frozen=True)
class WorkspaceSnapshotGcReport:
    planned: list[str]
    cleaned: list[str]
    blocked: list[str]
    failures: list[str]


def collect_workspace_snapshot_gc(cutoff, dry_run: bool, *, legacy_files_only=False) -> WorkspaceSnapshotGcReport:
    report = _collect_purged_workspace_snapshot_gc(cutoff, dry_run, legacy_files_only=legacy_files_only)
    root = _local_storage_root()
    if root is not None and not dry_run and not legacy_files_only:
        _settle_unlinked_claims(root, report)
    return report


def _settle_unlinked_claims(root, report):
    """Finish a durable claim left behind after the last media unlink."""
    retries = StorageCleanupRetry.objects.filter(
        collector="workspaceSnapshot", state__in=("cleaning", "failed"),
    )
    for retry in retries.iterator():
        key = retry.storageKey
        obj = WorkspaceSnapshotObject.objects.filter(
            pk=retry.pk, state="collected", publicationToken=retry.publicationToken,
        ).first()
        if obj is None:
            continue
        try:
            if _media_present(root, key):
                continue
            with transaction.atomic():
                from .workspace_snapshot_publication import require_collected_incarnation
                owner = Session.objects.select_for_update().get(pk=obj.session_id)
                if (_media_present(root, key)
                        or not require_collected_incarnation(owner, key, obj.publicationToken)):
                    continue
                now = timezone.now()
                finished = StorageCleanupRetry.objects.filter(
                    pk=retry.pk, collector="workspaceSnapshot", publicationToken=obj.publicationToken,
                ).filter(
                    Q(state="cleaning", leaseExpiresAt__lte=now)
                    | Q(state="failed", nextCleanupAt__lte=now)
                ).update(
                    state="cleaned", lastFailure="", leaseOwner="", leaseExpiresAt=None,
                    nextCleanupAt=None, quarantinedAt=None, cleanedAt=now, updatedAt=now,
                )
                if finished:
                    report.cleaned.append(key)
        except Exception as error:
            report.failures.append(f"{key}: {error}")


def _media_present(root, key):
    try:
        _checked_path(root, key, directory=False)
    except FileNotFoundError:
        return False
    return True


def _collect_purged_workspace_snapshot_gc(cutoff, dry_run: bool, *, legacy_files_only) -> WorkspaceSnapshotGcReport:
    """Collect exact storage keys of permanently deleted Sessions.

    The Session tombstone and object modification time must precede cutoff.
    Agent configuration retirement cannot reclaim Session-owned data.
    Unknown Run directories are reported as blocked, not interpreted as owned
    recovery data. This collector never accesses Runtime checkpoint tables.
    """
    root = _local_storage_root()
    report = WorkspaceSnapshotGcReport([], [], [], [])
    if root is None:
        return report
    sessions = Session.objects.filter(
        status="deleted", purgedAt__lte=cutoff,
    ).only("id", "workspace_id")
    for session in sessions.order_by("id").iterator():
        try:
            prefix = _session_prefix(session)
            if not dry_run and not legacy_files_only and WorkspaceSnapshotUpload.objects.filter(
                finalObject__session=session, updatedAt__lte=cutoff,
            ).exists():
                from .workspace_snapshot_publication import retire_upload_metadata
                with transaction.atomic():
                    owner = Session.objects.select_for_update().get(pk=session.pk)
                    if _owner_reclaimable(owner, session, cutoff):
                        # Finalized stages cease to pin their objects only after
                        # a permanent purge and a verified Runtime drain.
                        WorkspaceSnapshotUpload.objects.filter(
                            finalObject__session=owner, state="staged", updatedAt__lte=cutoff, finishedAt__lte=cutoff,
                        ).delete()
                        retire_upload_metadata(owner, cutoff)
        except Exception as error:
            report.failures.append(f"session:{session.id}: {error}")
            continue
        keys = (_legacy_file_keys(root, prefix, report) if legacy_files_only
                else _snapshot_keys(root, prefix, session.id, report))
        for key in keys:
            try:
                # Persist the attempt before the deletion transaction. A crash
                # while unlinking must leave a reclaimable lease, not reset it.
                claim = None
                if not dry_run:
                    path = _checked_path(root, key, directory=False)
                    if path.stat().st_mtime > cutoff.timestamp():
                        report.blocked.append(key)
                        continue
                    # A parent's purge cannot reclaim a child that is still
                    # running. Do not spend attempts on this legitimate wait.
                    with transaction.atomic():
                        owner = Session.objects.select_for_update().get(pk=session.id)
                        if not _owner_reclaimable(owner, session, cutoff, key):
                            report.blocked.append(key)
                            continue
                        from .workspace_snapshot_publication import collect_key
                        object=collect_key(owner, key, kind=_object_kind(path.name))
                        token=object.publicationToken
                    claim = claim_storage_key(key, "workspaceSnapshot",publication_token=token)
                    if claim is None:
                        report.blocked.append(key)
                        continue
                # Match public deletion and snapshot I/O: parent before child.
                # Do not enumerate or copy payloads while holding these locks.
                with transaction.atomic():
                    owner = Session.objects.select_for_update().only(
                        "status", "purgedAt", "workspace_id",
                    ).get(pk=session.id)
                    if not _owner_reclaimable(owner, session, cutoff, key):
                        report.blocked.append(key)
                        continue
                    try:
                        path = _checked_path(root, key, directory=False)
                    except FileNotFoundError:
                        # A concurrent collector or interrupted retry may have
                        # already removed precisely this object.
                        continue
                    if path.stat().st_mtime > cutoff.timestamp():
                        report.blocked.append(key)
                        continue
                    if dry_run:
                        report.planned.append(key)
                    else:
                        from .workspace_snapshot_publication import require_collected_incarnation
                        if not require_collected_incarnation(owner,key,token):
                            report.blocked.append(key)
                            continue
                        delete = partial(_delete_observed_snapshot, session_id=str(session.id), encoding=object.snapshotEncoding)
                        result = clean_storage_key(key, "workspaceSnapshot", delete, claim=claim,publication_token=token)
                        if result.state == "cleaned":
                            report.cleaned.append(key)
                        elif result.state == "blocked":
                            report.blocked.append(key)
                        else:
                            report.failures.append(f"{key}: {result.failure}")
            except FileNotFoundError:
                # Uploader cleanup does not need the owner lock: after the
                # checked lstat it may independently unlink its temporary name.
                continue
            except Exception as error:
                report.failures.append(f"{key}: {error}")
    return report


def _delete_observed_snapshot(key, *, session_id, encoding=None):
    with protection_observations.operation("snapshotGc"):
        protection_observations.bind(sessionId=session_id)
        measured = False
        metadata = None
        if protection_observations.active():
            if _TEMPORARY_FILE.fullmatch(key.rsplit("/", 1)[-1]):
                # The uploader can still write its open FD or unlink its name
                # outside the owner lock. A stat cannot attribute reclaimed
                # bytes to this attempt; preserve that missing measurement.
                protection_observations.unavailable("gcReclaimedBytes")
            else:
                try:
                    metadata = os.stat(default_storage.path(key))
                    measured = True
                except FileNotFoundError:
                    measured = True
                except Exception:
                    protection_observations.unavailable("gcReclaimedBytes")
        with protection_observations.elapsed("gcElapsedMs"):
            try:
                from . import workspace_directory
                if encoding == workspace_directory.ENCODING:
                    workspace_directory.remove_registered_directory(key)
                    workspace_directory.remove_portable_archive(key)
                if key.rsplit("/", 1)[-1].startswith(".workspace-portable-"):
                    workspace_directory.remove_portable_temporary(key)
                else:
                    delete_stored_object_for_gc(key)
            finally:
                if measured:
                    try:
                        remains = default_storage.exists(key)
                    except Exception:
                        protection_observations.unavailable("gcReclaimedBytes")
                    else:
                        # Count logical last-link bytes only. An open reader,
                        # sparse allocation or backend durability is not measured.
                        reclaimed = (metadata.st_size if metadata is not None
                                     and metadata.st_nlink == 1 and not remains else 0)
                        protection_observations.increment("gcReclaimedBytes", reclaimed)


def _owner_reclaimable(owner, session, cutoff, key=None):
    if (owner.workspace_id != session.workspace_id or owner.status != "deleted"
            or owner.purgedAt is None or owner.purgedAt > cutoff):
        return False
    if key is not None and retired_storage_key_is_referenced(key, purged_snapshot_owner=owner):
        return False
    pending = pending_uploads(owner)
    if not pending.exists():
        return True
    if pending.exclude(state="staged", updatedAt__lte=cutoff, finishedAt__lte=cutoff,
                       temporaryObject__collectedAt__lte=cutoff).exists():
        return False
    with connection.cursor() as cursor:
        if not released_session(cursor, owner) or unresolved_after_drain(pending).exists():
            return False
    from .workspace_snapshot_publication import key_digest
    prefix = _session_prefix(owner) + "/"
    for upload in pending.select_related("finalObject", "temporaryObject"):
        for obj in (upload.finalObject, upload.temporaryObject):
            if (obj.pk != key_digest(obj.storageKey) or not obj.storageKey.startswith(prefix)
                    or retired_storage_key_is_referenced(obj.storageKey, purged_snapshot_owner=owner)):
                return False
    return True


def _session_prefix(session: Session) -> str:
    for value in (session.workspace_id, session.id):
        if not _safe_component(value):
            raise WorkspaceSnapshotGcError("workspace_snapshot_owner_path_invalid")
    return f"workspaces/{session.workspace_id}/sessions/{session.id}"


def _safe_component(value: str) -> bool:
    return (
        bool(value)
        and value not in {".", ".."}
        and "/" not in value
        and "\\" not in value
        and ":" not in value
        and "\x00" not in value
    )


def _local_storage_root() -> Path | None:
    try:
        root = Path(os.path.abspath(default_storage.path("")))
    except Exception as error:
        raise WorkspaceSnapshotGcError("workspace_snapshot_gc_requires_local_storage") from error
    # Resolve no aliases, including an alias in the configured root's ancestors.
    # A future object backend must provide a separate exact-version collector.
    current = Path(root.anchor)
    try:
        for part in root.parts[1:]:
            current /= part
            metadata = current.lstat()
            if _is_link(metadata) or not stat.S_ISDIR(metadata.st_mode):
                raise WorkspaceSnapshotGcError("workspace_snapshot_storage_root_invalid")
    except FileNotFoundError:
        # An installation without any file uploads need not have created its
        # local storage directory. Do not create one merely to collect no keys.
        return None
    except OSError as error:
        raise WorkspaceSnapshotGcError("workspace_snapshot_storage_root_unavailable") from error
    return root


def _is_link(metadata) -> bool:
    return stat.S_ISLNK(metadata.st_mode) or bool(
        getattr(metadata, "st_file_attributes", 0)
        & getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0)
    )


def _checked_path(root: Path, key: str, *, directory: bool) -> Path:
    parts = key.split("/")
    if any(not _safe_component(part) for part in parts):
        raise WorkspaceSnapshotGcError("workspace_snapshot_gc_key_invalid")
    current = root
    for index, part in enumerate(parts):
        current /= part
        metadata = current.lstat()
        if _is_link(metadata):
            raise WorkspaceSnapshotGcError("workspace_snapshot_path_symlink")
        must_be_directory = index < len(parts) - 1 or directory
        valid = stat.S_ISDIR(metadata.st_mode) if must_be_directory else stat.S_ISREG(metadata.st_mode)
        if not valid:
            raise WorkspaceSnapshotGcError("workspace_snapshot_path_kind_invalid")
    return current


def _children(root: Path, prefix: str, report: WorkspaceSnapshotGcReport) -> list[str]:
    try:
        path = _checked_path(root, prefix, directory=True)
        with os.scandir(path) as entries:
            return sorted(entry.name for entry in entries)
    except FileNotFoundError:
        return []
    except Exception as error:
        report.failures.append(f"{prefix}: {error}")
        return []


def _object_kind(name):
    if _TEMPORARY_FILE.fullmatch(name):
        return "temporary"
    if _FILE_PACK.fullmatch(name):
        return "filePack"
    return "file" if _FILE_OBJECT.fullmatch(name) else "snapshot"


def _directory_files(root: Path, prefix: str, report: WorkspaceSnapshotGcReport):
    for name in _children(root, prefix, report):
        if _SNAPSHOT_FILE.fullmatch(name) or _TEMPORARY_FILE.fullmatch(name):
            yield f"{prefix}/{name}"


def _legacy_file_keys(root: Path, prefix: str, report: WorkspaceSnapshotGcReport):
    files = f"{prefix}/files"
    for shard in _children(root, files, report):
        if len(shard) == 2 and all(char in "0123456789abcdef" for char in shard):
            for name in _children(root, f"{files}/{shard}", report):
                if ((_FILE_OBJECT.fullmatch(name) and name.startswith(shard))
                        or _TEMPORARY_FILE.fullmatch(name)):
                    yield f"{files}/{shard}/{name}"

    packs = f"{prefix}/file-packs"
    for name in _children(root, packs, report):
        if _FILE_PACK.fullmatch(name) or _TEMPORARY_FILE.fullmatch(name):
            yield f"{packs}/{name}"


def _snapshot_keys(root: Path, prefix: str, session_id: str, report: WorkspaceSnapshotGcReport):
    snapshots = f"{prefix}/snapshots"
    for generation in _children(root, snapshots, report):
        if _GENERATION.fullmatch(generation):
            yield from _directory_files(root, f"{snapshots}/{generation}", report)

    known_runs = set(AgentRun.objects.filter(session_id=session_id).values_list("id", flat=True))
    run_prefix = f"{prefix}/agent-runs"
    for run_id in _children(root, run_prefix, report):
        if run_id not in known_runs:
            path = f"{run_prefix}/{run_id}"
            try:
                _checked_path(root, path, directory=True)
            except FileNotFoundError:
                continue
            except Exception as error:
                report.failures.append(f"{path}: {error}")
            else:
                report.blocked.append(path)
            continue
        checkpoints = f"{run_prefix}/{run_id}/execution-checkpoints"
        for digest in _children(root, checkpoints, report):
            if _DIGEST.fullmatch(digest):
                yield from _directory_files(root, f"{checkpoints}/{digest}", report)
