# PostgreSQL performance evaluation

Use a disposable local PostgreSQL instance built from
`packages/workspace/postgres/Dockerfile`. The test role needs permission to
create databases. Set `TEST_POSTGRES_USER`, `TEST_POSTGRES_PASSWORD`,
`TEST_POSTGRES_DB` and `TEST_POSTGRES_PORT` to match the instance.

Run the same storage measurement as the Hosted Performance workflow from the
repository root.

```sh
CENTAERIS_ALLOW_POSTGRES_TEST_RESET=1 TEST_POSTGRES_HOST=127.0.0.1 \
  uv run --frozen --package api python -B perf/harness/observation_storage.py \
  --output /tmp/workspace-growth.json
```

The runner creates a uniquely named test database, applies migrations, and
records one synthetic response and one usage receipt per round. At 20, 81,
512 and 2,046 rounds, it repeats the last commit and checks that each table
has exactly one row per round. The runner drops its test database on exit.

The report records cumulative SQL execution counts, PostgreSQL tuple sizes
and JSON sizes for events and receipts. At 512 and 2,046 rounds, an increase
of 15% or more per round over the 81-round baseline fails the check. Replay
and sampling queries are excluded from the SQL count. The byte measurements
exclude indexes, vacuum overhead and page slack.

The workflow also runs the historical artifact validators. Their fixtures
describe earlier workloads. Only the fresh database run measures the current
build. No provider calls or browser sessions are required.

## Interpreting other measurements

A provider cache-hit rate requires the provider's cached-input usage field.
Stable prefix bytes and estimated tokens do not prove a provider cache hit.

## Worker and browser

Worker pickup tests use a deterministic clock or a clearly identified local
sample. Browser measurements use one `performance.now()` clock from event
acceptance through reducer application, DOM commit, and a double-animation-frame
boundary. That boundary proves a paint opportunity, not physical GPU display
time.
