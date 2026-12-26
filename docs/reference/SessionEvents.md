# Session events

This document defines the clean-slate v1 Session document, its durable records,
and the projections delivered to Desktop and TUI. Core owns these semantics.
Hosts may choose a storage engine and transport, but they must preserve the
identities, ordering, validation, and reduction rules below.

The three related contracts have different jobs:

- `session.manifest.v1` identifies one Session document;
- `session.event.v1` records durable facts in that document;
- `runtime_event` reports live process activity and is not durable Session
  truth.

Hosted Workspace persistence and its Redis delivery cache are outside this
local Runtime contract. Redis is not part of the public Session format.

## Run failure presentation

Desktop and TUI display failed and interrupted runs as dedicated, plain-text
notices in transcript order, matching Web. A projected `notice` is a run error
only when `noticeType` is `run_boundary` and `presentation.sourceType` is
`agent_run_failed` or `agent_run_interrupted`. The boundary body's status is not
the failure discriminator. Start and completion boundaries retain their normal
lifecycle behavior. Tool failures, transport problems and protocol errors keep
their own presentation and do not become run failures merely because their text
contains an error code.

The displayed reason is the durable event's `message`, projected into the
boundary's content; `reasonType` still governs the interruption contract.
Known model/provider/completion codes get a readable explanation followed by
the original code. Unknown codes in those namespaces retain their code after
the generic failure label. Ordinary descriptions remain plain text, except for
the explicit fixed-message translations already used by Web.
`assets/run-error-messages.json` supplies English presentation copy to the local
clients. Web owns its localized copy; parity tests protect the complete mapping
and English wording. This catalog is presentation data, not Runtime semantics.

Desktop uses an alert icon aligned to the first line in a rounded strip. TUI
uses an ASCII `!` marker and indented continuation lines. Both retain reasons
after history reload and replace the live overlay with authoritative transcript
history without displaying the same terminal event twice. Presentation does not
change cancellation, retry or run completion semantics.

Local Runtime can send `RuntimeError` before its durable terminal event. Clients
show this as provisional run-error copy and keep observing the run. The terminal
fact replaces the provisional notice, ends observation and remains authoritative
after reload; late runtime errors cannot replace the settled reason.

Referenced reasons must be read through `transcript/content-range`, never
presented as a byte-count placeholder. Desktop uses its existing paged content
reader and read retry. TUI starts reads only for visible error rows, uses its
existing 16 KiB request chunks, four-request concurrency and 32-entry preview
cache, and assembles the declared reason before display. Loading and read
failure are explicit. Session, generation, reference and byte offsets are
validated; stale results cannot become another view's reason. Reopening the
TUI Session clears the preview cache and retries a failed read.

## Session document

A local Session is UTF-8 JSONL. The first line is exactly one manifest. Every
following line is exactly one wire record. The file ends with `LF`; blank lines
and a truncated final line are invalid.

The v1 manifest has this exact shape:

```json
{
  "schemaVersion": "session.manifest.v1",
  "sessionId": "session-id",
  "protocolMajor": 1,
  "createdAtMs": 1,
  "writerVersion": "0.1.0",
  "requiredFeatures": [],
  "integrityMode": "record"
}
```

`sessionId` and `writerVersion` are non-empty. `createdAtMs` is a non-negative
Unix timestamp in milliseconds. v1 supports no `requiredFeatures`; a non-empty
array therefore means the reader does not implement the document. Unknown
manifest fields fail.

The CLI and Workspace Runtime use the Core Session codec to store and expand
model observation bases and ordered changes. The local JSONL document is
self-contained. Profiles from older Runtime versions migrate their observation
directories before retiring them.

## Wire record

Every durable record has the exact envelope below. Optional identity fields are
omitted, not serialized as aliases.

```json
{
  "schemaVersion": "session.event.v1",
  "eventVersion": 1,
  "sequence": 1,
  "type": "user_message",
  "eventId": "event-user",
  "sessionId": "session-id",
  "turnId": "turn-id",
  "agentRunId": "agent-run-id",
  "createdAtMs": 1,
  "payload": {}
}
```

- `sequence` starts at 1 and is contiguous across the complete Session
  document. It is the only durable record order. Timestamp order is not a
  substitute.
- `eventId` is non-empty, at most 160 bytes, and unique within the Session. It
  is opaque to readers.
