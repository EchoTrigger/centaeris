import io
import json
import tarfile
from tempfile import TemporaryDirectory
from pathlib import Path
from datetime import timedelta
from unittest.mock import Mock, patch

from django.core.management import CommandError, call_command
from django.test import SimpleTestCase, TestCase
from django.utils import timezone

from . import material_processor
from .material_contract import KnowledgeError
from .material_leases import MAX_ATTEMPTS
from .models import Installation, MaterialProcessingTask, MaterialProcessor, ProcessingSpecification
from .material_test_support import processing_specification


class ProcessorInitializationTests(TestCase):
    def setUp(self):
        self.client = Mock()
        self.spec = processing_specification()
        self.client.images.get.return_value.id = self.spec["executionImageDigest"]
        self.client.containers.list.return_value = []
        self.probe = self.client.containers.create.return_value
        self.probe.wait.return_value = {"StatusCode": 0}
        response = dict(self.spec, schema="knowledge.processor_spec.v1")
        del response["executionImageDigest"]
        self.probe.logs.return_value = json.dumps(response).encode()

    def initialize(self):
        env = {"MATERIAL_PROCESSOR_NAMESPACE": "owned", "MATERIAL_PROCESSOR_IMAGE": "processor-image",
               "MATERIAL_PROCESSOR_DEVICE": "cpu"}
        with patch.dict(material_processor.os.environ, env), patch.object(
                material_processor.docker, "from_env", return_value=self.client):
            return call_command("initialize_material_processor", stdout=io.StringIO())

    def test_registration_before_first_login_is_repeatable(self):
        self.assertEqual(Installation.objects.get().status, "pending")
        digest = material_processor.processing_spec_digest(self.spec)
        for _ in range(2):
            self.assertEqual(self.initialize(), digest)
            registration = MaterialProcessor.objects.select_related("specification").get(name="document")
            self.assertEqual(registration.specification_id, digest)
            self.assertEqual(registration.specification.payload, self.spec)
        self.assertEqual(ProcessingSpecification.objects.count(), 1)
        self.assertEqual(Installation.objects.get().status, "pending")
        self.assertEqual(self.probe.remove.call_count, 2)

    def test_failed_probe_preserves_registration_and_retry_uses_current_image(self):
        previous = self.initialize()
        self.client.images.get.return_value.id = "sha256:" + "4" * 64
        self.probe.wait.return_value = {"StatusCode": 1}
        with self.assertRaisesRegex(ValueError, "material_processor_spec_failed"):
            self.initialize()
        self.assertEqual(MaterialProcessor.objects.get().specification_id, previous)
        self.probe.wait.return_value = {"StatusCode": 0}
        self.assertNotEqual(self.initialize(), previous)

    def test_conflicting_payload_is_not_published(self):
        digest = material_processor.processing_spec_digest(self.spec)
        ProcessingSpecification.objects.create(specDigest=digest, payload={})
        with self.assertRaisesRegex(ValueError, "material_specification_conflict"):
            self.initialize()
        self.assertFalse(MaterialProcessor.objects.exists())


