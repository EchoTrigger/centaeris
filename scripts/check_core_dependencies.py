"""Check Core and the shared model packages using Cargo's declared dependencies."""

import json
from pathlib import Path
import subprocess


CORE_MANIFEST = Path(__file__).resolve().parents[1] / "packages/core/Cargo.toml"
FORBIDDEN_DIRECT_DEPENDENCIES = {"rusqlite", "postgres", "windows-sys", "libc", "fs2", "zstd"}
MODEL_DEPENDENCIES = {
    "centaeris-model-catalog": set(),
    "centaeris-core": {"centaeris-model-catalog"},
    "centaeris-model-gateway": {"centaeris-model-catalog"},
    "centaeris-model-http": {"centaeris-model-gateway"},
    "centaeris-model-client": {"centaeris-core", "centaeris-model-gateway"},
}


def check_core_direct_dependencies(manifest=CORE_MANIFEST):
    manifest = manifest.resolve()
    metadata = json.loads(subprocess.check_output([
        "cargo", "metadata", "--format-version", "1", "--no-deps", "--offline", "--locked",
        "--manifest-path", str(manifest),
    ], encoding="utf-8"))
    core = next((package for package in metadata["packages"]
                 if Path(package["manifest_path"]).resolve() == manifest), None)
    if core is None:
        raise RuntimeError(f"Cargo metadata does not contain {manifest}")

    violations = []
    for dependency in core["dependencies"]:
        name = dependency["name"]
        if dependency["kind"] is not None or name not in FORBIDDEN_DIRECT_DEPENDENCIES:
            continue
        alias = f" as {dependency['rename']}" if dependency["rename"] else ""
        target = f" for {dependency['target']}" if dependency["target"] else ""
        violations.append(f"{name}{alias}{target}")

    if violations:
        raise RuntimeError("Core direct normal dependencies must stay adapter-free: " + ", ".join(violations))
    return metadata["packages"]


def check_model_dependencies(packages):
    """Check local production edges, including renamed and target-specific dependencies."""
    workspace = {package["name"]: package for package in packages}
    for name, expected in MODEL_DEPENDENCIES.items():
        if name not in workspace:
            raise RuntimeError(f"Missing model dependency boundary: {name}")
        actual = set()
        for dependency in workspace[name]["dependencies"]:
            if dependency["kind"] is not None:
                continue
            target = dependency["name"]
            if target in workspace:
                owned = Path(workspace[target]["manifest_path"]).parent
                if not dependency.get("path") or Path(dependency["path"]) != owned:
                    raise RuntimeError(f"{name} must use the workspace copy of {target}")
            elif not dependency.get("path"):
                continue
            actual.add(target)
        if actual != expected:
            raise RuntimeError(f"{name} local production dependencies: expected {sorted(expected)}, got {sorted(actual)}")


if __name__ == "__main__":
    packages = check_core_direct_dependencies()
    check_model_dependencies(packages)
