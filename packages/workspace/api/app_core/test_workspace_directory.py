from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from unittest import skipUnless
from unittest.mock import patch

from django.conf import settings
from django.test import TestCase, override_settings

from . import workspace_directory
from .storage_gc_retry import StorageCleanupDeferred
from .workspace_snapshot import SnapshotValidationError, validate_snapshot_stream


@skipUnless(sys.platform == "linux", "requires Linux directory pins and xattrs")
class WorkspaceDirectoryTests(TestCase):
    @contextmanager
    def version(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            pool, version = "pool-1", "version-1"
            tree = root / pool / version / "tree"
            tree.mkdir(parents=True)
            (tree / "file").write_bytes(b"example")
            (tree / "empty").mkdir()
            (tree / "link").symlink_to("file")
            data = json.dumps({
                "schema": workspace_directory.RECEIPT_SCHEMA,
                "pool": pool, "version": version, "expandedSizeBytes": 7, "fileCount": 3,
            }, separators=(",", ":")).encode()
            sha = hashlib.sha256(data).hexdigest()
            key = "versions/" + sha + ".snapshot"
            (tree.parent / "receipt").write_bytes(data)
            media = root / "media"
            (media / key).parent.mkdir(parents=True)
            (media / key).write_bytes(data)
            with (
                patch.dict(os.environ, {
                    "CENTAERIS_WORKSPACE_DIRECTORY_ROOT": directory,
                    "CENTAERIS_WORKSPACE_DIRECTORY_POOL": pool,
                }),
                patch.object(workspace_directory, "_TRUSTED_OWNER_UID", root.stat().st_uid),
                override_settings(MEDIA_ROOT=media, STORAGES={
                    **settings.STORAGES, "default": {"BACKEND": "django.core.files.storage.FileSystemStorage"},
                }),
            ):
                yield tree, data, key, {
                    "snapshotSha256": "sha256:" + sha, "snapshotSizeBytes": len(data),
                    "expandedSizeBytes": 7, "fileCount": 3,
                }

    def test_same_pool_receipt_and_foreign_portable_archive(self):
        with self.version() as (tree, data, key, descriptor):
            handle, selected = workspace_directory.select_download(io.BytesIO(data), descriptor, "pool-1", key)
            with handle:
                self.assertEqual(handle.read(), data)
            self.assertEqual(selected["encoding"], "directoryV1")
            foreign, selected = workspace_directory.select_download(io.BytesIO(data), descriptor, "pool-2", key)
            with foreign:
                manifest = validate_snapshot_stream(foreign, selected)
            self.assertEqual(manifest["directories"], ["empty"])
            self.assertEqual(manifest["symlinks"], [{"path": "link", "target": "file"}])
            self.assertEqual(manifest["files"][0]["sha256"], "sha256:" + hashlib.sha256(b"example").hexdigest())
            # An independently persisted archive remains readable after the source placement leaves.
            tree.parent.rename(tree.parent.with_name("relocated"))
            foreign, again = workspace_directory.select_download(io.BytesIO(data), descriptor, "pool-2", key)
            with foreign:
                self.assertEqual(validate_snapshot_stream(foreign, again), manifest)
            self.assertEqual(again, selected)

    def test_gc_waits_for_reader_and_removes_both_representations(self):
        with self.version() as (tree, data, key, descriptor):
            foreign, _ = workspace_directory.select_download(io.BytesIO(data), descriptor, "pool-2", key)
            foreign.close()
            with workspace_directory.pin_directory(data, descriptor):
                with self.assertRaises(StorageCleanupDeferred):
                    workspace_directory.remove_registered_directory(key)
            self.assertTrue(tree.exists())
            workspace_directory.remove_registered_directory(key)
            workspace_directory.remove_portable_archive(key)
            self.assertFalse(tree.exists())
            self.assertFalse(Path(settings.MEDIA_ROOT, key + ".portable").exists())

    def test_receipt_rejects_an_altered_descriptor(self):
        with self.version() as (_tree, data, _key, descriptor):
            with self.assertRaises(SnapshotValidationError):
                workspace_directory.verify_receipt(data, descriptor | {"fileCount": 1})

    def test_receipt_rejects_untrusted_pool_owner(self):
        with self.version() as (tree, data, _key, descriptor):
            owner = tree.parent.parent.stat().st_uid
            with patch.object(workspace_directory, "_TRUSTED_OWNER_UID", owner + 1):
                with self.assertRaisesRegex(SnapshotValidationError, "workspace directory pool is mutable"):
                    workspace_directory.verify_receipt(data, descriptor)