- `sessionId` equals the manifest identity on every record.
- `turnId` identifies one conversational turn. `agentRunId` identifies the
  AgentRun that owns the fact. Records projected into an AgentRun stream require
  both unless the catalog below says otherwise.
- `createdAtMs` is a Unix timestamp in milliseconds; it does not determine
  replay position or idempotence.
- `payload` is always an object. Fields use exact `camelCase`.
- Unknown envelope fields, record types, event versions, and payload fields
  fail. Tool-owned objects such as `normalizedInput` and `operations` retain
  their declared tool contract rather than acquiring Session fields.

Some Core writers derive stable event IDs with:

```text
evt_v1_<kind>:sha256:<lowercase hex sha256(JSON([kind, components]))>
```

Other writers use a different opaque ID form. Consumers compare the complete
`eventId`; they must not recreate it, identify events by text, or treat a hash
as a request to emit a checksum sidecar.

Parsing the primitive shape is only the first validation stage. A valid Session
must also reduce successfully: references resolve, AgentRun and Execution
lifecycles are ordered, tool calls pair with their results, identities do not
conflict, and terminal invariants hold.

## Durable record catalog

`Run identity` describes the identities required by a semantically valid v1
Session. `Stream` says whether the record is projected into AgentRun replay.

| `type` | Run identity | Stream | Exact payload fields |
| --- | --- | --- | --- |
| `session_meta` | none | no | `recordId`, `title`, `cwd`, `sessionKind`, `parentSessionId`, `runtimeJobId`, `sortOrder`, `isPinned`, `isUnread` |
| `agent_run_started` | turn + run | yes | `userObjective` preserves the accepted prompt, including empty text for attachment-only input |
| `agent_run_execution_started` | turn + run | no | `executionId`, `authorizationDigest`, `recoveredFromCheckpointId` |
| `agent_run_execution_ended` | turn + run | no | `executionId`, `outcome`, `reasonCode`, `retryable`, `lastCheckpointId`, `indeterminateToolCallIds` |
| `agent_run_recovery_attempted` | turn + run | no | `attempt`, `checkpointId` |
| `user_message` | turn + run | yes | `messageId`, `text`, `attachments` |
| `host_event_input` | turn + run | no | `inputId`, `messageId`, `source`, `content` |
| `turn_supplement` | turn + run | yes | `supplementId`, `messageId`, `message`, optional `attachments` |
| `assistant_message` | turn + run | yes | `messageId`, `modelMarkdown`, `artifactRefs`, `status` |
| `tool_call` | turn + run | yes | `callId`, `toolName`, `toolContractDigest`, `providerId`, `normalizedInput`, `displayTarget` |
| `tool_result` | turn + run | yes | `callId`, `toolName`, `resultState`, `modelContent`, `fullOutputPath`, `outputStartByte`, `outputByteLength`, `outputComplete`, `summary`, `operations`, `modelInputImages`, `latencyMs` |
| `tool_call_closure` | turn + run | no | tool result fields plus `recovery`, `callEventId`, `triggerAgentRunId`, `triggerTurnId` |
| `reasoning_block` | turn + run | yes | `blockId`, `requestId`, `text`, `status` |
| `model_request_started` | turn + run | no | `requestId`, `purpose`, `loopIndex`, `toolChoice`, `maxOutputTokens`, `promptCacheKey`, `promptCacheRetention`, `preparedPromptSchema`, `contextTokenEstimate`, `contextTokenBreakdown`, `agentComposition`, `observations` |
| `provider_usage` | turn + run | no | `inputTokens`, `outputTokens`, `totalTokens`, `promptCacheHitTokens`, `promptCacheMissTokens`, optional `cacheCreationInputTokens` and `reasoningTokens` |
| `phase_event` | turn + run | yes | `stage`, `message` |
| `external_evidence_ref` | turn + run | yes | `objectRef`, `contentType`, `sha256`, `byteLength`, `sourceKind`, `locator` |
| `source_associated` | turn + run | yes | `associationId`, `inputRef`, `sourceIdentity`, `sourceToolCallId`, `sourceToolName`, optional `range` |
| `artifact_published` | turn + run | yes | `publicationId`, `artifactRef`, `toolCallId`, `filename`, `sizeBytes`, `sha256` |
| `compaction` | turn + run | yes | `compactionId`, `summaryMessageId`, `summaryMarkdown`, `firstKeptMessageId`, `createdReason`, optional `contextObservations` |
| `checkpoint_ref` | turn + run | no | `checkpointId`, `kind`, `objectRef`, `status`, `payloadSha256`, `payloadByteLength`, `updatedAtMs` |
| `tombstone` | owning rewrite turn + run | yes | `tombstoneId`, `targetEventIds`, `reasonType` |
| `file_fact` | turn + run | no | `schema`, `toolName`, `toolCallId`, `operation`, `path`, `targetPath`, `previousFileHash`, `readSnapshotHash`, `fileHash`, `bytesWritten`, `addedLines`, `removedLines`, `sessionId`, `executionOwner` |
| `agent_run_completed` | turn + run | yes | `doneReason` |
| `agent_run_failed` | turn + run | yes | `reasonType`, `message` |
| `agent_run_interrupted` | turn + run | yes | `reasonType`, `message`, `retryable` |

