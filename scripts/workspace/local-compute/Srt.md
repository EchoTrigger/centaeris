# Reproduce the Linux sandbox-runtime comparison

Run the comparison on a disposable Debian 13 x86-64 host with systemd, cgroup v2, Docker with runsc, Node 22.21.0, npm and Python 3. Use an isolated checkout of the same revision for both backends. Build `@centaeris/agent-worker` first. Use a trusted image with CPython 3.12.10 at `/usr/local` for runsc. The commands below copy the interpreter and standard library from that exact image for SRT. Never use an untrusted image for the host interpreter.

The driver needs root to set up transient units and control Docker. Each SRT unit drops to UID and GID 1000 with no supplementary groups before loading the public `SandboxManager` API. The service owns a private network namespace, private tmpfs and cgroup. SRT restricts reads and writes and wraps each command. Resource limits here depend on systemd.

## Prepare the standalone dependency tree

Run from the repository root in Bash. Set `WORKSPACE_IMAGE` to the locally available image reference. Keep this directory and the driver checkout under trusted ownership, accessible for reading by UID 1000. Use a local executable filesystem.

```bash
set -euo pipefail
image=$(docker image inspect --format '{{.Id}}' "${WORKSPACE_IMAGE:?}")
export LOCAL_SRT_ROOT=$(mktemp -d /var/tmp/local-srt.XXXXXXXX)
root=$LOCAL_SRT_ROOT
chmod 755 "$root"
mkdir -p "$root"/{deps,python/{bin,lib}}
(
  cd "$root/deps"
  apt-get download bubblewrap socat ripgrep libwrap0
  for package in ./*.deb; do dpkg-deb -x "$package" .; done
  install -m 755 "$(command -v node)" usr/bin/node
)
npm install --prefix "$root" --ignore-scripts --no-fund --no-audit --no-save \
  @anthropic-ai/sandbox-runtime@0.0.84 @pondwader/socks5-server@1.0.10 \
  commander@12.1.0 node-forge@1.7.0 zod@3.25.76
chmod 755 "$root/node_modules/@anthropic-ai/sandbox-runtime/vendor/seccomp/x64/apply-seccomp"
(
  id=$(docker create --runtime=runsc --network=none --read-only --user 1000:1000 --pull=never "$image" /bin/true)
  trap 'docker rm "$id"' EXIT
  docker cp "$id:/usr/local/bin/python3.12" "$root/python/bin/python3"
  docker cp "$id:/usr/local/lib/libpython3.12.so.1.0" "$root/python/lib/"
  docker cp "$id:/usr/local/lib/python3.12" - | tar --exclude=site-packages -C "$root/python/lib" -xf -
)
LD_LIBRARY_PATH="$root/python/lib" "$root/python/bin/python3" --version
```

The original run used Debian packages `bubblewrap 0.12.0-1~deb13u1`, `socat 1.8.0.3-1+deb13u1`, `ripgrep 14.1.1-1+b4` and `libwrap0 7.6.q-36`. Record any version differences. No system packages or persistent services are required beyond the prerequisites.

## Verify then measure

Run the isolation test separately to avoid interfering with timing. The empty source argument generates a fixed workbook. To reuse an earlier sample, pass its path in place of the empty string. Keep the reported input hash and image ID with the results.

```bash
"$root/deps/usr/bin/node" --test scripts/workspace/local-compute/srt.test.mjs
"$root/deps/usr/bin/node" scripts/workspace/local-compute/measure.mjs "$image" '' 30 > pairs.jsonl
"$root/deps/usr/bin/node" scripts/workspace/local-compute/summarize.mjs pairs.jsonl
```

Check that the first record lists both `runsc` and `srt`. The SRT cgroup includes the helper process and network relay for that session. The test checks cancellation of the command tree, disk capacity, cgroup limits and separation between simultaneous sessions. Each service exits when its input pipe closes. Once all runs finish, discard only the dedicated dependency directory created above.

Timing starts at the SDK call. The first download uses an authenticated
loopback fixture. Verify Workspace publication separately. A pair uses
one cold and one warm command per backend, then closes each guest.
The release time belongs to that single close. The warm memory value
includes the cold peak. Each value comes from the Linux service or container
cgroup and excludes shared Docker services and the calling client.
A missing whole-tree measurement leaves that gate unverified.
