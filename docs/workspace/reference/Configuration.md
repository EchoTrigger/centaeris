# Configuration

Copy `.env.example` to `.env` for local development. Empty required secrets
fail at startup; the example file intentionally contains no usable secret.

Ordinary multipart upload envelopes, shared temporary spool bytes and concurrent upload slots
also require explicit deployment values; `.env.example` leaves them blank.
See [Upload and temporary-space limits](../operations/Uploads.md) for the four
inputs, physical volume requirements and verified offline recovery procedure.
The API upload pool excludes JSON/control requests and the exact internal signed
snapshot paths; their original transport and authorization remain unchanged.

## Required secrets

| Variable | Purpose |
| --- | --- |
| `DJANGO_SECRET_KEY` | Django signing and security state |
| `INTERNAL_API_TOKEN` | API-to-Runtime and worker internal authentication |
| `AGENT_RUN_AUTHORIZATION_SIGNING_KEY` | Immutable AgentRun authorization signatures |
| `CREDENTIAL_ENCRYPTION_KEY` | Encryption of stored model and MCP credentials |
| `POSTGRES_PASSWORD` | PostgreSQL service authentication |
| `BOOTSTRAP_SUPERADMIN_PASSWORD` | Initial administrator bootstrap |

Do not reuse these values across environments. They must not enter Git, image
layers, browser responses, Session logs, Plugin packages, or test artifacts.

## Browser login

Workspace uses Django database sessions and a persistent, HTTP-only,
SameSite=Lax cookie. The browser can retain the cookie for up to 400 days
after renewal. Closing the browser does not end the session. Clearing site
data or losing the browser profile can remove the cookie earlier.

