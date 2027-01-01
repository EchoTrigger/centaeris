"""Protection observations account for actual API work without changing outcomes."""

from contextlib import redirect_stderr
import io
import hashlib
import json
import os
from pathlib import Path
import tempfile
from unittest.mock import patch

from django.test import SimpleTestCase, override_settings

from .workspace_snapshot import SnapshotValidationError, validate_snapshot_stream
from . import workspace_observations, workspace_snapshot_gc


def protection_records(output):
    return [json.loads(line) for line in output.getvalue().splitlines() if line.startswith('{"schema":')]


def total(records, metric):
    values = [row["value"] for row in records if row["metric"] == metric]
    if not values:
        raise AssertionError(f"{metric} was not measured")
    return sum(values)


def snapshot(content):
    manifest = json.dumps({"schema": "workspace.snapshot.v1", "files": [{
        "path": "test.txt", "sizeBytes": len(content), "sha256": "sha256:" + hashlib.sha256(content).hexdigest(),
        "executable": False,
    }]}, separators=(",", ":")).encode()
    body = len(manifest).to_bytes(4, "big") + manifest + content
    return body, {"encoding": "frameV1", "snapshotSizeBytes": len(body), "snapshotSha256": "sha256:" + hashlib.sha256(body).hexdigest(),
                  "expandedSizeBytes": len(content), "fileCount": 1}


