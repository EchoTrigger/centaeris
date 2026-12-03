"""Build and test API on fresh, uniquely named Compose volumes; never reuse a deployment."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import uuid

ROOT = Path(__file__).resolve().parents[2]
project = "centaeris-deploy-test-" + uuid.uuid4().hex[:12]
image = project + ":api"
values = {}
for line in (ROOT / ".env.example").read_text().splitlines():
    key, separator, value = line.partition("=")
    if separator and not key.startswith("#"):
        values[key] = value
values.update({
    "DJANGO_SECRET_KEY": "synthetic-deployment-test", "INTERNAL_API_TOKEN": "synthetic-token",
    "AGENT_RUN_AUTHORIZATION_SIGNING_KEY": "synthetic-signing-key",
    "CREDENTIAL_ENCRYPTION_KEY": "z5wA0vTzQGNG2LkVbNqnd3CPnGds4M8Xqy9lXgkqfZI=",
    "POSTGRES_PASSWORD": "synthetic-test-password", "BOOTSTRAP_SUPERADMIN_PASSWORD": "synthetic-test-password",
    "API_HOST_PORT": "0", "COMPOSE_PROJECT_NAME": project,
    # Synthetic fixture capacity; production still requires explicit inputs.
    "UPLOAD_BODY_MAX_BYTES": "1048576", "UPLOAD_TEMP_MAX_BYTES": "4194304", "UPLOAD_MAX_CONCURRENT": "2",
    "WORK_RETURN_AUDIT_INTERVAL_SECONDS": "3600",
    "ARTIFACT_S3_BUCKET": "centaeris-artifact-fixture",
    "ARTIFACT_S3_ACCESS_KEY_ID": "artifact-fixture-access",
    "ARTIFACT_S3_SECRET_ACCESS_KEY": "artifact-fixture-secret",
    "RUSTFS_ROOT_ACCESS_KEY": "artifact-fixture-access",
    "RUSTFS_ROOT_SECRET_KEY": "artifact-fixture-secret",
})
env = {k: v for k, v in os.environ.items() if k not in values}
env["CENTAERIS_SOURCE_REVISION"] = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()

with tempfile.TemporaryDirectory(prefix=project) as temporary:
    root = Path(temporary)
    env_file = root / "synthetic.env"
    env_file.write_text("\n".join(f"{k}={v}" for k, v in values.items()), encoding="utf-8")
    override = root / "override.json"
    override.write_text(json.dumps({"services": {name: {"image": image} for name in ("api", "api-init")}}))
    compose = ["docker", "compose", "--project-name", project, "--env-file", str(env_file),
               "-f", str(ROOT / "docker-compose.yml"), "-f", str(override)]

    def run(*args):
        subprocess.run([*compose, *args], cwd=ROOT, env=env, check=True)

    try:
        run("build", "api")
        run("up", "--detach", "--no-build", "rustfs")
        run("run", "--rm", "--no-deps", "--entrypoint", "python", "api-init",
            "/app/scripts/workspace/verify-api-deployment.py", "prepare-artifact-bucket")
        run("up", "--detach", "--no-build", "--wait", "--wait-timeout", "180", "api")
        run("exec", "-T", "api", "python", "/app/scripts/workspace/verify-api-deployment.py", "write")
        run("up", "--detach", "--no-build", "--no-deps", "--force-recreate", "--wait", "api")
        run("exec", "-T", "api", "python", "/app/scripts/workspace/verify-api-deployment.py", "read")
    finally:
        original_error = sys.exception()
        cleanup_errors = []
        for command in (
            [*compose, "down", "--volumes", "--remove-orphans"],
            ["docker", "image", "rm", image],
        ):
            try:
                subprocess.run(command, cwd=ROOT, env=env, check=True)
            except (OSError, subprocess.CalledProcessError) as error:
                cleanup_errors.append(error)
                print(f"Deployment smoke cleanup failed: {error}", file=sys.stderr)
        if cleanup_errors and original_error is None:
            raise cleanup_errors[0]
print("API fresh-volume and container-replacement deployment smoke passed.")
