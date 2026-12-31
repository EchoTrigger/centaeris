# Document processing

## Required service

The document-processor image is a required material-worker dependency. The
dedicated Python service inspects its image and specification, then registers the
current specification with the platform. The installer runs
`initialize_material_processor` and verifies that the registered specification
matches the selected image. An unavailable processor prevents work from
being claimed. Material tool registration requires an active specification.

The deployment runs one `material-scheduler` and one Celery `material-worker`.
The worker processes up to four documents at a time by default. Set
`MATERIAL_WORKER_CONCURRENCY` to a positive integer and recreate the worker
to change this limit. Each active document has its own resource limits.
Reduce concurrency if OCR or other services leave little free memory.

The dedicated `material-broker` uses a persistent Redis
volume and disables eviction. PostgreSQL holds the authoritative processing
status and result. A broker restart can delay delivery, and the scheduler
recovers eligible PostgreSQL tasks even when delivery never occurred.

Specification checks and document conversions run under `runc` as UID 10001
with a read-only root, no network, no capabilities and no privilege escalation.
Each container has a limit of 4 CPUs, 4 GiB of memory and 512 processes or
threads. The temporary filesystem at `/tmp` has a 4 GiB ceiling and shares
the container's memory budget. Provide at least 4 CPUs for both CPU and GPU modes.

Before database migration, the installer runs `initialize_material_processor
--check-isolation`. It inspects the container settings, converts a random text
file and checks the returned Markdown and page manifest. The probe and each
document task use fresh anonymous input and output volumes. Docker removes
these volumes with the container. Monitor free space on the Docker host.
The processor caps combined output at 256 MiB and the manifest at 64 MiB.
The worker checks these limits again when reading the archive.

## Supported classes

The processor provides native inspection or conversion for supported Office,
PDF, text, and image inputs. OCR is used when a native representation is
insufficient and the selected specification requires it. The representation is
bound to the source version and processing specification.

DOCX processing compares visible source text with the converted pages before
publication. A run of 36 missing 12-character anchors indicates sustained
loss. If the file contains floating tables, the processor retries conversion
once with inline tables in a temporary copy. The original stays unchanged.
Persistent loss fails the task. This check cannot guarantee that every short
clause, formula or image survived conversion.

The processor marks headings and regular table rows only when it can match
them to native PDF text. Unmatched content keeps its rendered text. Search
segments retain the canonical source locations for headings and table headers.

## Streaming

Long documents are processed incrementally. There is no fixed page-count
ceiling. Each page or frame is handled in order and output is written as it is
accepted, while pixel, output-size, timeout, process, and memory budgets remain
enforced. A permanent error stops immediately; repeated transient I/O or timeout
errors stop after the bounded retry policy.

MCP reads/searches return a durable operation handle while processing is pending.
The model polls get_operation and reads again after completion. Cancellation
detaches that run's operation; even cancelling all waiters does not stop a live
platform material. Source deletion/version changes prevent stale publication.
Worker restart reclaims expired leases without accepting results from an old epoch.

## Measurement boundary

Synthetic and native-parser tests cover more than 1,000 pages or frames, UTF-8
locations, bounded output, and manifest validation. They do not prove OCR
quality on every real document.

Model reuse is currently process-local. Cross-document warm reuse and the
historical startup reduction have not been remeasured and must not be claimed
without a current controlled run.

## Shared library indexes after a processor change

Keep the material scheduler and worker on the same release. Every 30 seconds
the worker scans up to 100 source objects and queues up to 20 eligible files.
It rebuilds from the original file when the same content generation and SHA-256
have an older index but lack one for the active processor. Files with no previous
index and failed tasks require manual action. Select the files and choose
**Reindex**. Each request covers up to 1,000 files.

Use `gc_deleted_resources --dry-run` to count eligible replacements. For a live
shared file, GC waits at least 30 days after the newer index was chunked.
It verifies the replacement files and search data, and retains old indexes
pinned by citations, evidence receipts or read snapshots. Queued and running
workspace runs also defer collection. GC stages retired files transactionally.
The worker retries storage cleanup after an interruption. Trash retention
continues to govern deleted files.
