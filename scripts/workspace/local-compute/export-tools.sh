#!/bin/sh
# The installer mounts an empty staging directory at /out in the pinned API image.
set -eu
cd /out
mkdir -p tools/python/bin tools/python/lib
cp /usr/local/bin/node node
cp -a --no-preserve=ownership /app/packages/workspace/agent-worker worker
cp -a --no-preserve=ownership /opt/centaeris-local/deps tools/deps
cp /usr/local/bin/python3.12 tools/python/bin/python3
ln -s python3 tools/python/bin/python
cp /usr/local/lib/libpython3.12.so.1.0 tools/python/lib/
cp -a --no-preserve=ownership /usr/local/lib/python3.12 tools/python/lib/
cp -a --no-preserve=ownership /opt/centaeris-local/books/. tools/python/lib/python3.12/site-packages/
chmod -R a+rX,go-w tools worker node
chmod 0755 worker/node_modules/@anthropic-ai/sandbox-runtime/vendor/seccomp/x64/apply-seccomp
test -x tools/deps/usr/bin/bwrap
test -x tools/deps/usr/bin/socat
test -x tools/deps/usr/bin/rg
