# Hosted model gateway boundary

Hosted Runtime resolves the provider bound to the Run's model configuration.
For OpenAI Responses, Chat Completions and Anthropic Messages, Core builds
the request and Runtime sends it to the provider. Django controls admission,
credential selection and revocation. Only the local model fixture uses
the Django model execution endpoint.

Django binds the provider template and conversation ID to the grant.
Command Code GOAT receives `CommandCode-Session-Id`. OpenCode Go receives
`x-opencode-session` and the Workspace User-Agent. A child uses the conversation
in its persisted job binding, including follow-ups after parent completion.
Runtime checks the child's execution lease before dispatch.

At each lifecycle execution lease, Runtime requests a model grant from Django.
The request proves Runtime signing-key possession and binds the Run, lease and
provider. Django seals the matching bearer and route to that request using
AES-256-GCM with a key derived from the shared Runtime signing key. Runtime
retains the bearer in the scoped model client and compares the current
PostgreSQL authority witness immediately before each provider dispatch, including
retries. A stale grant or lease rejects the selected route. The provider must use
HTTPS with a certificate trusted by Runtime. Redirects are disabled.

The direct route reuses Core's protocol adapters and the bounded Rust HTTP
transport. It writes sanitized per-attempt ModelRunLog outcomes, including token
usage and cancellation, without calling the Django model execution endpoint.
If the connection drops before a result, the log records
`model_provider_outcome_unknown`. The outer Runtime loop owns retries for both
routes. The native adapter has no additional retry budget.

A rejected grant stops dispatch. Runtime never retries that request through
Django. Provider diagnostics and session title generation use separate
application operations and keep their SDK clients.

Supplier-account concurrency, request/token quotas and shared cooldown belong
to the model gateway or upstream operator. Django does not maintain account
slots, quota advisory locks, shared cooldown records or a polling queue for
provider admission. Gateways must count streaming attempts until their streams
close; an RPM limit alone is not a concurrent-request limit. Direct-provider
deployments must supply their own upstream quota policy.

Application resource protection remains independent: Run admission and Runtime
execution/residency limits, HTTP capacity, PostgreSQL pools, upload occupancy
and storage stream lanes retain their existing contracts. Removing supplier
quotas does not make these controls account-wide model quotas or a complete
global limit on every model endpoint. API workers/connections and gateway
ingress limits must also fit the deployment's memory and connection capacity.

Application SDK clients retain `max_retries=0` and the configured provider timeout. A
cancelled synchronous call is rejected before provider dispatch; streaming
cancellation closes its provider iterator/client and records cancellation.
Ordinary ORM leases are returned before network waits, while caller-owned
transactions remain intact. This does not promise immediate interruption of an
already-running synchronous SDK request; it remains bounded by its timeout.

Runtime handles provider failures and retry advice in the model loop.
A retry must pass the same authorization checks as the initial request.

Connection failures, lost responses (`model_provider_outcome_unknown`) and
retryable provider errors share one budget per model step. The default is five
retries after the initial request, at most six attempts in total. Runtime
rechecks dispatch authority and resends the prepared prompt with completed tool
results. It clears partial streaming output before retrying and does not replay
the tools. If the provider already processed a lost request, it may charge again.
An explicit terminal failure frame keeps its own retry classification.
Closing the browser ends the subscription. The backend Run continues.

For JSON and SSE failures, the API can include an optional `providerMessage`
from the provider's structured error. It masks the configured key, filters
credential patterns and limits the text to 1,024 characters including an
ellipsis when truncated. Runtime applies a display check before saving the
last failure in the session. Model request logs keep the reason code and
attempt metadata without the display text. The optional native route extracts
structured errors directly and applies the same Runtime check.

Web renders this text literally in its original language. A provider HTTP
error code precedes the text when available. A successful stream can carry an
error event without an HTTP error code. Neither the internal gateway's 502
nor the stream's 200 supplies a provider status. Missing or filtered text
uses the localized reason. Retry decisions depend on the classified failure
and status, never on words in the message.

The local Rust transport has no model concurrency admission. Local and hosted
endpoints remain independently configured; a common gateway is not required.

