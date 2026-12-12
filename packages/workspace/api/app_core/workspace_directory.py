"""Trusted directory placement for whole workspace versions."""
from contextlib import contextmanager
import io
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import tempfile

from .workspace_snapshot import MAX_MANIFEST_BYTES, SnapshotValidationError, write_snapshot_archive

ENCODING = "directoryV1"
RECEIPT_LIMIT = 4096
_TRUSTED_OWNER_UID = 0
RECEIPT_SCHEMA = "runtime.workspace.directory.v1"
COMPONENT = re.compile(r"[a-z0-9-]{1,64}", re.ASCII)


def _receipt(data, descriptor):
    if len(data) > RECEIPT_LIMIT:
        raise SnapshotValidationError("workspace directory receipt too large")
    try:
        value = json.loads(data)
    except (ValueError, UnicodeDecodeError) as error:
        raise SnapshotValidationError("invalid workspace directory receipt") from error
    if (not isinstance(value, dict) or set(value) != {
            "schema", "pool", "version", "expandedSizeBytes", "fileCount"}
            or value["schema"] != RECEIPT_SCHEMA
            or not all(isinstance(value[field], str) and COMPONENT.fullmatch(value[field])
                       for field in ("pool", "version"))
            or type(value["expandedSizeBytes"]) is not int
            or type(value["fileCount"]) is not int
            or not 0 < value["fileCount"] <= MAX_MANIFEST_BYTES // 12
            or any(value[field] != descriptor[field] for field in ("expandedSizeBytes", "fileCount"))):
        raise SnapshotValidationError("workspace directory receipt does not match descriptor")
    return value


def _configured_pool(name):
    root = os.environ.get("CENTAERIS_WORKSPACE_DIRECTORY_ROOT")
    if not root or not os.path.isabs(root) or name != os.environ.get("CENTAERIS_WORKSPACE_DIRECTORY_POOL"):
        raise SnapshotValidationError("workspace directory pool unavailable")
    base = Path(root)
    if base.resolve(strict=True) != base or base == Path("/"):
        raise SnapshotValidationError("workspace directory pool path is invalid")
    pool = base / name
    facts = pool.lstat()
    if not stat.S_ISDIR(facts.st_mode) or facts.st_uid != _TRUSTED_OWNER_UID or facts.st_mode & 0o022:
        raise SnapshotValidationError("workspace directory pool is mutable")
    return pool


def _path(data, descriptor):
    receipt = _receipt(data, descriptor)
    return _configured_pool(receipt["pool"]) / receipt["version"]


@contextmanager
def pin_directory(data, descriptor, *, exclusive=False):
    """Pin the attested placement and verify its receipt before using the tree."""
    import fcntl
    path = _path(data, descriptor)
    fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    try:
        facts = os.fstat(fd)
        if facts.st_uid != _TRUSTED_OWNER_UID or facts.st_mode & 0o022:
            raise SnapshotValidationError("workspace directory version is mutable")
        fcntl.flock(fd, (fcntl.LOCK_EX | fcntl.LOCK_NB) if exclusive else fcntl.LOCK_SH)
        directory = Path(f"/proc/self/fd/{fd}")
        receipt = os.open("receipt", os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC, dir_fd=fd)
        with os.fdopen(receipt, "rb") as received:
            if received.read(RECEIPT_LIMIT + 1) != data:
                raise SnapshotValidationError("workspace directory receipt changed")
        yield directory / "tree", path
    finally:
        os.close(fd)


def verify_receipt(data, descriptor):
    """Validate the bounded receipt at ingress, without reading the trusted tree."""
    if ("sha256:" + hashlib.sha256(data).hexdigest() != descriptor["snapshotSha256"]
            or len(data) != descriptor["snapshotSizeBytes"]):
        raise SnapshotValidationError("workspace directory receipt integrity failure")
    with pin_directory(data, descriptor):
        pass


PORTABLE_METADATA = "user.centaeris.workspace_archive"


def _checked_portable_archive(path, origin):
    handle = os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC), "rb")
    try:
        metadata = json.loads(os.getxattr(handle.fileno(), PORTABLE_METADATA))
        if (metadata.pop("directoryReceiptSha256") != origin["snapshotSha256"]
                or metadata["encoding"] != "tarZstdV1"
                or any(metadata[field] != origin[field] for field in ("expandedSizeBytes", "fileCount"))
                or os.fstat(handle.fileno()).st_size != metadata["snapshotSizeBytes"]):
            raise SnapshotValidationError("workspace archive representation changed")
        return handle, metadata
    except BaseException:
        handle.close()
        raise


