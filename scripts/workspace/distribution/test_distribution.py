"""Validate the user-facing Compose graph without a running Docker daemon."""
import json
import os
from pathlib import Path
import subprocess
import tempfile
import unittest

from compose import ROOT, ROLES, generate, source, write


class DistributionTests(unittest.TestCase):
    images = {name: f"ghcr.io/example/{name}@sha256:{i:064x}" for i, name in enumerate(ROLES)}
    revision = "a" * 40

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
