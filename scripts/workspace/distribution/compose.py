"""Derive a single build-free Compose application from the production service graph."""
import json
from pathlib import Path
import re
import subprocess

ROOT = Path(__file__).resolve().parents[3]
ROLES = ("postgres", "runtime", "workspace-general", "api", "web", "document-processor")
DEFAULTS = {
    "DJANGO_DEBUG": "0", "API_BASE_URL": "/", "WEB_ORIGIN": "http://localhost:6767",
    "WEB_HOST_PORT": "6767", "UPLOAD_BODY_MAX_BYTES": str(68 << 20),
    "UPLOAD_TEMP_MAX_BYTES": str(272 << 20), "UPLOAD_MAX_CONCURRENT": "2",
    "WORK_RETURN_AUDIT_INTERVAL_SECONDS": "1800",
}


def template():
    lines = ["# Generated for first installation. Keep the resulting .env private.", "CENTAERIS_INSTALLATION_ID="]
    for line in (ROOT / ".env.example").read_text().splitlines():
        key, sep, value = line.partition("=")
        if not sep or key.startswith(("#", "BOOTSTRAP_", "POSTGRES_TEST_", "REDIS_TEST_", "API_HOST_PORT")):
            continue
        lines.append(f"{key}={DEFAULTS.get(key, value)}")
    return "\n".join(lines) + "\n"


def source():
    return json.loads(subprocess.check_output([
        "docker", "compose", "-f", "docker-compose.yml", "-f", "docker-compose.prod.yml",
        "config", "--no-interpolate", "--no-normalize", "--no-path-resolution", "--format", "json",
    ], cwd=ROOT))


def generate(config, images, revision):
    if set(images) != set(ROLES) or not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError("Release requires six images and a source commit")
    services = config["services"]
    for name in ("postgres-test", "redis-test"):
        del services[name]
    volumes = config["volumes"]
    del volumes["postgres-test-data"]
    for key, volume in volumes.items():
        volumes[key] = {**(volume or {}), "labels": {"centaeris.installation": "${CENTAERIS_INSTALLATION_ID:?Run init}"}}
    mapping = {services[role]["image"]: images[role] for role in ROLES}
    if len(mapping) != len(ROLES):
        raise ValueError("Ambiguous build outputs")
    for name, service in services.items():
        service.pop("build", None)
        ref = service["image"]
        service["image"] = mapping.get(ref, ref)
        if not re.fullmatch(r"[^@]+@sha256:[0-9a-f]{64}", service["image"]):
            raise ValueError(f"{name}: missing registry digest")
        if name != "web" and service.get("ports"):
            raise ValueError(f"Unexpected host port for {name}")
        if service["image"] == images["api"]:
            env = service["environment"]
            env["CENTAERIS_INSTALL_MODE"] = "web"
            if name == "api":
                env["CENTAERIS_SOURCE_REVISION"] = revision
            elif name == "api-init":
                del env["BOOTSTRAP_SUPERADMIN_PASSWORD"], env["BOOTSTRAP_SUPERADMIN_EMAIL"]
            elif name == "platform-reconciler":
                # This client has no database credentials. Wait on the internal API.
                service["entrypoint"] = ["python", "/app/scripts/workspace/distribution/wait_api.py", *service["entrypoint"]]
            else:
                service["entrypoint"] = ["python", "manage.py", "wait_for_installation", "--", *service["entrypoint"]]
    ports = services["web"]["ports"]
    if len(ports) != 1 or ports[0]["host_ip"] != "127.0.0.1" or str(ports[0]["published"]) != "6767":
        raise ValueError("Expected only the production loopback port")
    for mount in services["runtime"]["volumes"]:
        if mount["type"] == "bind":
            mount.setdefault("bind", {})["create_host_path"] = False
    services["runtime"]["environment"]["WORKSPACE_GENERAL_IMAGE"] = images["workspace-general"]
    services["material-worker"]["environment"]["MATERIAL_PROCESSOR_IMAGE"] = images["document-processor"]
    # Same pinned image, sandbox options and Docker authority as the worker.
    # Only the probe runs before installation. Queue consumers still wait for administrator creation.
    services["material-init"] = {
        **services["material-worker"],
        "profiles": ["bootstrap"], "restart": "no",
        "depends_on": {"api-init": {"condition": "service_completed_successfully"}},
        "entrypoint": ["python", "manage.py", "initialize_material_processor"],
    }
    services["artifact-init"] = {
        "image": images["api"], "profiles": ["bootstrap"], "restart": "no",
        "networks": ["artifact-storage"], "read_only": True,
        "tmpfs": ["/tmp:rw,nosuid,nodev,mode=1777"], "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "volumes": [{"type": "bind", "source": "./host/rc", "target": "/opt/rc", "read_only": True,
                     "bind": {"create_host_path": False}}],
        "entrypoint": ["python", "/app/scripts/workspace/distribution/artifacts.py"],
        "environment": {**config["x-artifact-storage-environment"],
                        "RUSTFS_ROOT_ACCESS_KEY": "${RUSTFS_ROOT_ACCESS_KEY}",
                        "RUSTFS_ROOT_SECRET_KEY": "${RUSTFS_ROOT_SECRET_KEY}"},
    }
    return {key: config[key] for key in ("name", "networks", "services", "volumes")}


def write(folder, images, revision):
    folder.mkdir(parents=True, exist_ok=True)
    config = generate(source(), images, revision)
    output = json.dumps(config, indent=2) + "\n"
    if str(ROOT) in output or "CENTAERIS_SOURCE_REVISION:?" in output or ":local\"" in output:
        raise ValueError("Local build inputs leaked into release")
    (folder / "compose.yaml").write_text(output)
    (folder / ".env.example").write_text(template())
    return config
