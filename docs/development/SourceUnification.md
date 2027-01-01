# Shared source and product boundaries

The release unit is the browser workspace. Use [the architecture guide](../workspace/architecture/Architecture.md)
for request flow and [invariants](Invariants.md) for ownership checks.

| Location | Owns |
| --- | --- |
| `packages/workspace/web` | Browser UI, session views and settings |
| `packages/workspace/api` | Authentication, grants, run leases, durable events, token receipts and storage |
| `packages/workspace/agent-worker` | Agent execution with the OpenAI Agents SDK, TypeScript tools and provider clients |
| `packages/workspace/local-compute` | Locked dependencies for optional local commands |
| `packages/workspace/documents` | Document conversion, extraction and OCR |
| `packages/workspace/postgres` | Database image and search extension |
| `packages/workspace/installer` | Linux host checks, release identity, initialization and upgrade |
| `packages/ui`, `packages/visuals` | Browser components and visualization rendering |
| `packages/model-catalog` | Model metadata consumed by the API |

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

Use the root pnpm and uv lockfiles for Workspace packages, and the
installer's Cargo manifest and lockfile for the installer. The API image
contains the Node worker. Build all four image roles from the same checkout.
Application-level model policy and identity stay in the API. The Worker
owns SDK interaction and validates tool input. The on-demand compute
service consumes only the local tool contract.

## Product gates

Use [Testing](Testing.md) to select gates. The
[source checks](../../scripts/ci.py) cover shared packages and the Worker.
The [Workspace checks](../../scripts/workspace/ci.py) cover the installer,
API, document processor and Web. The Docker gate runs on a disposable
Linux host. Developer workstations and CI hosts are separate from the
[installer's target environment](../workspace/operations/SelfHosting.md).

## Images and data identity

The installer checks release files, Docker daemon, storage root, installation
and volume identity. Keep the original directory and a matched backup for
upgrades. Verify database migrations, versioned objects and model credentials
before accepting new work.

## Independent publication

[Workspace Release](../../.github/workflows/release-workspace.yml) builds a
candidate from a selected commit. The [publication workflow](../../.github/workflows/release-product.yml)
promotes only an explicitly approved, reviewed main candidate. Verify the
exact source revision, successful CI, host acceptance and signed manifest
according to the [release process](ReleaseProcess.md).
