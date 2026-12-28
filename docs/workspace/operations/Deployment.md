# Deployment

## Build inputs

The Workspace checkout and one compatible Runtime Framework revision are both
required. The current Compose build accepts Runtime source through the named
`centaeris` build context. A release pipeline must materialize an exact revision
and use it for both Cargo and Docker builds.

The platform reconciliation client shares the API image. It invokes only Django
business reconciliation; Runtime owns Run leases, execution and completion wakeups.

Required images include API, Runtime Server, Web, general execution,
document processor, and PostgreSQL. Redis uses a pinned upstream image digest.
The PostgreSQL image builds pg_bigm on a pinned PostgreSQL base for
[Session body search](../reference/SessionSearch.md). Deploy that image before
running the search migration, retaining the existing PostgreSQL data volume;
both application and test databases require the extension.
Execution and document processing are normal runtime dependencies.

## Local start

```powershell
Copy-Item .env.example .env
# Fill every blank secret and provision the Artifact bucket below.
pwsh -File scripts/workspace/start-local.ps1
```

The start script builds required images, runs initialization, and starts the
persistent stack. One-shot image checks confirm required binaries exist; they
do not remain as background services.

## Execution defaults

The deployment template uses `perRun`, Docker/runsc and measured shared admission
(`RUNTIME_NATIVE_SHARED_ADMISSION=1`). Run dispatch and HTTP handlers have no
local concurrency quota, including HostSupervisor RPC dispatch. Global, Workspace
and host environment count quotas are unset by default; memory budgets are 12 GiB, and
workspace byte budgets are 32 GiB. New environments have ceilings of 2 CPU cores,
8 GiB of memory and 10 GiB of storage. When storage use is unknown, three new
environments consume 30 GiB of the 32 GiB budget. Host-derived memory headroom and conservative unknown-allocation charges
remain active, so concurrency follows available resources rather than a fixed count.
`DOCKER_CREATE_CONCURRENCY=4` bounds create calls per Runtime process.

Docker's classic `overlay2` image store on XFS with `ftype=1` and project quota
enforcement (`pquota`) is required. Runtime refuses an unsupported driver,
backing filesystem or missing directory-type support. Docker must also accept
per-container `StorageOpt.size`; verify actual quota enforcement on the target
host before rollout. Use the matching
HostSupervisor with cgroup v2, automatic idle pause, and demand resume enabled. The running limit
is optional and unset by default; idle grace remains 3000 ms.
Pause eligibility requires released controller authority and no queued demand;
it does not pause an active Run merely because the model is waiting. Pausing
retains memory and all resident resource charges. Docker's containerd image
store reports `overlayfs` and does not satisfy this host contract. Select the
classic store explicitly (`features.containerd-snapshotter=false`) on Docker
versions that default to containerd. Check the target daemon before rollout:

```sh
docker info --format '{{.Driver}} {{json .DriverStatus}} {{.CgroupVersion}}'
```

In a multi-host deployment, give the API a health-checked `RUNTIME_URL` backed
by Runtime replicas with the same PostgreSQL store and execution profile. For
example, release reads the durable cleanup receipt through this endpoint even
when a different replica performed cleanup. Each execution Worker uses its
host's Runtime in `RUNTIME_INTERNAL_URL` for host-local operations.

Execution claimers on each Runtime use its Docker host identity. Jobs with
existing sandbox holdings stay on that host for execution and cleanup. For
new sandboxes, claiming a job reserves one available position within the
host's explicitly configured `RESIDENT_HOST_COUNT`, when present, until the lease
ends or the resident ledger holds the sandbox. Without a count quota, dispatch
keeps host affinity and leases while preparation enforces resource admission. CPU, memory, storage and running limits are enforced by the existing
preparation path. Control claims need no new sandbox position. Configure all
Runtime replicas on a host with the same count policy. Set a global count quota
only when the deployment needs an additional administrative ceiling.

