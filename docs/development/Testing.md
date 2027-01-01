# Testing

Run commands from the repository root with the [locked toolchain](Building.md).
Use isolated test inputs. Never point these checks at a deployed database,
object store or Docker daemon.

## Select a gate

| Change | Command |
| --- | --- |
| Documentation and layout | `python3 -B scripts/test_source_layout.py` |
| TypeScript Worker and SDK dependencies | `python3 -B scripts/ci.py Worker` |
| Shared JavaScript, components and visualization contracts | `python3 -B scripts/ci.py Node` |
| Installer and generated contracts | `python3 -B scripts/workspace/ci.py --stage Rust` |
| API and deployment contracts | `python3 -B scripts/workspace/ci.py --stage Contracts` |
| Document processing and support tooling | `python3 -B scripts/workspace/ci.py --stage Support` |
| PostgreSQL API suite | `python3 -B scripts/workspace/ci.py --stage ApiPostgres` |
| Web production build, unit and component tests | `python3 -B scripts/workspace/ci.py --stage Web` |

CI runs on Linux. The [workflow](../../.github/workflows/ci.yml) sets up
the PostgreSQL image with pg_bigm and a dedicated Redis instance for live
transport tests. Set `TEST_POSTGRES_*` and `TEST_REASONING_REDIS_URL` to
matching disposable resources before running the database suite locally.

Both API jobs discover the full Django suite. The migrations job runs tests
whose module or class name contains `migration`. The regular job runs the
remainder. The aggregate requires matching discovery digests. To reproduce
one partition, append `--api-part migrations` or `--api-part regular` to
the ApiPostgres command. Test historical data with
`isolated_migration_database` and verify cleanup.

Run `python3 -B scripts/ci.py Source` for both shared source gates and
`python3 -B scripts/workspace/ci.py` for the Workspace stages. The separate
Docker fresh-start gate requires a disposable runner and verifies document
isolation, empty-volume startup, worker health and persistence after API
replacement. See [release checks](../workspace/eval/ReleaseGate.md) for
candidate verification and host acceptance.

## Identity rule contracts

Django Ninja defines the request and response schemas for identity group rules.
After a schema change, regenerate the Web validators from the repository root.

```sh
pnpm --filter @centaeris/identity-rules install --frozen-lockfile
uv run --frozen --package api python scripts/workspace/identity-rules/generate.py
```

The Contracts gate runs the same export with `--check` and fails on drift.
The Web tests cover the generated operations and cross-field checks.
Keep form drafts separate from validated requests.

## Test quality

Reuse existing behavioral coverage before adding tests. Add a focused regression
when a reported defect or new behavior lacks coverage; refactors, extractions and
component splits do not automatically require new characterization tests.
Consolidate overlapping cases around their observable contract.

During implementation, run directly affected tests and necessary compile or type
checks. Reuse passing results while their relevant inputs remain unchanged. A
commit, handoff or change of agent does not require another test run. The lead
coordinates integrated validation at a stable candidate; full suites and end-to-end acceptance run when affected semantics or the actual CI and
release requirements call for them. Generic skill checklists do not expand the
agreed scope. Sub-agents receive a bounded validation scope and report existing
results for reuse instead of repeating each other's checks.

Frontend visual design uses manual appearance acceptance rather than TDD.
Frontend browser end-to-end checks are not CI or release gates. The dormant
Electron shell has no product build or acceptance gate. Maintainers manually
accept visual appearance and interaction behavior.
Implement and iterate on layout, icons, spacing, color and typography directly.
Focused behavioral tests still protect parsing, validation, requests, state
transitions, streaming, recovery, accessibility interactions and content
preservation. Do not turn visual preferences into pixel or class-name assertions.

Pure declarative configuration and catalog-data updates do not require new tests
or a red/green TDD cycle when implementation semantics stay unchanged. This
includes model IDs, provider endpoints and protocol selections, context/output
limits, reasoning presets, and capability flags. Verify authoritative values,
validate the format/schema, and run directly affected existing checks. Do not
copy mutable catalog facts into a second provider or model inventory in tests.
Consumer tests should verify that the catalog is correctly projected and applied.
Parsing, validation, request construction, routing logic, and persistence changes
still require focused behavioral tests.

