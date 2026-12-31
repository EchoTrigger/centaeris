# Isolated performance harness

Run from the repository root. The only deployment controller is
`python perf/harness/control.py`. It pins project `centaeris-perf`, the base and
performance Compose files, and `perf/.state/test.env`. It does not read the root
private `.env`. Use the controller for owned deployment changes.

## Setup and smoke

The isolated API and chat worker share an image. They trust only the
fixture's additional CA for the mock model. The chat worker has no local
tool socket. This setup starts a dedicated object store and database.
To check response storage growth and replay separately, follow the
[PostgreSQL measurement guide](../docs/workspace/eval/PerformanceEvaluation.md).

```powershell
python perf/harness/control.py init
bash perf/certs/generate.sh
python perf/harness/control.py check
python perf/harness/control.py build
python perf/harness/control.py up
```

Use `sample --experiment-id sample-001 --seconds 30` to capture service
resources. Run `python perf/harness/control.py stop` after requests drain.
Keep credentials and any synthetic models in the isolated environment.

Initialization refuses to replace existing credentials or certificates. API is
bound to localhost:18000; optional Web uses localhost:13000. The test project owns
separate networks and data volumes. Mock CA trust is added only by the performance
overlay. TLS validation stays enabled. The chat worker has no access to
the Docker daemon. Stop the test stack only after current requests finish.
The stop action preserves the performance volumes.

## Evidence and source boundary

Only source scripts, tests and configuration belong here. Credentials under
`.state/`, generated certificates under `certs/out/`, downloaded binaries under
`k6/bin/` and old results under `results/` are ignored. The entire `perf/` directory
is excluded from production Docker build contexts; the mock has its own context.

Evidence is written to the sibling `centaeris-perf-evidence/<experiment-id>/`;
experiment IDs cannot be reused. Manifests record revisions, dirty paths, container
identities and image digests without credentials. Original evidence snapshots are
retained outside the repository. Superseded deployment/sampling scripts are archived
there under `harness-migration-20260906` and are not supported entry points.

## Measurement discipline

Preflight checks container ownership, health, a verified TLS handshake from API to
mock, and complete resource samples. A sampling/command failure invalidates the
experiment; empty columns must never be treated as zero resource use.

An empty queue does not mean unchanged history. For a fixed-history comparison,
restore the same synthetic test-data snapshot before each stage and record its
identity. Continuous-history experiments must be labeled as such. Never attach
production volumes or reuse production accounts. Existing K6 scenarios are workload
sources; accepted requests and completed iterations are not completed AgentRuns.
Persist exact run IDs and verify their terminal states separately.

The single Run smoke requires a completed run and verified artifact bytes.
Throughput, capacity, fairness, restart recovery, and historical cost each have
separate checks. Run failures must remain visible. Cancellation does not count as
successful draining.

## K6 scenarios

| Capability | Entrypoint |
| --- | --- |
| Single Run smoke | `k6/scenarios/run-smoke.js` |
| Event stream load | `k6/scenarios/event-stream-load.js` |
| Event stream reconnect | `k6/scenarios/event-stream-reconnect.js` |
| Run arrival load | `k6/scenarios/run-arrival-load.js` |
| Tool execution load | `k6/scenarios/tool-execution-load.js` |
| Mixed workload soak | `k6/scenarios/mixed-workload-soak.js` |

Event stream connection-open and first actual event have separate millisecond
Trends. Committed frames use the real API `session.stream.item.v1` contract and
must match the requested Run/session. Run and artifact timings are milliseconds.

Every K6 workload requires `API_BASE`, `PERF_WORKSPACE_ID` and
`PERF_MODEL_REFS` (JSON object with `short`, `tools` and/or `long` model IDs).
Only models needed by that scenario are required. There is no first-workspace
selection and the K6 workloads never create global providers or models. Prepare
workspace-local providers/models through the existing workspace management APIs.
Keep fixture state, credentials and results outside the source checkout.