For runsc, the registered Docker runtime must also contain exactly one explicit
`--overlay2=none` argument in `runtimeArgs`. Keep its other required runtime
arguments. Runtime rejects missing or conflicting overlay arguments at startup.
Set the Docker `exec-root` to a root-owned directory whose path contains no
symlinks. On systems where `/var/run` points to `/run`, use `/run/docker` so
runsc reports a bundle path that HostSupervisor can trust.
gVisor's default `--overlay2=root:self` keeps guest writes in a separate overlay;
Docker's filesystem archive can then expose an empty or stale lower view instead
of those writes. See [gVisor filesystem configuration](https://gvisor.dev/docs/user_guide/filesystem/).

New environments record `centaeris.workspace_backing=dockerOverlayfs` under this
validated policy. Stopped workspace export requires that original creation marker.
A daemon configuration change does not prove the backing of an older container,
and must not be used to add the marker retroactively. Legacy recovery requires
an independently committed Session snapshot when its guest writes cannot be read.
Direct runc execution does not use gVisor overlay arguments.

For runsc, Session environments also mount the trusted execution helper read-only
at `/tmp/.centaeris-rootfs`. This child mount prevents runsc from replacing an
empty `/tmp` with its own tmpfs. Other `/tmp` writes therefore share the root
writable-layer quota. The marker does not add a writable host directory or
volume; direct runc environments do not need it.

Shared admission also requires host pressure stall information (PSI). Verify that
`/proc/pressure/memory` and `/proc/pressure/cpu` are readable before rollout. A
kernel built with `CONFIG_PSI_DEFAULT_DISABLED=y` requires `psi=1` in its boot
parameters and a host reboot before these files become available. Runtime cannot
start shared admission without the required host resource observations; enabling
cgroup v2 alone does not enable PSI.

The application does not select or migrate Docker storage. A host using another
driver or filesystem needs a separately planned storage transition: drain work,
stop data writers, transfer images through Docker's supported save/load or
registry interfaces, and migrate persistent volumes with ownership and permissions
preserved. Do not copy an incompatible image store into the new data root.
Size the shared XFS disk for images, platform data and concurrent environments.
Each new sandbox has a separate 10 GiB writable-layer limit.
Keep compilation and build caches outside the target deployment filesystem.
Explicit runc deployments must disable
shared admission with `RUNTIME_NATIVE_SHARED_ADMISSION=0` and explicitly clear
both `RUNTIME_RUNSC_MAX_RUNNING_ENVIRONMENTS` and `RUNTIME_RUNSC_IDLE_PAUSE_MS`.

Existing private `.env` files are not overwritten by these defaults. Reconcile
the listed variables explicitly; remove old count values when adopting resource-only
admission. Preserve secrets and existing signed
environment profiles. `perRun` still destroys an instance after terminal cleanup;
enabling rotation does not turn it into cross-Run retained execution. The
dense-memory fixture separately overrides the Workspace memory budget to 8 GiB. See
[configuration](../reference/Configuration.md#resident-sandbox-capacity) for limits.

## Material search index

[BM25 relevance search](../reference/Configuration.md#material-search) is on
by default. With BM25 enabled, `api-init` runs `reindex_material_search` after
migrations to rebuild legacy segments. It then runs `backfill_material_terms`
to index published segments for the current dictionary.

When upgrading an existing database, changing the dictionary, or enabling
BM25 again, keep readers and writers on the same index version.

1. Drain active material processing and stop old API replicas and material workers before initialization.
2. Run `api-init` with the new image and the same settings as the material workers.
3. Check that both commands report `failed=0` and `remaining=0`. Resolve any failures and rerun initialization before serving searches.
4. Start the API and material workers from the same release, then resume publication.

For a staged backfill, both commands accept `--limit` and repeated
`--representation-id` options. Run the final initialization without filters.

Migration `0082_segment_source_context` gives earlier segments an empty list
of context ranges. It preserves existing citations. A new processor image
registers a new specification. Reprocess original files under that specification
to obtain the new DOCX conversion and section boundaries. Check indexed counts
against the original file list. A successful term backfill alone does not
reconvert files.

If your deployment uses [Workspace reranking](../reference/Configuration.md#material-search),
keep `MATERIAL_RERANK_CONFIG` and `MATERIAL_BM25_ENABLED=1` through migration `0079`.
The migration imports existing bindings once. Check the selections in
**Settings** → **Models** and clear the variable. Manage subsequent changes in
**Retrieval enhancement**.

To switch to literal search, set `MATERIAL_BM25_ENABLED=0` and recreate the API
and material workers together. Saved rankings remain inactive until BM25 resumes.
This preserves existing indexes. New materials published in this mode need
a backfill when you re-enable BM25.

## Initialization

`api-init` runs before API replicas. It validates or creates the installed
Plugin catalog, applies Django migrations, and bootstraps the configured
administrator. Initialization failure blocks rollout and must not clear the
Plugin volume.

The Django migration chain includes `0078_knowledge_segment_terms`. Migration
`0033_session_workspace_authority` distinguishes an unknown legacy file baseline
from a committed empty workspace; `0034` fences snapshot publication and GC. Run
the same migration chain against fresh and existing supported databases. Runtime performs its own
published-schema upgrade to store version 19 when the matching service starts.
Version 19 records the dispatch host on Worker leases. Drain existing Worker
leases before the upgrade so the matching Runtime can issue host-bound leases.
Version 18 creates a durable sandbox deployment identity in PostgreSQL. All
Runtime replicas sharing that store use the same identity on newly created
sandboxes. On a shared Docker daemon, containers labeled by a different store
are excluded from the deployment's ownership reconciliation. They still use
physical host capacity. Independent stores have independent reservations, so
partition their host budgets accordingly.

Existing unlabeled containers still reconcile against the durable ledger. An
unlabeled container with no provable owner blocks reconciliation until an
operator verifies and removes it. A restored database keeps its identity. Run
independent copies of that database on separate daemons.

Drain existing workers and complete their cleanup responsibilities before
changing execution mode or replacing the HostSupervisor. Preserve database and
file volumes, historical authorizations and signed environment profiles. Existing
bindings keep their original configuration; stopped instances retain their
file-protection and cleanup responsibilities throughout the upgrade.

The `gc` service runs the server-side lifecycle collector. Worker and Runtime
start only after their required dependencies become healthy.

## Production topology

Apply `docker-compose.prod.yml` with the base Compose file. It removes the API
host port and binds Web to host loopback. An external HTTPS reverse proxy is the
only public entry point. PostgreSQL, Redis, Runtime, platform reconciliation, and test services
remain on internal networks.

The production override is a topology baseline, not a complete infrastructure
product. TLS certificates, host firewall, backups, monitoring, and secret
injection remain deployment responsibilities.

## Workspace version storage

Leave the pool setting empty to save and restore complete tar.zst archives.
To enable native directory versions, set `CENTAERIS_WORKSPACE_DIRECTORY_POOL`
to a stable identifier made of lowercase ASCII letters, digits and hyphens.
Each independently writable storage pool needs its own identifier.

Compose mounts its `workspace-directory` named volume at
`/var/lib/centaeris-workspace-directory` in Runtime, API, and GC. The daemon
stores a default local volume under its configured data root. Runtime compares
its mounted volume identity with the host supervisor's Docker volume observation.
Startup requires the same XFS device as the Docker data root, active project
quota enforcement, and a successful reflink of a nonempty file. Never reuse a
pool identifier for a replacement volume with different contents.

Keep the volume and the shared snapshot media available to GC through upgrades.
See [directory versions](../../../packages/workspace/api/WORKSPACE_DIRECTORY_VERSIONS.md)
for integrity and reference retention.

## Artifact storage on the single host

The default Compose project runs RustFS on a private Docker network. Its
persistent `artifact-data` volume belongs to the target XFS daemon. The API,
material worker and garbage collector use a dedicated versioned bucket for every
Artifact. Library copies, material outputs and Session snapshots continue to
use the local storage volume.

1. Set the settings in `.env.example`. Use separate RustFS administrator and
   Artifact service credentials. Give the Artifact identity access to read
   bucket versioning, read objects and exact versions, conditionally create
   objects, and delete exact versions in the dedicated bucket.
2. Verify the runtime socket and the XFS backing of Docker's persistent volumes.
   Reserve disk capacity for PostgreSQL, the Artifact volume, local files, and
   Sandbox storage. Sandbox quotas apply to Sandbox writes.
3. Start RustFS alone. From a trusted administration client attached to the
   private Compose network, create the configured bucket, enable versioning,
   and configure the Artifact service identity. See the
   [RustFS IAM instructions](https://docs.rustfs.com/en/security-compliance/iam).
4. Start the stack. `api-init` verifies bucket versioning with the configured
   service credentials before running database migrations. Check Artifact
   publication, download, preview and cleanup.

After building or loading the candidate images, use the base file and the
production port override on the verified runtime daemon.

```sh
export CENTAERIS_SOURCE_REVISION="$(git rev-parse HEAD)"
docker compose -f docker-compose.yml -f docker-compose.prod.yml config --quiet
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d rustfs
# Create the bucket, enable versioning and provision the Artifact identity.
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

Initialize an unreleased development installation with a fresh database and
bucket. The forward migration stops if it encounters earlier local Artifact
metadata. A fresh installation can use separate volumes and a separate project.

Keep bucket versioning enabled for the installation's lifetime. Back up the
database, the exact object versions it references, and the local file volumes
as a matching set. Verify that a restore can read the recorded versions.


## Update

1. Back up PostgreSQL and persistent file volumes.
2. Build all images from one candidate source revision.
3. Render and inspect the final Compose configuration.
4. Run the release gate, including a fresh-database migration.
5. Stop new work, run initialization and migrations, then replace services.
6. Verify health, empty-Plugin operation, document processing, and one AgentRun.

Do not remove volumes as an update step. Rollback is valid only when old
services understand current data formats or a tested restore is performed.

## Stop

For an opt-in retained cohort, complete the
[retained exit procedure](../eval/EnvironmentTaskService.md#supported-configuration-and-coordinated-exit)
before stopping its matching API, Worker and Runtime consumers.

`docker compose down` stops containers and preserves named volumes. Adding
`--volumes` is destructive and is not part of routine stop or upgrade.
