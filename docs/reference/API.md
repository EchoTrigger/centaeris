# Public API index

> Historical reference for [revision c306564a](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/docs/reference/API.md).
> For current setup and contracts, use the [Workspace documentation](../README.md).

This page maps public contracts to their implementation and focused reference.
It does not duplicate every schema. The clean-slate release supports one v1
shape; unknown schemas, identities, and fields fail loudly.

Core constants and contract implementations are the source of truth for runtime semantics. Start audits at:

- `packages/core/src/runtime.rs` and `packages/core/src/runtime/contracts.rs` for the Core protocol and runtime contracts;
- `packages/core/src/session.rs` and `packages/core/src/session/wire.rs` for session events and manifests;
- `packages/core/src/runtime/event.rs` for runtime events;
- `packages/core/src/runtime/driver.rs` (re-exported by `runtime.rs`) and
  `packages/core/src/session/host_event_input.rs` and
  `packages/core/src/session/turn_input.rs` for Rust initial and active input
  APIs; see [Session input rules](SessionEvents.md#metadata-and-message-rules);
- `packages/core/src/extension/` for extension contracts;
- `packages/core/src/tool/` for model-visible tool contracts.

Execution contracts are exported from `centaeris_core::execution`:
`policy.rs` defines `ExecutionPolicy`, `FileSystemPolicy`, and `NetworkPolicy`;
`process.rs` defines `ExecutionCommandRequest`, `ExecutionError`,
`ExecutionProcessOutput`, `ExecutionAttempt`, and `ExecutionPolicySummary`.
`ExecutionHostRunner` continues to own the command/file dispatch boundary.
Concrete isolation backends are Host implementation details.

Host status reports `policyEnforced`; process policy summaries report `enforced`.
Neither status nor process attempts/summaries accept `sandboxType`.
The Host failure categories distinguish `permissionDenied`, `policyUnavailable`,
and `hostUnavailable`; the corresponding durable tool error remains
`permission_denied`, `sandbox_unavailable`, or `host_unavailable`.
`sandbox_unavailable` is the existing generic isolation-failure category, not
a concrete backend identity. Its canonical spelling is retained because tool
execution receipts deserialize `ToolErrorInfo` during recovery.
Unknown cancellation outcomes preserve the existing recovery transition,
report `executed: null`, and set `toolError.retryable` to false.
The removed Rust module/type names and old `ExecutionHostFailureKind` value
`sandboxUnavailable` have no aliases. Execution policy field meanings are unchanged.

Stored result details remain historical JSON facts, not deserialized Host
command outputs; the enclosing receipt's typed tool error keeps its canonical
shape. This migration does not rewrite Session history or replay old tools.
New Host exchanges require the current strict shape; update Host
consumers with Core rather than mixing versions. See the
[execution contract decision](../architecture/ExecutionHostContract.md) for
ownership and the remaining local isolation migration.

`packages/cli/runtime/src/host_protocol.rs` owns the local Host protocol identity,
and `packages/cli/runtime/src/runtime_command_registry.rs` owns its method registry.
See [Runtime protocol](RuntimeProtocol.md) for the stable boundary and
[Session events](SessionEvents.md) for event projection.

JSON, event, host-protocol, and Electron bridge fields use exact `camelCase`. Built-in model tool names and model-visible parameter keys use canonical `lower_snake_case`. Storage identifiers remain storage-native.

`file_mutation_pre_apply_fact_v1.path` and its optional `targetPath` carry the exact opaque identities supplied by the `ExecutionHost`. Core validates the generic mutation schema, operation, hashes, Session identity, and execution owner without classifying Host-private namespaces.

## Contract families

| Contract | Source |
| --- | --- |
| Session manifests and events | `packages/core/src/session.rs`, `packages/core/src/session/wire.rs` |
| Runtime events and continuation | `packages/core/src/runtime/event.rs`, `packages/core/src/runtime/` |
| Built-in model tools | `packages/core/src/tool/` |
| Plugin, Skill, MCP, CLI, and Hook declarations | `packages/core/src/extension/` |
| Local Host protocol | `packages/cli/runtime/src/host_protocol.rs`, `packages/cli/runtime/src/runtime_command_registry.rs` |

## Model input images

`packages/core/src/model/prepared_prompt.rs` owns image inspection and limits:
10 MiB (10,485,760 bytes) and 100,000,000 pixels per image, with positive
dimensions and PNG/JPEG/WebP headers. Inspection does not fully decode pixels.
The local host accepts PNG only and reuses Core inspection before saving an
import; its per-message attachment count remains eight. `PreparedPromptV1`
binds `inputImages` to user-message placeholders. The `model_image_contract`
example generates checked-in fixtures consumed by Workspace contract tests.

## MCP contracts

`centaeris_mcp::HttpMcpClient` is a plugin-independent HTTP client for host-owned
registrations. It reuses protocol negotiation, bounded discovery/response parsing,
and result projection. Hosts supply credentials and connection-scoped `x-` headers;
model tool arguments must not configure headers. It does not fabricate plugin
activation or citation facts, follow redirects, or retry ambiguous tool calls.
The host owns catalog freezing, credential refresh, registration and cancellation.
`tool::layer::MODEL_TOOL_RESULT_MAX_BYTES` exposes Core's existing inline-result
budget so adapters can reject oversized results before capture without duplicating
the numeric limit. Neither API contains platform material semantics.

The declaration remains `mcp_servers_v1` and explicitly selects pinned tools
(`tools` plus `modelContractDigest`) or `toolDiscovery` (package-owned
`namePrefix`, `concurrencySafe`, and `scopes`). The modes cannot be combined.
Pinned contracts retain their lazy exact-discovery check. Dynamic directories
are discovered before activation starts, cached, and refreshed at model-request
boundaries after a change notification, reconnect or upstream contract rejection.
Core validates the directory and freezes each request's executable contracts.
Upstream metadata never controls package scopes or concurrency; stale calls are
rejected without argument rewriting or automatic business replay. Delegated
packets freeze the exact contracts they were granted. See
[the package contract](SkillPackageSpec.md#mcp-declarations) for naming, limits
and discovery lifecycle.

The package-catalog publisher validates every declared MCP contract offline before emitting a catalog. Missing fields or stale model-contract digests block catalog generation; file digests alone do not establish a valid tool contract. Generic package resolution freezes resource identities without repeating MCP semantic validation; runtime MCP loading remains strict. Image builds must run the catalog check explicitly before copying release assets.

First-use diagnostics identify the provider and separate single-flight queue wait, initialize, and tools/list elapsed time. They never log bearer credentials or endpoint URLs.

Publishers can synchronize declarations from complete, authorized JSON-RPC `tools/list` response snapshots and check the result offline:

```powershell
cargo run --locked -p centaeris-cli-runtime --bin centaeris-mcp-contract -- --sync <declaration.json> <server-id>=<tools-list.json>
cargo run --locked -p centaeris-cli-runtime --bin centaeris-mcp-contract -- --check <declaration.json>
```

Supply one snapshot binding per declared server. Paginated or incomplete snapshots fail; synchronization preserves exact description text (including surrounding whitespace) and schema array order and writes atomically. Descriptions must contain non-whitespace text and are preserved verbatim for hashing and model presentation. Live discovery comparison ignores leading/trailing whitespace and differences between whitespace runs (including indentation and line endings), while requiring the same non-whitespace words in order. Missing descriptions, changed words, tool identities, and input schemas still fail. `--write` only recomputes digests for an already complete pinned declaration. For `toolDiscovery`, `--check` validates configuration and `--sync` validates snapshots without pinning their schemas.

Tool descriptions are limited to 4096 Unicode characters and 16384 UTF-8 bytes; each input schema is limited to 65536 serialized JSON bytes. MCP declarations and discovery responses are bounded to 4 MiB before decoding. Dynamic registration, activated MCP declarations, and the complete resolved tool catalog each enforce a 4 MiB cumulative serialized budget before accumulation or hashing. Oversized inputs fail explicitly without truncating contracts or changing digests. These byte budgets do not impose a message-count limit. Plugin resource hashing streams file bytes using the unchanged length-prefixed digest format.

## Model-request persistence and context

`GenerateResult.reasoning_content` carries provider display text, including
Responses summaries and Anthropic thinking text. It is not model history.
`GenerateResult.continuation_reasoning_content` carries only adapter-approved
plain-text continuation; Core uses this field when constructing assistant model
semantics. OpenAI-compatible adapters preserve their existing continuation
behavior. Provider signatures and opaque reasoning require their own contract
and are not inferred from display text. Adapters emit full current-attempt
`ModelClientStreamEvent::Reasoning` snapshots as text arrives. An empty snapshot
marks a retry boundary; Core seals the previous partial block as `interrupted`
and allocates a new request identity before forwarding the next attempt.

Core allocates `requestId` once before a model call. A successful main call with
nonblank display reasoning commits a `reasoning_block` before returning its
result for tool execution or finalization. Its exact payload is `blockId`,
`requestId`, `text`, and `status`; `blockId` is `reasoning:{requestId}`. The
record must reference a prior main request in the same turn and AgentRun.
The contract accepts sealed `done` or `interrupted` blocks; the completed-result
path emits `done`; failures and cancellation seal received text as `interrupted`.
Exact duplicate commits are idempotent;
conflicting seals and records after the run terminal fail. No duration is inferred.
Compaction requests do not produce display blocks, and these records never
reconstruct model context. Desktop projects them as `Reasoning` events; both
frontends restore their existing peer blocks from committed history. Core and
both frontends consume `packages/core/tests/fixtures/reasoning_block.json`.

Desktop coalesces body and reasoning into Core-projected `ModelSnapshot`
notifications with a monotonic `revision`. Its live journal retains text deltas;
`agent_run_stream_replay` returns `liveSnapshot` separately from durable `items`
and `nextCursor`. Subscriptions fetch this snapshot after connecting. Recovery
seals journaled reasoning through Core; a previously sealed block is not replaced
by stale live data. `live_reasoning.json` is the shared snapshot fixture.

Rust and hosted Python adapters consume the same synthetic protocol corpus at
`packages/core/tests/fixtures/model_reasoning.json`. It covers JSON completion,
stream completion, interruption, visible text separation, empty or opaque
reasoning, malformed text, and tool calls. Schema versions remain unchanged.

One `model_request_started` record owns the ordered observations for one request.
The Host expands its stored observation changes before handing the record to
Core or returning it in a model request query. The public `observations` field
remains an ordered array. The local `.jsonl` file contains the full Session
record history. The decoder reports missing bases and failed integrity checks.

Automatic prompt compaction is driven by token pressure, not message count; explicit manual compaction remains available. There is no message-count truncation or ceiling. Requests use the full active projection, including any compaction summary/replay prefix, which remains pinned until the next compaction. Compaction preserves atomic tool groups. Compaction failure must not silently discard history, and the hard token budget can reject an oversized request. Reusable-prefix measurements describe projection stability, not a guarantee of a provider's cache-hit rate. The protocol remains v1 with no compatibility aliases.

Hosted REST/SSE endpoints, database models, workspace authorization, concrete
package contents, and commercial extensions are intentionally outside this
public API.
