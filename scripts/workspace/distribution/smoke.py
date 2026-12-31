"""Exercise the staged images on a disposable CI project before any registry upload."""
import base64
import json
import os
import re
from pathlib import Path
import secrets
import shutil
import subprocess
import tempfile

from compose import ROOT, ROLES, source


def smoke(folder):
    bundle = ROOT / "dist/centaeris"
    config = json.loads((bundle / "compose.yaml").read_text())
    # Preserve the release graph. Use the exact local source images of the staged OCI objects.
    local = source()["services"]
    references = {config["services"][name]["image"]: local[name]["image"] for name in ROLES}
    for service in config["services"].values():
        service["image"] = references.get(service["image"], service["image"])
        for key, value in service.get("environment", {}).items():
            if value in references:
                service["environment"][key] = references[value]
    (folder / "compose.yaml").write_text(json.dumps(config))
    (folder / "host").mkdir()
    shutil.copy(bundle / "host/rc", folder / "host/rc")
    variables = dict(line.split("=", 1) for line in (bundle / ".env.example").read_text().splitlines()
                     if line and not line.startswith("#"))
    for key in ("CENTAERIS_INSTALLATION_ID", "DJANGO_SECRET_KEY", "INTERNAL_API_TOKEN", "POSTGRES_PASSWORD",
                "AGENT_RUN_AUTHORIZATION_SIGNING_KEY", "RUSTFS_ROOT_ACCESS_KEY", "RUSTFS_ROOT_SECRET_KEY",
                "ARTIFACT_S3_ACCESS_KEY_ID", "ARTIFACT_S3_SECRET_ACCESS_KEY"):
        variables[key] = secrets.token_hex(10 if key.endswith(("KEY_ID", "ACCESS_KEY")) else 20)
    variables["CREDENTIAL_ENCRYPTION_KEY"] = base64.urlsafe_b64encode(secrets.token_bytes(32)).decode()
    (folder / ".env").write_text("".join(f"{k}={v}\n" for k, v in variables.items()))
    project = "test-install-" + secrets.token_hex(12)

    def compose(*args):
        return subprocess.check_output(["docker", "compose", "-p", project, *args], cwd=folder,
                                       text=True, timeout=360).strip()

    def check_chat_worker():
        compose("exec", "-T", "chat-worker", "python", "-c", """
from pathlib import Path
import time

for _ in range(20):
    for proc in Path("/proc").glob("[0-9]*/comm"):
        try:
            if proc.read_text().strip() == "node":
                raise SystemExit(0)
        except FileNotFoundError:
            continue
    time.sleep(1)
raise SystemExit("No chat worker process after first installation")
""")

    cookies = str(folder / "cookies")
    origin = "http://localhost:6767"

    def request(path, data=None, expected=200):
        cmd = ["curl", "-sS", "--max-time", "15", "--retry-connrefused", "--retry", "3",
               "-c", cookies, "-b", cookies, "-H", "Origin: " + origin, "-w", "\n%{http_code}"]
        if data:
            csrf = request("csrf")["csrfToken"]
            cmd += ["-H", "X-CSRFToken: " + csrf, "--json", "@-"]
        body, code = subprocess.check_output(cmd + [origin + "/api/" + path], text=True,
                                             input=json.dumps(data) if data else None).rsplit("\n", 1)
        if int(code) != expected:
            raise RuntimeError(f"Unexpected {path} response: {code}")
        return json.loads(body)

    try:
        compose("up", "-d", "--wait", "postgres", "redis", "material-broker", "rustfs")
        for _ in range(2):
            compose("run", "--rm", "-T", "--no-deps", "artifact-init")
        compose("up", "--no-deps", "--exit-code-from", "api-init", "api-init")
        probe = ("run", "--rm", "-T", "--no-deps", "material-init")
        digest = compose(*probe)
        assert re.fullmatch(r"sha256:[a-f0-9]{64}", digest)
        assert compose(*probe) == digest
        compose("up", "-d", "--wait", "api", "web", "chat-worker")
        assert request("install/status") == {"pending": True}
        account = {"email": "admin@example.test", "password": secrets.token_hex(24)}
        request("login", account, 403)
        request("install", {**account, "password": "short"}, 400)
        assert request("install", account) == {"pending": False}
        request("install", account, 409)
        request("login", account)
        check_chat_worker()
        compose("up", "-d", "--force-recreate", "--wait", "api-init", "api", "web", "chat-worker")
        assert request("install/status") == {"pending": False}
        request("login", account)
        check_chat_worker()
        print("Workspace installation, login, repeat installation rejection, chat worker and recreation passed.")
    finally:
        compose("down", "--volumes")


if __name__ == "__main__":
    if os.environ.get("GITHUB_ACTIONS") != "true":
        raise SystemExit("Requires a disposable Actions runner")
    with tempfile.TemporaryDirectory() as tmp:
        smoke(Path(tmp))
