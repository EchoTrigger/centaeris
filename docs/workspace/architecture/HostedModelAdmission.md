# Hosted model gateway boundary

Hosted Runtime resolves the provider bound to the Run's model configuration.
For OpenAI Responses, Chat Completions and Anthropic Messages, the shared Rust
model gateway builds the request. Runtime checks the grant and sends it to
the provider. Django controls admission,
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

The direct route uses the shared model client and bounded HTTP transport. It writes sanitized per-attempt ModelRunLog outcomes, including token
usage and cancellation, without calling the Django model execution endpoint.
If the connection drops before a result, the log records
`model_provider_outcome_unknown`. The outer Runtime loop owns retries for both
routes. The native adapter has no additional retry budget.

The hosted retry loop binds the signed organization, workspace, user, Run
and model configuration to each attempt. A durable Core request and the
attempt ordinal identify a dispatch within its Run and child job. Calls
without a durable ID can use a local nonce only when no quota applies.
PostgreSQL stores the ID and body fingerprint at admission. A second process
cannot dispatch the same attempt or reuse its ID with different bytes.

The attempt ID keys the ModelRunLog row. Runtime records the initiating user,
workspace and admission time. Older receipts keep those fields empty. Cache
creation and reasoning counts never increase the provider's reported total.
Repeating the same receipt succeeds.
A different Run, model, user, status, diagnostic or known counter causes a
conflict. A missing count differs from zero. A later receipt may fill missing
counts if it preserves all known values and supplies a missing total.
The host retries a storage outage once, delivering only the receipt.
An unacknowledged receipt can leave the original reservation in place.

A rejected grant stops dispatch. Runtime never retries that request through
Django. Provider diagnostics and session title generation use separate
application operations and keep their SDK clients.

## Member and shared quotas

An owner or administrator can configure a limit for one user, each member
of a group, or a group as a whole. Use the existing IAM group ID for a
managed group, manual group or the all-members group. The member view
deduplicates manual and synchronized membership. Access to the model remains
a separate requirement. Local CLI requests do not consult Workspace quotas.

Run the following in the Workspace API environment. The command reads one
UTF-8 JSON object and returns the rule's `quotaId`.

```sh
python manage.py configure_model_quota --workspace-id "$WORKSPACE_ID" --actor-id "$USER_ID" < quota.json
```

This rule gives each group member 1,000,000 tokens over the preceding five hours.

```json
{
  "groupId": "group_example",
  "scope": "member",
  "limit": 1000000,
  "windowKind": "rolling",
  "durationSeconds": 18000
}
```

Use `"scope": "shared"` with a group for one common budget. To set an
individual override, use `"scope": "member"` and provide the numeric
`userId` in place of `groupId`. An optional `familyId` restricts the rule to
one Workspace model family across revisions. Limits are nonnegative integers
in provider tokens. A zero limit stops new calls.

| Window | Fields and reset behavior |
| --- | --- |
| `rolling` | `durationSeconds` looks back from each admission and excludes the exact left boundary. |
| `fixed` | `durationSeconds` and `anchorAt` define consecutive periods starting at the anchor or an integral offset from it. |
| `day`, `week`, `month` | `timeZone` defaults to UTC. `resetMinute` counts minutes since local midnight. Weekly `resetDay` runs from Monday (1) to Sunday (7). A monthly day beyond month end uses the last day of that month. |

For the same family selection and window, a user's rule takes
priority over a group rule, then the all-members default. The strictest of
equally specific rules applies. A group restored during an older Run cannot
raise its allowance through restored access. Every other window, matching
family scope and shared pool must also permit the call. A user's earlier
attempts in the window count toward a newly selected personal rule. Shared
pools only count attempts that named that pool at dispatch.

### Adjusting a limit

Send the existing ID and the fields to change. This example raises the limit
temporarily. At the end instant the current base limit applies automatically,
with the same consumption history.

```json
{
  "id": "quota_example",
  "temporaryLimit": 1500000,
  "temporaryFrom": "2027-01-04T09:00:00+08:00",
  "temporaryUntil": "2027-01-04T18:00:00+08:00"
}
```

Send all three temporary fields as null to cancel the adjustment. You can
change `limit`, `enabled` and `validUntil` independently. Set `validFrom` on
creation. Each interval includes its start and excludes its end. Timestamps
require an offset. Changing a rule's target or window requires a
different rule. Repeating a create for an existing combination fails.

### Admission and settlement

Runtime locks the Workspace against quota edits, then locks the initiating
membership and matching shared rules in ID order. It rechecks authorization
and current limits after waiting. On success the transaction inserts one
`pending` attempt and releases the locks before contacting the provider.
A retry that reaches the provider has its own attempt under the same user.

The check compares usage and outstanding reservations against each limit
before adding the new attempt. If any budget is already exhausted, the
provider receives no request. An admitted call can cross the threshold.
For example, when 900,000 tokens are reserved against a 1,000,000 token
limit, a call estimated at 150,000 tokens can still start. Further calls
stop until settlement or window expiry frees enough capacity.

Runtime reserves the estimated context plus the configured output allowance.
A complete token total replaces the estimate, including an explicit zero
or a total from a failed attempt. For OpenAI protocols the gateway keeps
the reported input, output and total even when the first two do not add
up to the third. For Anthropic Messages it sums the protocol's disjoint
ordinary input, cache creation, cache read and output counts once.

When the gateway cannot determine a total, the reservation stands until
a consistent receipt supplies one or the window expires. A confirmed
non-send or unmetered rejection releases the reservation. When an applicable receipt has neither a total nor an
estimate, Runtime stops new calls with `model_quota_unavailable`.
An exhausted limit returns `model_quota_exhausted`. Neither denial
triggers an automatic retry.

Deleting an API Run removes its diagnostics and request fingerprint. Its
numeric receipt survives through the remaining applicable windows. Cleanup
rechecks due rows in batches. Window expiry stops counting a receipt even
if physical cleanup runs later.

Apply `0111_workspace_model_quotas` before switching Runtime. It follows the
usage attribution migration on the IAM baseline. Existing attributed receipts
count toward personal limits.
Earlier shared membership cannot be reconstructed from today's IAM state.

## Supplier limits and retries

Supplier-account concurrency, request/token quotas and shared cooldown belong
to the model gateway or upstream operator. Django does not maintain supplier-account
slots, shared cooldown records or a polling queue for provider admission. Gateways must count streaming attempts until their streams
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

Each model step has a finite host retry budget. Only a proven pre-send
connection failure or explicit provider rate-limit rejection can qualify.
Runtime stops if the attempt produced output or usage, if the wait would
exhaust the deadline, or if the dispatch is no longer authorized. A lost
response (`model_provider_outcome_unknown`), timeout, generic server error or
partial stream can represent a processed request. Runtime preserves the
observed usage and ends that generation without resending the prompt.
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
supplier-account quota errors use the generic failure label and retain the
nonretryable unknown-error path.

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

The remaining Python SDK paths disable SDK retries. Runtime bounds SSE API
response-header waiting using the model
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
