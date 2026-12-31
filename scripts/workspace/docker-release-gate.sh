#!/usr/bin/env bash
set -Eeuo pipefail

if [[ "${CENTAERIS_CI_DESTRUCTIVE_DOCKER:-}" != "1" ]]; then
  echo "docker release gate requires an explicitly disposable CI Docker host" >&2
  exit 64
fi

workspace_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$workspace_root"
export CENTAERIS_SOURCE_REVISION="$(node scripts/workspace/source-revision.mjs)"
storage_driver="$(docker info --format '{{.Driver}}')" || {
  echo "Docker storage backend could not be verified" >&2
  exit 69
}
case "$storage_driver" in
  overlay2) ;;
  *) echo "fresh-start gate requires Docker classic overlay2 storage" >&2; exit 69 ;;
esac
if ! docker info --format '{{json .DriverStatus}}' | python3 -c '
import json, sys
status = dict(json.load(sys.stdin))
sys.exit(0 if status.get("Backing Filesystem") == "xfs" and status.get("Supports d_type") == "true" else 1)
'; then
  echo "fresh-start gate requires XFS with d_type support" >&2
  exit 69
fi
if ! docker info --format '{{json .Runtimes}}' | grep -q '"runsc"'; then
  echo "fresh-start gate requires runsc on an explicitly disposable Docker host" >&2
  exit 69
fi

if docker ps -aq --filter label=com.docker.compose.project=centaeris-workspace | grep -q .; then
  echo "refusing to reuse an existing centaeris-workspace Compose project" >&2
  exit 65
fi
if docker volume ls -q | grep -q '^centaeris-workspace_'; then
  echo "refusing to reuse existing centaeris-workspace volumes" >&2
  exit 65
fi

