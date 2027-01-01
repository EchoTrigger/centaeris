"""Validate the user-facing Compose graph without a running Docker daemon."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch

from compose import ROOT, ROLES, generate, source, write
from package import daemon_reference, export_oci
from verify import digest, verify


class BuildTests(unittest.TestCase):
    def test_default_build_renders_every_image_without_deployment_credentials(self):
        sys.path.insert(0, str(ROOT / "scripts/workspace"))
        try:
            import build
        finally:
            sys.path.pop(0)
        checked = []
        run = subprocess.run
        revision = "a" * 40

        def verify(args, *, cwd, env, check):
            self.assertEqual(args[-2], "build")
            role = args[-1]
            result = run([*args[:-2], "config", "--format", "json"], cwd=cwd, env=env,
                         check=check, text=True, capture_output=True)
            services = json.loads(result.stdout)["services"]
            self.assertEqual(services[role]["build"]["labels"]["io.centaeris.source.revision"], revision)
            checked.append(role)

        with patch.object(sys, "argv", ["build.py"]), patch.object(build, "source_revision", return_value=revision), \
                patch("subprocess.run", side_effect=verify):
            build.main()
        self.assertEqual(checked, list(ROLES))


class DaemonReferenceTests(unittest.TestCase):
    def test_export_uses_the_selected_docker_daemon(self):
        for host in ("", "unix:///run/builder/docker.sock"):
            with self.subTest(host=host), patch.dict(os.environ, DOCKER_HOST=host), \
                    patch("package.run") as copy, patch("package.subprocess.check_output", return_value=b"{}"):
                export_oci(daemon_reference("api"), Path("api.tar"))
                options = ["--src-daemon-host", host] if host else []
                copy.assert_called_once_with("skopeo", "copy", *options, "--format", "oci",
                                             "docker-daemon:api:latest", "oci-archive:api.tar")

    def test_only_unqualified_names_get_the_docker_default_tag(self):
        digest = "sha256:" + "a" * 64
        for ref, expected in (
            ("centaeris-workspace-agent-api", "centaeris-workspace-agent-api:latest"),
            ("localhost:5000/team/api", "localhost:5000/team/api:latest"),
            ("team/web:preview", "team/web:preview"),
            ("team/web@" + digest, "team/web@" + digest),
        ):
            with self.subTest(ref=ref):
                self.assertEqual(daemon_reference(ref), expected)


class CandidateTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = root = Path(tmp.name)
        repo, sha, version = "Example/Repo", "a" * 40, "workspace-v0.1.0"
        self.args = (root, repo, "refs/heads/main", sha, "123", version)
        images = {role: f"ghcr.io/example/repo-{role}@sha256:{i:064x}" for i, role in enumerate(ROLES)}
        release = root / "centaeris"
        config = write(release, images, sha)
        (release / "host/rc").write_bytes(b"storage client")
        (release / "centaeris").write_bytes(b"installer")
        for path in ("host/LICENSE-APACHE", "host/LICENSE-MIT", "LICENSE", "COPYRIGHT", "LICENSING.md",
                     "THIRD_PARTY_NOTICES.md", "WORKSPACE_NOTICES.md",
                     "packages/model-catalog/centaeris_model_catalog/logos/LICENSE"):
            (release / path).parent.mkdir(parents=True, exist_ok=True)
            (release / path).write_text("license")
        notices = release / "installer-licenses"
        notices.mkdir()
        notice = notices / "LICENSE"
        notice.write_text("dependency license")
        (notices / "index.json").write_text(json.dumps({
            "packages": [{"files": [{"path": notice.name, "sha256": digest(notice)}]}],
        }))
        bundle = root / f"centaeris-{version}-linux-amd64.tar.gz"
        with tarfile.open(bundle, "w:gz") as tar:
            tar.add(root / "centaeris", arcname="centaeris")
        source_zip = root / "centaeris-source.zip"
        source_zip.write_bytes(b"source")
        for role in ROLES:
            (root / (role + ".tar")).write_bytes(role.encode())
        self.data = dict(repository=repo, revision=sha, version=version, runId="123",
                         platform="linux/amd64", images=images,
                         components={p.relative_to(release).as_posix(): digest(p)
                                     for p in release.rglob("*") if p.is_file()},
                         upstream={k: config["services"][k]["image"] for k in ("redis", "rustfs")},
                         sha256={p.name: digest(p) for p in (bundle, source_zip)},
                         ociArchives={p.name: digest(p) for p in root.glob("*.tar")})
        self.manifest = root / "release.json"
        self.manifest.write_text(json.dumps(self.data))

    @patch("verify.subprocess.run")
    def test_acceptance_is_bound_to_main_and_exact_manifest(self, cosign):
        accepted = digest(self.manifest)
        verify(*self.args, accepted=accepted)
        branch = (*self.args[:2], "refs/heads/feature", *self.args[3:])
        verify(*branch, archives=self.folder)
        self.assertIn("https://github.com/Example/Repo/.github/workflows/release-product.yml@refs/heads/feature",
                      cosign.call_args.args[0])
        with self.assertRaises(ValueError):
            verify(*branch, accepted=accepted)
        self.manifest.write_text(json.dumps(self.data, indent=2))
        with self.assertRaises(ValueError):
            verify(*self.args, accepted=accepted)
        cosign.side_effect = subprocess.CalledProcessError(1, "cosign")
        with self.assertRaises(subprocess.CalledProcessError):
            verify(*self.args)

    @patch("verify.subprocess.run")
    def test_local_overlay_identity_is_checked_in_the_release_archive(self, cosign):
        components = self.data["components"]
        for path in ("docker-compose.local.yml", "host/centaeris-local.socket", "host/centaeris-local@.service"):
            with self.subTest(path=path):
                original = components[path]
                components[path] = "0" * 64
                self.manifest.write_text(json.dumps(self.data))
                with self.assertRaisesRegex(ValueError, "Invalid release component"):
                    verify(*self.args, archives=self.folder)
                components[path] = original

    @patch("verify.subprocess.run")
    def test_reject_wrong_identity_assets_and_compose(self, cosign):
        for change in (dict(revision="b" * 40), dict(runId="124"), dict(repository="other/repo"),
                       dict(images={**self.data["images"], "api": "api:latest"}),
                       dict(images={**self.data["images"], "api": "ghcr.io/example/repo-api@sha256:" + "f" * 64})):
            self.manifest.write_text(json.dumps({**self.data, **change}))
            with self.subTest(change=change), self.assertRaises(ValueError):
                verify(*self.args)
        self.manifest.write_text(json.dumps(self.data))
        for name in ("api.tar", "centaeris-source.zip"):
            (self.folder / name).write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, name):
                verify(*self.args, archives=self.folder)


class DistributionTests(unittest.TestCase):
    images = {name: f"ghcr.io/example/{name}@sha256:{i:064x}" for i, name in enumerate(ROLES)}
    revision = "a" * 40

    def test_all_four_local_build_references_are_explicit(self):
        services = source()["services"]
        refs = {name: daemon_reference(services[name]["image"]) for name in ROLES}
        self.assertEqual(len(refs), 4)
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
            self.assertNotIn("MATERIAL_PROCESSOR_RUNTIME", template + bundle)
            self.assertNotIn(str(ROOT), bundle)
            self.assertNotIn("fixture", bundle)
            for origin, limit in (("http://localhost:6767", "71303168"), ("http://localhost:7767", "73400320")):
                env = template.replace("http://localhost:6767", origin).replace("71303168", limit)
                (folder / ".env").write_text(env.replace("CENTAERIS_INSTALLATION_ID=", "CENTAERIS_INSTALLATION_ID=instance"))
                rendered = json.loads(subprocess.check_output(
                    ["docker", "compose", "--profile", "bootstrap", "config", "--format", "json"],
                    cwd=folder, env={k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "DOCKER_CONFIG"}}))
                services = rendered["services"]
                self.assertEqual(len({s["image"] for s in services.values()}), 6)
                self.assertFalse(any("build" in s or "-test" in name for name, s in services.items()))
                self.assertEqual([k for k, v in services.items() if v.get("ports")], ["web"])
                self.assertEqual(services["web"]["ports"][0]["host_ip"], "127.0.0.1")
                self.assertEqual(services["web"]["restart"], "unless-stopped")
                for name in ("api-init", "document-processor", "artifact-init", "material-init"):
                    self.assertEqual(services[name]["restart"], "no")
                for name in ("api", "web"):
                    self.assertEqual(services[name]["environment"]["UPLOAD_BODY_MAX_BYTES"], limit)
                self.assertEqual(services["api"]["environment"]["WEB_ORIGIN"], origin)
                self.assertEqual(services["api"]["environment"]["DJANGO_DEBUG"], "0")
                self.assertFalse({"runtime", "workspace-general", "platform-reconciler"} & services.keys())
                worker = services["chat-worker"]
                self.assertEqual(worker["image"], self.images["api"])
                self.assertEqual(worker["entrypoint"], [
                    "python", "manage.py", "wait_for_installation", "--", "python", "manage.py", "run_chat_worker",
                ])
                self.assertEqual(worker["depends_on"]["api-init"]["condition"], "service_completed_successfully")
                self.assertEqual(worker["cap_drop"], ["ALL"])
                self.assertFalse(any(m["type"] == "bind" for m in worker["volumes"]))
                for name in ("api-init", "api", "chat-worker"):
                    settings = services[name]["environment"]
                    self.assertNotIn("WORKSPACE_EXECUTOR", settings)
                    self.assertFalse(any(key.startswith("RUNTIME_") for key in settings))
                    self.assertNotIn("WORKSPACE_LOCAL_SOCKET", settings)
                self.assertEqual(services["material-worker"]["environment"]["MATERIAL_PROCESSOR_IMAGE"], self.images["document-processor"])
                self.assertEqual(services["document-processor"]["runtime"], "runc")
                probe = services["material-init"]
                self.assertEqual(probe["profiles"], ["bootstrap"])
                self.assertEqual(probe["entrypoint"], ["python", "manage.py", "initialize_material_processor"])
                for field in ("image", "environment", "volumes", "cap_drop", "security_opt"):
                    self.assertEqual(probe[field], services["material-worker"][field])
                for name, service in services.items():
                    variables = service.get("environment", {})
                    if name not in {"rustfs", "artifact-init"}:
                        self.assertFalse(any(key.startswith("RUSTFS_") for key in variables))
                    if service["image"] == self.images["api"] and name != "artifact-init":
                        self.assertEqual(variables["CENTAERIS_INSTALL_MODE"], "web")
                for volume in rendered["volumes"].values():
                    self.assertEqual(volume["labels"]["centaeris.installation"], "instance")

            local = json.loads(subprocess.check_output([
                "docker", "compose", "-f", "compose.yaml", "-f", "docker-compose.local.yml",
                "--profile", "bootstrap", "config", "--format", "json",
            ], cwd=folder, env={k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "DOCKER_CONFIG"}}))
            for name, service in local["services"].items():
                if name != "chat-worker":
                    self.assertEqual(service, services[name])
                    continue
                socket_dir = "/run/centaeris-local"
                self.assertEqual(service["environment"]["WORKSPACE_LOCAL_SOCKET"], socket_dir + "/worker.sock")
                mounts = [m for m in service["volumes"] if m["type"] == "bind"]
                self.assertEqual(len(mounts), 1)
                self.assertEqual(mounts[0]["source"], socket_dir)
                self.assertEqual(mounts[0]["target"], socket_dir)
                self.assertTrue(mounts[0]["read_only"])
                self.assertFalse(mounts[0]["bind"].get("create_host_path", False))


if __name__ == "__main__":
    unittest.main()