### Provider usage

Core stores each reported count independently. A missing count stays unknown.
A reported zero stays zero. Output never comes from subtracting input from
the total. Cache creation and reasoning are breakdowns of the input and
output respectively. Do not add them to the total again.

The Session projection sums known counts and sets `sessionIncomplete` when
any recorded attempt lacks input, output, or total usage. Replaying a record
without the two optional breakdowns leaves those values unknown. A Run
reports `meteredProviderAttempts` alongside `providerAttempts` so a reader can
identify partial totals.

### Metadata and message rules

`AgentRunRequest.initial_input` is a Rust-only `AgentRunInitialInput`, restricted
to `UserMessage`, identified `UserInput { input_id, message }`, and `HostEvent`.
`UserMessage` retains the ordinary Session path; `UserInput` retains its admitted
body and stable hosted ID and follows the same user-request hook path.
It is not a persisted request or a new Runtime
transport operation. Hosts admit idle work using the existing Run, Session log,
lease fence, and authorization state. For a host-driven Run, record
`agent_run_started` with the objective from accepted task state, then append
`host_event_input` under the same admission fence. Do not create a `user_message`
for the notification. `AgentRunSessionState::host_event_input_record` preserves
the accepted input when rebuilt after an uncertain append. Its `Some` result
advances the in-memory ledger and supplies a record for durable append; `None`
means that ledger already tracks the same input and turn. Neither return value
alone proves a committed append. After an uncertain result, rebuild the ledger
from confirmed committed records before retrying the original input.

`host_event_input.inputId` is a non-empty opaque identifier of at most 160 UTF-8
bytes; `source` is an opaque correlation label of at most 128 bytes. Neither may
have surrounding whitespace or control characters. Core does not interpret or
dereference `source`, and it grants no authority. `content` must contain
non-whitespace text, is bounded to 72,000 Unicode scalar values, and is preserved
without trimming. `messageId` is the stable Core identity derived from Session
and input IDs by `HostEventInput::new`;
changing its payload or owning turn conflicts with the original input.

The provider sees an explicit non-authoritative JSON notification wrapper even
when the provider protocol represents it with the user role. It does not replace
the accepted user objective, run `UserPromptSubmit`, create a user transcript
bubble, or participate in real-user compaction replay. It can anchor its own tool
continuation and live compaction suffix. Trusted Agent instructions and accepted
task state remain the source of objectives and permissions.

Runtime snapshots and wait checkpoints retain their existing fields and typed
enums. Notification origin is derived into existing message metadata from the
authoritative input record by stable message ID, including restoration from
main request observations. `host_event_origin` checks the derived message's
consistency; it does not authenticate `source`, check Run ownership or permissions,
or prove durable admission. Missing origin metadata is not proof of user input.
Reconstruction from Session records does not restore all snapshot metadata or
wait routing; recovery still needs the existing persisted wait metadata and
checkpoint, plus Run and authorization state.

Readers of older logs preserve their original records;
no old notification is backfilled as read or handled. Earlier readers reject the
new record type. This requires no layout or SQLite schema change, and does not
expand support for older unsupported schemas.

A matching `model_request_started` record with `purpose: "main"` and a matching
message observation is evidence that the input entered the main prompt at that
record's `createdAtMs`. Compaction requests, missing IDs, provider receipt, and
business handling are separate facts. Core adds no Read/handled record. A new
notification cannot resume an existing wait; infrastructure recovery reuses the
original input and Run identity. Reusing an input owned by another Run cannot
resume the wait, even with the same input or message ID; the existing wait's
authorization identity must also match. Hosts own admission and eventual
idle admission.

