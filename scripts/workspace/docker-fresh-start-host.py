"""Verify that the document processor uses the intended Docker daemon and runsc."""
import json
from pathlib import Path
import shutil
import subprocess


def daemon_flags(arguments):
    values = {}
    wanted = {"config-file", "data-root", "exec-root", "containerd-namespace"}
    for index, argument in enumerate(arguments):
        name, separator, value = argument.removeprefix("--").partition("=")
        if not argument.startswith("--") or name not in wanted:
            continue
        if not separator:
            if index + 1 == len(arguments) or arguments[index + 1].startswith("--"):
                raise RuntimeError(f"Docker --{name} value unavailable")
            value = arguments[index + 1]
        values[name] = value
    return values


def daemon_configuration(expected_id):
    docker = str(Path(shutil.which("docker")).resolve(strict=True))
    info = json.loads(subprocess.check_output(
        [docker, "--host", "unix:///var/run/docker.sock", "info", "--format", "{{json .}}"], text=True))
    if info["ID"] != expected_id:
        raise RuntimeError("gate and document worker must use the same local Docker daemon")
    pid = int(Path("/run/docker.pid").read_text())
    arguments = Path(f"/proc/{pid}/cmdline").read_bytes().decode().rstrip("\0").split("\0")
    if Path(arguments[0]).name != "dockerd":
        raise RuntimeError("local Docker daemon process identity unavailable")
    flags = daemon_flags(arguments[1:])
    config_path = Path(flags.get("config-file", "/etc/docker/daemon.json"))
    config = json.loads(config_path.read_text()) if config_path.exists() else {}
    data_root = Path(flags.get("data-root", config.get("data-root", "/var/lib/docker")))
    if not data_root.is_absolute():
        raise RuntimeError("absolute Docker data-root required")
    if data_root.resolve() != Path(info["DockerRootDir"]).resolve():
        raise RuntimeError("Docker data-root does not match the local daemon configuration")
    exec_root = Path(flags.get("exec-root", config.get("exec-root", "/var/run/docker")))
    namespace = flags.get("containerd-namespace", config.get("containerd-namespace", "moby"))
    if not exec_root.is_absolute() or not namespace or "/" in namespace or namespace in (".", ".."):
        raise RuntimeError("Docker runtime root configuration invalid")
    runtime = info["Runtimes"]["runsc"]
    runtime_path = Path(runtime.get("path", runtime.get("Path", "")))
    if not runtime_path.is_absolute():
        located = shutil.which(str(runtime_path))
        if located is None:
            raise RuntimeError("installed runsc binary unavailable")
        runtime_path = Path(located)
    return {"runtimePath": str(runtime_path.resolve(strict=True)),
            "runtimeRoot": str(exec_root.resolve() / "runtime-runc" / namespace),
            "dockerPath": docker}