builder=(docker --host unix:///run/centaeris-builder/docker.sock)
# This disposable CI host must expose config digests through .Id on both
# engines. A containerd-backed builder may return an OCI index digest instead.
if [[ "$("${builder[@]}" info --format '{{.Driver}}')" != overlay2 ]]; then
  echo "fresh-start gate requires classic overlay2 on the CI builder" >&2
  exit 69
fi

umask 077
fixture_directory="$(mktemp -d)"
env_file="$fixture_directory/compose.env"
compose=(docker compose --parallel 1 --env-file "$env_file")
builder_compose=("${builder[@]}" compose --parallel 1 --env-file "$env_file")

cleanup() {
  status=$?
  set +e
  if [[ $status -ne 0 ]]; then
    "${compose[@]}" ps
    "${compose[@]}" logs --no-color --tail=200
  fi
  "${compose[@]}" down --volumes --remove-orphans
  rm -rf -- "$fixture_directory"
  exit "$status"
}
trap cleanup EXIT

python3 - "$workspace_root/.env.example" "$env_file" <<'PY'
from pathlib import Path
import sys

source = Path(sys.argv[1]).read_text(encoding="utf-8").splitlines()
target = Path(sys.argv[2])
values = {
    "DJANGO_SECRET_KEY": "ci-only-django-secret-key",
    "INTERNAL_API_TOKEN": "ci-only-internal-api-token",
    "AGENT_RUN_AUTHORIZATION_SIGNING_KEY": "ci-only-agent-run-signing-key",
    "CREDENTIAL_ENCRYPTION_KEY": "z5wA0vTzQGNG2LkVbNqnd3CPnGds4M8Xqy9lXgkqfZI=",
    "POSTGRES_PASSWORD": "ci-only-postgres-password",
    "BOOTSTRAP_SUPERADMIN_PASSWORD": "ci-only-bootstrap-password",
    # Synthetic empty-volume acceptance inputs, never deployment defaults.
    "UPLOAD_BODY_MAX_BYTES": "1048576",
    "UPLOAD_TEMP_MAX_BYTES": "4194304",
    "UPLOAD_MAX_CONCURRENT": "2",
    "WORK_RETURN_AUDIT_INTERVAL_SECONDS": "3600",
    "ARTIFACT_S3_BUCKET": "centaeris-artifact-fixture",
    "ARTIFACT_S3_ACCESS_KEY_ID": "artifact-fixture-access",
    "ARTIFACT_S3_SECRET_ACCESS_KEY": "artifact-fixture-secret",
    "RUSTFS_ROOT_ACCESS_KEY": "artifact-fixture-access",
    "RUSTFS_ROOT_SECRET_KEY": "artifact-fixture-secret",
}
rendered = []
for line in source:
    key, separator, value = line.partition("=")
    if separator and key in values:
        line = f"{key}={values[key]}"
    rendered.append(line)
target.write_text("\n".join(rendered) + "\n", encoding="utf-8")
PY

"${compose[@]}" config --quiet
"${compose[@]}" config --format json | python3 scripts/workspace/verify-deployment-compose.py

built_services=(postgres document-processor api web)
for service in "${built_services[@]}"; do
  # Compose delegates to Bake, whose child process also needs the builder host.
  DOCKER_HOST=unix:///run/centaeris-builder/docker.sock "${builder_compose[@]}" build --pull "$service"
done
built_image_names="$("${builder_compose[@]}" config --format json | python3 -c '
import json, sys
services = json.load(sys.stdin)["services"]
for name in sys.argv[1:]:
    print(services[name]["image"])
' "${built_services[@]}")"
mapfile -t built_images <<< "$built_image_names"
declare -A expected
for image in "${built_images[@]}"; do
  digest="$("${builder[@]}" image inspect --format '{{.Id}}' "$image")"
  [[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || exit 66
  expected[$image]="$digest"
done
"${builder[@]}" image save "${built_images[@]}" | docker image load
for image in "${built_images[@]}"; do
  if [[ "${expected[$image]}" != "$(docker image inspect --format '{{.Id}}' "$image")" ]]; then
    echo "runtime image differs from the ext4 build: $image" >&2
    exit 66
  fi
done
"${compose[@]}" config --format json | python3 scripts/workspace/verify-deployment-images.py
"${compose[@]}" up -d --no-build rustfs
"${compose[@]}" run --rm --no-deps --entrypoint python api-init /app/scripts/workspace/verify-api-deployment.py prepare-artifact-bucket
"${compose[@]}" up -d --no-build --wait --wait-timeout 420 postgres redis rustfs api chat-worker material-worker material-scheduler title-worker web

for service in postgres redis rustfs api chat-worker material-broker material-worker material-scheduler title-worker web; do
  "${compose[@]}" ps --status running --services | grep -Fx "$service" >/dev/null
done

"${compose[@]}" exec -T api python manage.py migrate --check --noinput
"${compose[@]}" exec -T chat-worker python /app/scripts/workspace/distribution/check_chat_worker.py
"${compose[@]}" exec -T api python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health', timeout=5).read()"
"${compose[@]}" exec -T web wget -qO- http://127.0.0.1:3000/ >/dev/null

"${compose[@]}" exec -T api python /app/scripts/workspace/verify-api-deployment.py write
"${compose[@]}" up -d --no-build --no-deps --force-recreate --wait api
"${compose[@]}" exec -T api python /app/scripts/workspace/verify-api-deployment.py read

for service in postgres document-processor api web; do
  image_id="$("${compose[@]}" images -q "$service" | head -n 1)"
  test -n "$image_id"
  test "$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.licenses" }}' "$image_id")" = "AGPL-3.0-only"
  test "$(docker image inspect --format '{{ index .Config.Labels "org.opencontainers.image.revision" }}' "$image_id")" = "$CENTAERIS_SOURCE_REVISION"
  test "$(docker image inspect --format '{{ index .Config.Labels "io.centaeris.source.revision" }}' "$image_id")" = "$CENTAERIS_SOURCE_REVISION"
  docker run --rm --entrypoint /bin/sh "$image_id" -ec 'test -f /usr/share/licenses/centaeris-workspace/LICENSE'
done

echo "Workspace Docker fresh-start gate passed."