Wait resumption within the running Server uses the original lease. Runtime
Server startup after an abnormal exit conservatively marks unfinished Runs as
`stopped`, as described in
[AgentRun ownership and shutdown](RuntimeProtocol.md#agentrun-ownership-and-shutdown).

`session_meta.sessionKind` is `main` or `subagent`. A main Session has null
`parentSessionId` and `runtimeJobId` and a non-null `sortOrder`. A subagent has
non-empty parent and origin Job identities and a null `sortOrder`.
`session_meta.runtimeJobId` identifies the first task that created the child
Session. Later tasks keep that child Session and have their own AgentRun and
Job identities. Subagent lifecycle events carry the individual Job identity
in `payload.runtimeJobId`.

A message attachment has exact fields `inputRef`, `displayName`, `contentType`,
and optional `placeholder`. A placeholder is valid only for an `image/*`
attachment, occurs exactly once in the message text, and is unique among that
message's image attachments.

An assistant message ID is exactly `message:<turnId>:assistant`; one AgentRun
has at most one sealed assistant message. `status` is `done` or `error`.
`artifactRefs` contains at most 64 unique `artifact:` identities and exactly
matches the publication order accumulated for that AgentRun.

`phase_event.stage` is exactly `model_process_summary`. An AgentRun commits at
most one phase event for a given turn identity.

### Execution rules

An Execution starts only while its AgentRun is running and no other Execution
is active. `authorizationDigest` is `sha256:` plus 64 lowercase hexadecimal
characters. A replacement Execution names an existing recovery checkpoint;
one checkpoint cannot start two replacements.

`agent_run_execution_ended.outcome` is `completed`, `failed`, `lost`, or
`cancelled`. `lastCheckpointId` is a non-empty string or null.
`indeterminateToolCallIds` is a duplicate-free string array. The active
Execution must end before the AgentRun can become terminal.

### Tool records

A `tool_result` follows exactly one earlier `tool_call` with the same `callId`,
`toolName`, `turnId`, and `agentRunId`. The result state is one of:

```text
successWithOutput
successNoOutput
successNoMatches
failed
denied
aborted
```

Failed, denied, aborted, and cancelled work still receives a terminal tool
result. Context construction, compaction, replay, and presentation preserve the
call/result group and its order.

`toolContractDigest` uses the standard `sha256:` digest form.
`normalizedInput` is an object. `displayTarget` is at most 256 Unicode
characters. `operations` contains the tool's structured operation facts.
`modelInputImages` uses the exact `ModelInputImageSourceRefV1` union in
`packages/core/src/model/prepared_prompt.rs`.

A complete result stored inline has null `fullOutputPath` and
`outputStartByte`, and `outputByteLength` equals the UTF-8 byte length of
`modelContent`. A large complete result may reference the Runtime's bounded
temporary capture with a positive start byte. An incomplete result has no
capture path or start byte. These storage fields do not authorize a client to
read an arbitrary path.

### Model requests and usage

`model_request_started.purpose` is `main` or `compaction`. One record owns the
complete ordered observation list for that provider request; standalone
observation records do not exist.

Main observations are in canonical groups: at most one `system_prompt`, then
zero or more `message`, then zero or more `input_image`, then at most one
`tool_catalog`, then at most one `input_uptake` with a non-empty, unique, ordered
`inputIds` list. A compaction request contains exactly one `compaction_prompt`
observation, uses `toolChoice: {"type":"none"}`, and has no tool catalog.
Observation unions and their nested message, image, and tool-definition shapes
are the strict v1 types in `packages/core/src/runtime/driver.rs` and
`packages/core/src/model/prepared_prompt.rs`.

Archived requests can contain one `required_completion_delivery` observation
after the catalog and before input uptake. Session recovery validates the
observation and reconstructs the conversation from its messages and receipts.
An interrupted archived request can reuse its recorded user message when its
Run, turn, and authorization still match. The original request remains
available in history.

An identified initial input and queued active inputs enter `input_uptake` only
on the main request that incorporates them. An initial item also returned by
the queue is matched by exact identity and body and included once. Active
HostEvents keep their native message identity and non-authoritative origin;
they do not replace the Run's original `initial_input` or accepted objective.
Preparation checks the queue once before compaction and once after compaction,
before sealing the main request. Later arrivals wait for the next legal boundary;
they do not cancel a provider call or interrupt a side-effecting tool batch.
An already generated tool batch may commit before the next intake.

`TurnControl::new_durable_inputs` accepts one `TurnInputStorePort` and the
existing Run, lifecycle job, Session, authorization and lease/claim binding.
The port returns typed `UserSupplement` or `HostEvent` payloads, prioritizes
users and preserves sequence within each kind. The Host durably materializes
inputs under that fence, reusing their original committed input records during
recovery. An initial input reuses its admission record rather than becoming a
new supplement. Queue admission, claim and materialization establish no Read.
Core acknowledges queue-held IDs only after the main request safe-point commit
succeeds. The immutable Read reference is that record's `eventId`, `requestId`
and `createdAtMs`; a lost queue acknowledgement does not erase this fact.
Historical requests without `input_uptake` remain valid and do not acquire new
Read facts during reconstruction. Core adds no Read or handled table.

The port's `close_if_empty` atomically tests both input kinds and closes admission
only when the shared queue has no pending item. This fence coordinates Final
and a racing input; Hosts retain the existing coordinator owner chain for idle
admission and handoff. Pending input keeps an active Run eligible to continue
after a completed tool turn. Ordinary text and HostEvent arrival do not approve,
answer or resolve existing approval, question or RuntimeJob waits.

`maxOutputTokens` is positive. `preparedPromptSchema` equals the Core v1
prepared-prompt identity. `contextTokenBreakdown` sums exactly to
`contextTokenEstimate`, and its per-MCP-tool entries are unique and sum to
`mcpToolTokens`. `agentComposition` is one validated
`ResolvedAgentCompositionV1`; its `compositionDigest` cannot change during the
AgentRun.

Every provider usage field is an unsigned integer or null. A record may contain
only the fields the provider actually reported. `totalTokens`, when present,
cannot be less than `inputTokens`. Cache fields are evidence only when supplied
by the provider; zero or null is not proof of a cache hit.

### Evidence, source associations, and artifacts

All SHA-256 fields use `sha256:` plus 64 lowercase hexadecimal characters.
`external_evidence_ref` identifies captured bytes and their source locator; it
does not inline those bytes.

A source association binds an admitted input and immutable source revision to a
successful tool call. Its fields are `associationId`, `inputRef`,
`sourceIdentity`, `sourceToolCallId`, `sourceToolName`, and optional `range`.
`sourceIdentity` contains an opaque `sourceRef`, a Host-defined `revision`, and
`sha256`. Identity strings use NFC normalization and have no outer whitespace.
`sourceRef` contains no path separators. `range`, when present, contains an
inclusive one-based `startLine` and `endLine`.

The source tool call must exist, match the same turn and AgentRun, have the
declared tool name, and have a successful result. Repeated tool facts for the
same `associationId` retain the original association when their source identity
and range agree. Conflicting identities fail.

Application services own material categories, document page, region and table
locators, citation eligibility, and presentation metadata. Their projections
join product records to the generic source association. Existing persisted
product citation records require application-owned reconstruction before strict
Core parsing.

An artifact publication follows a successful source tool call. `publicationId`
is `pub_` plus 64 lowercase hexadecimal characters; `artifactRef` starts with
`artifact:`; `filename` is a basename of at most 255 bytes; `sizeBytes` is at
most 64 MiB. The publication digest describes the artifact bytes and is later
bound into the sealed assistant message through `artifactRefs`.

### Compaction, checkpoints, file facts, and tombstones

Compaction is additive. It records a summary and the first message retained
after the compacted prefix; `firstKeptMessageId` is a non-empty string or null.
It does not delete the underlying events and must preserve atomic tool groups.

Manual compaction also commits `contextObservations`, the resulting active model
messages and image source references. Recovery uses the latest committed main
request or manual compaction context, then applies subsequent input and tool
facts. The host commits this context before returning a successful compaction
response. Automatic compaction records its context through the consuming main
request.
The host rejects a manual context commit when the Session advances during
summary production. Conditional snapshot writes preserve a newer cache after
the authoritative commit.

A checkpoint reference never embeds a checkpoint, snapshot, message list, or
state object. `kind` is `wait` or `recovery`; `status` is `paused_question`,
`waiting`, or `committed`. Its digest and byte length bind the external
checkpoint object.

`file_fact.schema` is exactly `file_mutation_pre_apply_fact_v1`, and operation
is `create`, `overwrite`, or `update`. `path` and optional `targetPath` are
opaque ExecutionHost identities. Core does not infer Host-private namespaces.
Optional hashes and counters are null or valid values; the nested `sessionId`
equals the record Session.

A tombstone names existing event IDs to omit from the active projection. The
original records remain append-only. Tombstones are processed before ordinary
reduction, cannot target other tombstones, and cannot create ambiguous rewrite
history.

## AgentRun terminal contract

Exactly one terminal record ends an AgentRun:

- `agent_run_completed` maps to completed and requires one sealed `done`
  assistant message;
- `agent_run_failed` maps to failed and may have no assistant or a sealed
  `done`/`error` assistant;
- `agent_run_interrupted` maps to interrupted and follows the same assistant
  rule. Its `reasonType` is `cancelled`, `stopped`, `shutdown`, or
  `provider_interrupted`.

No Execution may remain active when the terminal record commits. Once a
terminal record is durable, clients remove all active process rows for that
AgentRun; a presentation-only "run stopped" message is not a Session fact.

## Stream projections

The Local Runtime delivers two wrappers through `session/update`.

A live item is:

```json
{
  "type": "runtime_event",
  "event": {
    "id": "runtime:ModelTextDelta:...",
    "version": "v1",
    "type": "ModelTextDelta",
    "at": 1,
    "sessionId": "session-id",
    "turnId": "turn-id",
    "taskId": "agent-run-or-operation-id",
    "parentTaskId": "turn-id",
    "status": "running",
    "visibility": "user",
    "processState": "thinking",
    "payload": {},
    "meta": {"source": "core.agent_runtime"}
  }
}
```

A durable replay item is:

```json
{
  "type": "session_event",
  "agentRunId": "agent-run-id",
  "cursor": "0",
  "event": {
    "id": "durable-event-id",
    "version": "v1",
    "type": "UserMessage",
    "at": 1,
    "sessionId": "session-id",
    "turnId": "turn-id",
    "taskId": "agent-run-id",
    "parentTaskId": "turn-id",
    "status": "done",
    "visibility": "internal",
    "payload": {},
    "meta": {"source": "core.session_log", "durable": true}
  }
}
```

`RuntimeEventProjection` is strict. `version` is `v1`; `payload` and `meta` are
objects; `visibility` is `user` or `internal`. The complete allowed event-type
set is owned by `packages/core/src/runtime/event.rs`.

The decimal `session_event.cursor` is the stable zero-based position assigned
while projecting an AgentRun's durable facts. It is not the Session record
`sequence`. Transcript readers do not page these raw projections: they read the
versioned `transcript.page.v1` display model and then apply
`transcript.patch_set.v1` revisions. Active, uncommitted model text is recovered
separately from the bounded live-text journal snapshot.

Durable events are idempotent by `event.id`. Reconnect may replay an event a
client already saw. Clients retain facts by identity and order; equal text in
two different durable events remains two facts.

## Live text and supersession

`ModelTextDelta` and `ModelTextReplace` are transient. The Local Runtime batches
them and journals their append/replace operations under the exact
`(sessionId, turnId, agentRunId)` identity so an interrupted process can recover
already produced text. The journal is a recovery mechanism, not Session
history and not an additional replay source.

When `assistant_message` commits, its durable `Final` projection supersedes all
live text for the same identity. Adding the final event and removing the live
projection is one logical client state transition. A delayed live event for an
already sealed identity is ignored. Text equality is never the supersession
key.

On an interrupted run, non-empty recovered live text may be sealed as an
`assistant_message` with `status: error` before the interrupted terminal record
commits. A corrupt live-text journal is isolated and reported; it must not stop
recovery of healthy AgentRuns.

Other live Runtime events describe current process state. A committed
`phase_event`, tool record, final assistant message, or terminal AgentRun record
becomes the durable fact for its corresponding operation. Presentation state
such as expanded tools, scroll tracking, and elapsed timers stays in the
client; it is not written as Session truth.

## Change policy

This is one strict v1 contract. A change to the manifest, event envelope,
payload fields, nested public types, projection mapping, or reduction rules
updates Core, exact fixtures, this reference, and the release gate together.
Old record names, optional compatibility aliases, and unknown fields are not
accepted.