def portable_archive(data, descriptor, key):
    """Keep one independently restorable full archive after the first transfer."""
    from django.core.files.storage import default_storage
    from .assets import _sync_directory

    path = Path(default_storage.path(key + ".portable"))
    try:
        return _checked_portable_archive(path, descriptor)
    except FileNotFoundError:
        pass
    with pin_directory(data, descriptor) as (root, _):
        with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".workspace-portable-") as output:
            import fcntl
            fcntl.flock(output.fileno(), fcntl.LOCK_EX)
            manifest = _read_manifest(root, descriptor)
            result = write_snapshot_archive(
                output, manifest, descriptor, lambda entry: _open_file(root / entry["path"]))
            metadata = {name: result[name] for name in (
                "encoding", "snapshotSha256", "snapshotSizeBytes", "expandedSizeBytes", "fileCount")}
            metadata["directoryReceiptSha256"] = descriptor["snapshotSha256"]
            os.setxattr(output.fileno(), PORTABLE_METADATA, json.dumps(metadata, separators=(",", ":")).encode("utf-8"))
            output.flush()
            os.fsync(output.fileno())
            try:
                os.link(output.name, path, follow_symlinks=False)
            except FileExistsError:
                pass
            _sync_directory(os.fspath(path.parent))
    return _checked_portable_archive(path, descriptor)


def _open_file(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC)
    try:
        metadata = os.fstat(fd)
        if not stat.S_ISREG(metadata.st_mode) or metadata.st_uid != _TRUSTED_OWNER_UID or metadata.st_nlink != 1:
            raise SnapshotValidationError("workspace directory has an unsafe file")
        return os.fdopen(fd, "rb")
    except BaseException:
        os.close(fd)
        raise


