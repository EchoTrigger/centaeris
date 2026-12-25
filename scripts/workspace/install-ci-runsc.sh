#!/usr/bin/env bash
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
# Full release includes the shim and gvisor-bin sidecars required by runsc.
# https://gvisor.dev/docs/user_guide/install/
archive="${RUNNER_TEMP}/gvisor-x86_64.tar.zstd"
curl --fail --silent --show-error --location \
  https://github.com/google/gvisor/releases/download/release-20260921.0/gvisor-x86_64.tar.zstd \
  --output "$archive"
echo "e3e7776afd36b08431c668a60f4271f9e9787ce0def960be680acb1681af3861  $archive" | sha256sum --check
# The runner makes /usr/local/bin writable for Node tooling. Native
# host control requires root-owned, non-writable executable ancestry.
runsc_directory=/usr/libexec/centaeris-ci-runsc
sudo install -d --owner=root --group=root --mode=0755 "$runsc_directory"
sudo tar --zstd --no-same-owner --extract --file "$archive" --directory "$runsc_directory"
"$runsc_directory/runsc" --version
sudo "$runsc_directory/runsc" install -- --platform=systrap --in-sandbox-cgroup=v2 --overlay2=none
sudo systemctl reload docker
docker info --format '{{json .Runtimes}}'
docker run --rm --runtime=runsc hello-world@sha256:d1a8d0a4eeb63aff09f5f34d4d80505e0ba81905f36158cc3970d8e07179e59e
