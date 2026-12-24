"""Validate the user-facing Compose graph without a running Docker daemon."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch

from compose import ROOT, ROLES, generate, source, write
from package import daemon_reference, export_oci


class DaemonReferenceTests(unittest.TestCase):
    def test_export_uses_the_selected_docker_daemon(self):
        for host in ("", "unix:///run/builder/docker.sock"):
            with self.subTest(host=host), patch.dict(os.environ, DOCKER_HOST=host), \
                    patch("package.run") as copy, patch("package.subprocess.check_output", return_value=b"{}"):
                export_oci(daemon_reference("runtime"), Path("runtime.tar"))
                options = ["--src-daemon-host", host] if host else []
                copy.assert_called_once_with("skopeo", "copy", *options, "--format", "oci",
                                             "docker-daemon:runtime:latest", "oci-archive:runtime.tar")

    def test_only_unqualified_names_get_the_docker_default_tag(self):
        digest = "sha256:" + "a" * 64
        for ref, expected in (
            ("centaeris-workspace-runtime", "centaeris-workspace-runtime:latest"),
            ("localhost:5000/team/api", "localhost:5000/team/api:latest"),
            ("team/web:preview", "team/web:preview"),
            ("team/web@" + digest, "team/web@" + digest),
        ):
            with self.subTest(ref=ref):
                self.assertEqual(daemon_reference(ref), expected)


class DistributionTests(unittest.TestCase):
    images = {name: f"ghcr.io/example/{name}@sha256:{i:064x}" for i, name in enumerate(ROLES)}
    revision = "a" * 40

    def test_all_six_local_build_references_are_explicit(self):
        services = source()["services"]
        refs = {name: daemon_reference(services[name]["image"]) for name in ROLES}
        self.assertEqual(len(refs), 6)
        for name, ref in refs.items():
            original = services[name]["image"]
            self.assertIn(":", ref.rsplit("/", 1)[-1])
            self.assertIn(ref, (original, original + ":latest"))

    def test_reject_floating_or_incomplete_images(self):
        for bad in ({}, {**self.images, "api": "api:latest"}):
            with self.assertRaises(ValueError):
                generate(source(), bad, self.revision)

    def test_release(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            write(folder, self.images, self.revision)
            template = (folder / ".env.example").read_text()
            bundle = (folder / "compose.yaml").read_text()
            self.assertNotIn("BOOTSTRAP_SUPERADMIN", template + bundle)
            self.assertNotIn(str(ROOT), bundle)
            self.assertNotIn("fixture", bundle)
            for origin, limit in (("http://localhost:6767", "71303168"), ("http://localhost:7767", "73400320")):
                env = template.replace("http://localhost:6767", origin).replace("71303168", limit)
                (folder / ".env").write_text(env.replace("CENTAERIS_INSTALLATION_ID=", "CENTAERIS_INSTALLATION_ID=instance"))
                rendered = json.loads(subprocess.check_output(
                    ["docker", "compose", "--profile", "bootstrap", "config", "--format", "json"],
                    cwd=folder, env={k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "DOCKER_CONFIG"}}))
                services = rendered["services"]
                self.assertEqual(len({s["image"] for s in services.values()}), 8)
                self.assertFalse(any("build" in s or "-test" in name for name, s in services.items()))
                self.assertEqual([k for k, v in services.items() if v.get("ports")], ["web"])
                self.assertEqual(services["web"]["ports"][0]["host_ip"], "127.0.0.1")
                for name in ("api", "web"):
                    self.assertEqual(services[name]["environment"]["UPLOAD_BODY_MAX_BYTES"], limit)
                self.assertEqual(services["api"]["environment"]["WEB_ORIGIN"], origin)
                self.assertEqual(services["api"]["environment"]["DJANGO_DEBUG"], "0")
                self.assertEqual(services["runtime"]["environment"]["WORKSPACE_GENERAL_IMAGE"], self.images["workspace-general"])
                self.assertEqual(services["material-worker"]["environment"]["MATERIAL_PROCESSOR_IMAGE"], self.images["document-processor"])
                for name, service in services.items():
                    variables = service.get("environment", {})
                    if name not in {"rustfs", "artifact-init"}:
                        self.assertFalse(any(key.startswith("RUSTFS_") for key in variables))
                    if service["image"] == self.images["api"] and name != "artifact-init":
                        self.assertEqual(variables["CENTAERIS_INSTALL_MODE"], "web")
                for volume in rendered["volumes"].values():
                    self.assertEqual(volume["labels"]["centaeris.installation"], "instance")
                self.assertTrue(all(m["source"].startswith("/run/") or m["source"].startswith("/opt/")
                                    or m["source"] == "/var/run/docker.sock"
                                    for m in services["runtime"]["volumes"] if m["type"] == "bind"))


if __name__ == "__main__":
    unittest.main()