def _read_manifest(root, descriptor):
    # The immutable tree stays under a shared GC pin through both scan and encode.
    # lstat and readlink keep user-controlled links outside the traversal.
    files, directories, symlinks = [], [], []
    size = 0
    pending = [("", root)]
    while pending:
        prefix, current = pending.pop()
        with os.scandir(current) as entries:
            for entry in entries:
                name = prefix + entry.name
                facts = entry.stat(follow_symlinks=False)
                if len(files) + len(directories) + len(symlinks) >= descriptor["fileCount"]:
                    raise SnapshotValidationError("workspace directory node count changed")
                if stat.S_ISLNK(facts.st_mode):
                    symlinks.append({"path": name, "target": os.readlink(entry.path)})
                elif stat.S_ISDIR(facts.st_mode):
                    directories.append(name)
                    pending.append((name + "/", entry.path))
                elif stat.S_ISREG(facts.st_mode):
                    size += facts.st_size
                    if size > descriptor["expandedSizeBytes"]:
                        raise SnapshotValidationError("workspace directory byte count changed")
                    with _open_file(entry.path) as source:
                        digest = hashlib.file_digest(source, "sha256").hexdigest()
                    files.append({"path": name, "sizeBytes": facts.st_size,
                                  "sha256": "sha256:" + digest, "executable": bool(facts.st_mode & 0o111)})
                else:
                    raise SnapshotValidationError("workspace directory has an unsafe node")
    files.sort(key=lambda file: file["path"])
    directories.sort()
    symlinks.sort(key=lambda link: link["path"])
    return json.dumps({"schema": "workspace.snapshot.v2", "files": files, "directories": directories,
                       "symlinks": symlinks}, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def select_download(handle, descriptor, requested_pool, key):
    """Return a receipt for the same pool or a complete archive for a foreign pool."""
    with handle:
        receipt = handle.read(RECEIPT_LIMIT + 1)
    if (len(receipt) != descriptor["snapshotSizeBytes"]
            or "sha256:" + hashlib.sha256(receipt).hexdigest() != descriptor["snapshotSha256"]):
        raise SnapshotValidationError("workspace directory receipt integrity failure")
    if _receipt(receipt, descriptor)["pool"] == requested_pool:
        try:
            verify_receipt(receipt, descriptor)
        except FileNotFoundError:
            pass
        else:
            return io.BytesIO(receipt), descriptor | {"encoding": ENCODING}
    return portable_archive(receipt, descriptor, key)

def remove_registered_directory(key):
    """Collect the sealed version after the caller verifies root and incarnation fences."""
    from django.core.files.storage import default_storage
    from .assets import _sync_directory
    from .models import WorkspaceSnapshotObject
    from .storage_gc_retry import StorageCleanupDeferred

    try:
        with default_storage.open(key, "rb") as handle:
            data = handle.read(RECEIPT_LIMIT + 1)
    except FileNotFoundError:
        return
    try:
        raw = json.loads(data)
        descriptor = {name: raw[name] for name in ("expandedSizeBytes", "fileCount")}
    except (ValueError, KeyError, TypeError) as error:
        raise SnapshotValidationError("invalid collected workspace directory receipt") from error
    if hashlib.sha256(data).hexdigest() + ".snapshot" != key.rsplit("/", 1)[-1]:
        raise SnapshotValidationError("collected workspace directory receipt changed")
    path = _path(data, descriptor)
    tomb = path.with_name(".collect-" + path.name)
    try:
        _remove_detached_directory(tomb)
        with pin_directory(data, descriptor, exclusive=True):
            filename = key.rsplit("/", 1)[-1]
            aliases = WorkspaceSnapshotObject.objects.filter(
                snapshotEncoding=ENCODING, storageKey__endswith="/" + filename,
            ).exclude(storageKey=key).values_list("storageKey", "state")
            if any(state == "live" or default_storage.exists(alias) for alias, state in aliases):
                return
            os.rename(path, tomb)
            _sync_directory(os.fspath(path.parent))
            shutil.rmtree(tomb)
    except BlockingIOError as error:
        raise StorageCleanupDeferred from error
    except FileNotFoundError:
        # A crash can leave an already-detached tree after the receipt was fenced.
        try:
            _remove_detached_directory(tomb)
        except BlockingIOError as error:
            raise StorageCleanupDeferred from error
        if path.exists():
            raise
    _sync_directory(os.fspath(path.parent))


def _remove_detached_directory(path):
    import fcntl

    try:
        fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            shutil.rmtree(path)
        except FileNotFoundError:
            pass
    finally:
        os.close(fd)


def remove_portable_archive(key):
    from django.core.files.storage import default_storage
    from .assets import _sync_directory

    archive = Path(default_storage.path(key + ".portable"))
    archive.unlink(missing_ok=True)
    _sync_directory(os.fspath(archive.parent))

def remove_portable_temporary(key):
    import fcntl
    from django.core.files.storage import default_storage
    from .assets import _sync_directory
    from .storage_gc_retry import StorageCleanupDeferred

    path = Path(default_storage.path(key))
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except FileNotFoundError:
        return
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as error:
            raise StorageCleanupDeferred from error
        path.unlink(missing_ok=True)
        _sync_directory(os.fspath(path.parent))
    finally:
        os.close(fd)


def collect_unregistered_directories(cutoff, dry_run, report):
    """Recover staged or unregistered trees whose publisher no longer holds its pin."""
    from .assets import _sync_directory
    from .models import WorkspaceSnapshotObject
    from .workspace_snapshot_publication import live_upload_keys
    from django.core.files.storage import default_storage

    name = os.environ.get("CENTAERIS_WORKSPACE_DIRECTORY_POOL")
    if not name or not COMPONENT.fullmatch(name):
        return
    import fcntl

    try:
        pool = _configured_pool(name)
        paths = list(pool.iterdir())
    except FileNotFoundError:
        return
    except (OSError, SnapshotValidationError) as error:
        report.failures.append(f"workspace directory pool: {error}")
        return

    registered = {
        key.rsplit("/", 1)[-1] for key, state in WorkspaceSnapshotObject.objects.filter(
            snapshotEncoding=ENCODING).values_list("storageKey", "state")
        if state == "live" or default_storage.exists(key)
    }
    for path in paths:
        version = re.fullmatch(r"[0-9a-f]{32}", path.name)
        stage = re.fullmatch(r"\.stage-[A-Za-z0-9_]+", path.name)
        discarded = re.fullmatch(r"\.(?:discard|collect)-[0-9a-f]{32}|\.discard-\.stage-[A-Za-z0-9_]+", path.name)
        if not version and not stage and not discarded:
            continue
        try:
            fd = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
            try:
                if not discarded and os.fstat(fd).st_mtime > cutoff.timestamp():
                    continue
                if version:
                    with os.fdopen(os.open("receipt", os.O_RDONLY | os.O_NOFOLLOW, dir_fd=fd), "rb") as seal:
                        data = seal.read(RECEIPT_LIMIT + 1)
                    raw = json.loads(data)
                    descriptor = {key: raw[key] for key in ("expandedSizeBytes", "fileCount")}
                    receipt = _receipt(data, descriptor)
                    if receipt["pool"] != name or receipt["version"] != path.name:
                        raise SnapshotValidationError("unregistered directory identity mismatch")
                    filename = hashlib.sha256(data).hexdigest() + ".snapshot"
                    if filename in registered:
                        continue
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                observed = path.lstat()
                opened = os.fstat(fd)
                if (observed.st_dev, observed.st_ino) != (opened.st_dev, opened.st_ino):
                    continue
                if version:
                    aliases = WorkspaceSnapshotObject.objects.filter(
                        storageKey__endswith="/" + filename,
                    ).select_related("session")
                    if any(default_storage.exists(obj.storageKey)
                           or (obj.state == "live" and (obj.snapshotEncoding == ENCODING
                               or obj.storageKey in live_upload_keys(obj.session)))
                           for obj in aliases):
                        continue
                if dry_run:
                    report.planned.append(path.name)
                else:
                    if not discarded:
                        tomb = path.with_name(".discard-" + path.name)
                        os.rename(path, tomb)
                        _sync_directory(os.fspath(pool))
                        path = tomb
                    shutil.rmtree(path)
                    _sync_directory(os.fspath(pool))
                    report.cleaned.append(path.name)
            finally:
                os.close(fd)
        except FileNotFoundError:
            continue
        except BlockingIOError:
            report.blocked.append(path.name)
        except (OSError, ValueError, KeyError, TypeError) as error:
            report.failures.append(f"{path.name}: {error}")
