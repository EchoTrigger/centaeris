# Run Workspace local tools on Linux

Use a dedicated unprivileged account on a Linux x86-64 Worker host. The
verified host uses Debian 13, systemd 257 with a user manager, delegated
cgroup v2 CPU, memory and PID controllers, user namespaces, util-linux
and Bash. Install the Worker with its locked dependencies. Keep the
packaged sandbox-runtime seccomp helper executable. Run the Worker and
its dependencies from trusted paths outside `/tmp`.

Set `WORKSPACE_LOCAL_ROOT` to an absolute, administrator-owned toolchain
directory. Commands can read the Python tree. It must contain only trusted
runtime files, without user data or credentials.

| Relative path | Required contents |
| --- | --- |
| `deps/usr/bin` | `bwrap`, `socat`, `rg` |
| `deps/usr/lib/x86_64-linux-gnu` | Runtime libraries for these tools, including libwrap |
| `python/bin/python3` and `python/bin/python` | The same CPython interpreter |
| `python/lib` | Matching shared library, standard library and application packages |

The manager runs as the unprivileged Worker user in a private mount,
network and PID namespace. Its input pipe ties its lifetime to the Worker.
Each Run gets a new bounded tmpfs. Only the command, plugin and hook
processes run under sandbox-runtime. This design shares the Linux kernel.
Keep it on a host with an isolation boundary appropriate for the workload.

## Continue work on a file

The Worker shares one SDK `SandboxSession` across calls and supplements in a
Run. The first authorized local action starts the guest. Closing the session
discards its processes and scratch files.

A later Run can open a published file from the same user's conversation.
Workspace offers up to eight recent files and keeps files from the same turn
together. A failed or cancelled reply does not undo an earlier publication.
A new attachment takes priority. To use a version outside the list, attach it again.
Workspace checks access and the publication receipt, then verifies the bytes
of the selected version before sending them to the new guest. Editing a file
publishes a new version and leaves the earlier download intact.

## Enable local tools for Compose

Leave the local overlay out for a chat-only deployment. To enable it, create
a dedicated unprivileged Linux account and group named `centaeris-local`.
Use `loginctl enable-linger centaeris-local` and verify the user's systemd
manager has the CPU, memory and PID controllers. Store the toolchain above in
`/opt/centaeris-local/tools`. Copy `/usr/local/bin/node` and
`/app/packages/workspace/agent-worker` from the verified API image for this
release to `/opt/centaeris-local/node` and `/opt/centaeris-local/worker`.
Keep the installation root-owned and traversable by the service account.
Preserve the deployed dependency symlinks
and executable modes.

Install the adjacent `centaeris-local.socket` and `centaeris-local@.service`
files in `/etc/systemd/system`. Run `systemctl daemon-reload` and
`systemctl enable --now centaeris-local.socket`. Add `-f docker-compose.local.yml`
after the main Compose files. Only the chat worker mounts the socket directory.
The host starts one process on the first local action in a Run. Closing the
connection releases the private scope. Drain active Runs before replacing
the image and host files together. Remove the overlay and stop the socket
to disable local tools.

## Reproduce the comparison

Use a disposable Linux machine with Node 22 and a running systemd user
manager for UID 1000. Build `@centaeris/agent-worker` from the candidate.
For the historical comparator, build the same package from commit
`a7c238bbb662664cf5c449ace16a08de5a0b1765` in a separate checkout with its own
locked dependencies and set `RUNSC_MODULE` to the absolute path of that
checkout's `packages/workspace/agent-worker/dist/runsc.js`. Only the
comparison driver needs root and a Docker daemon with runsc registered.
The SRT arm drops to UID 1000 with no supplementary groups.

Use the same trusted image as the comparator. Set `WORKSPACE_IMAGE` to its
immutable local ID. The following preparation assumes CPython 3.12.10 in
`/usr/local` and the workbook packages in `/opt/centaeris/venv`. Supply
the same package versions if your baseline uses a different layout.

```bash
set -euo pipefail
image=$(docker image inspect --format '{{.Id}}' "${WORKSPACE_IMAGE:?}")
root=$(mktemp -d /var/tmp/workspace-srt.XXXXXXXX)
export WORKSPACE_LOCAL_ROOT="$root"
mkdir -p "$root"/{deps,python/{bin,lib}}
(
  cd "$root"
  apt-get download bubblewrap socat ripgrep libwrap0
  for package in ./*.deb; do dpkg-deb -x "$package" deps; done
  id=$(docker create --runtime=runsc --network=none --read-only --user 1000:1000 --pull=never "$image" /bin/true)
  trap 'docker rm "$id"' EXIT
  docker cp "$id:/usr/local/bin/python3.12" python/bin/python3
  ln -s python3 python/bin/python
  docker cp "$id:/usr/local/lib/libpython3.12.so.1.0" python/lib/
  docker cp "$id:/usr/local/lib/python3.12" - | tar -C python/lib -xf -
  for dep in openpyxl et_xmlfile; do
    docker cp "$id:/opt/centaeris/venv/lib/python3.12/site-packages/$dep" python/lib/python3.12/site-packages/
  done
)
chmod 755 "$root"
setpriv --reuid=1000 --regid=1000 --clear-groups node --test \
  packages/workspace/agent-worker/tests/{srt,local-execution}.test.mjs
node scripts/workspace/local-compute/measure.mjs "$image" '' 30 30 > pairs.jsonl
node scripts/workspace/local-compute/summarize.mjs pairs.jsonl
```

The empty input path generates a deterministic workbook. Supply a fixed file
to replay a prior sample. Record its digest, the image ID and host load.
Time the SDK command through the first authenticated loopback download.
Verify actual Workspace publication separately.

Run 30 interleaved cold and warm pairs and 30 pairs of four concurrent
sessions. For each batch measure Linux host `MemAvailable` against the
median of a 250 ms idle period, sample every 10 ms through cleanup, and
hold results for 500 ms after all four downloads. Report sampling gaps,
idle variation, peak and held deltas, and the residual after cleanup.
This measures incremental host demand including helper processes. It
excludes the fixed cost of services already running at baseline.
Per-scope peaks have different process coverage and are diagnostic only.
Investigate memory changes against the observed load and failure rate.
Discard only the test toolchain once verification is complete.
