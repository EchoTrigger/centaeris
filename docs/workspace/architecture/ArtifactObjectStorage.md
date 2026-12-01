# Artifact storage contract and isolated validation

Hosted publication defaults to local storage. The single-host
[RustFS Compose override](../operations/Deployment.md#artifact-storage-on-the-single-host)
selects RustFS for new Artifacts. Every read and cleanup uses the locator on
the existing Artifact.

## Hosted publication

Runtime checks the existing publication receipt using the Run and tool-call
identity. When a new extraction is needed, the Guest reads the source in bounded
chunks and emits a versioned header, the bytes and a SHA-256 trailer. Runtime
verifies the successful Host result into a private temporary file and streams
that same file to Django. An uncertain upload response triggers a lookup under
the original publication identity before any retransmission.

Django reserves publication metadata before writing bytes. The local backend
validates incoming bytes in an unnamed
file on the same Linux filesystem as the final artifact. The filesystem must
support `O_TMPFILE` and hard links, and the API container uses `/proc/self/fd`
to install the verified inode at its exact storage key. Process exit before
installation releases the unlinked bytes. Installation never replaces a
concurrent winner. Django commits the published state under current authority.
The interactive Library copy has its own storage key and deletion lifecycle.

The RustFS backend verifies the request in a bounded private spool. It commits
a write intent on the Artifact before issuing a conditional PUT and records
the exact version after verifying the version's size and SHA-256. A retry can
recover a committed upload from that reservation before finalizing publication.
If a write may have reached RustFS and no version has been confirmed, the
reservation remains pending. Cleanup keeps that row so a late object can be
reconciled. A definite connection failure or storage rejection can release the
intent for another attempt.

## Storage ownership

Paths below are relative to `packages/workspace/api/`.

| Path / symbol | Current behavior | Artifact slice consequence |
| --- | --- | --- |
| `app_core/artifact_publish.py::publish_artifact` | Bounded hashing (64 MiB maximum), create-or-verify and transactional publication | Django owns publication and records the backend and exact RustFS version |
| `artifact_publish.py::_ingest_artifact_library_copy` | Saves a separate local copy in the interactive user's Library | The copy uses the verified source and has its own deletion lifecycle |
| `app_core/http/downloads.py::_select_artifact_download` | Resolves published Artifact and rechecks user/Session access | Authorize before opening bytes; bucket prefixes do not confer access |
| `app_core/http/storage_stream.py` | Bounded lanes, 64 KiB chunks, cancellation closes handles, missing storage currently returns 409 | Preserve streaming and cleanup; existing public download does **not** implement HTTP Range |
| `app_core/deleted_resource_gc.py` | Ownership/generation/lease checks before deletion; library orphan cleanup also lists directories | Delete recorded resources only after eligibility checks; bucket listing is not a business-fact reconstruction mechanism |
| `app_core/assets.py::store_immutable_bytes_at_key` | Local path, temporary file, fsync and exclusive hard link | Evidence and snapshots use this helper. Artifact publication uses a streaming local stage with the same exclusive installation semantics |
| `app_core/http/internal.py` | Snapshot local paths and hard links | Outside the Artifact slice |
| Plugin installation | Filesystem paths and rename/replace | Executable installation remains a filesystem concern |
| Hosted transcript captures/chunks | Fixed event association and bytes in PostgreSQL | The Artifact backend has no role in transcript persistence |

`app_core/test_artifact_storage_contract.py` covers concurrent writers,
conflicting bytes, storage identity, and truncated or hash-invalid uploads.

## Storage contract

The Artifact stores the backend ID, key, byte length, application SHA-256 and,
for RustFS, the exact object version. Bucket configuration and credentials
stay server-side. The public APIs continue to address an Artifact by ID.

1. **Create or verify:** use a stable application upload/publication identity.
   Conditional creation cannot overwrite a winner. Same-key retries verify size
   and digest before reuse; different bytes conflict. ETag is an opaque
   conditional-request token, never an application SHA-256.
2. **Read the recorded version:** never resolve a historical reference through
   the latest object at that key. Bound reads, close streams, reject incomplete
   and incorrectly bounded responses. Range is a backend proposal, not a public
   API addition. Version plus Content-Range/length does not independently verify
   every range's digest; transport integrity or chunk digests need separate tests.
3. **Distinguish outcomes:** known key/version absence is missing; 401/403 is
   denial; conditional failure is conflict; transport/server failure is
   unavailable. Missing bucket, denial and timeout never prove resource deletion.
   These internal categories do not change existing API status codes.
4. **Publish in Django:** upload success means bytes exist, not business
   publication. Recheck ownership, generation, publication identity and deletion
   state in the existing transaction before exposing the verified reference.
   Reuse `ArtifactPublication`; PostgreSQL and object storage share no transaction.
5. **Delete precisely:** application tombstone/revocation comes first. Background
   GC rechecks references and active work, then deletes the exact version.
   Repeated deletion is safe; stale GC cannot delete a newer version. Orphans
   require recoverable cleanup records, not blind prefix deletion.

Binary Office/PDF contents remain on the Artifact/material file channel. This
does not enlarge the 50 KiB tool-text boundary or put binary data into SSE text.

## Reproducible isolated experiment

`scripts/workspace/artifact_storage_probe.py` is evaluation-only: boto3 1.43.97 with its
standalone uv lock (botocore 1.43.104), no production dependency or application
import. With Docker and uv, choose a new evidence directory outside the repo:

```powershell
docker pull --platform linux/amd64 rustfs/rustfs@sha256:ba0a1b53e36f321c0d46f3867104abef169f7bc59c467c664ddac87e7ddc9a8b
uv run --locked --script scripts/workspace/artifact_storage_probe.py --evidence D:/Projects/centaeris-storage-evidence/my-new-run
```

The probe creates a fresh Compose project, synthetic credentials, private network
and data volume, with a random host port bound only on 127.0.0.1. It refuses
existing project resources, removes its project/volume afterwards, redacts log
credentials and compares unrelated running container IDs. Image and SDK caches
remain. Killing the process can prevent `finally` cleanup: inspect the recorded
project before manual cleanup.

Limits: 1 CPU, 1 GiB, 128 PIDs, four concurrent requests; SDK connect/read timeout
2/3 seconds and one attempt; readiness deadline 60 seconds; each Docker command
timeout 60 seconds. Largest object: 5 MiB + 4 bytes; synthetic payloads total
less than 64 MiB. There is no filesystem quota or whole-process watchdog: this
is bounded input testing, not disk exhaustion or process-hang acceptance.
Bucket versioning is explicitly enabled; null version IDs fail validation.

| Actual SDK/HTTP case | Result |
| --- | --- |
| Empty, UTF-8 and binary round trips | Passed |
| Four concurrent same-key/same-content conditional writes; differing bytes | Passed; one shared version, conflict rejected |
| Retry after deliberately disregarding successful PUT response | Passed; same version reused |
| First/last byte and 64 KiB Range, invalid interval, wrong If-Match | Passed |
| Same-key AAA → BBB; old reference reads AAA; repeated old-version deletion preserves BBB | Passed |
| Wrong credentials versus known missing key | Passed; distinct outcomes |
| Multipart completion, opaque ETag, abort and abandoned-part listing | Passed |
| Incomplete HTTP PUT body | Passed; no completed object visible |
| Outage, restart and persisted fixed-version read | Passed after probe endpoint fix |

The first run passed eight cases but timed out after restart: Docker reassigned
the published port and the probe reused its old client. A regression test now
requires port discovery and client recreation after restart. The second run
observed port 57646 → 57410 and passed all nine cases. Both receipts remain
outside the repository; the successful receipt records source/lock hashes,
SDK versions, image identity, timings, resource removal and container comparison.

Final review added guards for ambiguous HEAD 404 (unavailable, not proven missing)
and differing-length conflicts. After those changes the final probe again passed
all nine cases. Five service-free probe guards now protect isolation, endpoint
rediscovery and outcome classification; five API characterization tests protect
the existing local primitives. The complete local CI passed (547 API tests,
118 Web tests); the scripts gate was rerun after the final probe adjustments.

The response-loss case models an unobserved committed response, not a proxy
dropping packets. Restart is single-node orderly stop/start, not power loss.
These results do not certify disk-full behavior, tenant IAM policy, production
TLS, arbitrary corruption detection, backup restore, high availability,
sustained performance or full S3 compatibility.

Primary references: [RustFS compatibility](https://docs.rustfs.com/en/reference/s3-compatibility),
[CLI configuration](https://docs.rustfs.com/en/reference/cli),
[1.0.0 announcement](https://rustfs.com/blog/announcing-rustfs-1-0-0-ga/),
[boto3 release](https://pypi.org/project/boto3/1.43.97/).
Vendor compatibility claims do not replace the pinned-image experiment.

## Rollout boundaries

The forward migration records local backend identity for existing rows.
The RustFS override changes the backend selected for new reservations.
Existing-object migration would copy, verify and switch locators with
rollback records. Enable RustFS on the deployment host after validating its
mount and capacity, outage recovery and the restoration of a matching
PostgreSQL backup and versioned object store. Assess other file types on
their own lifecycle and retention requirements.
