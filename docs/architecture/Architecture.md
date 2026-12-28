# Architecture

## Runtime ownership

`packages/core` is the only owner of runtime semantics. It defines sessions,
turns, model requests, tool execution, runtime events, checkpoints, context
projection, and continuation. Core does not depend on Electron, a terminal,
Docker, HTTP control planes, or a concrete database.

Hosts and adapters translate external systems into Core contracts:

| Package | Responsibility |
| --- | --- |
| `packages/sqlite` | Local `RuntimeStore` schema, transactions, and persistence |
| `packages/mcp` | Lazy MCP connection, discovery validation, and call translation |
| `packages/agent` | Rust Agent SDK, Session host interface and local execution adapters |
| `packages/cli/runtime` | In-process local Runtime and JSON-RPC transport |
| `packages/electron-shell` | Dormant window, renderer isolation and packaging infrastructure |
| `packages/cli` | Interactive terminal, Print, JSON and RPC mode entry points |
| `packages/ui` | Shared frontend primitives and theme foundations |
| `packages/visuals` | Shared inline visualization rendering |
| `packages/sdk` | Typed TypeScript Session RPC client |
| `packages/model-catalog` | Shared provider identities, model capabilities and configuration |
| `packages/model-client` | Implements Core's `ModelClient` using the gateway and a host-supplied transport |
| `packages/model-gateway` | Encodes a provider request, processes previews and validates one final result |
| `packages/model-http` | Shared bounded model HTTP and SSE transport |
| `packages/workspace/api` | Hosted identity, authorization, admission, and product facts |
| `packages/workspace/runtime` | Hosted Core composition, durable Job dispatch, lease fencing, and execution adapters |

[Ownership and invariants](../development/Invariants.md) links these boundaries
to their contracts and existing validation.

An adapter may translate identities, transport, storage, or process behavior. It
must not define a second prompt, tool loop, continuation state machine, or
Session truth.

Core associates successful tool calls with immutable source identities and
optional line ranges through `source_associated` records. Host input adapters
translate application identities into `runtime.declared_source.v1`,
`runtime.resolved_source.v1`, and `runtime.source_manifest.v1`. Application
services own material eligibility, document locators, citation projections,
and preview authorization.

Historical product citation records remain authoritative in their original
storage. Local and hosted storage readers reconstruct generic source records
for Core while retaining event identities, sequence positions, and original
document evidence. Local queued provider receipts advance transactionally
before their runtime store actor starts, retaining product evidence alongside
the generic facts.

## Session entry points

The local Rust Session API and RPC handler share admission, operation receipts,
Run controls and persistence. Native connections receive typed notifications;
RPC connections encode the same method and params as JSONL. The CLI owns
terminal and headless interaction and composes the app service in process.
A connection's lifetime is distinct from its service-owned Runs.