[Browser login sessions](#browser-login-sessions) have separate server
deadlines for password and external sign-in. Logout, credential deletion,
account deactivation and password changes or resets can end access earlier.
Browser sessions do not determine business application grant expiry or the
lifetime of Agents and accepted work.

Migration `0102_retire_login_proofs` removes three unused proof columns.
Stop the previous API and workers before migrating. Start all processes
on the same revision. Existing login IDs and session deadlines are preserved.

## Workspace Sessions and Runs

Each interactive Session belongs to one user and one Workspace. A project groups
that owner's Sessions within the Workspace. Session history, files, child work,
and receipts stay within their ownership scope. Archiving keeps the Session and
its history. Deleting an interactive Session requests permanent purge. Trash
retention applies to soft-deleted Sessions. See
[data and recovery](../operations/Data.md#session-ownership-migration).

Users select a Workspace model and can select its thinking mode for the next
submitted Run. Each accepted Run freezes those choices. The Run's signed
authorization supplies its allowed capabilities. Ordinary native Runs inherit
the Workspace's enabled Plugins and freeze the activation in that authorization.
Workspace-scoped MCP credentials resolve within the same Workspace against
current enablement and credential bindings.

Before an upgrade that changes the resource contract, follow the writer and Run
drain procedure in [Sandbox execution profile](#sandbox-execution-profile).

## Agent prompt

Set `CENTAERIS_AGENT_PROMPT` in `.env` for Compose, or in the API process
environment, to replace the default Agent Prompt for newly accepted Runs. The
setting applies to Workspace conversations. Leave it
empty for the built-in prompt. The API normalizes line endings and Unicode,
trims outer whitespace, and accepts up to 16,000 Unicode characters.

The API stores the selected text in the existing `AgentRun.agent_instructions`
snapshot and sends it as `sessionInstructions` to Runtime. An operation retry
uses the snapshot it accepted. A nonempty snapshot supplies the replacement and
an empty snapshot selects the default. A new Run in the same Session can use
updated deployment configuration.

On upgrade, a Run that already committed a request with a released Harness-only
prompt continues with that recorded system prompt and its saved instructions.
Runs that have yet to send a model request use the current assembly. Existing
Run snapshots and request records require no database rewrite.

## External sign-in

Use `SSO_PROVIDERS_JSON` for providers defined by the deployment. The default
empty array adds no providers. Platform administrators can enable or disable
these providers. Edit their settings in the deployment configuration.

### Choose the sign-in protocol

Use one sign-in method per identity namespace. In **Settings → Platform →
Single sign-on**, select **Add sign-in method**, choose the protocol and
select the matching deployment reference. Register the displayed callback
with the provider. Keep password sign-in available while testing.

| Protocol | Fields in a named deployment reference | Additional settings on the form |
| --- | --- | --- |
| OpenID Connect | `protocol: "oidc"`, `issuer`, `clientId`, `clientSecret`, optional `trustedOrigins` | Include `openid` in the scope. The default is `openid profile`. The subject is `sub`. |
| SAML 2.0 | `protocol: "saml"`, `idpEntityId`, `ssoUrl`, `idpCertificates`, optional `sloUrl` and SP key pair | Register the displayed metadata URL as the SP entity ID. Use a persistent NameID. |
| OAuth 2.0 | `clientId`, `clientSecret`, `authorizeUrl`, `tokenUrl`, `userinfoUrl` | Set the stable subject field and the scopes required by this provider. |
| CAS | `protocol: "cas"`, `serverUrl` | Choose `casVersion` (`2.0` or `3.0`). The CAS user identifier is the subject. |

Each reference can include a fixed `logoutUrl` for user-initiated sign-out.
For deployment-managed methods in `SSO_PROVIDERS_JSON`, combine the reference
fields with the method settings, `providerId` and `displayName`. The OAuth
form below remains valid with no protocol discriminator.

### Provider examples

- [Okta](https://developer.okta.com/docs/concepts/auth-servers/). Choose OIDC.
  Use the exact issuer for the authorization server, such as
  `https://{yourOktaDomain}` or `https://{yourOktaDomain}/oauth2/{authorizationServerId}`.
- [Microsoft Entra ID](https://learn.microsoft.com/en-us/entra/identity-platform/v2-protocols-oidc).
  Choose OIDC. Use the tenant GUID in
  `https://login.microsoftonline.com/{tenantId}/v2.0`. For the public cloud,
  set `trustedOrigins` to `["https://graph.microsoft.com"]` to allow its
  UserInfo endpoint. A shared `common` issuer cannot identify a single tenant.
- [GitHub OAuth Apps](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps).
  Use `https://github.com/login/oauth/authorize`,
  `https://github.com/login/oauth/access_token` and `https://api.github.com/user`
  for authorization, token exchange and profile retrieval. Set the token
  authentication method to `client_secret_post`, subject to `id` and display
  name to `login`. A GitHub account alone does not establish organization
  membership. Use approval or linked accounts for restricted workspaces.

OIDC requires authorization code flow with PKCE S256. Discovery must match
the issuer. Keep extra trusted HTTPS origins limited to the endpoints
required by that issuer. The client verifies the ID token and requires
any UserInfo response to identify the same subject.

For SAML, provide one or two current RSA signing certificates in PEM format
in `idpCertificates`. Overlap certificates when rotating keys. For signed SP
requests and logout responses, configure `spCertificate` and `spPrivateKey`
together. Use HTTP-Redirect for the login request and HTTP-POST for the
response. The assertion must be signed and unencrypted. Configure the IdP
to send short attribute names for group matching.

For CAS, set `serverUrl` to the server root including its context path.
Register the callback path with a variable `state` query parameter. The
client sends the identical service URL when redeeming the ticket at
`serviceValidate` (2.0) or `p3/serviceValidate` (3.0). Use a standard CAS
XML response with a single user and optional flat, repeated attributes.
Keep callback and logout query strings out of reverse proxy logs.

### OAuth 2.0 settings

Each OAuth provider requires `providerId`, `displayName`, `clientId`, `clientSecret`,
`authorizeUrl`, `tokenUrl`, `userinfoUrl` and `subjectField`.

| Optional field | Default | Meaning |
| --- | --- | --- |
| `scope` | Empty | Requested OAuth scopes |
| `displayNameField` | `name` | Profile field for the display name |
| `allowedAttributes` | `[]` | User info fields available to group rules, for example `["org.type", "roles"]`. |
| `tokenEndpointAuthMethod` | `client_secret_basic` | Client authentication method. Also accepts `client_secret_post`. |
| `sessionLifetimeSeconds` | `604800` | Fixed external session lifetime in seconds. Accepts integers from 1 through 2147483647. |
| `logoutUrl` | Unset | Registered HTTPS logout endpoint. Omit credentials, query strings, and fragments. |

Profile field paths may use dots for nested JSON objects. The subject must be the
provider's stable user identifier; email does not automatically link accounts.

List up to 32 distinct, case-sensitive paths in `allowedAttributes`. A path can
contain up to 128 characters and eight dot-separated segments. Start each
segment with an ASCII letter or underscore. Subsequent characters may also
include digits and hyphens.

Group rules distinguish integers from strings. A field may contain either
type or a nonempty list of values of the same type. A mixed list, a blank
string or an unsupported type invalidates the field. The service records
which rules matched without storing the returned attribute values.

Register the exact callback `${WEB_ORIGIN}/api/sso/<providerId>/callback` with the
provider. This integration uses Authlib's authorization code flow with state and
PKCE S256. The provider must support PKCE and return JSON user information using
a bearer token. OAuth does not define a universal userinfo endpoint or field map;
configure those from the provider's documentation. Choose OIDC for the
`openid` scope.

Keep provider secrets in deployment configuration outside Git and image layers.
Providers and `WEB_ORIGIN` require HTTPS. `SSO_ALLOW_INSECURE_HTTP=1` is permitted
only with `DJANGO_DEBUG=1` for an isolated local test deployment.

### Clients for platform settings

To let platform administrators configure sign-in, set `SSO_CLIENT_SECRETS_JSON`
to a JSON object in the API environment. Each key names one client. For OAuth 2.0 the value
contains `clientId`, `clientSecret`, `authorizeUrl`, `tokenUrl`, `userinfoUrl`
and optionally `logoutUrl`. Use HTTPS endpoints without credentials, query
strings or fragments. Use an HTTPS `WEB_ORIGIN` for the callback.

The administrator selects the client by name. The deployment fixes the client
ID and endpoints together so that a client secret can only go to its configured
token endpoint. The browser receives the reference and the public settings.
The secret stays on the server.

Managed clients use the default Requests CA bundle for connection tests and
sign-in. They ignore environment proxies and `.netrc` credentials. Existing
deployment-defined OAuth providers retain their environment proxy and CA settings.
For both types, supply the final token and userinfo URLs. The API rejects
redirects from these endpoints.

Open **Settings → Platform → Single sign-on** to add a sign-in method.
New methods start disabled. Save the settings, test the sign-in and enable
the method when ready. The test uses the saved settings and leaves the
administrator's account, links and browser session unchanged.

Enabled methods appear on the login page by default. To offer a method
only via `/login/{providerId}`, clear its visibility checkbox or set
`showLoginButton` to `false` in its deployment configuration.
The link starts sign-in directly. Cancellation or failure returns the user
to the regular login page, where password sign-in remains available.

The selected workspaces determine sign-in eligibility. A linked account
must belong to at least one of them. Signing in does not change or restore
its memberships. Editing the selection applies to future sign-ins.
Disable the method to sign out existing sessions.

### First sign-in

The default policy is **Linked accounts only**. For a managed method, choose how to
handle a verified identity that has no linked account.

- **Linked accounts only** requires the user to link an existing account first.
- **Automatic registration** creates an account on first sign-in. Use this
  when the upstream client already restricts access to the intended users.
- **Require approval** records a request on first sign-in. Once a platform
  administrator approves it, the user signs in again with the same identity.

For registration or approval, select one eligible workspace. The new
account has no local password and joins that workspace as a member.
An email match with an existing account or pending invitation blocks
registration. See [First login](API.md#first-login) for timing and error codes.

### Linking existing accounts

An existing user signs in locally, opens **Security → External sign-in**, verifies
the current password, and authorizes their external identity. The same local User
and workspace membership are used on subsequent external sign-ins.
Unlinking requires a usable local password and invalidates sessions using
that identity. Local sessions remain available.

Each `providerId` permanently identifies one registration. Workspace
registers configured providers during `migrate` and checks the registration
before starting authorization. Removing a provider or unlinking its last
account keeps the registration reserved. Secret rotation and display name
changes preserve existing links and sessions.

For OAuth, the identity namespace includes the client ID, the three endpoints
and the subject field. For OIDC it includes the issuer and client ID. SAML
uses the IdP entity ID and CAS uses the server URL. If the namespace changes,
Workspace rejects sign-in and linking with
`sso_provider_changed` and invalidates external sessions for that provider
on their next authenticated request. Restore the original settings to keep
using the registration. To switch namespaces, choose a new `providerId`,
register its callback URL, and ask users to link the new provider from
their local accounts. Other providers and local sign-in remain available.

Back up the database before upgrading. The upgrade checks the fingerprints
in existing links and authorization attempts. If records for an ID disagree,
review the original deployment configuration and resolve the conflicting
records before retrying. The upgrade preserves accounts, memberships, links,
and signed password sessions. External sessions without a recorded deadline
require a new sign-in. Restart unfinished authorization attempts after the
upgrade or a configuration revision change.

A configuration revision identifies a provider's settings without its client
secret. Reapplying the same settings reuses the revision. Audit records tie
the start and outcome of each verified authorization attempt to a request ID
and revision. They contain local identifiers and result codes. They omit
authorization codes, tokens, passwords, external subjects, and profile data.

The standalone `scripts/workspace/oauth_test_provider.py` supplies synthetic
Alice/Bob identities for local acceptance. Its fixed credentials and account
selector are test fixtures. Keep it on an isolated test host.

### Provider availability

Platform superusers can use `GET /api/admin/identity-providers` to list configured
providers that match their registered namespaces. Each item in `providers` has
`id`, `displayName`, `protocol`, `enabled`, `isCurrentLogin`, and `revision`.
The public `GET /api/sso/providers` returns only `id` and `displayName` for
enabled providers.

Send `enabled` and the latest opaque `revision` in a CSRF-protected
`PATCH /api/admin/identity-providers/{providerId}` request. The response
contains the updated `provider` and a `signedOut` flag. A stale revision
returns `409 identity_provider_changed`. Reload the list before retrying.

Disabling a provider ends its sessions and cancels pending sign-ins and
account links. Existing links and password sessions remain intact. When
`isCurrentLogin` is true, disabling the provider also signs out the caller.
Restoring its deployment entry keeps the disabled state. Enabling it again
allows new sign-ins. Upgraded registrations start enabled.

### Personnel changes

Sign-in verifies the person who signs in. It does not fetch a roster.
For an OIDC or SAML directory that pushes changes, configure
[SCIM 2.0 provisioning](../operations/DirectorySync.md). While the directory
manages a sign-in method, the roster command can only preview changes.
After stopping directory management, obtain a fresh roster before applying
another batch.

Use the Django management command `sync_identity_people` when your identity
provider supplies a separate roster or change feed. An operator or a scheduled
job must verify the source and the completeness of the export before submitting
it. Run the command in the Workspace API environment with the same settings and
database as the service. It reads one UTF-8 JSON object from standard input.

```sh
python manage.py sync_identity_people < roster.json
python manage.py sync_identity_people --apply --confirm "$confirmation" < roster.json
python manage.py sync_identity_people --apply < changes.json
```

The first command previews the batch without changing records. Review the
counts, then set the shell variable `confirmation` to the value returned in
`confirmation` and submit the same file. If the provider revision or affected
identities change, preview again. The last command applies a delta or partial
feed directly. A scheduler can run it when a trusted update arrives.

| Field | Meaning |
| --- | --- |
| `requestId` | UUID for this batch. Reuse it only when retrying the same batch. |
| `providerId` | ID of an enabled, registered sign-in provider. |
| `observedAt` | Source observation time as an ISO 8601 timestamp with a time zone. |
| `kind` | `snapshot`, `delta` or `partial`. |
| `people` | Array of records with a unique string `subject`, a boolean `enabled` and optional `attributes` for enabled people. Use the same stable subject as sign-in. Attribute keys must match configured names. |

A `snapshot` represents the entire provider roster. **An empty snapshot can
suspend every linked identity observed by the cutoff.** Submit a snapshot
only after collecting every page. A `delta` updates the people listed.
Use `partial` for an incomplete feed. It applies only explicit suspensions.
Older observations cannot replace newer ones. At equal times, an explicit
suspension takes precedence. A newer enable is required to undo it.

Standard output is a JSON receipt with `requestId`, `status` and counts for
`suspend`, `restore`, `refresh` and `ignored`. A preview includes the confirmation
value. Retrying a completed batch returns the saved receipt. A rejected batch
exits with a nonzero status. Protect the input files as personnel data.

The personnel reconciliation service uses the registered provider and
its stable subject identifier. It never creates accounts or matches by email.
A complete profile replaces the previous mapping result for that identity.
An empty profile clears its matches. A status update without attributes
does not renew group membership or extend a browser session.

An explicit suspension ends browser sessions for that identity and suspends
the workspace membership created through that identity. It preserves separate
invitations and grants from other sources. For an invited member, the affected
identity stops granting access to managed groups. Restoring the identity
requires a newer observation. A new profile or sign-in must establish group
eligibility again. Jobs accepted before suspension cannot
reuse that restored grant. Independent permissions continue to apply.

Workspace rechecks eligibility before the next model dispatch and when
opening protected material. Revocation cannot recall a request already sent
to a provider. A partial roster can report explicit suspensions. Missing rows
in a partial roster never suspend people or extend eligibility.

Run `migrate` after changing deployment-managed providers and before starting
workers. The database records the active provider revision for dispatch.
Once synchronization history exists, downgrading past the personnel migration
is blocked to preserve revocations.

### Browser login sessions

Local password sessions expire after 30 days of inactivity. Set
`LOCAL_LOGIN_IDLE_DAYS` to a positive number of days to change the interval.
Successful authenticated browser requests, including background requests,
refresh the deadline. Workspace records activity at one-minute intervals.
Public endpoints and failed requests do not renew the session.

On upgrade, local logins without a deadline get 30 days from migration.
Existing deadlines stay in place until the next successful authenticated
request. Explicit shorter session limits still apply.

External sessions expire seven days after sign-in by default. Activity never
extends the deadline. A verified upstream or eligibility deadline can shorten
it. Increasing the provider lifetime applies to new sessions. Workspace also
checks shorter limits when it validates an existing session.

The browser cookie can outlast server authorization. For 30 days after
natural expiry of an external session, `GET /api/me` returns 401 and can
direct the browser back to the original provider. The response includes
the `X-Centaeris-Expired-Provider` header only
while the signed session, account, identity, and provider remain available.
The web client can start normal authorization once with `resume: true` and a
relative `returnTo` on `POST /api/sso/{providerId}/login`. The callback must
resolve to the same account and external identity. If the cookie or record
is gone, or the 30 days have elapsed, the user signs in manually.
Revocation and explicit logout do not start another sign-in.

The GC service runs `python manage.py clearsessions` daily. It deletes
expired local sessions and external sessions past the 30-day window.
Workspace enforces deadlines even if the cleanup job has not run yet.

`GET /api/account/login-sessions` lists the caller's active sessions with
the current browser first, then others by recent activity. There is no
limit on concurrent logins. Device labels use recognized browser and
platform names. The public session ID is
independent of the cookie. All browser mutations require CSRF protection.

| POST path | JSON body | Effect |
| --- | --- | --- |
| `/api/logout` | `{}` | End this browser session. |
| `/api/account/login-sessions/{sessionId}/revoke` | `{}` | End one of the caller's sessions. |
| `/api/account/login-sessions/revoke-all` | `{"confirm":true}` | End all the caller's sessions. |
| `/api/admin/users/{userId}/login-sessions/revoke-all` | `{"confirm":true}` | A platform superuser can end another account's sessions. |
| `/api/account/login-sessions/logout-upstream` | `{}` | End the current session and return its registered `logoutUrl`. |

An unavailable upstream logout page leaves the local session closed.
The OAuth profile cannot prove a new authentication or a logout notification.
Those operations require a protocol adapter that verifies the provider's
evidence.

## Service addresses

The bundled Compose deployment owns internal service addresses: PostgreSQL is
`postgres:5432`, Redis is `redis:6379`, and API is `api:8000`. Both API and worker
Runtime URLs derive from `RUNTIME_PORT`. These internal addresses are not `.env`
knobs. `POSTGRES_DB`, `POSTGRES_USER`, published host ports, `API_BASE_URL`, and
`WEB_ORIGIN` remain deployment inputs.

`WEB_ORIGIN` is the canonical address used in generated links. Optional
`WEB_EXTRA_ORIGINS` lists additional exact, comma-separated browser origins
allowed by both CORS and CSRF checks. Wildcards and URL paths are rejected.
Set `API_BASE_URL=/` to use the Web server's same-origin `/api/` proxy; this
keeps browser cookies on the hostname used to open the page.

Standalone processes still accept the application environment variables
`POSTGRES_HOST`, `POSTGRES_PORT`, `REDIS_URL`, `RUNTIME_URL`, and
`API_INTERNAL_URL`. External databases or custom network layouts require an
explicit Compose override updating every affected consumer; the bundled topology
gate does not certify those custom overrides. Production uses an external HTTPS
reverse proxy. Do not expose internal service tokens or database ports through it.

## Web execution ownership

The bundled Compose deployment and standalone API default to `WORKSPACE_EXECUTOR=runtime`.
For an isolated Workspace worker deployment, apply migrations and set
`WORKSPACE_EXECUTOR=worker` on every API and worker process. Drain pending runs
before switching executors. The API reads the bundled model catalog directly.
Build the Node worker for the API and title queue as well. Model discovery
uses the saved provider connection. Worker diagnostics and automatic titles
share its SDK clients without starting an Agent or reserving chat tokens.
To enable automatic titles, configure the existing title queue and select an
authorized title model. The API can still accept messages if the queue is down.

From the repository root, install the pinned dependencies with `pnpm install
--frozen-lockfile`, then run `pnpm --filter @centaeris/agent-worker run build`.
Start the API and run the following command in the API environment with Node
on the path.

```sh
python packages/workspace/api/manage.py run_chat_worker
```

The command starts one persistent Node process. The upstream gateway or
provider controls model concurrency. The worker waits for the local pipe to
drain before claiming more work. It can start other runs while the provider
is responding. Workspace token quotas still apply to every request.

Start a Session with an enabled Chat Completions, Responses or Anthropic
Messages model and an HTTPS provider. Use `--no-tools` to disable tool calls.
With tools enabled, the agent can count words, search and read authorized
materials, ask questions, delegate tasks and call configured MCP tools.
`publish_artifact` returns an unchanged personal attachment accepted in this
turn. It cannot turn shared read access into a permanent personal copy.

The worker can resume sealed conversations without starting a compute
environment. During generation, the Web client shows text as it arrives.
On success, the worker checks the SDK's `finalOutput` against the settled
response. Only the final answer enters subsequent conversation history.
A failed or cancelled turn can still display its draft.

Each provider request, including a continuation after a tool, reserves the
configured context limit as a conservative upper bound. A reported total
replaces that hold. When a provider reports only input and output counts,
the total stays unknown and the hold remains until its quota window expires.
Cancellation ends publication rights immediately. Late usage can still
settle the original request. A replacement worker resumes from recorded
responses and tool results. If the outcome of a write is unknown, the
worker looks up the original operation and never repeats the write.

### On-demand local commands

Leave `WORKSPACE_LOCAL_ROOT` unset to disable local tools. To enable
them, set it on the Worker host to the absolute path of a trusted,
read-only [toolchain](../../../scripts/workspace/local-compute/Srt.md).
Use a dedicated, unprivileged Linux x86-64 account with a systemd user
manager, delegated cgroup v2 CPU, memory and PID controllers, and
unprivileged user namespaces. The chat Worker needs no Docker socket.
Keep the Worker, its dependencies and the toolchain outside `/tmp` and
outside locations writable by the account or guest.

The Worker uses Anthropic sandbox-runtime with bubblewrap and seccomp.
Commands share the Linux kernel. Use a separate compute host or VM for
workloads that require an independent kernel boundary. The document
processor retains its own isolation settings.

A chat, a material search or a download can complete without a guest.
`exec_command` starts one on first use. It has no external network,
a private memory-backed workspace and the admitted CPU, memory and process
limits. The workspace is capped by the smaller storage and workspace limit.
The chat worker runs commands serially within a Run. It releases the guest
when the Run ends. Only published files survive. To continue in a new
Run, attach the saved version.

A command can stage one authorized personal attachment as `input` plus
its extension and publish one named output from the workspace root.
The Worker pipe accepts up to 2 MiB each way for these files. Direct
attachment delivery through `publish_artifact` keeps its existing limits.

Local plugins use a static stdio MCP tool directory or a matching
`PreToolUse` or `PostToolUse` handler for a local tool. Use self-contained
Python or Bash scripts from the enabled package. Discovery never starts
an untrusted process. The Worker checks the live MCP contract and asks
the host to authorize the call again before execution. Denied or failed
tools return control to the Agent. An unresolved write cannot be retried.

## Storage and concurrency

- Compose shares one storage-root anchor between API/GC configuration and their
  named-volume targets, and one Plugin-root anchor between API/init configuration
  and API/init/Runtime mounts. They are not independently configurable in `.env`.
  Standalone API processes still require `STORAGE_ROOT` and `PLUGIN_CATALOG_ROOT`.
- `STORAGE_STREAM_LANES` and `STORAGE_STREAM_CHUNK_BYTES` bound file streaming.
- `REDIS_BROWSER_MAX_CONNECTIONS` bounds browser streaming connections per API
  process.
- `API_WORKERS` must remain within the validated range.
- Bundled Compose sets `API_POSTGRES_POOL_MAX_SIZE=10` on each ASGI API process;
  standalone Django processes default to `0` unless explicitly configured.
  `0` disables pooling. Django keeps `CONN_MAX_AGE=0`; its PostgreSQL
  backend uses `psycopg_pool` for connection reuse. The setting does not reach
  `api-init`, material processing, GC, or mail processes. Runtime has its own
  connection budgets. Provider request concurrency and rate limits belong to the configured upstream gateway or provider.
  Before increasing API workers or replicas, budget
  `API_WORKERS × API replicas × API_POSTGRES_POOL_MAX_SIZE` together with the
  Runtime pools, other database clients, and operational reserve
  against PostgreSQL `max_connections`. Set the value to `0` and replace only
  the API to return to direct Django connections.
- `RUNTIME_POSTGRES_POOL_SIZE`, `RUNTIME_POSTGRES_CONTROL_POOL_SIZE`, and
  `RUNTIME_POSTGRES_LISTENER_LIMIT` independently bound ordinary operations,
  execution-control probes/transitions, and PostgreSQL job listeners in each
  Runtime process. Store and SessionLog clones share these budgets.
- `RUNTIME_POSTGRES_CHECKOUT_TIMEOUT_MS` bounds only waiting for a pool slot.
  `RUNTIME_POSTGRES_CONNECT_TIMEOUT_MS` bounds only establishing a new database
  connection. Neither value is a statement or end-to-end request deadline.
- `REDIS_MAXMEMORY` bounds transient live state; Redis eviction does not delete
  PostgreSQL facts.

Invalid or unsafe budgets fail instead of falling back to an unbounded value.

### Run ownership and request deadlines

| Variable | Default | Scope |
| --- | ---: | --- |
| `AGENT_RUN_EXECUTION_MODE` | `perRun` | Worker physical lifetime: destroy the original instance after confirmed Run cleanup; `retained` explicitly keeps it for reuse |
| `EXECUTION_QUEUE_WAIT_SECONDS` | 300 | Maximum age before first execution; expiry requests semantic cancellation |
| `RUNTIME_HTTP_REQUEST_TIMEOUT_SECONDS` | 30 | Absolute handler response deadline for short ordinary RPCs |
| `RUNTIME_HTTP_CONTROL_TIMEOUT_SECONDS` | 5 | Absolute control handler response deadline; also used by API/worker control clients |
| `WORK_RETURN_AUDIT_INTERVAL_SECONDS` | required | Deployment-selected delay between shared work-return repair pages; a whole pass spans all retained source pages |

`perRun` keeps the original instance through retries and lease takeover of the same Run.
Published artifacts remain in artifact storage; the destroyed instance provides no
cross-Run process or workspace continuity. Changing this process setting does not
retire existing instances: follow the [coordinated exit procedure](../eval/EnvironmentTaskService.md#supported-configuration-and-coordinated-exit)
before switching a retained cohort.

Run submission and lifecycle dispatch have no local concurrency quota. A Job
lease establishes one current owner; yield, terminal transitions and lease
reconciliation retain their existing authority contracts. Worker starts each
claimed Job independently, with separate advance and cleanup dispatchers.

Model request concurrency and rate limits belong to the configured upstream
gateway or provider. The API validates authorization and prepared input before
forwarding a model request. Physical environments retain their declared resource
budgets, shared host admission and per-environment tool coordination.

Hosted Runtime explicitly selects tool parallelism 64; Core's generic default
remains 16. A parent and its hosted child runtimes share their tool coordinator.
This capacity bounds eligible parallel tools; tools requiring serial execution,
including the default bash/write/edit policies, still share one serial permit.
Each Runtime process can execute three child jobs at once. Borrowed children
can use those slots in the same workspace even when they have permission to
edit files or run commands. The serial permit covers each conflicting tool
call. Each child processes its own follow-ups in order, including when the
previous job is backing off. A free slot goes first to a Session without a slot.

Queue expiry is checked under the same AgentRun row lock as the first running
transition, and by the bounded lifecycle reconciler. Logical waits and recovery
backoff are excluded. Expired work cannot start user execution; committing its
cancelled terminal record still requires a lifecycle step and may occur later.
An unavailable Runtime leaves expiry pending and blocks that first transition.

Short/control deadlines include request-body reading and waiting for the blocking
handler after headers are parsed. AgentRun steps and knowledge processing keep
their lease/cancellation lifetime; job waits retain 20-second waits and a 25-second
HTTP deadline. Database checkout/connect and statement/lock waits receive the
remaining request budget. This is not a universal SQL or transaction execution
deadline: a blocking operation already underway may finish after the HTTP timeout.
It retains its HTTP permit and connection until it exits; a timeout is not evidence
of rollback and never authorizes replay of uncertain work.

The current initial database definitions include `execution_job_tenants` and the
API's `agent_run_initial_queue` partial index. Schema numbers stay at v1; existing
pre-release databases are not migrated or backfilled automatically. Isolated
verification must initialize the current schema, not reuse an incompatible one.

### API memory observations

Each ASGI process emits an `api_memory_sample` every 30 seconds. It includes
the deployment revision, RSS and peak RSS, cgroup memory, glibc allocated/free
arena bytes, and HTTP/stream lifetime counters. Up to 16 active and 16 recently
completed request identities are sampled, with authorized route and Run bindings.
Request bodies, credentials and query strings are not recorded. Unsupported
allocator or cgroup metrics are reported as unavailable rather than zero.

Compose limits only the API's glibc arenas through `API_MALLOC_ARENA_MAX=8`.
The mmap and trim thresholds retain glibc's adaptive behavior. This bounds arena
proliferation; it does not guarantee return of all free heap pages to the host.
A local concurrent model-request comparison rejected fixed mmap thresholds
because they increased request latency. No periodic collection, heap trimming
or automatic restart is added.

Worker wait and dispatch-failure diagnostics use `workspace.worker.diagnostic.v1`
without enabling performance tracing. A confirmed Job yield records its Job ID,
lane, control stage, transition reason, and safe HTTP error category/status/route.
An unconfirmed yield does not produce a waiting record. Exception text,
credentials and lease owners are excluded. Runtime classifies the exact
`cleanup execution environment lost` failure as
`cleanup_execution_environment_lost`.

API and Worker Docker logs rotate at 20 MiB per file, retaining five files per container.
Recreate the API container to apply allocator environment and logging changes;
restarting an existing container does not apply new Compose configuration.

## Execution and processing

### Resident sandbox capacity

Resident limits count containers while executing, paused, or waiting for work.
They bound retained resources independently of execution leases and task dispatch;
yielding an execution lease does not free its resident sandbox capacity.

| Variable | Default | Scope |
| --- | ---: | --- |
| `RESIDENT_GLOBAL_COUNT` | Unset | Optional resident sandbox count quota across Runtime hosts sharing the database |
| `RESIDENT_GLOBAL_MEMORY_BYTES` | 12884901888 | Global admission memory budget (12 GiB) |
| `RESIDENT_GLOBAL_CPU_MILLI` | 8000 | Global CPU ceiling (8 cores); shared admission checks each request |
| `RESIDENT_GLOBAL_PIDS` | 8192 | Global process budget |
| `RESIDENT_GLOBAL_WORKSPACE_BYTES` | 34359738368 | Global workspace byte budget (32 GiB) |
| `RESIDENT_TENANT_COUNT` | Unset | Optional resident sandbox count quota within one Workspace |
| `RESIDENT_TENANT_MEMORY_BYTES` | 12884901888 | Workspace admission memory budget (12 GiB) |
| `RESIDENT_TENANT_CPU_MILLI` | 4000 | Workspace CPU ceiling (4 cores); shared admission checks each request |
| `RESIDENT_TENANT_PIDS` | 2048 | Workspace process budget |
| `RESIDENT_TENANT_WORKSPACE_BYTES` | 34359738368 | Workspace byte budget (32 GiB) |
| `RESIDENT_STARTUP_MEMORY_BYTES` | 268435456 | Host memory allowance for a new preparation (256 MiB), capped by its cgroup ceiling |
| `RUNTIME_PREWARM_SLOTS` | 1 | Single-use sandbox per host. Set to 0 to disable. Accepts only 0 or 1. |
| `RESIDENT_HOST_COUNT` | Unset | Optional sandbox count quota per Docker host, capped by any global count quota. A start awaiting a resident entry occupies a position for the duration of its execution lease |
| `RESIDENT_HOST_MEMORY_HEADROOM_BYTES` | Greater of 20% of Docker host RAM or 512 MiB | Memory reserved for host services |
| `RESIDENT_HOST_CPU_HEADROOM_MILLI` | 100 per Docker host CPU core | CPU reserved for host services |

Compose defaults to resource-based admission without an extra environment count quota.
Explicit global, Workspace and host count quotas remain available. Runtime also
derives host capacity from Docker and retains host headroom.
The shared policy charges fresh observed memory plus swap and PID usage for known
residents. New preparations need host headroom plus `RESIDENT_STARTUP_MEMORY_BYTES`, not
headroom plus the full cgroup ceiling. Aggregate global/Workspace declaration
checks remain unchanged. Pending or unknown creations keep their full declared charge; unknown
workspace usage keeps the declared workspace byte budget. CPU remains a
per-environment ceiling and is not summed as a reservation. Headroom that leaves
no capacity fails rather than allowing overbooking.

Compose supplies the eight finite global and Workspace resource budgets and passes explicit
overrides to Runtime. All Runtime replicas sharing one database must use the same
global and Workspace limits. Leave host headroom variables unset to use the
Docker host-derived defaults; Compose renders unresolved pass-through entries as
null and omits them from the container environment. Leave count variables unset to omit the count quota; an empty value is invalid.
Every explicit resident limit or headroom override must be a positive integer. Empty values, zero, negative
values, and non-integers reach Runtime and
fail validation instead of silently selecting a default.

Compose and `.env.example` set `RUNTIME_NATIVE_SHARED_ADMISSION=1` for the
matching Docker/runsc HostSupervisor. Direct Runtime launches still require an
explicit shared-admission switch and resource budgets; an unset switch retains
declaration-based admission. Capacity planning includes reservations and
containers awaiting confirmed removal, not only active execution leases. A
known capacity wait preserves the original Run/Job without consuming failed
retry budget. The dense-memory acceptance uses an explicit 8-GiB Workspace
override; it does not change this 12-GiB deployment default.

### Sandbox execution profile

`SANDBOX_MEMORY_BYTES`, `SANDBOX_CPU_MILLI`, `SANDBOX_PIDS_LIMIT`, and
`SANDBOX_WORKSPACE_BYTES` initialize resource defaults for a Workspace. Owners
and administrators can change CPU, memory and per-environment disk defaults in
Settings → Environment without restarting the API or Runtime. PID limits retain
their deployment default.

The saved defaults and their revision are snapshotted when a SessionEnvironment
is created. Its first Run freezes those resources into the existing signed
`runtime.environment_profile.v1`; later Runs reuse that profile. Changing
defaults does not resize a running container, change an existing environment or
rewrite a signed grant. A new Session or an existing lifecycle operation that
creates a new SessionEnvironment uses the latest settings. An explicitly bound
maintenance profile retains its independently authorized resource values.

`workspaceBytes` remains the workspace data budget for admission, inputs and
expanded snapshots. The settings page's environment disk value also sets
`storageBytes` in an ordinary profile. Docker enforces `storageBytes` as the
hard limit of each environment's writable container layer, shared by workspace
files, disk-backed temporary files, caches and installed dependencies. Read-only
image layers and plugin mounts are outside that limit; system memory filesystems
remain subject to the environment's memory limit. The shared host disk must have
capacity for all environments, images and platform data; it is not the per-sandbox
limit. CPU, memory and resource admission retain their existing contracts.
The deployment example sets new environments to 4 GiB of memory and 2000 CPU
milli (two cores). These are upper bounds. Existing signed environment profiles
keep their original resource limits.

The forward resource-settings migration initializes Workspace values from the
deployment defaults. For historical environments it preserves resources from
an already bound profile, or uses the deployment defaults for an unused
environment. Historical rows have no resource-settings revision because none
was recorded. Profiles, their digests and existing authorizations are unchanged.

Before upgrading the resource contract, stop application writes and drain Runs,
cleanup Jobs, maintenance operations and resident instances using the existing
lifecycle. Then stop workers and run the forward migration with
`SANDBOX_WORKSPACE_BYTES` configured. Unresolved creation dispatches block the
migration. It creates a new current Environment binding with `workspaceBytes`;
old Environments, Run bindings, signed grants and committed workspace descriptors
remain unchanged. Start the matching API/Runtime version together after migration.
Compose defaults Session execution's `OCI_RUNTIME` and the material Worker's
independent `MATERIAL_PROCESSOR_RUNTIME` to `runsc`. Install and
register gVisor on the Docker host before using that profile. Hosts without
gVisor, including local Docker Desktop test environments, must explicitly set
`OCI_RUNTIME=runc`, `MATERIAL_PROCESSOR_RUNTIME=runc`,
`RUNTIME_NATIVE_SHARED_ADMISSION=0`, and explicitly empty
values for both runsc scheduling variables. Runtime selection accepts exactly `runsc` or `runc`; an empty,
invalid or unregistered selection fails rather than falling back. Existing
private `.env` values are not replaced when the default changes.

Document-processing task containers have a separate fixed budget of 4 GiB,
four CPU cores and 512 processes/threads. The process budget covers LibreOffice
conversion and PaddleOCR initialization under gVisor; 64 is insufficient for
these paths. Session sandbox resource settings do not change this budget.

The Docker `runsc` registration must explicitly include exactly one
`--overlay2=none` runtime argument. This makes guest workspace writes reach the
Docker OverlayFS layer used by stopped-instance preservation. Missing, duplicate,
or conflicting overlay arguments fail Runtime startup. New instances carry a
fixed workspace-backing marker; existing containers are not relabeled. This
runsc setting does not apply to direct `runc` execution.
`RUNTIME_EXECUTION_RECOVERY_MAX_ATTEMPTS` defaults to 5 replacement preparation
attempts per AgentRun; the initial execution is excluded. Each attempt is recorded
under the current lifecycle lease before preparing a replacement. A failed
preparation or process restart does not refund it. Retry delays are 1, 2, 4, 8,
and 16 seconds with deterministic ±20% jitter; the worker yields until the Runtime's
`retryAtMs` deadline. Only checkpoint-covered execution can enter this path.
Unknown tool side effects are not retried.

Compose owns the processor image reference through one YAML anchor shared by
the build service and material Worker. The general execution image is shared
between its build service and Runtime.
`KNOWLEDGE_PROCESSOR_IMAGE` is not a Compose `.env` input. Both images are required
services; build them before starting their respective execution services.

`KNOWLEDGE_PROCESSOR_DEVICE` is exactly `cpu` or `gpu:0`. One value configures
both the build and material Worker (as MATERIAL_PROCESSOR_DEVICE). The Dockerfile derives the installation extra from
that device (`cpu` or `gpu`); do not supply a separate `PROCESSOR_EXTRA`.
The shared `local` image tag deliberately does not encode `gpu:0`. Rebuild after
a device change. GPU deployment additionally requires compatible host hardware
and drivers, and a Compose override granting exactly one visible GPU to the
processor spec service. Configuration checks alone are not a GPU execution
certification.
The Docker release gate compares actual built/runtime image IDs and the image's
embedded device, so an existing stale image cannot satisfy the check.

`MATERIAL_WORKER_CONCURRENCY` sets the number of concurrent document tasks
per worker. It defaults to `4`. Recreate `material-worker` after a change.
See [Document processing](../operations/DocumentProcessing.md) for per-task limits.

## Material search

| Setting | Default | Meaning |
|---|---|---|
| `MATERIAL_BM25_ENABLED` | `1` | Use BM25 for relevance search. Set `0` for literal search. Compose passes this setting to the API, initialization, and material workers. |
| `MATERIAL_RERANK_CONFIG` | empty | Legacy JSON bindings keyed by Workspace ID. Only `api-init` receives them for migration `0079`. |

Workspaces use BM25 by default. Administrators can enable **Retrieval enhancement**
in **Settings** → **Models**. The Runtime catalog supplies the System One endpoint
for the selected decision model. The chat model can use another provider.
One search can send multiple requests for up to 50 complete segments in
total. Each batch includes the query and shares the same eight-second limit.

For an upgrade from environment-based reranking, keep the existing JSON through
migration `0079`. Each entry selects a `providerId` and `model` from the catalog's
`decisionModels` and requires exactly one credential source.

- `credentialProviderId` references a provider in the same Workspace. The API reuses the credential only for an active provider with the matching template and API base.
- `apiKey` supplies a dedicated key. The migration encrypts the key before storing it. Protect the environment file and rendered Compose output.

Clear the variable after migration. Subsequent changes to the variable have no effect.

The following `.env` example uses placeholder IDs and a placeholder key.

```dotenv
MATERIAL_RERANK_CONFIG='{"workspace-a":{"providerId":"command-code-goat.default","model":"typesafe/jev-1.14.0","credentialProviderId":"provider-test"},"workspace-b":{"providerId":"typesafe.default","model":"jev-1.14.0","apiKey":"replace-with-dedicated-key"}}'
```

See the [available model IDs](../../reference/ProviderCatalog.md#decision-models)
and [scoring and disclosure limits](../architecture/PlatformMaterials.md#personal-library-and-shared-source-search)
before enabling reranking.

For an existing database, follow the [material index upgrade procedure](../operations/Deployment.md#material-search-index).

## Docker Engine transport

Runtime container management, exec and archives use one shared local Docker Engine client and
negotiates the API version at initialization. `DOCKER_HOST`, when supplied, must
name a `unix://` socket or `npipe://` named pipe. Otherwise the platform default
local endpoint is used. Nonempty `DOCKER_CONTEXT` and remote TCP endpoints fail
explicitly; there is no CLI fallback. Initialization failure requires
a Runtime restart after the endpoint is repaired.

Queries have a 5-second deadline; create/start/remove requests have a 30-second
deadline. At most two create requests are issued concurrently per Runtime
process, including time spent waiting for that local permit. These are per-call
limits, not a deadline for the entire preparation sequence or a fleet-wide quota.
An expired request can still have taken effect in the daemon and is inspected
before its result is accepted.

Processor batch containers use Engine wait/logs, retaining the existing 64 KiB
per stdout/stderr channel, specification timeout and processing timeout. Ordinary
exec drains stdout/stderr independently and retains 8 MiB per channel, with raw
byte counts and an explicit truncation diagnostic. Hook diagnostics retain their
64 KiB limit; helpers enforce their existing output limits. MCP keeps the shared
4 MiB raw-line budget. Snapshot and archive payloads are streamed with bounded
buffers, not collected into a whole-payload allocation.

Exec create/start have bounded API handshakes. Once attached, command deadlines
and cancellation remain the host's responsibility; stream closure is not proof
that the remote process stopped. Synchronous helper reads/writes have a 30-minute
idle ceiling; MCP does not inherit that ceiling as a session lifetime. Archive
upload has a 30-second request deadline and download reads a 30-second idle
deadline. Processor download additionally enforces maxOutputBytes plus the
existing 64 MiB manifest allowance and bounded tar overhead. Unknown write or
exec outcomes are not automatically replayed.

The Runtime image no longer contains Docker CLI. Debian production uses the
mounted local Unix socket and must pass the daemon gate on its deployed Engine
version. Host-side Compose and diagnostic scripts may still use Docker CLI.
No precreated pool is enabled.

## Email

Password-reset mail is disabled unless `PASSWORD_RESET_ENABLED=1` and the
separate mail-sender service has valid SMTP configuration. The API process does
not silently send mail through an unconfigured backend.

## Office preview

DOCX, XLSX and PPTX previews use the existing document-processing worker and
LibreOffice installed in the document-processor image. No separate Office
viewer service or Office-specific environment variable is required. Keep the
document processor specification active and run the material worker with access
to the same object storage as the API. See
[Office preview operations](../operations/OfficePreview.md).

## Garbage collection

Cleanup failures use finite attempt limits and persistent retry delays. Set
`GC_MAX_CLEANUP_ATTEMPTS`, `GC_RETRY_BASE_SECONDS`, and `GC_RETRY_MAX_SECONDS`
through the deployment environment. Defaults, quarantine handling and migration
recovery are documented in [Garbage collection](../operations/GarbageCollection.md).

## Production review

After the first eligible per-run start, Runtime can prepare one empty keeper
using the same general image, helper and resource limits. A matching request
claims it once. The standby counts toward host and global quotas. A request
that needs a different configuration can reclaim its capacity. Directory
workspaces, plugin mounts, credentialed proxies and an explicit runsc running
limit use cold starts. Runtime discards idle keepers on restart.

The host supervisor and Runtime must use the same protocol revision. Upgrade
them together. Both verify the physical container and its allocation through
the Docker API. The allocation occupies a local metadata volume that stays
outside the sandbox until Runtime deletes it after container removal.

Runtime's `DOCKER_CREATE_CONCURRENCY` limits simultaneous Docker container-create
calls (integer 1..16, default 4); invalid values fail startup. This does not change
task dispatch, start/remove concurrency or execution limits. The production
Compose configuration supplies 4 and passes explicit overrides through. Isolated
perf experiments use
`PERF_DOCKER_CREATE_CONCURRENCY` in `perf/.state/test.env` through the perf overlay.

Before deployment, set `DJANGO_DEBUG=0`, use explicit allowed hosts and web
origin, rotate all example values, verify HTTPS termination, and render the
complete Compose configuration with:

```powershell
docker compose --env-file .env -f docker-compose.yml -f docker-compose.prod.yml config
```


### Native retained-memory scheduling

Compose and `.env.example` enable automatic idle pause and demand resume with
`RUNTIME_RUNSC_IDLE_PAUSE_MS=3000`, with no default running-environment count quota.
An optional positive `RUNTIME_RUNSC_MAX_RUNNING_ENVIRONMENTS` applies per Docker host.
Leave that count unset to retain pause/resume without a count quota. Explicitly
empty both values in Compose to disable rotation; direct Runtime launches can
leave both unset. Idle eligibility requires
released controller authority and no queued demand. An active Run is not paused
merely because it is waiting for a model response. `perRun` still removes its
instance after terminal cleanup rather than retaining it between Runs. Pausing preserves the original
container, memory and files, and every resident memory/PID/storage/count debit.
Only an exact observed pause releases its running slot. Unknown outcomes remain
charged; restart reconciles persisted power state before admission starts.

Run dispatch, Runtime HTTP handlers and HostSupervisor RPC operations have no
fixed concurrency quota. Host RPC authentication, request-size bounds, absolute
header deadlines and resource-observation admission remain active. Hosted
tool concurrency is 64 while Core's existing default remains 16. Resident tenant
limits remain physical resource budgets. Control and cleanup retain their
dedicated PostgreSQL connection pools.

The native activation guard preserves released provider history and refuses
activation while old physical, power, cleanup or creator-job responsibilities
remain unsettled. It never interprets a timeout or missing inventory as removal.
Historical API migrations and snapshot references must be preserved when upgrading
previously deployed databases; see the native migration acceptance gate.
