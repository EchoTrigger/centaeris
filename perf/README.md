# Isolated performance harness

Run from the repository root. The only deployment controller is
`python perf/harness/control.py`. It pins project `centaeris-perf`, the base and
performance Compose files, and `perf/.state/test.env`. It does not read the root
private `.env`. Use the controller for owned deployment changes.

## Setup and smoke

Initialization uses `runsc`, requiring a Docker host with gVisor registered.
On hosts without it, explicitly initialize with
`python perf/harness/control.py init --oci-runtime runc`. This explicit profile
also disables runsc shared admission and clears its pause/resume settings. The
option applies only to initialization; it does not rewrite an existing test
environment or the root private `.env`. A configured runtime failure never
selects another runtime.

```powershell
python perf/harness/control.py init
bash perf/certs/generate.sh
python perf/harness/control.py check
python perf/harness/control.py build
python perf/harness/control.py up
```

Run the [single Hosted Run smoke](../docs/development/Acceptance.md#hosted-run)
with an explicit Workspace and model. The older `control.py smoke` uses retired
global model administration endpoints.

For a short end-to-end harness check (not a capacity claim), use the pinned K6
builder and a bounded load:

```powershell
bash perf/k6/build.sh
python perf/harness/control.py load --experiment-id load-001 --rate 12 --seconds 15
python perf/harness/control.py sample --experiment-id sample-001 --seconds 30
```

`load` records accepted run IDs, final per-run timestamps/status, K6 logs, resource
samples and baseline history counts. All accepted IDs must match completed durable
runs exactly. A failed command, invalid sample, unsuccessful terminal or drain
timeout fails the experiment. The outcome is explicitly continuous-history; fixed
snapshot restoration is a separate operator preparation step, not an automatic
consequence of draining. The existing controller runs one stage per invocation.

Initialization refuses to replace existing credentials or certificates. API is
bound to localhost:18000; optional Web uses localhost:13000. The test project owns
separate networks and data volumes. Mock CA trust is added only by the performance
overlay. TLS validation stays enabled. Production image tags are not rebuilt by
the controller; the document processor image is an existing shared read-only
dependency and must be built using the normal project build before setup.

Fresh isolated CA files use `perf/certs/out/isolated/`, leaving any legacy certificate
files mounted by an existing development stack unchanged.

Before starting the stack, install the supervisor and helper from the same checkout
using the [native host deployment instructions](../packages/workspace/executor/deploy/README.md).
Use `/var/lib/centaeris-perf/host/execution_agent` for the helper and
`/run/centaeris-perf-host/control.sock` for the supervisor socket, with separate
control and output directories under `/var/lib/centaeris-perf/host/`.
Initialization pins these performance-owned paths in `perf/.state/test.env`.
Runtime mounts the helper at its original path and the socket directory at
`/run/centaeris-host`, both read-only. Configuration validation checks those exact
bindings and rejects production host paths or access from other services.

Runtime dispatches each claimed Job independently. Run `stop` only after the
stack drains; it preserves test volumes. There is no automatic volume deletion,
password reset, cancellation, or replay of failed runs.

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

For the separate bounded native runsc process-recovery experiment, see
[Durable execution probe](../docs/workspace/eval/DurableExecutionProbe.md).
It uses a unique fixed-size filesystem and external oracle, and does not change
the existing Docker deployment or claim support from unit-test substitutes.

### Hosted transcript capture acceptance

After the normal isolated build and startup, run one bounded synthetic capture
workload. Choose a new evidence directory outside the repository:

```powershell
python perf/harness/transcript_capture_validation.py --evidence D:/Projects/centaeris-storage-evidence/transcript-capture-unique-id
python perf/harness/control.py stop
```

The stack must be idle and pass the existing ownership, health and TLS preflight.
The workload generates 110,000 bytes of UTF-8 stdout, overwrites its spill file
with equal-length different bytes, then removes it. All three tools and the real
AgentRun must succeed; the SSE terminal and durable database state must agree.
The script reads the formatted historical result in pages of at most 64 KiB
(at most eight pages), checks the original text, then replaces only API/Runtime
services while idle and requires exactly the same archived bytes. It preserves
test data and never cancels a Run to obtain a passing result.

A child process has a 360-second deadline. Ordinary HTTP/SSE operations reuse the
bounded workload client; content requests have a ten-second deadline. Only the
explicit projection-not-ready response and capture-unavailable response permit
bounded readiness waits (20 and 15 seconds respectively). Other errors or invalid
content fail immediately. The external manifest and report retain source/image
identities, exact accepted/completed IDs, tool-result metadata, request statuses
and timings, byte/page counts and SHA-256; credentials and full output stay out
of those files. Existing evidence directories cannot be reused.

This check proves retention of a published capture after source mutation and
service replacement. It does not certify full-text delivery before publication,
production deployment, throughput, or recovery of uncaptured old results. Validate
the production Web build separately using the conversation checklist in
`docs/workspace/eval/FrontendManualAcceptance.md`, including deliberate multi-page expansion.

### Bounded API connection-pool validation

After the normal isolated setup/build, use the dedicated controller:

```powershell
python perf/harness/pool_validation.py build
python perf/harness/pool_validation.py up
python perf/harness/pool_validation.py run --experiment-id pool-validation-unique-id
python perf/harness/pool_validation.py stop
```

The existing document processor image must also be available under the isolated
`centaeris-perf-processor:local` tag. This controller uses the same ownership and
configuration validation as `control.py`, with the checked-in `compose.pool.yml`
overlay. It does not read the private root `.env`. It fixes one API process and
two environments; CPU/memory budgets are explicit in that overlay. Docker startup
may also start unrelated containers according to their own restart policies;
the experiment never changes those containers.

Two continuous-history stages use pool size 8 followed by explicit 0. Each admits
at most twelve paced mock runs over a 60-second arrival window, at most two
outstanding Runs, with three independent SSE observers per Run. Admission stops
on HTTP/SSE failure, unsuccessful Run, service exit/OOM, missing resource sample,
or sampled database connections reaching 80% of `max_connections`. A child process
has a 210-second hard deadline; admitted work is not cancelled or counted as
successful merely to drain it. Exact accepted IDs, successful observer terminals
and durable completed Runs must agree. If a failure leaves active work, preserve
the evidence and investigate before stopping the stack.

Only the API is replaced between stages. All other container identities are
checked, including worker and PostgreSQL. The test env file is restored after
the experiment; running API configuration remains the last measured stage until
stopped/replaced, so the restored file alone is not a rollback action.

`Pool.Dockerfile` adds a perf-only ASGI wrapper to the normal API image. It samples
the existing pool in the actual serving PID every second without creating a pool
or borrowing a connection. Its `CONNECTION_POOL_PROBE` records include numeric pool
statistics and typed errors correlated with HTTP 500s, excluding credentials,
request bodies and exception messages. No metrics endpoint or production API
code is added. Pool samples, PostgreSQL connection logs, request latency/status,
resource samples, image identities and exact Run outcomes stay in the external
evidence directory. Saturation, host-wide capacity and throughput improvement are
not certified by this bounded correctness/rollback check.

For the bounded historical-notification amplification probe, run
`python perf/harness/outbox_profile.py --experiment-id outbox-001`. It requires
an idle isolated stack with no active waiters, temporarily stops its worker,
replaces only `perf.outbox.history` synthetic fixtures at 0/3,641/36,410 rows,
and exercises real reconcile/pending/waiter endpoints. It resets PostgreSQL
statement statistics on this test server and records HTTP results, fixture
generation/pending counts and SQL work. Worker startup is restored afterward.
The largest acknowledged fixture remains in the test database. This probe does
not establish steady-state CPU or capacity; do not run it alongside another test.

For a bounded loaded comparison, run `python perf/harness/history_load.py
--experiment-id history-load-001`. It requires two environments and an idle stack,
then runs 30 arrivals/minute for 90 seconds at 0/3,641/36,410/0 acknowledged
synthetic notification rows. Each fixture change stops only the idle worker and
preserves all real runs. Real run history accumulates; the final zero-fixture
stage helps identify time drift but does not replace a restored-snapshot study.
Each stage saves database-clock timestamps, raw session counters, statement
statistics, resource samples, accepted IDs and completed run receipts. Counter
resets and invalid windows fail measurement. Windows include setup and drain;
they are not pure steady-state samples. After success the 36,410-row baseline is
restored. Do not run alongside another load or reset database statistics.

```powershell
python -m unittest discover -s perf/tests -v
```

These regressions also run in `scripts/workspace/ci.ps1`. Docker Compose rendering tests use
synthetic configuration; live smoke runs require the isolated deployment.

## Workspace protection costs

See [workspace protection measurements](../docs/workspace/eval/WorkspaceProtectionBaseline.md)
for opt-in Runtime/API/helper observations, accounting rules, synthetic workloads
and the real helper collect/restore experiment. The full-size helper baseline
records complete reads and frame output for six paired scenarios. Automatic
Runtime triggers and API/GC deployment costs require their own isolated run;
missing measurements are not filled with zeros.

The paired conditional-capture probe in the same guide checks unchanged receipts,
changed full frames, real restore, active-writer rejection and protected-input
exclusion. It requires the matching instrumented helper. Its source-read and
stdout-byte measurements do not estimate physical disk or complete API cost.

## Harness repair (2026-09-20)

- Smoke consumes the current replayable run SSE endpoint. Its child process has a
  hard 180-second lifetime; a busy nonterminal stream cannot extend that deadline.
  K6 terminal observers use the same endpoint with an overall request timeout.
- PostgreSQL statements travel on stdin, including large accepted-ID sets. `up`
  initializes `pg_stat_statements` in the isolated database.
- Sampling failures invalidate the experiment but do not terminate a running K6
  workload. K6, sampling, drain and accounting errors retain separate phase labels
  in `failure.json`; `outcome.json` is retained even for unsuccessful experiments.
- `requestedDurationSeconds` is the configured load duration;
  `observedWorkloadSeconds` is the controller's elapsed time when it first observes
  K6 exit (includes setup and sampling delay), not an exact active-load duration.
  Check K6 logs/summary for interrupted windows. Never relabel them as complete.
- `completionBuckets` counts successful completions by UTC completion minute.
  Creation cohorts are a different statistic. `completedLatencyMs` excludes failed,
  cancelled and unfinished runs; `statuses` reports them separately. Partial first
  and last minute buckets must not be compared with full minutes.
- Keep background VM activity and continuous-history growth in the report. They
  can affect medians and trends, not only maxima. No capacity/extrapolation claim
  is justified by these uncontrolled Windows runs alone.


## Lightweight tool latency

Use `k6/scenarios/session-latency.js` for bounded end-to-end arrival or rolling
Session measurements. The fixture owns authentication, target model IDs and a
loopback `PERF_LATENCY_CONTROL` HTTP endpoint. `GET /admission` returns
`{"allowed":true}` while the declared load budget is open; `GET /release/{runId}`
returns `{"released":true}` only after that original Run's environment release
and lifecycle Job completion. Fixed multi-VU cohorts additionally poll
`GET /barrier/{turnNumber}/{runId}` for `{"ready":true}` after every environment
in that cohort releases, keeping the following turn a simultaneous burst.
Arrival scenarios never use this barrier. These endpoints belong to an isolated test owner,
not the product API. They must not query or mutate another deployment.

Set `PERF_LATENCY_PLAN` to an exact JSON object, for example:

```json
{"mode":"arrival","task":"workspace","sessionPolicy":"rolling","vus":16,"iterations":2,"rate":12,"durationSeconds":180,"timeoutSeconds":120}
```

`mode` is `arrival`, `iterations` or `continuous`; `sessionPolicy` is `fresh`, `pairs` or
`rolling`; `task` is `text`, `single-tool` or `workspace`. A workspace first Run
writes a distinct random 4 MiB file and SHA-256 sidecar. A followup validates its
size and digest after restoration. Each iteration submits one Run, observes and
verifies its SSE results, then waits for release. That wait occupies a VU and is
reported independently; submission-to-text starts immediately before the message
POST. A new Session is created by that same POST, not an earlier setup request.

Arrival plans preallocate the complete fixed VU budget; record k6
`dropped_iterations` separately from HTTP rejections and fixture-stopped
submissions. Plans admit at most 200 scheduled iterations and use bounded stream
and release deadlines. The fixture owner must enforce the cumulative budget
across windows and collect every accepted Run through drain, including failed
client observations. Do not automatically retry rejected messages.

Continuous stability acceptance uses this fixed profile:

```json
{"mode":"continuous","task":"workspace","sessionPolicy":"rolling","vus":32,"iterations":2,"rate":18,"durationSeconds":540,"timeoutSeconds":120}
```

This is one uninterrupted arrival stream with 162 planned message POSTs. Its
three 180-second windows share the same Sessions, API process and pool; the
collector groups observations without an intermediate restart or manual cleanup.
The 32 VUs provide client observation capacity while sandbox admission follows
the deployed resource policy. A dropped iteration or an unsubmitted input fails
acceptance. Preserve failed experiments instead of extending them to fill a
successful-sample target.

`harness/session_latency_acceptance.py` checks original request/Run identity,
at least 100 actually completed and verified followups, lifecycle completion and
release. First turns, rejections, intentional disconnects and incomplete client
observations do not contribute to those followups. Record resource waiting and
rejection separately, with per-window outcomes.

The fixture must supply observations from the actual API process and pool,
including live connections, individual unreturned leases, active and expired
waiters, and PostgreSQL transaction state. A separate observer connection can
verify backend facts but cannot substitute for API pool observations. Legitimate
idle pool growth is allowed when internal occupancy matches actual connections.
Missing observations or a process/pool replacement fail acceptance. Record the
native binary manifest, API source and service identities; image labels alone
do not identify source supplied through a bind mount.

The final drain deadline starts at the scenario's absolute end of new-input
scheduling, including in-flight requests. Within 120 seconds, every original Run
and Job must settle, all test sandboxes and resident responsibilities must be
released, and pool ownership, waiting and transaction state must return to the
declared idle baseline. Report each condition's recovery time and the final
composite observation; k6 exit does not restart the deadline. Keep response-time
measurements as a comparison with the existing baseline, separate from stability.

For dispatch attribution, `experience_timing.py` additionally separates first
claim, first Worker step-request start and first Runtime startup-profile start.
Cross-process intervals require `--shared-wall-clock`; absent or reversed
intervals stay null. `stepRequestToRuntimeStartupMs` includes transport and server
work before startup and does not by itself establish a queue. Use
`--model-kind delayedMock` for a deliberately delayed synthetic model.

Use `k6/scenarios/light-experience.js` with `perf-light-experience` for the
model-independent tool comparison. `single-tool` runs the first real Bash command;
`multi-step` measures two real commands and file continuity in one Run. Keep
`PERF_EXPERIENCE_SAME_SESSION=true` for rolling Session tests. In `perRun` mode
those iterations still create distinct physical instances after prior cleanup.
Do not run a preparation command before the measured first tool.

For a startup comparison, run `PERF_EXPERIENCE_TASK=single-tool` with
`PERF_EXPERIENCE_ITERATIONS=1` and `PERF_EXPERIENCE_SAME_SESSION=false`. Run each
Runtime variant with `PERF_EXPERIENCE_VUS=1` and then `PERF_EXPERIENCE_VUS=8`
against the same model configuration. Each batch requires one verified tool
result per admitted Run.

Enable `WORKSPACE_PERF_OBSERVATIONS=1` on the Runtime and HostSupervisor before
starting the isolated fixture. This adds no execution permission or persistent
ready state. The Runtime emits `startupProfile`, model-attempt timings,
`toolService`, and `hostCommand`; the Host emits `taskReady` and
`taskLeaderExited` when it receives each valid runner receipt. Host markers do
not measure the guest's first instruction. Successful command completion still
requires leader exit, complete output, consumed output pages, and cleanup.

After the existing k6 runner has written its safe `run-records.jsonl`, analyze
the matching Runtime and Host observation logs without starting services:

```sh
python -B perf/harness/experience_timing.py \
  --client-records /tmp/experience/run-records.jsonl \
  --runtime-observations /tmp/experience/runtime-observations.jsonl \
  --host-observations /tmp/experience/host-observations.jsonl \
  --execution-mode perRun --model-kind immediateMock \
  --output /tmp/experience/timing-report.json
```

The output path must be new; inputs may be bare observation JSONL or Docker
JSON logs. The reader bounds input bytes and selected record counts, filters to
original admitted Jobs, and writes only approved scalar fields. Use the existing
fixture-owned paths and credentials; this command does not load credentials,
submit Runs, generate model requests, or collect arbitrary log prose.

For startup comparisons, also enable `WORKSPACE_PERF_OBSERVATIONS=1` on the
Worker and pass its log with `--worker-observations`. `startupMetrics` counts
Worker RPCs, yield RPCs, and model HTTP attempts attributable to each Run. It
reports the first request's safe point and its overlap with post-capture
generation observation. Pass `--shared-wall-clock` only when the client, Worker,
and Runtime use the same wall clock, as in a single WSL2 host. That enables
submission-to-first-HTTP and the interval between the first and last observed
claim before dispatch. Absent observations are reported as `null`.

Interpret the measurements independently:

- `newRunToFirstToolSuccessMs` is submission to the client's first successful
  tool result. It includes normal queueing, preparation and consistency work.
- Per-call `serviceMs` is the Runtime's monotonic interval from the tool-call
  safe point to a successful durable tool-result commit. Error, failed commit,
  unpaired, or ambiguous observations do not become successful durations.
- `secondToolClientCallToResultMs` measures the second command in the same Run
  on the client clock. It is not a reused container across different Runs.
- Request-local model `firstEventMs`, `firstTextMs`, and `httpMs` remain separate.
  `httpMs` measures the HTTP attempt through response validation, including body
  reads after a terminal streaming result. The existing client may accept that
  result after a subsequent body-read error, so this metric does not establish
  clean HTTP EOF. Tool-only model responses have no text TTFT. Request identity
  is captured at HTTP-attempt start; retries are separate attempts. Existing
  `firstModelTextMs` is Run submission to
  first observed assistant text and may occur after tools; it is not model TTFT.
- For the first model request with parallel checkpoint preparation,
  `model_output_ready_safe_point` ends after the checkpoint and current lease
  are confirmed. Its duration includes any wait after model output arrives.
  Compare the end marker with request-local first-event timing and report
  client-observed assistant text separately.
- Startup components and child spans can overlap. `runtimeCoveredMs` is only
  the union of recorded Runtime intervals, never their sum or a reconstructed
  causal critical path. Wall-clock end markers place approximate intervals;
  durations come from producer-local monotonic clocks. Do not subtract client,
  Runtime, Host, or event `createdAtMs` timestamps across clock domains.
- Request preparation records `modelInputEstimate`, `promptCompaction`,
  `modelInputIntake`, `modelInputProjection`, `agentsInstructionsRead` and
  `agentsInstructionsReuse` with
  their original `turnId`. The estimate projects message structure and image
  counts without reading image contents; the formal projection resolves pixels.
  Estimate and projection are separate intervals. AGENTS reads remain nested in
  either interval. Count
  the reads for the first main request and compare their intervals with its HTTP
  start rather than adding parent and child durations.
  Core can reuse an AGENTS read, including an absent file, between the estimate
  and final projection of one preparation when the host supplies the same trusted
  observation revision. Compaction invalidates that observation. The Docker host
  supplies it only for a fresh per-Run instance without plugin mounts, materialized
  inputs, restore or dispatch history, and closes it before the first model request.
  For an empty directory observed during preparation, the first instruction
  read can return absence without launching a filesystem helper. A nonempty
  directory, uncertain observation or changed revision requires a live read.
  Retained and recovered instances continue reading. Every preparation starts
  with a new observation, so this does not cache instructions across requests.

The report is explicitly `latencyOnly`, with missing evidence listed as
`notObserved`; neither the execution mode argument nor a fast command proves
physical instance policy. It cannot pass the four-environment, sparse, or dense
acceptance gates. Keep independent artifact download/size/hash, original Run/Job
identity and retry counts, sustained physical CPU overlap, exact cleanup receipt,
physical absence, resource release, and controller release evidence. Report
queue-free service samples separately from user latency including congestion.
Use matched source/configuration/workspace sizes for comparisons and adequate
repetitions for p50/p95. The 500 ms value is an investigation target, not an
unmeasured pass threshold.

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

## Lifecycle coordination comparison

`python perf/harness/lifecycle_comparison.py --build-executables --output /path/outside/checkout/comparison.json`
compares the historical Python coordinator with the native Runtime using the
existing Django/Runtime fixture. Set `TEST_POSTGRES_*` to an owned disposable
PostgreSQL server with `track_commit_timestamp=on`; never use an application
database. Compilation finishes before sampling. Both executables use the same
test-only waiter and empty physical adapters.

The default is 30 samples per mode after three warmups, with a fixed 50 ms model
response. It reports dispatch-to-model, model-to-observed-Job-completion, terminal
commit-to-parent-wake latency, and coordinator HTTP counts. The wake case checks
that the parent becomes eligible without executing it. The report records versions,
fixture changes, binary digests, case outcomes and raw samples. Samples run
sequentially, baseline then candidate; this does not control for time-varying host
load. Temporary source assets remain available through sampling and are removed
with the copied executables afterward. Real provider and sandbox latency,
production capacity, CPU/RSS and database query cost are separate measurements.

## Local processing comparisons

These probes measure internal costs separately from the real-tool k6 gate:

```sh
cargo test -p centaeris-core --release --lib repeated_processing_timings -- --ignored --nocapture --test-threads=1
node --expose-gc --experimental-strip-types perf/harness/presentation_content_store.mjs BASELINE_REVISION
cargo test -p runtime_server --release --bin runtime_server resident_processing_timings -- --ignored --nocapture --test-threads=1
```

Use the same test-only Rust probes on both revisions. Core reports medians of
five 100-call batches, including index creation and output destruction, excluding
fixture construction and input clones. The Web probe alternates baseline and
candidate stores with identical prebuilt inputs, including contract validation,
and reports p50/p95. Its heap/RSS deltas are process snapshots, not peak or
retained browser-memory measurements.

The Runtime probe requires the existing gate-owned disposable PostgreSQL
database variables and `pg_stat_statements` in that test server. It resets only
that fixture's schemas and statistics; never point it at an application database.
It reports 15 full reconciliation samples per inventory size and SQL execution
counts across the gate, transaction, and wake path. Its separate usage samples
include the database read. Keep connection topology and server configuration
fixed; SQL executions are not identical to network round trips.

These synthetic counts and timings do not establish a latency SLO or a physical
concurrency result. Report the real-tool k6 results and original Run/Job cleanup
evidence separately. Retain existing ordering, content equality, unknown-creation
accounting, and maintenance locking behavior when changing lookup structures.
