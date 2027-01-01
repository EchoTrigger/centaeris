"""Validate the rendered Compose configuration before the disposable build."""
import json
from pathlib import Path
import sys


def verify_compose(config, workspace):
    if config["name"] != "centaeris-workspace":
        raise ValueError("unexpected deployment project")
    services = config["services"]
    if services["document-processor"].get("runtime") != "runc":
        raise ValueError("document processor requires runc")
    if any(key in {"WORKSPACE_EXECUTOR", "MATERIAL_PROCESSOR_RUNTIME"} or key.startswith("RUNTIME_")
           for service in services.values() for key in service.get("environment", {})):
        raise ValueError("unexpected legacy execution configuration")
    required = {"api", "document-processor", "postgres", "web"}
    if not required <= {name for name, service in services.items() if "build" in service}:
        raise ValueError("deployment build is incomplete")
    for name, consumer in (("document-processor", "material-worker"), ("api-init", "chat-worker"), ("rustfs", "api-init")):
        if services[name].get("profiles") or name not in services[consumer]["depends_on"]:
            raise ValueError(f"{consumer}: missing required {name} ownership")
    for name in required:
        if not services[name].get("image"):
            raise ValueError(f"{name}: explicit deployment image is required")
        if Path(services[name]["build"]["context"]).resolve() != workspace.resolve():
            raise ValueError(f"{name}: build context differs from source")
        if services[name]["build"].get("additional_contexts"):
            raise ValueError(f"{name}: unexpected additional build context")
    if {"runtime", "workspace-general", "platform-reconciler"} & services.keys():
        raise ValueError("unexpected legacy execution service")
    worker = services["chat-worker"]
    if (worker["image"] != services["api"]["image"]
            or worker["entrypoint"] != ["python", "manage.py", "run_chat_worker"]
            or worker["depends_on"]["api-init"]["condition"] != "service_completed_successfully"
            or worker.get("cap_drop") != ["ALL"]
            or "no-new-privileges:true" not in worker.get("security_opt", [])
            or worker.get("privileged") or worker.get("cap_add")
            or any(volume["type"] == "bind" for volume in worker["volumes"])):
        raise ValueError("unexpected chat worker image, startup or host access")
    expected = {"artifact-data", "material-broker-data", "plugin-data", "postgres-data",
                "storage-data", "upload-temp", "workspace-directory"}
    if set(config["volumes"]) != expected:
        raise ValueError("deployment volume ownership differs")
    directory = "/var/lib/centaeris-workspace-directory"
    pools = set()
    for name in ("api", "gc"):
        service = services[name]
        env = service["environment"]
        pools.add(env["CENTAERIS_WORKSPACE_DIRECTORY_POOL"])
        if env["CENTAERIS_WORKSPACE_DIRECTORY_ROOT"] != directory or not any(
            mount["type"] == "volume" and mount["source"] == "workspace-directory"
            and mount["target"] == directory and not mount.get("read_only", False)
            for mount in service["volumes"]
        ):
            raise ValueError(f"{name}: workspace directory volume differs")
    if len(pools) != 1:
        raise ValueError("workspace directory pool differs across services")
    for name, volume in config["volumes"].items():
        if volume["name"] != f"centaeris-workspace_{name}":
            raise ValueError(f"{name}: volume belongs to another project")


if __name__ == "__main__":
    verify_compose(json.load(sys.stdin), Path(__file__).resolve().parents[2])
