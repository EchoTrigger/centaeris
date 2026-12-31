"""Validate container build inputs and checked-out source provenance."""
import importlib.util
from pathlib import Path
import shlex
import shutil
import subprocess
import tempfile
import tomllib
import unittest

ROOT = Path(__file__).resolve().parents[1]


def rendered_config():
    spec = importlib.util.spec_from_file_location(
        "deployment_contract", ROOT / "scripts/workspace/deployment-contract.test.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.compose_config()


class DeploymentMigrationTests(unittest.TestCase):
    def test_workspace_images_include_their_build_inputs_and_notices(self):
        services = rendered_config()["services"]
        project = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))
        manifests = {Path(name) / "pyproject.toml" for name in project["tool"]["uv"]["workspace"]["members"]}
        for name in ("api", "web", "document-processor", "postgres"):
            dockerfile = ROOT / services[name]["build"]["dockerfile"]
            copied = set()
            for line in dockerfile.read_text(encoding="utf-8").splitlines():
                if not line.startswith("COPY ") or line.startswith("COPY --from="):
                    continue
                for source in shlex.split(line)[1:-1]:
                    with self.subTest(image=name, source=source):
                        self.assertTrue((ROOT / source).exists(), source)
                        copied.add(Path(source))
            for notice in ("LICENSE", "LICENSING.md", "COPYRIGHT"):
                self.assertIn(Path(notice), copied, name)
            if name in {"api", "document-processor"}:
                for source in {*manifests, Path("uv.lock"), Path("pyproject.toml")}:
                    self.assertTrue(any(source.is_relative_to(path) for path in copied), f"{name}: missing {source}")
            if name == "api":
                for source in ("packages/workspace/agent-worker", "packages/workspace/api",
                               "packages/model-catalog/centaeris_model_catalog"):
                    self.assertIn(Path(source), copied)

    def test_installer_metadata_resolves_from_its_own_locked_inputs(self):
        source = ROOT / "packages/workspace/installer"
        with tempfile.TemporaryDirectory(prefix="installer-cargo-") as temporary:
            stage = Path(temporary)
            for name in ("Cargo.toml", "Cargo.lock"):
                shutil.copyfile(source / name, stage / name)
            shutil.copytree(source / "src", stage / "src")
            result = subprocess.run(["cargo", "metadata", "--offline", "--locked", "--no-deps",
                                     "--format-version", "1"], cwd=stage, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            package = tomllib.loads((stage / "Cargo.toml").read_text(encoding="utf-8"))["package"]
            self.assertEqual(package["name"], "workspace-installer")

    def test_image_provenance_uses_one_checked_out_monorepo_revision(self):
        revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
        for name, service in rendered_config()["services"].items():
            if "build" in service:
                labels = service["build"]["labels"]
                self.assertEqual(labels["org.opencontainers.image.revision"], revision, name)
                self.assertEqual(labels["io.centaeris.source.revision"], revision, name)
                self.assertNotIn("io.centaeris.core.revision", labels)


if __name__ == "__main__":
    unittest.main()
