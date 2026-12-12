# Shared source and product boundaries

Shared runtime foundations, the Rust Agent SDK, local clients, and frontend
foundations live directly under `packages/`. Hosted API, Web, Worker, Runtime,
Executor, and document processing belong to `packages/workspace/`.
`packages/core` owns runtime semantics and generic source associations.
The Core Session module owns ordered observation encoding for the CLI and
Workspace runtimes. Workspace Runtime and API own the dispatch message digest
and its validation.
`packages/cli/runtime` composes the in-process Runtime for the standalone CLI. Workspace owns hosted control-plane facts, material evidence,
document locators, and citation presentation.

## Provenance and history

Core baseline: 17797776852fcaffb2ef3b444ff4b7bad85f990f.
Workspace snapshot: 81e27cffe1fa29ea1e923923139fb6445f52d808.
[The manifest](../workspace/source-snapshot/manifest.json) records source repositories,
complete SHAs, original Git blob identities, modes and path mappings. Original
Workspace history remains in its repository; no archival or visibility change
is part of source unification. Only the root configuration is effective.

## Licensing boundaries

Original Centaeris code, documentation, and all first-party packages are licensed
under AGPL-3.0-only. [LICENSING.md](../../LICENSING.md) records this scope and the
third-party materials that retain their own licenses and notices. Package
manifests and bundled license texts must agree with that scope. Frozen source
snapshots retain their recorded contents and manifests.

## Dependencies

Rust uses one Cargo workspace and local Core paths. Local default members retain
the original local product crates; hosted packages are selected independently.
The merged resolution retains every registry version within one of the two frozen
source baselines. Existing Core versions stay selected where constraints allow;
incompatible major versions required by hosted packages remain side by side.
The added hosted crates and their dependency graph account for the lock growth.

pnpm links SDK, UI, visuals, and Workspace Web through one root lock. The
dormant Electron shell has its own lockfile and no product build entry.
Pinned dependencies and transitive overrides are declared in the root manifests.
The Python members under `packages/workspace/` share the root `uv.lock`.
Local product builds use the Cargo and pnpm workspaces.

## Product gates

```sh
python scripts/ci.py Source
python scripts/workspace/ci.py --stage Rust
python scripts/workspace/ci.py --stage Web
python scripts/workspace/ci.py --stage Contracts
python scripts/workspace/ci.py --stage RuntimePostgres
python scripts/workspace/ci.py --stage ApiPostgres
python scripts/workspace/ci.py --stage Support
python scripts/workspace/ci.py
python scripts/products.py build tui
python scripts/products.py build runtime-server
python scripts/products.py build hosted-execution
python scripts/workspace/build.py
```

The Python gate owns disposable test databases selected by TEST_POSTGRES_*.
Heavy product builds are serial. The shared CI always runs scope and Required
gates; selected failed, cancelled, missing or skipped jobs fail the aggregate.
Shared locks, build inputs and unclassified changes expand validation. UI changes
include the hosted parity consumers; hosted changes select their actual components.
Browser interaction E2E remains outside CI.

## Images and data identity

Compose entries stay at the root and retain centaeris-workspace, services, volumes,
mounts and container data paths. Dockerfiles copy product source plus required
workspace manifests. .dockerignore protects the actual context independently of
Git ignore rules, including local overlays, credentials, caches and test output.
Image source/revision labels use the actual clean monorepo SHA. No database schema
or stored deployment data is migrated by this source change.

## Independent publication

TUI and Workspace manual release entries build independently. Their
publish input defaults to false. Opt-in publication requires main and passing CI
for the same source SHA; local implementation does not invoke those workflows.
The supported local distribution matrix remains Windows x64. A product release
does not make every platform or other product supported.

## Deferred retry investigations

The following observations come from static review and have not been reproduced
at runtime. They remain follow-up investigations after source migration; existing
logic and tests are retained, and these are not claimed as migration regressions.

- Hosted session send page: a network failure occurs before server acceptance.
  After editing text, model or attachments, the old pending operation blocks the
  changed input; receipt lookup returns 404 but does not release that state.
  Verify non-acceptance before permitting a fresh changed input, while retaining
  duplicate-execution protection.
- Hosted material library: chat creation is accepted, but later material read or
  association fails. After deleting the Session/Agent, retry returns 410 while the
  old operation stays pending and blocks a new material/Agent selection. Verify
  the terminal missing-resource state and allow a new creation operation.

Neither investigation is repaired, suppressed or certified by this migration.