Retained transcript failures keep their original diagnostic codes. Retired
quota reasons use the generic failure label rather than instructing operators
to configure the removed quota domain. Runtime no longer gives those reasons a
quota-specific classification; they retain the nonretryable unknown-error path.

Migration `0013_remove_model_quota_domain` removes the credential binding and
obsolete quota table, preserving credentials (including encrypted secrets and
versions), model configuration and host-capacity records. Historical migrations
remain unchanged. Stop intake and drain model calls before applying the forward
migration and switching API binaries; old binaries require the removed schema.
Reversing the migration recreates an empty quota table and null bindings, not
the discarded account policy. Restoring old behavior requires a backup or
explicit operator configuration; a schema rollback alone is insufficient.

`test_model_gateway.py` covers credentials without quota configuration, upstream
failure metadata, no local retry/cooldown and pre-dispatch cancellation.
`test_model_database_leases.py` exercises real HTTPS calls and disconnects with
a one-connection ordinary pool. The migration test upgrades populated legacy
credentials and verifies retained models and upload occupancy.

The existing Python SDKs remain the hosted protocol implementation, with SDK
retries disabled. Runtime bounds SSE API response-header waiting using the model
request timeout and SSE reads use the existing stream-idle budget. The API/SDK
continues to own the upstream call timeout. Runtime does not impose a shorter
independent total deadline on synchronous JSON proxy calls. Cancellation retains stream ownership
and close behavior. Update Runtime before enabling API responses with
`retryAfter` or `providerMessage`. Strict older decoders reject unknown fields.

Runtime observations distinguish `modelResponseHeaders`, `modelFirstEvent`,
`modelFirstText` and `modelHttp`. Proxy attempt counts describe calls to API,
not a proven count of supplier dispatches after ambiguous network failures.

After a result arrives, an idle timeout or read error ends reading. Runtime
validates the received text, payload and tool calls without resending the request.
When the latest Run ends with a transient model failure, Web offers a retry
button. It submits a new message (`继续`) in the same session and leaves the
composer draft and pending attachments untouched.

## Workspace token quotas

Django checks these limits when a caller uses `reserve_model_attempt`.
The current Runtime sends requests without this step. Saving a rule alone
does not limit live traffic or grant model access.

A Workspace owner or administrator can supply one UTF-8 JSON object to
the management command. The command returns the rule's `quotaId`.

```sh
python manage.py configure_model_quota --workspace-id "$WORKSPACE_ID" --actor-id "$USER_ID" < quota.json
```

For a group to share one million provider tokens over the preceding five
hours, replace `group_example` with its IAM group ID in `quota.json`.

```json
{
  "groupId": "group_example",
  "scope": "shared",
  "limit": 1000000,
  "windowKind": "rolling",
  "durationSeconds": 18000
}
```

Use `"scope": "member"` for separate limits per group member. For one user,
replace `groupId` with a numeric `userId` and use `member`. The optional
`familyId` selects a model family across revisions.

| Window | Boundaries |
| --- | --- |
| `rolling` | Look back `durationSeconds` from admission. Exclude the exact left boundary. |
| `fixed` | Use consecutive periods of `durationSeconds` aligned to `anchorAt`. |
| `day`, `week`, `month` | Reset at `resetMinute` minutes past midnight in `timeZone`, default UTC. Weekly `resetDay` runs from Monday (1) to Sunday (7). Monthly resets use the last day if the selected day exceeds the month length. |

For the same window and model scope, a user rule takes priority over group
rules. Group rules take priority over the all-members default. The lowest
limit wins a tie. Every other window, applicable model scope, and shared
pool must also allow the request.

To adjust a rule, pass its `quotaId` as `id` with the new `limit`. To change
it temporarily, send `id`, `temporaryLimit`, `temporaryFrom`, and
`temporaryUntil` together. Use timestamps with explicit offsets. The base
limit resumes at `temporaryUntil`. Neither change resets usage.

Admission reserves the estimate in `ModelRunLog` before the caller can send.
One request can cross the limit. Further requests stop while the balance is
exhausted. A reported total, including zero, replaces the estimate. A
confirmed unsent request releases it. An unknown total keeps the estimate
in each applicable window until settlement or expiry. A group change or
session deletion leaves the original shared charges in place.