`run-smoke.js` and `tool-execution-load.js` additionally require
`PERF_ARTIFACT_EXPECTATION`, a JSON object containing exactly `filename`,
`sizeBytes` and `sha256` (`sha256:` plus 64 lowercase hex digits). The expectation
comes from the fixed external workload input, never from model output. The mock
`perf-file-workload` profile requests the configured real Bash command, then
`publish_artifact({path: "/mnt/data/perf-result.bin"})`, then finishes. Configure
its Bash command to create the expected file; the mock does not create bytes.

Completion requires paired successful tool calls/results, at least one actual
Bash result, the publication fact bound by `toolCallId`, and a public artifact
download whose bytes match the external size/hash. Changed downloaded bytes,
missing publication, a failed tool or another Run's event fail the sample even
when the model emits `agent_run_completed`. Every smoke attempt records a
success/failure sample so an uncaught JavaScript error cannot silently exit K6
successfully with an empty checks series.

These checks establish client/contract behavior until run against a real owned
product fixture. Unit HTTP fixtures do not establish product acceptance,
physical concurrency, cleanup or retirement.

## Tests

Set `CENTAERIS_K6_BINARY` to an existing pinned K6 binary and
`CENTAERIS_TEST_PYTHON` to a Python interpreter when running the Node tests.
The stream fixtures execute the real API's pure committed-item producer.
No binary needs to be copied into the checkout. Real K6 tests use only bounded
local synthetic HTTP servers and leave no product resources running.

## Historical comparisons

The original native rotation fixture and shared runtime are retired. The
restart matrix and working-set validators can still read historical evidence.
Earlier scenarios containing global model administration URLs or SQL under
the old runtime schema require their original checkout. Their resource and
latency data cannot establish a pass for a current build.

For local tool workloads, use the dedicated host setup and measurement
utilities under `scripts/workspace/local-compute/` in the verified source.

## Presentation delivery comparison

Run the browser transport and presentation controller against the current
Workspace SSE endpoint on an isolated Linux stack. Prepare a stable synthetic
Session whose initial snapshot includes the requested body reference. Supply
the test account's `sessionid=...` cookie as `PERF_PRESENTATION_COOKIE` through
the local test environment. The probe accepts only a loopback API origin,
uses the existing Session, and prints timing data without emitting cookies or
body text.

```sh
API_BASE=http://127.0.0.1:18000 \
PERF_WORKSPACE_ID=fixture-workspace \
PERF_PRESENTATION_SESSION_ID=fixture-session \
PERF_PRESENTATION_REFERENCE='{"refId":"session-event:fixture:text","revision":"1","byteLength":"1048576"}' \
node perf/harness/presentation_delivery.mjs
```

Use the exact reference from the fixture's snapshot. The probe measures request
start to first applied range and to the applied checkpoint, then reconnects
with that cursor and measures time to the resumed checkpoint. It requires the
same generation and watermark on resume and rejects retransmission of the
selected body. Use `PERF_PRESENTATION_SLOW_MS` to delay application of each
range. The report gives p50 and p95 after three warmups, with 25 samples by
default. Keep revision, history, fixture bytes, and host configuration fixed
between variants. Use the stack sampler for service CPU and RSS.

PR CI exercises the probe against a synthetic HTTP response and checks in
Django that the 1 MiB body uses one Runtime request before the checkpoint.
The existing presentation tests cover slow consumption, cancellation, and
replay. The per-Run k6 event-stream scenarios still measure the per-Run API.

## Presentation store measurements

~~~sh
node --expose-gc --experimental-strip-types perf/harness/presentation_content_store.mjs BASELINE_REVISION
~~~

The probe alternates baseline and candidate stores with identical prebuilt
inputs, includes contract validation and reports p50/p95. Heap and RSS
deltas are process snapshots. They do not measure peak browser memory.
