import io
import json
import os
from pathlib import Path
import tempfile
import uuid

import docker
from django.core.management.base import BaseCommand, CommandError

from app_core.material_identity import processing_spec_digest
from app_core.material_processor import (
    MaterialWorker, container_options, processor_mounts, unpack_outputs, write_input_archive,
)
from app_core.source_material_ingestion import document_specification


def check_isolation():
    """Exercise the worker's image and archive transport before touching the database."""
    client = docker.from_env(timeout=60)
    image = client.images.get(os.environ["MATERIAL_PROCESSOR_IMAGE"]).id
    options = container_options(os.environ.get("MATERIAL_PROCESSOR_DEVICE", "cpu"))
    nonce = uuid.uuid4().hex
    archive = io.BytesIO()
    write_input_archive(archive, io.BytesIO(nonce.encode()), len(nonce), "probe.txt", "text/plain")
    container = client.containers.create(
        image, ["process", "/data/input/request.json"], name="centaeris-document-probe-" + nonce,
        mounts=processor_mounts(), **options,
    )
    try:
        host = container.attrs["HostConfig"]
        if (host["Runtime"] != "runc" or host["Privileged"] or host["CapAdd"] or host["CapDrop"] != ["ALL"]
                or host["NetworkMode"] != "none" or not host["ReadonlyRootfs"]
                or not {"no-new-privileges", "no-new-privileges:true"}.intersection(host["SecurityOpt"])
                or host.get("Tmpfs") != options["tmpfs"]
                or host["Memory"] != options["mem_limit"] or host["NanoCpus"] != options["nano_cpus"]
                or host["PidsLimit"] != options["pids_limit"] or container.attrs["Config"]["User"] != options["user"]
                or sorted((m["Type"], m["Destination"]) for m in container.attrs["Mounts"]) != [
                    ("volume", "/data/input"), ("volume", "/data/output")]):
            raise CommandError("Document container isolation mismatch")
        container.put_archive("/data/input", archive)
        container.start()
        if container.wait(timeout=30)["StatusCode"] != 0:
            raise CommandError("Document conversion probe failed")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            chunks, _ = container.get_archive("/data/output")
            unpack_outputs(chunks, root, 4096)
            manifest = json.loads((root / "manifest.json").read_bytes())
            if ((root / "canonical.md").read_bytes() != f"# probe.txt\n\n## Page 1\n\n{nonce}\n\n".encode()
                    or manifest["pageCount"] != 1 or manifest["pages"][0]["pageText"]["text"] != nonce):
                raise CommandError("Document conversion output mismatch")
    finally:
        container.remove(force=True, v=True)


class Command(BaseCommand):
    help = "Probe and register the document image before the first Workspace login."

    def add_arguments(self, parser):
        parser.add_argument("--check-isolation", action="store_true",
                            help="Convert a test document without registering a processor or using the database.")

    def handle(self, *args, **options):
        if options["check_isolation"]:
            check_isolation()
            return "verified"
        # Use the worker's real sandbox probe without starting a queue consumer.
        worker = MaterialWorker()
        registered = document_specification()
        if (registered is None or registered.pk != worker.digest
                or registered.payload.get("executionImageDigest") != worker.image
                or processing_spec_digest(registered.payload) != worker.digest):
            raise CommandError("Document processor registration does not match the probed image")
        return worker.digest
