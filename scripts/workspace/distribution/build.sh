#!/usr/bin/env bash
# Build only on an isolated Actions runner. No registry credentials are required.
set -euo pipefail
test "${GITHUB_ACTIONS:-}" = true
unset UPLOAD_BODY_MAX_BYTES UPLOAD_TEMP_MAX_BYTES UPLOAD_MAX_CONCURRENT WORK_RETURN_AUDIT_INTERVAL_SECONDS
bash scripts/workspace/install-ci-runsc.sh
sudo apt-get update -qq
sudo apt-get install -y skopeo
mkdir -p dist/rustfs-cli
curl -fsSL --retry 4 https://github.com/rustfs/cli/releases/download/v0.1.40/rustfs-cli-linux-amd64-v0.1.40.tar.gz -o dist/rc.tar.gz
echo '3cf9eb5216626f9600a51daecadb068af311adf466efcf95eb115b1bf0c78e85  dist/rc.tar.gz' | sha256sum -c -
tar xzf dist/rc.tar.gz -C dist/rustfs-cli rc LICENSE-APACHE LICENSE-MIT
chmod 755 dist/rustfs-cli/rc
cargo build --release --locked --manifest-path packages/workspace/installer/Cargo.toml
python3 scripts/workspace/distribution/test_distribution.py
python3 -c 'from scripts.workspace.distribution.compose import template; print(template())' >dist/build.env
python3 scripts/workspace/build.py --env-file dist/build.env
docker build --target build --tag centaeris-supervisor:build --file packages/workspace/executor/Dockerfile.agent .
python3 scripts/workspace/distribution/package.py
python3 scripts/workspace/distribution/smoke.py