Remove source-name and formatting checks that do not protect an observable
contract. An empty implementation passing a check, or a harmless comment or
formatting change failing it, is evidence that the check is insufficient.
Preserve real security, protocol, and behavioral coverage rather than replacing
one source-pattern checklist with another. Package managers and compilers own
their configuration syntax; tests should exercise the resulting behavior.

Library note conditional commits, immutable content reads, migration/rollback,
history capacity and browser draft recovery are covered in
[LibraryNotes.md](LibraryNotes.md). PostgreSQL tests observe real commit and
independent-connection contention; Chromium acceptance exercises actual IndexedDB
across reload. Failure injection must preserve previously acknowledged content
and must not let an old response claim newer edits are saved.

Negative assertions remain appropriate for real contracts: unauthorized requests
must fail, credentials must not appear in output, unsupported protocol fields
must be rejected, and chat workers must not have Docker access. State the
contract being protected. Prefer dependency graphs, parsed structure, generated
registries, and public protocol results over source text matching. A comment
mentioning a prohibited dependency must not be mistaken for an actual import.
Static checks supplement behavioral coverage; they do not establish that a
feature works merely because certain source text is absent.

Web's `tests/unit/message-scroll.test.ts` exercises anchoring, reserved space,
manual reading, return-to-latest, and reset behavior through the scroll controller.
Browser layout acceptance remains separate from these controlled geometry tests.

Choose UI scenarios from observable risks such as wrapping, clipping, keyboard
navigation, zoom, localization, and layout transitions. Viewport dimensions are
test inputs, not correctness criteria. Assert useful relationships such as
visibility, alignment, and containment rather than incidental class names or
exact pixel values unless those values are an explicit product contract.

Before replacing a brittle test, identify equivalent existing coverage or add
the smallest missing behavioral test. Retain security and public-contract checks
when consolidating tests; a separate mutation campaign or new validation
framework is not required to remove an incidental assertion. Do not
implement this policy as another blacklist of source patterns in tests; enforce
it through review and evidence.

After closing a PostgreSQL client, observe backend and advisory-lock removal
with a bounded deadline: client close does not synchronize `pg_stat_activity`.
Continue asserting both counts reach zero, and use a retained-connection
negative control to prove that a real leak still fails.

## Web presentation delivery

[Web presentation delivery](../workspace/architecture/WebPresentation.md) defines
command acceptance, execution, applied SSE cursors, navigation snapshots and
owner read acknowledgements. Its fault matrix distinguishes local synthetic
coverage from production/WAF acceptance. Use an isolated synthetic PostgreSQL
instance configured through `TEST_POSTGRES_*`, never an application database.

```sh
uv run --frozen --package api python packages/workspace/api/manage.py test \
  app_core.test_presentation_stream app_core.test_presentation_authority \
  app_core.test_session_attention \
  app_core.test_session_attention_migration app_core.test_schema_wire_contract \
  app_core.test_workspace_session_list_queries app_core.test_session_projection_concurrency \
  --settings=api.test_settings --noinput
pnpm --filter web exec node --test \
  tests/unit/workspace-presentation-stream.test.mjs \
  tests/unit/api-deadlines.test.ts tests/unit/operation-receipts.test.mjs \
  tests/unit/session-read-state.test.ts
```

The notification migration reconstructs durable watermarks while preserving the
ambiguous legacy unread boolean as an explicit manual choice. Migration tests
must protect existing facts, read history and the forward-only reversal guard.
Concurrent HTTP ACKs and repeated terminal projection must not regress read state.
The ordinary Session-list query-growth test also protects batched discovery from
introducing one database query per Session.

The manual-unread storage rename is covered by
`test_session_attention_characterization` and
`test_session_manual_unread_migration`. Preserve the old field in historical
migration fixtures; assert stored choices, read watermarks, revisions, recency
and source facts survive the forward rename, and that writes to the renamed
column still invalidate navigation. Automatic read ACK and explicit mark-read
commands retain different effects. Compare generated OpenAPI plus validation and
serialization schemas across this storage-only change.