Hosted requests enter Django, which commits admission and authorization facts.
Workspace Runtime claims durable lifecycle Jobs under leases and composes Core
with platform authorization, PostgreSQL, and sandbox execution. The executor
runs environment tasks. The material Worker processes documents; it does not
schedule AgentRuns. See [hosted dispatch](../workspace/architecture/Architecture.md#run-lifecycle-dispatch).

## Tool concurrency ownership

Core's `ToolConcurrencyCoordinator` enforces tool capacity and serial-tool
exclusion. Hosts own `ToolConcurrencyRegistry` instances and inject resolved
coordinators into `AgentRuntime::new`. Equal scope strings share a budget only
within the same registry.

| Resource | Held by | Shared callers | Release boundary |
| --- | --- | --- | --- |
| Local registry | `RuntimeServerClientHub`, created by `run_server_with_business_owners` | Connections and background workers from that service | Last service handle, including its background `EventWriter` handles |
| Hosted registry | `HttpServerState`, created in Runtime Server `main` | Clones of that service's request state and dispatched execution steps | Last service/request/step handle |
| Local scope coordinator | Main/compaction `AgentRuntime` and subagent observer/worker runtimes | Same service and parent Session, including resumed Runs | Last runtime holding the coordinator |
| Hosted scope coordinator | `AgentRuntime`, retained `HostedRuntimeContext`, and its worker clones | Same service and source Session, including resumed execution steps and child Agents | Last executor/context clone; confirmed teardown removes the matching Run's retained context |
| Parallel tool permit | Spawned tool task | One parallel invocation | Released when the spawned task exits. The parent applies the result sink after joining that task. |
| Serial tool permit | Executor running the serial invocation | One serial invocation, including its result sink when present | Released when the serial invocation scope exits, after the result sink returns or as its error propagates. |

The local `EventWriter::tool_concurrency_for_session` resolves the budget from
its service. Main Runs and manual compaction supply their Session ID. Subagent
workers supply `parent_session_id`, checked against the persisted child binding;
the child's own Session ID does not select a new budget. New and resumed local
Runs both enter `run_session_agent_run` and use this same lookup.

Hosted `step` dispatch passes the service registry to `execute_agent_run`, which
uses the signed authorization's Session ID. It retains one coordinator clone in
`HostedRuntimeContext` and transfers another to `AgentRuntime`. Subagent runners
clone the retained coordinator instead of looking up a child Session budget.
When a later step replaces a retained context, its lookup happens first, so the
old context keeps the shared budget alive across replacement. Confirmed teardown
removes a retained context only when its Run identity matches; worker clones
already in flight keep their own references until they finish.

Registry entries are weak references. Expired entries are swept on the next
lookup; a live scope rejects conflicting normalized capacities. Disconnecting
a client or dropping a request does not terminate budgets held by executors.
Budgets are process-local transient coordination, with no persistent capacity
reservation to restore after restart. Core's `global_for_scope` constructor is
replaced by `registry.for_scope`; callers must hold a registry at their service
boundary and pass the returned coordinator explicitly.

## Request flow

1. A Host opens or creates a Session through the Local Runtime protocol.
2. The Local Runtime resolves the active model, working directory, extension
   activation, and `ExecutionHost` binding.
3. Core builds the model request from durable Session facts and the current
   request context.
4. Core validates and executes built-in or dynamic tools through the frozen
   execution and provider bindings.
5. Durable tool receipts, model output, continuation state, and terminal
   outcome are committed through the owning `SessionLogPort` or `RuntimeStore`
   adapter before Hosts publish their durable projections.
6. Clients render the same canonical events. They may differ in layout,
   but not in runtime meaning.

## Model prompt assembly

Core puts the fixed Harness first, followed by the default Agent Prompt or its
configured replacement. It appends any Host Instructions. The model receives
tool descriptions and schemas from the contracts registered for that request.

The CLI and TUI load project instructions from `AGENTS.md` through Core.
Workspace skips automatic loading. An explicit file read still follows the
workspace permissions. The skill catalog lists skills that the request can load through the
built-in `read` tool. Both enter the conversation as user-role context before the
input that anchors the request. Runtime supplies the working directory and shell
facts. With Host Instructions configured, Core includes those facts in the
system prefix. Otherwise it attaches them to the same conversation anchor.

Compaction summarizes conversation context. Core assembles the active Agent
Prompt for the next main request from configuration. Historical request
observations preserve the prompt that each request actually received.

## Model transport

Core owns model contracts, protocol adaptation and the existing retry budget.
The experimental local Rust client uses reqwest and Tokio directly. Model requests
have no process-wide concurrency cap, request-slot queue or shared supplier cooldown.
Session agent composition belongs to Agent scheduling; it does not limit model HTTP
requests made by other sessions, compaction or connectivity checks.

Transport errors retain typed categories. Request construction, invalid media types
and response-limit failures are terminal; transient failures use the configured
attempt budget. Retry-After applies only to the rejected logical request and is
captured as a deadline so passing it between layers does not restart the wait.
Encoded request text is shared across clones and sent without another full copy.
Dropping generation still cancels its transport future through the existing Core
cancellation path. Protocol adapters retain their tentative-output replacement and
validated-completion boundaries.


## Outbound HTTP product identity

The Local Runtime model HTTP client (JSON and SSE) and the MCP adapter's plugin
and host-owned HTTP clients send `User-Agent: centaeris/<version>` by default.
The version comes from their Cargo workspace package version, covered by the
product-version parity gate. Explicit model-provider request headers override
this default case-insensitively. The host-owned MCP client retains its existing
`x-`-only custom-header contract.

This identifies the sending software, not an authenticated user or the currently
attached local viewer. It does not change browser page requests, Runtime
wire contracts, or persistent records. Request-level loopback tests cover the
model JSON/SSE defaults and overrides, plus both MCP connection paths.

The Runtime sends the conversation ID in `x-opencode-session` for OpenCode Go
and `CommandCode-Session-Id` for Command Code GOAT. The ID stays stable across
runs, retries and compaction. Child runs use their own conversation ID.
Command Code requires a nonblank ID of up to 256 printable ASCII characters.
The transport applies the ID per request, even when conversations share a
connection. Jev decision requests use a separate transport without this header.
The Go catalog resolves omitted effort to explicit `high`, with `low`, `high`,
and `max` selectable and sent as `reasoning_effort`.

## Persistence

Local state lives below the user data root, which defaults to `~/.centaeris`.
SQLite owns indexed runtime state. Session JSONL and observation content remain
durable files with strict identities. The database adapter hydrates
storage-private content before Core decodes it; private storage references do
not become public Session events.

Core compiles without SQLite. SQLite integration and fault-injection tests live
with `runtime_sqlite`; private Core tests use narrow fakes.

## Execution

The Local Runtime executes against the user's selected working directory.
`ExecutionHost` file identities are opaque to Core. Hosts enforce their own
platform process boundary and translate results back into canonical tool
receipts. On Windows, the CLI runs its local Runtime natively and executes
host commands through Git for Windows Bash; Linux and macOS run the same Runtime
natively. The local Host claims no OS sandbox and reports that policy is not
enforced.

Core's execution policy and process contracts are independent of concrete
isolation backends. Hosts report whether policy is enforced and explicit error
categories. The [ExecutionHost contract](ExecutionHostContract.md) records the
current native local Host and the macOS Runtime CI results.

Process shutdown follows the runtime lifecycle. CLI AgentRuns
belong to the `cet` process, which drains its runtime on exit. Explicit cancel
and shutdown use Core interruption semantics.

The local Runtime owns process sessions and the native `process_*` dynamic tools. The Agent adapter persists admission
intent, provenance and bounded completion/output records. Its completion worker
uses normal idempotent Session run admission after the Session becomes idle;
cancelled/failed origins do not auto-resume. Internal admission shares client-run
Session leases, deletion fences and shutdown exclusion, while client connections
remain observers. This adds no second Core execution loop or Core wire schema.
See [process completion delivery](../reference/RuntimeProtocol.md#agent-background-commands-and-completion-delivery).

## Extensions

Plugins and Skills are runtime files, not source dependencies. A request freezes
one resolved activation before the model sees contributed Skills, CLI paths,
MCP tools, or Hooks. Core owns their composition and execution semantics; the
package does not receive a second Agent loop.

This repository contains local and hosted product components. packages/core
owns host-agnostic contracts and runtime semantics; packages/workspace/api owns hosted
control-plane facts, and packages/workspace/runtime adapts those contracts. Private
plugins, credentials, customer data and local deployment configuration remain external.

## Local Git workbench protocol

The local Runtime exposes `workspace_git_review_get`,
`workspace_git_review_diff_get`, `workspace_git_stage` and `workspace_git_unstage`
Host-surface commands. `workspace_git_commit` remains available at the Host boundary;
Git/gh agent operations are the primary commit workflow. System Git owns repository semantics; Core has no Git workbench
state. The Runtime adapter uses argument arrays and literal pathspecs, parses
NUL-delimited porcelain v2 status, and displays index and working-tree diffs separately.
Review operates on a selected repository root, including linked worktree roots;
opening a subdirectory asks the user to select the root rather than silently
changing the scope of a commit.

Writes carry the reviewed HEAD and a digest of `ls-files --stage -z`. The adapter
rejects an already-stale HEAD/index, serializes its own operations per canonical
worktree root, and runs Git outside the Runtime host-state mutex. This is an
optimistic preflight check, not an atomic fence against external Git processes.
Staging takes the current working file; it does not promise to stage the exact
bytes of an earlier diff. Refresh is explicit and every completed write is
followed by a fresh read. Conflicts and unfinished merge/rebase/cherry-pick/revert
operations require Git CLI resolution before a Host commit.

Commit messages go to `git commit --file=-` through stdin. User identity, hooks,
and signing remain Git-owned; no hook bypass or automatic write retry is added.
Each Git process has a 15-second bound and 1 MiB output capture limit. Incomplete
status/index output is rejected; diff output may be explicitly truncated. A hook
failure, timeout or lost response can leave an uncertain outcome. Callers must
reconcile before retrying.
This feature does not provide durable command receipts or exactly-once commits.
Successful Host commit responses include the resulting HEAD, checked against the expected parent;
external processes can still race this observation.

The shared `packages/cli/runtime/src/generated/workspace-git-samples.json` fixture is
checked against Rust serialization and strict request decoding. Real temporary-repository tests cover partial staging, unborn HEAD,
renames, literal paths, conflicts, hooks, and stale review rejection.

### Review view sources

`workspace_git_view_get` is an additive read endpoint for `unstaged`, `staged`
and `branch` views. It returns per-file numstat values (`null` for unavailable or
binary counts), rename identities and an optional requested file diff. Unstaged
also lists untracked and conflicted files without inventing textual diff statistics.
Branch compares the merge base of the chosen reference and HEAD against HEAD;
uncommitted edits are excluded. The base can be entered explicitly. Default
selection uses origin's symbolic HEAD, then origin/main, origin/master, main or
master when resolvable. No remote fetch is performed. There is no last-turn view:
the current application has no authoritative per-turn Git checkpoint for it.

Review presents collapsible file rows, a path filter, current-diff line search,
copy-path/open-file actions and a file menu for staging. It reads only the expanded
file diff, rejects late results after selection changes, and refreshes on window
focus/visibility return or every 60 seconds while the view is visible. Explicit
refresh remains available. All data is a live Git read, not an atomic worktree
snapshot. Git's machine stdout is captured as UTF-8 bytes without the general
process-output encoding heuristic; execution-host display decoding is unchanged.

## Local Host automation

OpenSSH command adaptation and persistent local schedules live in Runtime Host.
The scheduler uses ordinary idempotent Session/AgentRun admission; clocks and
plan storage do not enter Core. The CLI shares Host methods and Agent
tools. See [Local automation](../reference/LocalAutomation.md) for lifecycle,
command syntax, recovery boundaries and local-only limitations.

### Session catalog read boundary

The local Runtime owns a derived SQLite Session catalog at
`runtime/session-catalog.sqlite3`. Self-contained Session JSONL holds the
authoritative records, including ordered model observations. Catalog queries return metadata and run summaries without
hydrating unrelated history. Before mutating a source, the Runtime durably queues
its catalog repair; index publication occurs after source projection under the
Session log lock. The first import is resumable and ordinary reopen uses the saved
index. Warm dirty-source repair uses the existing Core incremental reducer state;
cold cache misses and rewrites reconstruct the affected source.

The Host adds `session/catalog` for bounded pages and revision-based discovery,
and deletion responses enumerate the actual deleted Session identities. Core
reducers, public Session records and the Runtime protocol remain unchanged.
Reducer checkpoints are bounded, disposable memory; full runtime-snapshot recovery
still reconstructs the selected Session from its authoritative records.
See [persistence acceptance](../eval/PersistenceAcceptance.md) for reconstruction,
maintenance boundaries and source-read regression tests.