class ProcessorIsolationTests(SimpleTestCase):
    def setUp(self):
        self.client = Mock()
        self.client.images.get.return_value.id = "sha256:" + "1" * 64
        self.container = self.client.containers.create.return_value
        self.container.attrs = {
            "Config": {"User": "10001:10001"},
            "HostConfig": {
                "Runtime": "runc", "Privileged": False, "CapAdd": None, "CapDrop": ["ALL"],
                "SecurityOpt": ["no-new-privileges"], "NetworkMode": "none", "ReadonlyRootfs": True,
                "Memory": 4 << 30, "NanoCpus": 4_000_000_000, "PidsLimit": 512,
                "Tmpfs": {"/tmp": "rw,nosuid,nodev,mode=1777,size=4g"},
            },
            "Mounts": [{"Type": "volume", "Destination": "/data/" + name} for name in ("input", "output")],
        }
        self.container.wait.return_value = {"StatusCode": 0}

    def probe(self):
        env = {"MATERIAL_PROCESSOR_IMAGE": "processor", "MATERIAL_PROCESSOR_DEVICE": "cpu"}
        with patch.dict(material_processor.os.environ, env), patch.object(
                material_processor.docker, "from_env", return_value=self.client):
            return call_command("initialize_material_processor", "--check-isolation", stdout=io.StringIO())

    def test_probe_checks_conversion_and_removes_volumes_before_database_setup(self):
        def output(path):
            self.assertEqual(path, "/data/output")
            source_path, data = self.container.put_archive.call_args.args
            self.assertEqual(source_path, "/data/input")
            with tarfile.open(fileobj=data) as inputs:
                source = inputs.extractfile("source").read().decode()
                request = json.load(inputs.extractfile("request.json"))
            self.assertEqual(request["inputPath"], "/data/input/source")
            self.assertEqual(request["outputDirectory"], path)
            if wrong_bytes:
                source = "unrelated"
            files = {
                "canonical.md": f"# {request['displayName']}\n\n## Page 1\n\n{source}\n\n",
                "manifest.json": json.dumps({"pageCount": 1, "pages": [{"pageText": {"text": source}}]}),
            }
            stream = io.BytesIO()
            with tarfile.open(fileobj=stream, mode="w") as archive:
                for name, value in files.items():
                    entry = tarfile.TarInfo("output/" + name)
                    entry.size = len(value.encode())
                    archive.addfile(entry, io.BytesIO(value.encode()))
            return [stream.getvalue()], {}

        self.container.get_archive.side_effect = output
        wrong_bytes = False
        self.assertEqual(self.probe(), "verified")
        self.assertEqual(self.client.containers.create.call_args.args[1], ["process", "/data/input/request.json"])
        self.container.remove.assert_called_once_with(force=True, v=True)
        wrong_bytes = True
        with self.assertRaises(CommandError):
            self.probe()
        self.assertEqual(self.container.remove.call_count, 2)

    def test_unsafe_container_never_starts_and_cleanup_includes_its_volumes(self):
        for key, value in (("Runtime", "unknown"), ("Privileged", True), ("CapAdd", ["NET_ADMIN"]),
                           ("NetworkMode", "bridge"), ("ReadonlyRootfs", False), ("PidsLimit", 0),
                           ("Memory", 0), ("NanoCpus", 0), ("SecurityOpt", []), ("Tmpfs", {})):
            with self.subTest(key=key), patch.dict(self.container.attrs["HostConfig"], {key: value}):
                self.container.reset_mock()
                with self.assertRaises(CommandError):
                    self.probe()
                self.container.start.assert_not_called()
                self.container.remove.assert_called_once_with(force=True, v=True)