Removing a display invalidation axis must retain fresh authorization while an
SSE producer is blocked and before prepared payloads are emitted. The migration
coverage seeds legacy global versions and pending rows and verifies that only
those derived rows are removed while useful scoped invalidations still work.

Session listing and navigation-only SSE authorization share a fully filtered,
unevaluated query scope. Characterization coverage preserves empty-list access,
active-user and definition visibility checks, delegation credential versions,
membership replacement, native branch bindings, public rejection statuses and
request grant/branch refreshes. Cost and side-effect tests observe actual reads
and writes: repeated authorization must not materialize navigation rows or
advance attention projections. Actual navigation reads still refresh and return
the complete allowed snapshot. These checks establish behavior and removed work,
not an unmeasured latency or capacity claim.

For changes limited to this authorization/list boundary, run:

```sh
uv run --frozen --package api python packages/workspace/api/manage.py test \
  app_core.test_presentation_authority app_core.test_workspace_session_list_queries \
  app_core.test_http_query_contract app_core.test_http_error_contract \
  --settings=api.test_settings --noinput
```

## Worker recovery and accounting

Verify that only the current lease owner can publish. Cover lost delivery
acknowledgements, cancellation and late provider usage. A refused tool call
must leave the agent able to continue. An unknown write outcome must never
trigger a second write. Check the original operation identity on recovery.
See [ownership and invariants](Invariants.md).

[PostgreSQL performance evaluation](../workspace/eval/PerformanceEvaluation.md)
measures committed responses and receipts after replay. Keep latency,
resource samples and provider usage separate.

## Product acceptance

Use [Reproducible product acceptance](Acceptance.md) for product paths,
expected evidence, diagnostics, and fixture cleanup.

## Stacked pull requests

CI groups runs by pull request. A newer run for the same PR cancels the
earlier one. Different layers run independently.

GitHub accepts a skipped required check. When a cancelled run has a
cancelled dependency and no failed dependencies, the skipped job is named
`Interrupted CI`. It cannot satisfy `Required gates`. A failed dependency
still runs the required check, even alongside a cancellation. A cancellation
during validation fails the check. If you cancel a run without a replacement,
rerun CI before merging.

For a [linked stack](https://docs.github.com/en/pull-requests/how-tos/merge-and-close-pull-requests/optimizing-ci-for-stacked-pull-requests),
`scripts/ci_scope.py` compares the stack base SHA with the checked-out
candidate using Git's three-dot diff. A web change on top of an API test
therefore selects the web, Docker and Workspace Python checks. A PR opened
against a feature branch before GitHub links the stack runs all product
checks. Missing or unavailable stack bases also select all products.

Run `python -B scripts/test_ci_scope.py` to exercise this routing with local
Git history, including a child replayed after a parent update. For a live
check, compare the selected products in each run's scope job with the paths
changed from the stack base. Verify that both PRs have distinct runs and
that the aggregate rejects any missing or unsuccessful required job.

After a parent lands, check the lowest unmerged PR with
`gh pr view NUMBER --json baseRefName,baseRefOid,headRefName,headRefOid`.
Confirm that the base is the updated trunk and the head matches
`git ls-remote origin refs/heads/BRANCH`. If GitHub still shows the previous
head, wait for the PR to sync. Review the new diff and verify the
`Required gates` result for that head before merging.

## Documentation and structural checks

For documentation paths and repository structure, run:

```sh
python scripts/test_source_layout.py
```

The existing CI scope job runs this check even when no product build is selected.
It checks local Markdown link destinations in root documentation, `docs/`, and
`.github/`, excluding the frozen source snapshot and ignored local guidance.
It does not validate heading anchors, external URLs, or semantic correctness.
Review changed claims against their owners and existing checks in the
[invariant index](Invariants.md). A passing path check is not behavioral evidence.

## Test data

Use generated files and synthetic accounts. Redact secrets and document
contents from logs. For an authorized provider run, record the provider,
model, input class, outcome and reported usage. Preserve missing counters
as unknown. Keep raw evidence outside the checkout.