class WorkspaceProtectionObservationTests(SimpleTestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory(prefix="api-protection-observations-")
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.enterContext(override_settings(MEDIA_ROOT=directory.name))

    def test_disabled_observations_do_not_emit_or_change_storage_result(self):
        path = self.root / "disabled.snapshot"
        path.write_bytes(b"body")
        output = io.StringIO()
        with patch.dict(os.environ, {"WORKSPACE_PERF_OBSERVATIONS": "0"}), redirect_stderr(output):
            workspace_snapshot_gc._delete_observed_snapshot(path.name, session_id="session:test")
        self.assertEqual(output.getvalue(), "")
        self.assertFalse(path.exists())

    def test_archive_validation_observes_consumed_bytes_without_recording_contents(self):
        body, descriptor = snapshot(b"credential:DO-NOT-LOG-THIS" + b"a" * (128 * 1024))
        damaged = body[:-1] + b"b"
        output = io.StringIO()
        with patch.dict(os.environ, {"WORKSPACE_PERF_OBSERVATIONS": "1"}), redirect_stderr(output):
            with self.assertRaises(SnapshotValidationError), workspace_observations.operation("archiveValidation"):
                with tempfile.TemporaryFile(dir=self.root) as staging:
                    validate_snapshot_stream(io.BytesIO(damaged), descriptor, output=staging,
                        on_read=lambda count: workspace_observations.increment("apiReceivedBytes", count))
        records = protection_records(output)
        self.assertEqual(total(records, "apiReceivedBytes"), len(damaged))
        self.assertTrue(all(row["outcome"] == "error" for row in records))
        self.assertNotIn("DO-NOT-LOG-THIS", output.getvalue())
        self.assertNotIn("credential", output.getvalue())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_verification_failure_counts_the_trailing_byte_probe(self):
        body, descriptor = snapshot(b"body")
        output = io.StringIO()
        with patch.dict(os.environ, {"WORKSPACE_PERF_OBSERVATIONS": "1"}), redirect_stderr(output):
            with self.assertRaises(SnapshotValidationError), workspace_observations.operation("archiveValidation"):
                validate_snapshot_stream(io.BytesIO(body + b"extra"), descriptor,
                    on_read=lambda count: workspace_observations.increment("apiVerificationReadBytes", count))
        self.assertEqual(total(protection_records(output), "apiVerificationReadBytes"), len(body) + 1)

    def test_partial_write_error_accepts_only_bytes_that_reached_the_file(self):
        body, descriptor = snapshot(b"body" * 100)

        class PartialWriter:
            def write(self, chunk):
                remaining = 37 - staging.tell()
                if remaining <= 0:
                    raise OSError("injected partial write")
                return staging.write(chunk[:remaining])

        received = []
        with tempfile.TemporaryFile(dir=self.root) as staging:
            with self.assertRaisesRegex(OSError, "injected partial write"):
                validate_snapshot_stream(io.BytesIO(body), descriptor, output=PartialWriter(), on_read=received.append)
            self.assertEqual(staging.tell(), 37)
            self.assertGreaterEqual(sum(received), 37)
            self.assertLess(sum(received), len(body))
        self.assertEqual(list(self.root.iterdir()), [])

    def test_gc_counts_only_removed_last_link_bytes_and_keeps_failed_deletion_zero(self):
        content = b"retained bytes"
        (self.root / "first.snapshot").write_bytes(content)
        os.link(self.root / "first.snapshot", self.root / "second.snapshot")
        output = io.StringIO()
        with patch.dict(os.environ, {"WORKSPACE_PERF_OBSERVATIONS": "1"}), redirect_stderr(output):
            workspace_snapshot_gc._delete_observed_snapshot("first.snapshot", session_id="session:test")
            with patch.object(workspace_snapshot_gc, "delete_stored_object_for_gc", side_effect=OSError("failed unlink")):
                with self.assertRaises(OSError):
                    workspace_snapshot_gc._delete_observed_snapshot("second.snapshot", session_id="session:test")
            workspace_snapshot_gc._delete_observed_snapshot("second.snapshot", session_id="session:test")
        reclaimed = [row for row in protection_records(output) if row["metric"] == "gcReclaimedBytes"]
        self.assertEqual([row["value"] for row in reclaimed], [0, 0, len(content)])
        self.assertEqual([row["outcome"] for row in reclaimed], ["ok", "error", "ok"])
        self.assertTrue(all(row["sessionId"] == "session:test" for row in reclaimed))

    def test_observation_sink_failure_does_not_prevent_reclamation(self):
        path = self.root / "sink.snapshot"
        path.write_bytes(b"body")
        with patch.dict(os.environ, {"WORKSPACE_PERF_OBSERVATIONS": "1"}), \
                patch("app_core.workspace_observations.print", side_effect=OSError("sink unavailable")), \
                self.assertLogs("app_core.workspace_observations", level="WARNING") as logs:
            workspace_snapshot_gc._delete_observed_snapshot(path.name, session_id="session:test")
        self.assertFalse(path.exists())
        self.assertIn("eventSink", logs.output[0])
        self.assertNotIn("sink unavailable", logs.output[0])

    def test_gc_error_after_unlink_still_counts_the_removed_bytes(self):
        path = self.root / "removed.snapshot"
        path.write_bytes(b"removed before failure")
        def delete_then_fail(_key):
            path.unlink()
            raise OSError("error after deletion")
        output = io.StringIO()
        with patch.dict(os.environ, {"WORKSPACE_PERF_OBSERVATIONS": "1"}), redirect_stderr(output), \
                patch.object(workspace_snapshot_gc, "delete_stored_object_for_gc", side_effect=delete_then_fail):
            with self.assertRaises(OSError):
                workspace_snapshot_gc._delete_observed_snapshot("removed.snapshot", session_id="session:test")
        records = protection_records(output)
        self.assertEqual(total(records, "gcReclaimedBytes"), len(b"removed before failure"))
        self.assertTrue(all(row["outcome"] == "error" for row in records))

    def test_gc_of_mutable_upload_temporary_keeps_reclaimed_bytes_unmeasured(self):
        key = ".centaeris-immutable-abcd1234.tmp"
        path = self.root / key
        path.write_bytes(b"still uploading")
        def growing_then_delete(_key):
            with path.open("ab") as handle:
                handle.write(b"more upload bytes")
            path.unlink()
        output = io.StringIO()
        with patch.dict(os.environ, {"WORKSPACE_PERF_OBSERVATIONS": "1"}), redirect_stderr(output), \
                patch.object(workspace_snapshot_gc, "delete_stored_object_for_gc", side_effect=growing_then_delete), \
                self.assertLogs("app_core.workspace_observations", level="WARNING") as logs:
            workspace_snapshot_gc._delete_observed_snapshot(key, session_id="session:test")
        records = protection_records(output)
        self.assertNotIn("gcReclaimedBytes", {row["metric"] for row in records})
        self.assertGreaterEqual(total(records, "gcElapsedMs"), 0)
        self.assertIn("gcReclaimedBytes", logs.output[0])
        self.assertNotIn(key, logs.output[0])
        self.assertFalse(path.exists())

    def test_missing_file_measurement_is_omitted_instead_of_reported_as_zero(self):
        path = self.root / "missing-stat.snapshot"
        path.write_bytes(b"unchanged")
        output = io.StringIO()
        real_stat = os.stat

        def failed_sample(target, *args, **kwargs):
            if str(path) == str(target):
                raise OSError("sample failure")
            return real_stat(target, *args, **kwargs)

        with patch.dict(os.environ, {"WORKSPACE_PERF_OBSERVATIONS": "1"}), redirect_stderr(output):
            with patch.object(os, "stat", side_effect=failed_sample), \
                    self.assertLogs("app_core.workspace_observations", level="WARNING"):
                workspace_snapshot_gc._delete_observed_snapshot(path.name, session_id="session:test")
        self.assertNotIn("gcReclaimedBytes", {row["metric"] for row in protection_records(output)})
        self.assertFalse(path.exists())
