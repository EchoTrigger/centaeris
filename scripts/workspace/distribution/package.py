"""Archive exact OCI objects for the separate registry staging job."""
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile

from compose import ROOT, ROLES, source, write

DIST = ROOT / "dist"
ASSETS = DIST / "release-candidate"
BUNDLE = DIST / "centaeris"
OCI = DIST / "oci"


def run(*args):
    return subprocess.check_output(args, cwd=ROOT, text=True).strip()


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def daemon_reference(ref):
    """Make Docker's implicit local tag explicit for Skopeo's docker-daemon transport."""
    if "@" in ref or ":" in ref.rsplit("/", 1)[-1]:
        return ref
    return ref + ":latest"


def export_oci(ref, archive):
    host = os.environ.get("DOCKER_HOST")
    options = ["--src-daemon-host", host] if host else []
    target = "oci-archive:" + str(archive)
    run("skopeo", "copy", *options, "--format", "oci", "docker-daemon:" + ref, target)
    return hashlib.sha256(subprocess.check_output(["skopeo", "inspect", "--raw", target])).hexdigest()


def extract(image, path, dest):
    container = run("docker", "create", image)
    try:
        run("docker", "cp", f"{container}:{path}", dest)
        dest.chmod(0o755)
    finally:
        run("docker", "rm", container)


def root_owned(info):
    info.uid = info.gid = 0
    info.uname = info.gname = "root"
    return info


def package():
    revision = run("git", "rev-parse", "HEAD")
    if revision != os.environ["GITHUB_SHA"] or run("git", "status", "--porcelain", "--untracked-files=no"):
        raise ValueError("Expected clean workflow checkout")
    version = "workspace-v" + json.loads((ROOT / "package.json").read_text())["version"]
    services = source()["services"]
    images = {}
    ASSETS.mkdir(parents=True)
    OCI.mkdir()
    for role in ROLES:
        ref = daemon_reference(services[role]["image"])
        image = json.loads(run("docker", "image", "inspect", ref))[0]
        labels = image["Config"]["Labels"]
        if (image["Architecture"] != "amd64" or image["Os"] != "linux"
                or labels["org.opencontainers.image.revision"] != revision
                or labels["org.opencontainers.image.licenses"] != "AGPL-3.0-only"):
            raise ValueError(f"{role}: unexpected build")
        digest = export_oci(ref, OCI / f"{role}.tar")
        images[role] = f"ghcr.io/{os.environ['GITHUB_REPOSITORY'].lower()}-{role}@sha256:{digest}"
    config = write(BUNDLE, images, revision)
    host = BUNDLE / "host"
    host.mkdir()
    extract(services["workspace-general"]["image"], "/opt/centaeris/bin/execution_agent", host / "execution_agent")
    extract("centaeris-supervisor:build", "/src/target/release/environment_host_supervisor", host / "environment_host_supervisor")
    for name in ("environment-host-supervisor.service", "host-supervisor.example.json"):
        shutil.copyfile(ROOT / "packages/workspace/executor/deploy" / name, host / name)
    unit = host / "environment-host-supervisor.service"
    unit.write_text(unit.read_text().replace("[Service]", "[Service]\nExecStartPre=/usr/bin/mkdir -p -m 0700 /run/docker/runtime-runc/moby"))
    shutil.copy(ROOT / "packages/workspace/installer/target/release/centaeris", BUNDLE)
    for name in ("rc", "LICENSE-MIT", "LICENSE-APACHE"):
        shutil.copy(DIST / "rustfs-cli" / name, host)
    for name in ("COPYRIGHT", "LICENSE", "LICENSING.md", "THIRD_PARTY_NOTICES.md"):
        shutil.copy(ROOT / name, BUNDLE)
    shutil.copy(ROOT / "docs/workspace/THIRD_PARTY_NOTICES.md", BUNDLE / "WORKSPACE_NOTICES.md")
    shutil.copy(ROOT / "docs/workspace/operations/SelfHosting.md", BUNDLE / "INSTALL.md")
    shutil.copy(ROOT / "docs/workspace/operations/Candidate.md", BUNDLE / "Candidate.md")
    archive = ASSETS / f"centaeris-{version}-linux-amd64.tar.gz"
    BUNDLE.chmod(0o700)
    with tarfile.open(archive, "w:gz") as tar:
        tar.add(BUNDLE, arcname="centaeris", filter=root_owned)
    run("git", "archive", "--format=zip", "--prefix=centaeris/", "--output", ASSETS / "centaeris-source.zip", "HEAD")
    manifest = {
        "version": version, "revision": revision, "platform": "linux/amd64",
        "repository": os.environ["GITHUB_REPOSITORY"], "runId": os.environ["GITHUB_RUN_ID"],
        "images": images, "upstream": {k: config["services"][k]["image"] for k in ("rustfs", "redis")},
        "sha256": {p.name: sha(p) for p in ASSETS.iterdir()},
        "components": {p.relative_to(BUNDLE).as_posix(): sha(p) for p in BUNDLE.rglob("*") if p.is_file()},
        "ociArchives": {p.name: sha(p) for p in OCI.iterdir()},
    }
    if any(p.stat().st_size >= 2**31 for p in ASSETS.iterdir()):
        raise ValueError("Release attachment too large")
    (ASSETS / "release.json").write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n")


if __name__ == "__main__":
    package()
