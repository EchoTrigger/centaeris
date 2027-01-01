"""Verify a downloaded Workspace candidate against independently selected inputs."""
import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tarfile

ROLES = ("postgres", "api", "web", "document-processor")


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verify(folder, repo, ref, revision, run, version, *, archives=None, accepted=None):
    manifest = folder / "release.json"
    subprocess.run([
        "cosign", "verify-blob", "--bundle", str(folder / "release.sigstore.json"),
        "--certificate-oidc-issuer", "https://token.actions.githubusercontent.com",
        "--certificate-identity", f"https://github.com/{repo}/.github/workflows/release-product.yml@{ref}",
        "--certificate-github-workflow-sha", revision, str(manifest),
    ], check=True)
    if not ref.startswith("refs/heads/") or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Expected a branch and full commit")
    if accepted is not None and (ref != "refs/heads/main" or digest(manifest) != accepted):
        raise ValueError("Only the exact host-accepted main manifest can be promoted")
    data = json.loads(manifest.read_bytes())
    expected = dict(repository=repo, revision=revision, runId=run, version=version, platform="linux/amd64")
    if any(data[k] != v for k, v in expected.items()) or not re.fullmatch(r"workspace-v[0-9]+\.[0-9]+\.[0-9]+", version):
        raise ValueError("Unexpected candidate identity")
    images = data["images"]
    if set(images) != set(ROLES) or set(data["upstream"]) != {"redis", "rustfs"}:
        raise ValueError("Incomplete image set")
    for role, image in images.items():
        prefix = f"ghcr.io/{repo.lower()}-{role}@sha256:"
        if not image.startswith(prefix) or not re.fullmatch("[0-9a-f]{64}", image[len(prefix):]):
            raise ValueError(f"Unexpected image: {role}")
    if not all(re.fullmatch(r"[^@]+@sha256:[0-9a-f]{64}", i) for i in data["upstream"].values()):
        raise ValueError("Unpinned upstream")
    bundle = f"centaeris-{version}-linux-amd64.tar.gz"
    if set(data["sha256"]) != {bundle, "centaeris-source.zip"} or set(data["ociArchives"]) != {
        role + ".tar" for role in ROLES
    }:
        raise ValueError("Unexpected asset set")
    for root, hashes in ((folder, data["sha256"]), (archives, data["ociArchives"])):
        if root is not None:
            for name, value in hashes.items():
                if digest(root / name) != value:
                    raise ValueError(f"Checksum mismatch: {name}")
    with tarfile.open(folder / bundle, "r:gz") as tar:
        required = {"compose.yaml", "docker-compose.local.yml", ".env.example", "centaeris", "host/rc",
                    "host/centaeris-local.socket", "host/centaeris-local@.service",
                    "host/LICENSE-APACHE", "host/LICENSE-MIT", "LICENSE", "COPYRIGHT", "LICENSING.md",
                    "THIRD_PARTY_NOTICES.md", "WORKSPACE_NOTICES.md", "installer-licenses/index.json",
                    "packages/model-catalog/centaeris_model_catalog/logos/LICENSE"}
        files = {entry.name.removeprefix("centaeris/"): entry for entry in tar if entry.isfile()}
        if not required <= files.keys() or files.keys() != data["components"].keys():
            raise ValueError("Unexpected release component set")
        for path, entry in files.items():
            if hashlib.file_digest(tar.extractfile(entry), "sha256").hexdigest() != data["components"][path]:
                raise ValueError(f"Invalid release component: {path}")
        notices = json.load(tar.extractfile("centaeris/installer-licenses/index.json"))
        if not notices["packages"]:
            raise ValueError("Missing installer license notices")
        for package in notices["packages"]:
            if not package["files"] or any(data["components"].get("installer-licenses/" + f["path"]) != f["sha256"]
                                            for f in package["files"]):
                raise ValueError("Installer license notice mismatch")
        services = json.load(tar.extractfile("centaeris/compose.yaml"))["services"]
    if (any(services[k]["image"] != v for k, v in {**images, **data["upstream"]}.items())
            or any("build" in s or s["image"] not in (*images.values(), *data["upstream"].values())
                   for s in services.values())
            or services["api"]["environment"]["CENTAERIS_SOURCE_REVISION"] != revision
            or any(name in services for name in ("runtime", "workspace-general", "platform-reconciler"))
            or services["document-processor"].get("runtime") != "runc"
            or any(key in {"WORKSPACE_EXECUTOR", "WORKSPACE_LOCAL_SOCKET", "MATERIAL_PROCESSOR_RUNTIME"} or key.startswith("RUNTIME_")
                   for service in services.values() for key in service.get("environment", {}))
            or services["chat-worker"]["image"] != images["api"]
            or services["chat-worker"]["entrypoint"] != [
                "python", "manage.py", "wait_for_installation", "--", "python", "manage.py", "run_chat_worker",
            ]
            or any(m["type"] == "bind" for m in services["chat-worker"]["volumes"])
            or any(services[name]["environment"]["MATERIAL_PROCESSOR_IMAGE"] != images["document-processor"]
                   for name in ("material-init", "material-worker"))):
        raise ValueError("Compose does not match manifest")
    print("Verified release.json SHA-256:", digest(manifest))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path)
    for name in ("repo", "ref", "revision", "run", "version"):
        parser.add_argument(name)
    parser.add_argument("--archives", type=Path)
    parser.add_argument("--accepted")
    verify(**vars(parser.parse_args()))