class ProcessorArchiveTests(SimpleTestCase):
    def test_processor_uses_only_runc_and_the_selected_image_id(self):
        environment = {"MATERIAL_PROCESSOR_NAMESPACE": "owned", "MATERIAL_PROCESSOR_IMAGE": "processor-image",
                       "OCI_RUNTIME": "retired", "MATERIAL_PROCESSOR_RUNTIME": "retired"}
        client = Mock()
        client.images.get.return_value.id = "sha256:processor"
        client.containers.create.side_effect = RuntimeError("spec_creation_stopped")
        with patch.dict(material_processor.os.environ, environment, clear=True), \
                patch.object(material_processor.MaterialWorker, "cleanup_specifications"), \
                self.assertRaisesRegex(RuntimeError, "spec_creation_stopped"):
            material_processor.MaterialWorker(client)
        self.assertEqual(client.containers.create.call_args.args[0], "sha256:processor")
        self.assertEqual(client.containers.create.call_args.kwargs["runtime"], "runc")
        self.assertEqual(client.containers.create.call_count, 1)

    def test_processor_resources_support_office_and_ocr_on_four_core_hosts(self):
        for device in ("cpu", "gpu:0"):
            with self.subTest(device=device):
                options = material_processor.container_options(device)
                self.assertEqual(options["runtime"], "runc")
                self.assertEqual(options["user"], "10001:10001")
                self.assertTrue(options["read_only"])
                self.assertEqual(options["network_mode"], "none")
                self.assertEqual(options["cap_drop"], ["ALL"])
                self.assertEqual(options["security_opt"], ["no-new-privileges"])
                self.assertEqual(options["mem_limit"], 4 << 30)
                self.assertIn("size=4g", options["tmpfs"]["/tmp"])
                self.assertEqual(options["nano_cpus"], 4_000_000_000)
                self.assertEqual(options["pids_limit"], 512)
                self.assertEqual("device_requests" in options, device == "gpu:0")
        with self.assertRaisesRegex(ValueError, "material_processor_device_invalid"):
            material_processor.container_options("gpu:1")

    def test_orphan_spec_cleanup_is_owned_and_does_not_interrupt_recent_creation(self):
        worker = object.__new__(material_processor.MaterialWorker)
        worker.namespace, worker.client = "owned", Mock()
        def container(name, age):
            value = Mock()
            value.name = name
            value.labels = {"workspace.material.namespace": "owned", "workspace.material.spec": "true"}
            value.attrs = {"Created": (timezone.now() - timedelta(seconds=age)).isoformat()}
            return value
        old = container("material-spec-" + "a" * 32, 180)
        recent = container("material-spec-" + "b" * 32, 10)
        foreign = container("foreign", 180)
        worker.client.containers.list.return_value = [old, recent, foreign]
        worker.cleanup_specifications()
        old.remove.assert_called_once_with(force=True, v=True)
        recent.remove.assert_not_called()
        foreign.remove.assert_not_called()

    def test_processor_mounts_are_anonymous_volumes_not_host_binds(self):
        mounts = material_processor.processor_mounts()
        self.assertEqual([mount["Target"] for mount in mounts], ["/data/input", "/data/output"])
        self.assertTrue(all(mount["Type"] == "volume" and not mount.get("Source") for mount in mounts))

    def archive(self, name, data=b"text", kind=tarfile.REGTYPE):
        stream = io.BytesIO()
        with tarfile.open(fileobj=stream, mode="w") as archive:
            entry = tarfile.TarInfo(name)
            entry.type = kind
            entry.size = len(data) if kind == tarfile.REGTYPE else 0
            archive.addfile(entry, io.BytesIO(data))
        return stream.getvalue()

    def test_output_archive_rejects_paths_links_and_unknown_files(self):
        with TemporaryDirectory() as directory:
            for name, kind in [("output/../escape", tarfile.REGTYPE), ("output/canonical.md", tarfile.SYMTYPE), ("output/extra", tarfile.REGTYPE)]:
                with self.subTest(name=name, kind=kind), self.assertRaises(ValueError):
                    material_processor.unpack_outputs([self.archive(name, kind=kind)], Path(directory), 1000)

    def test_output_archive_is_bounded_and_preserves_bytes(self):
        with TemporaryDirectory() as directory:
            root = Path(directory)
            material_processor.unpack_outputs([self.archive("output/canonical.md")], root, 1000)
            self.assertEqual((root / "canonical.md").read_bytes(), b"text")
            with self.assertRaises(ValueError):
                material_processor.unpack_outputs([self.archive("output/canonical.md", b"x" * 1001)], root, 1000)

    def test_output_budget_is_shared_and_metadata_has_its_own_limit(self):
        for name, size in (("preview.pdf", 4), ("manifest.json", (64 << 20) + 1),
                           ("workbook.json", (16 << 20) + 1)):
            with self.subTest(name=name), TemporaryDirectory() as directory:
                stream = io.BytesIO()
                with tarfile.open(fileobj=stream, mode="w") as archive:
                    entry = tarfile.TarInfo("output/canonical.md")
                    entry.size = 2
                    archive.addfile(entry, io.BytesIO(b"ok"))
                    entry = tarfile.TarInfo("output/" + name)
                    entry.size = size
                    archive.addfile(entry)
                with self.assertRaisesRegex(ValueError, "material_archive_too_large"):
                    maximum = 5 if name == "preview.pdf" else 256 << 20
                    material_processor.unpack_outputs([stream.getvalue()], Path(directory), maximum)


class MaterialWorkerFailureTests(TestCase):
    def test_failed_document_attempts_retain_the_safe_terminal_reason(self):
        worker = object.__new__(material_processor.MaterialWorker)
        worker.owner = "word-worker"
        worker.digest = "sha256:" + "a" * 64
        task = MaterialProcessingTask.objects.create(
            representationId="representation:sha256:" + "b" * 64,
            processingSpecification={}, payload={"specDigest": worker.digest},
        )
        container = Mock()
        container.logs.return_value = b"LibreOffice conversion failed\n"
        with patch.object(worker, "process", side_effect=material_processor._processor_exit_error(container)):
            for attempt in range(1, MAX_ATTEMPTS + 1):
                with self.assertRaisesRegex(KnowledgeError, "material_office_conversion_failed"):
                    worker.process_one(task.pk)
                task.refresh_from_db()
                self.assertEqual(task.attemptCount, attempt)
                self.assertEqual(task.status, "failed" if attempt == MAX_ATTEMPTS else "pending")
                self.assertEqual(task.errorCode, "material_office_conversion_failed")
                self.assertIsNone(task.leaseExpiresAt)
            self.assertFalse(worker.process_one(task.pk))

    def test_unknown_processor_stderr_is_not_used_as_the_error_code(self):
        container = Mock()
        container.logs.return_value = b"secret: LibreOffice conversion failed\n"
        self.assertEqual(material_processor._processor_exit_error(container).code, "material_processor_failed")
