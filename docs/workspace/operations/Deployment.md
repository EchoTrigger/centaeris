# Deployment

## Build inputs

For packaged installations, follow [Self-hosting](SelfHosting.md). For a
source build, use the [component build guide](../../development/Building.md).
The four product image roles are PostgreSQL with pg_bigm, API, Web and the
document processor. The API image contains the Worker, title queue,
scheduler, document worker and maintenance commands. Redis and RustFS use
upstream images pinned by digest.

## Initialization

Start from the verified package. The installer checks host, release and
storage identity. It provisions the versioned bucket, starts dependencies
and runs migrations. The API calls `prepare_workspace_worker` before new
claims, then prepares material indexes. The installer verifies the document
processor's image and registration before accepting the first login.

Use `docker compose ps --all` to check one-off tasks and service health.
The packaged Web endpoint binds to loopback port 6767. Protect access until
the first administrator signs in. To enable [local commands](SelfHosting.md#optional-local-tools--可选本地工具),
choose `./centaeris init --local` on first installation. Use the local Compose
overlay on subsequent starts and run `./centaeris doctor --local` after startup.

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

## Artifact storage on the single host

RustFS runs on a private Docker network. The `artifact-data` volume stores
versioned objects. Use dedicated service credentials and separate administrator
credentials. The service identity needs bucket-versioning reads, exact-version
reads and deletes, and conditional object creation. Verify the configured
bucket and service identity before opening the API.

## Update

Follow the [upgrade checklist](SelfHosting.md#upgrade-an-existing-installation--升级已有实例).
For [backup](SelfHosting.md#offline-backup--离线备份) or [restore](SelfHosting.md#restore-a-recovery-point--恢复数据),
drain the deployment and run `docker compose down` without removing volumes.
Preserve deployment state, credentials, instance records, PostgreSQL, file
volumes and exact object versions at the same recovery point. Keep old writers
stopped. Verify restored access and history in isolation.

## Stop

Drain active work before `docker compose stop`. Keep the Compose files,
installation directory and volumes. For an installation with local tools,
use both the base file and the local overlay.

The [previous implementation at c306564a](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/docs/workspace/operations/Deployment.md) covers older Compose layouts and sandbox settings.
