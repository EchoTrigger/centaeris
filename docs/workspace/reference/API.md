# Workspace API

## First administrator

In web installation mode, `GET /api/install/status` returns `pending`.
While setup is pending, submit `email` and `password` to `POST /api/install`
from the configured origin with a CSRF token. Password confirmation stays
in the browser. Successful setup creates the administrator and default
workspace in one transaction and returns `{"pending": false}`. Sign in
through the normal login page.

A `400 installation_invalid` response can include an `issues` array with
`invalid_email`, `password_too_short`, `password_entirely_numeric`,
`password_too_similar` or `password_too_common`. Show each known issue
beside its field. The server returns codes without the submitted values.
A completed installation returns `409` on repeat submission. After a lost
response, check the installation status before retrying. A `429` requires
waiting, and a `503` indicates unavailable installation state.

## External identity providers

`GET /api/sso/providers` returns `providers` with public `id` and `displayName`
fields. It lists enabled sign-in buttons. A hidden button does not disable
the provider. The dedicated Web entry `/login/{providerId}` uses the same
CSRF-protected `POST /api/sso/{providerId}/login` as the sign-in page.
Send a site-relative `returnTo` and navigate to the returned
`authorizationUrl`. Cancellation or failure returns to `/login` with
`ssoError`. Password sign-in remains available.

Database-managed providers admit an existing linked user only if the user
belongs to at least one active workspace in `workspaceIds`. Otherwise the
callback reports `sso_workspace_not_allowed`. A linked user keeps the same
account and roles. Login never restores a removed membership.

### Protocol endpoints

The relative paths below start at `/api/sso/{providerId}`. Keep the public
origin and callback path identical to the registered values.

| Method and path | Binding and result |
| --- | --- |
| `GET /callback` | Completes a browser-bound sign-in, link or test. Redirects with HTTP 302. |
| `GET /metadata` | Returns SAML SP metadata as `application/samlmetadata+xml`. Other protocols return 404. |
| `POST /callback` | SAML form containing `RelayState` and `SAMLResponse`. On success a 303 redirects the initiating browser to the GET callback. |
| `POST /logout` | OIDC back-channel form containing a signed `logout_token`. Returns 200 on acceptance. |
| `GET /logout` | Signed SAML HTTP-Redirect LogoutRequest. Redirects to the configured IdP with a LogoutResponse. |

POST forms use `application/x-www-form-urlencoded`. The SAML POST verifies
the request ID and the assertion before issuing a single-use handoff lasting
at most 60 seconds. The original browser session is required to redeem it.
An unsuccessful SAML browser response with a known outstanding request
returns through the same callback to the original sign-in or settings page.
A valid browser response for a known but expired request redirects to
`/login?ssoError=sso_state_invalid` with HTTP 303 and grants no session.
Malformed forms and unknown request states return 400. Logout notices apply only to
matching sessions and block matching in-flight logins. Unsigned CAS
logout requests are rejected.

A fresh OIDC or SAML confirmation starts a new fixed local session, even
when the original upstream authentication is older. The OIDC ID token
must be valid at verification. Its `exp` does not set the local deadline.
SAML `SessionNotOnOrAfter` and earlier eligibility deadlines still apply.
See [Browser login sessions](Configuration.md#browser-login-sessions).

### First login

The provider ID and verified subject identify the account. Deployment
providers and existing managed configurations default to `linkOnly`.
An unlinked login returns `sso_identity_unlinked` in this mode.

For `automatic`, the first successful sign-in creates a passwordless
account and one `member` membership in `targetWorkspaceId`. Every subject
accepted by this sign-in method qualifies. Use this mode only when the
upstream service already restricts access to the intended users.

For `approval`, the first sign-in submits an application and returns
`sso_approval_pending`. The applicant needs a display name or a
`preferred_username`. Approval grants no session or membership. A new
sign-in started after approval must verify the same subject again.
Earlier sign-ins cannot reuse the new binding. A late callback from
before approval returns `sso_state_invalid` once the account exists.
Rejection returns `sso_approval_rejected`. Applications and decisions
expire seven days after submission. A later sign-in starts a new
application. Changing the configuration or disabling the source
invalidates outstanding applications and decisions.

An upstream `email` matching a local account or an active invitation
returns `sso_provisioning_conflict` for an unlinked login. The callback
never copies this value to the account or accepts an invitation. Existing
users can sign in locally and link the source in account security.

The server omits upstream labels that repeat the subject or an email
address, ignoring surrounding whitespace and case. An automatic account
can have an empty display name. Approval requires a remaining display
name or login name, otherwise the callback returns `sso_profile_invalid`.
The login name appears only in the application. Linking preserves the
existing user's local name and email.

User, workspace member and trash actor responses include `displayName`
and `email`. Missing values are empty strings. The user in `GET /api/me`
and `POST /api/login` also includes `canVerifyPassword`. Accounts without
a local password cannot reset a password, unlink their sign-in method
or accept ownership. An ownership transfer to such an account returns
`409 workspace_owner_transfer_target_unverifiable`.

### Platform administration

All operations below require an installed platform and an authenticated
superuser. Writes require a CSRF token. The base path is
`/api/admin/identity-providers`. The server rejects unknown fields.

| Method and path relative to the base | Result |
|---|---|
| `GET` on the base path | Lists `id`, `displayName`, `protocol`, `enabled`, `revision` and `isCurrentLogin` for each source. |
| `PATCH /{providerId}` | Accepts `enabled` and the current `revision`. Returns `provider` and `signedOut`. Disabling a provider revokes its sessions and pending authorizations. |
| `GET /manage/configuration` | Returns `providers`, active `workspaces`, `secretRefs` and `callbackBaseUrl`. Append the provider ID and `/callback` to form the registered callback URL. |
| `POST /manage/validate` | Checks configuration, ownership, client reference, workspace IDs and revision locally. Returns `{"ok": true}`. |
| `POST /manage/test-connection` | Runs the protocol-specific checks below. Returns `{"ok": true}` on success. |
| `POST /manage/save` | Repeats validation and connection checks, then saves a revision. Returns `provider` and `signedOut`. New providers start disabled. |
| `POST /manage/test-login` | Accepts a saved `id` and `revision`. Returns `authorizationUrl` for a sign-in test, including for disabled providers. |
| `GET /manage/applications` | Returns pending `applications` in submission order. Each entry contains `id`, `providerId`, `providerName`, `workspaceId`, `workspaceName`, `displayName`, `loginName`, masked `subjectHint`, `createdAt` and `expiresAt`. |
| `POST /manage/applications/{applicationId}/decision` | Accepts `decision` with value `approve` or `reject`. Returns `{"ok": true}`. An expired or decided request returns `409 identity_application_unavailable`. A missing request returns `404 identity_application_not_found`. |

Each configuration entry includes `id`, `owner`, `revision` and
`configuration`. Deployment-owned sources have owner `deployment` and a
null configuration. Administrators can change availability but cannot
edit those settings. For owner `database`, the configuration contains a
reference to a [named client](Configuration.md#clients-for-platform-settings).
The server never returns the client secret.

Validation, connection testing and saving accept `id`, `revision` and
`configuration`. Use a null revision on creation. For an update, send
the current opaque revision. The ID starts with a lowercase letter and
contains up to 64 lowercase letters, digits, hyphens or underscores.

Copy the protocol's public fields from the selected reference. OAuth 2.0
keeps its original shape with no `protocol` field. OIDC uses `protocol: "oidc"`
with `issuer` and `clientId`. SAML uses `protocol: "saml"` with `idpEntityId`,
`ssoUrl` and nullable `sloUrl`. CAS uses `protocol: "cas"` with `serverUrl`
and adds `casVersion` (`2.0` or `3.0`). All four accept `logoutUrl`.

| Configuration field | Value |
|---|---|
| `displayName` | Required sign-in label, up to 160 characters. |
| `clientSecretRef` | Required `name` from `secretRefs`. |
| `clientId`, `authorizeUrl`, `tokenUrl`, `userinfoUrl`, `logoutUrl` | OAuth 2.0. Copy these fields from the same reference. The optional logout URL defaults to null. |
| `subjectField` | OAuth 2.0 only. Required field path for a stable upstream subject. |
| `allowedAttributes` | Up to 32 distinct [profile field paths](Configuration.md) available to group rules. Defaults to `[]`. |
| `workspaceIds` | A nonempty list of distinct active workspace IDs. |
| `provisioningMode` | Defaults to `linkOnly`. Also accepts `automatic` and `approval`. |
| `targetWorkspaceId` | Null or omitted for `linkOnly`. Other modes require one active ID from `workspaceIds`. |
| `scope`, `displayNameField` | Scope defaults to empty for OAuth and `openid profile` for OIDC. Omit scope for SAML and CAS. Display name defaults to `name`. |
| `tokenEndpointAuthMethod` | OAuth and OIDC only. Defaults to `client_secret_basic`. Also accepts `client_secret_post`. |
| `sessionLifetimeSeconds` | A positive integer up to 2147483647 or null for the default. |
| `showLoginButton` | Defaults to true. |

OIDC checks discovery and signing keys. SAML validates the generated SP
metadata locally and sends a `HEAD` request to the sign-in endpoint.
CAS checks login and ticket validation endpoints. OAuth sends separate
`HEAD` requests to the authorization, token and user info endpoints
without credentials. HTTP 2xx, 400, 401, 403 and 405 establish reachability
for `HEAD` checks. The OAuth authorization and SAML sign-in endpoints can
also return 302. GitHub's fixed public token endpoint also returns 404 on `HEAD`.
The check never sends a grant or follows a redirect. Token and user info
exchanges reject redirects. A failed certificate or connection check
returns `502 identity_provider_connection_failed`. A failed save leaves
the current revision in effect.

A stale edit returns `409 identity_provider_changed`. Reload the settings
before resubmitting. Changing the identity namespace returns
`409 identity_provider_namespace_conflict`. Use a new provider ID for
another namespace. A missing client reference blocks authentication.
Administrators can still disable the provider or select a replacement
reference for the same client and endpoints.

A trial uses the registered `/api/sso/{providerId}/callback`. If the callback
matches a valid trial for the same browser and administrator, it returns to
`/settings/identity-providers` with `ssoNotice=verified` or `ssoError`.
An invalid, expired or replayed callback returns to `/login`. The trial
verifies the upstream subject without linking it or changing the
administrator's local account.

## Sign-in groups and library access

The paths below are relative to `/api/workspaces/{workspaceId}`. Rule operations
require an owner or administrator session. Send a CSRF token with every
`POST`, `PUT`, and `PATCH`, including searches and previews.

| Method and path | Result |
|---|---|
| `GET /identity-groups` | Returns `revision`, `rules`, and the actions available or blocked for rule creation. |
| `GET /identity-groups/rules/{ruleId}` | Returns `revision`, `summary`, `candidate`, `published`, `canChangeProvider`, and the referenced `directoryGroups`. Before first activation, `published` is `null`. |
| `GET /identity-groups/options` | Returns `revision`, `providers` with allowed attributes and directory groups, `targets`, and `limits`. |
| `POST /identity-groups/rules/search` | Searches candidate conditions. Accepts `{revision, query}` and returns `{revision, ruleIds}`. Keep expression text in the request body. |
| `GET /identity-groups/groups/{groupId}/rules` | Returns the group, its actions and rule links, `effectiveCount`, `conflictCount`, and `conflicts` at a given `revision`. |
| `GET /groups/{groupId}/members` | Returns the current members. Only automatically managed groups include `sourceCount` for each member, counting distinct rules that currently grant membership. |
| `GET /identity-groups/groups/{groupId}/members/{membershipId}/rules` | Returns `revision`, `groupId`, `membershipId`, `userId`, and the current `sources` with their expiry times and exclusion status. |
| `POST /identity-groups/preview` | Validates a candidate, tests one observation, or calculates the effect of an action without changing membership. |
| `POST /identity-groups/rules` | Saves a new inactive candidate. Returns HTTP 201. |
| `PUT /identity-groups/rules/{ruleId}` | Updates an inactive candidate. The provider is fixed after first activation. |
| `POST /identity-groups/rules/{ruleId}/activate` | Publishes the saved candidate and reconciles assignments supported by current evidence. |
| `POST /identity-groups/rules/{ruleId}/deactivate` | Stops additions and renewals. Existing evidence keeps its original deadline. |
| `POST /identity-groups/rules/{ruleId}/revoke` | Revokes this inactive rule's assignments, including assignments retained after deletion. |
| `POST /identity-groups/rules/{ruleId}/delete` | Deletes an inactive rule. Send `removeAssignments` explicitly. The editor defaults to `false`. |
| `PUT /identity-groups/groups/{groupId}/exclusive-set` | Changes `exclusiveSet` for a managed group across all sources. An empty string removes the group from its set. |
| `PATCH /members/{membershipId}/identity-groups` | Sets and returns `{identityGroupsPaused}`. The existing member management hierarchy applies. |
| `GET /sources/{sourceId}/audience` | Returns `revision`, eligible `groups`, and selected `groupIds`. |
| `PUT /sources/{sourceId}/audience` | Saves `{revision, groupIds}` and returns the updated audience. An empty list removes the restriction. |

### Rule summaries and group links

The index omits conditions and expressions. Each summary reports `state`,
`source.status`, `availableActions`, and `blockedActions` with reasons.
`publication` is `neverPublished`, `unchanged`, or `changed`. Compare
`candidateTargets` and `publishedTargets` to see which groups each version
targets. `retained` reports the member count and the first and last deadlines.

Group `links` with `kind: "rule"` list one or more `relations` from
`candidateTarget`, `publishedTarget`, and `retainedAssignment`. Deleted rules
leave the index. A `deletedRetention` link identifies a deleted rule whose
remaining assignments can still be revoked.

### Save and test a rule

Use the same `revision` across the index, details, and options. Send
`{revision, requestId, rule}` to create or update one rule. A rule names a
provider, 1 to 100 custom groups, and up to 100 distinct workspace user IDs
to exclude. The example `rule` uses synthetic IDs and a string length condition.

```json
{
	"name": "Short identifiers",
	"providerId": "campus",
	"condition": {
		"mode": "basic",
		"match": "all",
		"conditions": [
			{"attribute": "user", "operator": "lengthAtMost", "values": [8]}
		]
	},
	"targets": [{"groupId": "group_example", "exclusiveSet": ""}],
	"excludedUserIds": []
}
```

- `basic` accepts `all` or `any` with 1 to 16 conditions. Supply one value for
  `equals` or array `contains`, up to 64 distinct values for `in`, no values
  for `exists`, or one positive integer for `lengthAtMost`.
- `advanced` accepts a single `expression` in the restricted CEL environment.
  Both modes use the same isolated evaluator and provider allowlist.
  See [Sign-in group rules](Configuration.md#sign-in-group-rules).
- `directory` takes a stable `directoryGroupId` from a managed connection.
  Recreating a group with the same display name produces a different ID.

Use one execution per group and provider, at most 512 per workspace.
Groups with manual members cannot become automatic groups. A first publication
can set an initial exclusive set. For managed groups send the existing value.
Conflicting matches within a set grant neither group.

Every preview requires `revision` and `intent`. For `save` or `test`, include
the candidate `rule` and its `ruleId` when editing. A successful `save` preview
returns `kind: "validation"` with `affectedGroupIds`. A `test` preview returns
`kind: "test"` with a `result` for one required `observation`.

| Value of `observation` | Result |
|---|---|
| `{"kind":"sample","sampleAttributes":{"user":"00000001"}}` | With the example rule, `matched` is `true`. The nine-character string `"000000001"` returns `false`. A numeric `user` yields `invalid_type`. An absent `user` yields `missing`. |
| `{"kind":"member","membershipId":"member_example"}` | Reports `paused`, `excluded`, `currentEffectiveGroupIds`, `currentConflictingGroupIds`, `observedAt`, and `verifiedAt` alongside `matched` and `reason`. |

The server never echoes sample attributes or uses them as identity evidence.
A member test cannot replay past sign-in attributes. It returns `matched: null`
with `needs_verification` for sign-in conditions. Directory tests require a
member. Missing current directory evidence yields `directory_unavailable`.

### Preview and apply a change

Preview `activate`, `deactivate`, `revoke`, or `delete` with `ruleId`. Include
`removeAssignments` for deletion. Preview `changeExclusiveSet` with `groupId`
and `exclusiveSet`. Any preview can return HTTP 200 with `kind: "conflict"`.
Each entry in `issues` identifies a `field`, `target`, `workspace`, or `rule`
scope and a reason. Only `kind: "impact"` includes a `confirmation`.

An impact preview identifies its `subject` by `kind` and `ruleId` or `groupId`.
The `impact` counts distinct `members` and distinct member and group pairs in
`assignments`. A reissued assignment counts once in `assignments` and once in
each of `distribution.removed` and `distribution.added`. Its former authorization
cannot resume earlier work. `effectiveMembersChanged` counts distinct people
whose effective groups change. Each direct or related group reports `effective`
counts for `gained`, `lost`, and `unchanged`. A `null` value for `pending` means
the full population is unknown.

For deactivation or deletion with `removeAssignments: false`, `retention`
reports `count`, `earliest`, and `latest`. Each assignment expires at the
earlier of its own deadline and the verification deadline. With no retained
members, both times are `null`. Other actions return `retention: null`.

Send `revision`, a fresh UUID `requestId`, the returned `confirmation`, and
the same action options to the action endpoint. The confirmation expires at
`expiresAt` after five minutes. The server verifies the actor, options,
configuration, evidence, and impact again under lock.

### Write receipts and retries

All rule writes return `revision` and `requestId`. The receipt `kind` determines
the other fields.

| `kind` | Meaning |
|---|---|
| `saved` | The server saved an inactive candidate with this `ruleId`. |
| `applied` | The server applied `intent` to `subject` and reports the resulting `impact`. |
| `historical` | A replay of an older receipt returns `action`, `ruleId`, and `historicalImpact`. Older receipts lack per-group eligibility changes. |

If a response is lost, retry the identical request with its original ID.
Only the original administrator with current access can replay that receipt.
Reusing the ID for another operation returns HTTP 409 with `requestIdReused`.
For `revisionChanged`, `impactChanged`, `confirmationExpired`, or `invalidState`,
reload the current state and preview the intended change again. Refresh the
index after a successful write.

### Membership and library access

Group list entries include `identityManaged`. A managed roster is read-only.
Use the member's decimal `userId` in `excludedUserIds` to exclude that user
from all targets of one rule. Other rules remain independent.
`identityGroupsPaused` blocks automatic access across sessions and preserves
manual memberships.

A restricted library requires a matching group grant. Selecting an audience
does not create a grant. Owners and workspace administrators retain control.
Library controllers cannot edit the audience. Remove conflicting grants
explicitly before saving. A restricted group must leave the audience before
its last rule can be removed. A stale revision or conflicting write returns
HTTP 409 and leaves the saved configuration intact.

## Workspace transport contracts

This document owns only Workspace transports. Exact fields are enforced by the
Django and Worker definitions in this repository.

Django JSON schemas inherit `StrictSchema`: ordinary Python field names map to
exact camelCase through Pydantic's shared alias generator. Exceptional wire names
such as `schema_id` to `schema` remain explicit. Python names are not alternate
input aliases; unknown fields and implicit type coercions remain rejected.
Operation validation and malformed JSON share one error-code mapping while
retaining their distinct defaults, method-specific codes and status codes.

Scalar query endpoints share `app_core/http/query.py` to reject unknown or
repeated fields and enforce required field names. Each handler retains its
value rules, error response and authorization order; Ninja still parses typed
parameters before entering the handler. Transcript citations and turn metadata
explicitly accept repeated `sequence` values and do not use the scalar check.

Browser REST and SSE routes are rooted at `/api`. PostgreSQL holds durable
events and grants. Redis carries transient updates. See the [request flow](../architecture/Architecture.md#request-flow)
for Worker ownership. The [older HTTP service](RuntimeHTTP.md) is documented
for historical evidence only.

## Workspace and Session resources

Browser REST and SSE use the signed-in user's authority, current Workspace
membership and resource ownership. A resource ID selects a record; possession
of it grants no access. Agent profiles, definitions and dedicated coordination
Sessions are not entry points for ordinary Session work.

| Action | Method and path | Input |
| --- | --- | --- |
| Update Workspace profile (owner/admin) | `PATCH /api/workspaces/{workspaceId}/profile` | `name`; optional `avatarDataUrl` |
| Read Workspace avatar (current member) | `GET /api/workspaces/{workspaceId}/avatar/{digest}` | Exact current avatar digest |
| List the user's active Sessions | `GET /api/workspaces/{workspaceId}/sessions` | No query fields |
| Create an empty Session | `POST /api/workspaces/{workspaceId}/sessions` | `operationId`, optional `projectId` |
| Read a Session | `GET /api/sessions/{sessionId}` | No Agent selector |
| Update Session metadata | `PATCH /api/sessions/{sessionId}` | One or more of `title`, `isPinned`, `isUnread` |
| Create a Session project | `POST /api/workspaces/{workspaceId}/session-projects` | `name` |
| Submit a message | `POST /api/workspaces/{workspaceId}/sessions/{sessionId}/messages` | `operationId` is required. Include `modelConfigRef` unless the server resolves a default at acceptance. Optional `text`, `thinkingMode`, `attachmentRefs`, `sourceIds`, `useDefaultSources`, `projectId`, `tailAction` |

Workspace profile updates require a trimmed, non-empty `name` of at most 160
characters. Omitting `avatarDataUrl` keeps the avatar; `null` removes it.
Uploads accept base64 PNG, JPEG or WebP data URLs, with at most 1 MiB of decoded
source bytes. The API verifies and decodes the image, applies EXIF orientation,
and stores a centered 256 × 256 PNG without source metadata. Name and avatar
changes commit together. The response is `{workspace: WorkspaceResponse}`;
every Workspace response includes required `avatarUrl` (a first-party path or
`null`). Avatar reads require current active Workspace membership and the exact
current digest, and return `image/png`, `X-Content-Type-Options: nosniff`, and
`Cache-Control: private, no-store`.

Session responses retain the existing Workspace, project, environment, title, origin, status,
pin, attention, active-Run and update metadata, without `agentId` or
`initialInputOrigin`. Projects contain `id`, `workspaceId`, `name` and
`createdAt`, without an Agent binding. Neither creation nor message input
accepts `agentId`.

Session metadata PATCH rejects an empty body, null values and unknown fields.

Send an enabled, current `modelConfigRef` that the caller can use for chat.
Omit the reference and effort to inherit the [chat policy](#workspace-chat-policy)
when a new turn is accepted, including queued turns. Without a policy, an
interactive member can omit both fields if exactly one authorized provider
model is available. Diagnostic models always require an explicit choice.
A failed policy lookup never falls back to another model.
An omitted or null `thinkingMode` uses the policy's
effort for its selected model, then the model's configured effort.
An explicit mode must match the model's supported modes. A locked policy
rejects a different model or effort with `400 chat_policy_locked`. The
server checks the policy again when accepting each turn.

`sessionId=new` creates a Session while accepting its first message. A
`projectId` is allowed only for this new-Session path. Existing Session messages
use explicit `attachmentRefs`; new-Session multipart messages can upload their
initial files. A message without text takes up to 50 attachments. Its images
must be PNG, JPEG or WebP and fit the model input limits.

Session asset responses include a nullable `materialInputRef`. Match transcript
attachments by link `id` first, then by this alias when the same library revision
already had a session input reference. Use the link `id` for submission.

Existing upload, transcript, cancellation, operation recovery and
file access contracts continue to use Session ownership and current resource
authorization. Creating or selecting a Session does not mount an entire Library.

Native interactive message submission can select up to 16 distinct Workspace
Sources with `sourceIds`. Use an array in JSON or repeat the form field for each
Source in a multipart upload. The accepting transaction verifies current read
access and stores the selection for that Run. Subsequent messages select their
own Sources. When members can switch Sources, an empty or omitted selection
adds no shared Sources.

To select the policy defaults, send `useDefaultSources: true` in JSON or
`useDefaultSources=true` in the form. Omit `sourceIds` in that case.
For adjustable defaults, the server excludes Sources that are no longer
readable or ready. An explicit unreadable, foreign, or unready Source
returns `404 source_not_found`.

A fixed selection applies even when both fields are absent. Any explicit
`sourceIds` array, including `[]`, returns `400 chat_policy_locked` under a
lock. If omission selected fixed Sources, a retry with the same operation
ID and an explicit empty list returns `409 operation_conflict`.
Losing access to any fixed Source blocks submission with
`400 chat_policy_unavailable`. Attachments remain available. App-delegated
submissions cannot select shared Sources. For a nonempty fixed selection,
delegated apps receive `403 shared_source_scope_forbidden`.

The receipt binds the request for defaults or the explicit set of IDs.
Reordering IDs preserves the same identity. Changing the selection or the
request for defaults under the same operation ID conflicts. Retrying after
a policy change returns the original receipt if the caller still has access.

### Library upload limits

`GET /api/upload-limits` requires a signed-in session. It returns
`{fileMaxBytes, bodyMaxBytes}` for the current deployment. The body limit
includes all multipart headers, fields, and files. The endpoint rejects query
parameters with HTTP 400. Anonymous requests return HTTP 401.

The Web app accepts up to 1,000 files per selection in personal and shared
libraries. It sends sequential requests of up to 50 files each and checks the
receipt for each batch. A retry keeps confirmed batches out of the queue.
If the connection drops, the server may already have committed the last batch.
Chat attachments retain the 50-file selection limit.

### Manage shared library files

| Action | Method and path | Source access |
| --- | --- | --- |
| Import files | `POST /api/workspaces/{workspaceId}/sources/{sourceId}/objects/import` | Write |
| Read index status | `GET /api/workspaces/{workspaceId}/sources/{sourceId}/objects/index` | Read |
| Index selected files | `POST /api/workspaces/{workspaceId}/sources/{sourceId}/objects/index/retry` | Write |
| Start or retry indexing | `POST /api/workspaces/{workspaceId}/sources/{sourceId}/objects/{objectId}/index/retry` | Write |
| Move files to trash | `POST /api/workspaces/{workspaceId}/sources/{sourceId}/objects/trash` | Write |
| Restore one file | `POST /api/workspaces/{workspaceId}/sources/{sourceId}/objects/{objectId}/restore` | Write |

To move files to trash, send `{"objects":[{"id":"…","sourceVersion":"…"}]}`
with 1 to 1,000 distinct file IDs from one library. HTTP 200 returns
`{deletedIds, failedIds}`. Missing, deleted, out-of-scope and changed files
appear in `failedIds`. The server moves only the matching versions to trash.
The files disappear from search and downloads immediately. Previous answers
remain in the transcript. A new upload can reuse a deleted file’s path under
a new object ID.

To restore a file within 30 days, send `{"deletionGeneration":1}` using the
generation from the trash listing. Restore the parent library first if it is
also in trash. The server checks the original bytes and current permissions.
An occupied path returns HTTP 409 `source_import_path_conflict` and leaves
both files intact. An outdated generation returns HTTP 409
`source_object_changed`. On success the server returns `{"ok":true}` and
reuses the current index or queues eligible files for processing using the
registered document processor. To permanently delete a file before it expires,
use the [batch purge endpoint](#batch-restore-and-permanent-deletion).

Import accepts `multipart/form-data` with one to 50 repeated `files` parts
and an equal number of repeated `displayPaths` parts in the same order.
Each path is relative, uses POSIX separators, and is unique in the request.
A batch can mix `.doc`, `.docx`, `.pdf`, `.txt`, and `.md` files. Each filename
and path must have matching extensions, ignoring case. The server sets the
content type from the extension, regardless of the MIME type sent by the
client. An unsupported or mismatched extension returns HTTP 400
`source_import_unsupported_type`. The Workspace upload and document processor
size limits apply.

HTTP 202 returns `{objects, processingSpecDigest}` when the Source objects
and durable indexing tasks commit. The background worker processes file contents
independently of any Run. Plain text and Markdown must be UTF-8. A missing document
processor registration returns HTTP 503 `material_processor_unavailable`.
A registered processor can accept work while its worker is offline.

A repeated upload to the same path with the same digest and routing metadata
reuses the object, version, and current-specification task. Changes to bytes or
to processor routing metadata keep the object ID and advance the content
generation and Source version.
The current version is the version exposed through Source reads. The earlier
original remains in storage until file or library cleanup. A failed batch
leaves existing Source objects and tasks intact. The existing deleted-resource
maintenance command reclaims abandoned upload keys after its configured age
cutoff.

The index lists ready files with a supported path extension. It returns
`{objects, processingSpecDigest, nextCursor}`. Each object contains
`objectId`, `displayPath`, `sourceVersion`, `contentGeneration`, `state`,
`attemptCount`, and a nullable `errorCode`.
The `state` is `unindexed`, `pending`, `running`, `failed`, or `indexed`.
`indexed` requires a published representation for that exact content
generation and processing specification. Pass the returned `nextCursor`
as `cursor` to read the next page of up to 100 files. A null cursor marks
the end. The specification digest is null when no document processor is
registered.

Retry uses the current version and processing specification. An `unindexed` file
can start indexing without another upload. A `failed` task resets to `pending`
with zero attempts. Both return HTTP 202 with `{object, processingSpecDigest}`.
A pending, running, or indexed file returns HTTP 409 `source_index_not_failed`.
An unsupported path extension returns HTTP 404 `source_object_not_found`. If the
stored filename or content type does not match the path extension, retry returns
HTTP 409 `source_index_unsupported_type`. Reimport the file to correct its metadata.

For batch indexing, send `{processingSpecDigest, objects}`. Use the digest
from the index response and 1 to 1,000 unique `{id, sourceVersion}` entries.
HTTP 202 returns `{acceptedIds, failedIds}`. Each requested ID appears once,
in request order within its list. Poll the index for completion.

Only current `unindexed` or `failed` files can enter the queue. Stale,
unavailable, unsupported, active and already indexed files appear in
`failedIds`. A changed processor or concurrent admission conflict returns
HTTP 409 `source_index_changed` for the whole batch. Refresh the index
before retrying. An unavailable processor returns HTTP 503.

### Workspace presentation

Workspace presentation uses
`GET /api/workspaces/{workspaceId}/presentation/events`, with only optional
`sessionId` and `Last-Event-ID` for recovery. Its frame identity is
`workspaceId` plus nullable `sessionId`; navigation carries the current Session
records. Unknown selectors, including `agentId`, fail validation. Browser title
and favicon belong to the Workspace layout, using its name and avatar (or its
name's first character when no avatar is set) through Session and settings navigation.

The feed emits `kind: "viewRevision"` initially and when its decimal-string
`contextRevision`, `historyRevision`, `workRevision`, or `subagentsRevision`
changes. A Session's subagent revision follows durable `subagent.run` Job
insertion, deletion, actual status changes, and committed child snapshots;
lease heartbeats do not advance it. Open child details refresh on this revision
while the Job remains running. The source mutation and presentation dirty key commit atomically. The
existing scoped notification listener and its 30-second durable reconciliation
recover changes after a lost notification.

`GET /api/sessions/{sessionId}/subagents` returns
`workspace.session.subagents.v1` with `sessionId` and `agents`, including terminal
history. Each agent has `runtimeJobId`, original `callId`, `childSessionId`,
`parentAgentRunId`, `parentTurnId`, `description`, `prompt`, raw Job `status`,
`createdAtMs`, and `updatedAtMs`. Appending `/{runtimeJobId}` returns
`workspace.session.subagent.v1` with `sessionId`, `agent`, and typed `messages`.
The parent Session's owner and current Workspace membership authorize both reads;
a child identity never authorizes a separate platform Session. Responses use
`Cache-Control: no-store`.

An active Run also emits an `activity` frame with exactly `schema:
"workspace.presentation.v1"`, `kind: "activity"`, `workspaceId`, `sessionId`,
`agentRunId`, `sourceHighWater`, and `activity`. The activity is `thinking` for
the current model phase, `working` for tools and other execution, or
`waitingInput` for a currently registered question wait bound to that Run
and its authorization. It follows the authority checkpoint from the same database
snapshot and carries no event cursor. Reconnecting restores the current value;
consuming the wait clears `waitingInput`, including when the transcript water is
unchanged. A terminal checkpoint clears active activity. Only applied checkpoints
acknowledge transcript delivery. These display states add no question or answer
submission by themselves.

When the Worker pauses for `request_user_input`, the same feed sends `kind: "question"`
with `workspaceId`, `sessionId`, `agentRunId`, `sourceHighWater`, and `question`.
The question is either null, clearing the pending card, or exactly
`{questionId, continuationId, turnId, question, options}`. `question` is the prompt
string and `options` is a string array. This frame follows the same-snapshot
authority checkpoint and activity, has no cursor, and restores the current
pending question after refresh. Private tool-call data and authorization digests
are not exposed in this frame. Accepting a response, consuming the wait or
stopping its Run clears the card. Reconnecting restores only a live wait.

If the Run ends with an unanswered question, the Session keeps the original
tool call with its choices and a matching interrupted result (`action: "aborted"`).
This preserves context for a later user message without reopening the prompt.
Only the model can ask a new question. Clients cannot submit `aborted` as a
response or answer an old question on a new Run.

`POST /api/sessions/{sessionId}/agent-runs/{agentRunId}/questions/{questionId}/responses`
accepts exactly `operationId`, `continuationId`, `action: "answer" | "skip"`, and
an optional `answer`. Answer actions require a nonempty answer string, which may
combine selected option numbers and free text. Skip actions omit `answer`.
HTTP 202 uses the ordinary hosted operation receipt with command
`respondQuestion`, preserving the original Run and its initial turn identity.
The response is accepted durably before waking that Run's original lifecycle Job.
Its receipt clears the question card and changes activity to `working`, including
after refresh while the question is pending. Retry uncertain requests
with the same operation ID, or look up
`GET /api/workspaces/{workspaceId}/operations/respondQuestion/{operationId}`.
Reusing an identity with different content or question binding returns 409.
Current Session ownership, Workspace membership and original Run authorization
still apply to requests and receipt recovery.

Migration `0040_question_responses` enables the receipt command and rejects any
remaining `runtime.await_question.v1` wait. Those old records have no authoritative
question body to copy; they must be resolved or reconstructed from authoritative
records before upgrading. New pending records use `runtime.await_question.v2`.

## Hosted command acceptance

`POST /api/workspaces/{workspaceId}/sessions` (`createSession`) and
`POST /api/workspaces/{workspaceId}/sessions/{sessionId}/messages`
(`submitMessage`, including `sessionId=new`) require `operationId` in JSON or
the supported multipart form. It is 1–128 ASCII letters, digits, or `- _ . :`.
Unknown fields and missing operation identities fail validation. A caller creates
one identity for one intended command and retains it across uncertain responses.

An accepted create returns HTTP 201; an accepted submission returns HTTP 202.
Both return exactly `operationId`, `command`, `status: "accepted"`, `sessionId`,
`agentRunId`, and `turnId`. The last two fields are null for `createSession`.
The receipt records acceptance, not the current Run state or a Session snapshot.
Read the Session and Run separately; a replay after completion still returns the
original accepted identities.

`GET /api/workspaces/{workspaceId}/operations/{command}/{operationId}` retrieves
the same receipt with HTTP 200 and `Cache-Control: no-store` without starting execution.
Unknown query fields are rejected. A missing receipt
returns HTTP 404 `operation_not_found`. Loss of access also returns 404; neither
response authorizes a client to replace an uncertain operation identity.

Receipt identity is scoped by authenticated user, Workspace, command, and
`operationId`. The server hashes the validated command input, including its
target Session and upload content identities. Model defaults and server-generated
attachment IDs are not request identity. A matching replay returns the original
receipt without repeating current model selection, queue admission, or lifecycle
scheduling. Changed input under the same identity returns HTTP 409
`operation_conflict`, after current resource authorization. An unavailable
original resource returns HTTP 410 `operation_resource_unavailable`; retrying
does not recreate deleted resources.

Business rows and the receipt commit in one transaction. Failed admission does
not consume the identity. A scheduling failure after acceptance is reconciled
against the same Run. This is command acceptance deduplication, not an
exactly-once guarantee for model calls or external tool effects. Existing
commands without operation identities are not reconstructed from message text.

Public message submission checks membership and resource authorization
before accepting work. A receipt identifies one command and its accepted
result. Reusing an identity for changed input fails.

Queue admission waits for the cross-replica transaction lock, then checks the
committed queue counts. The lock is released when that transaction ends.

The browser retains pending identity and input digests in tab-scoped storage,
without persisting prompts or file bytes. Uncertain retries keep the same ID,
including when a later retry is rejected. Explicit correction of an unresolved
message also keeps that ID: if the original input wins the race, the correction
conflicts and the original receipt is recovered. A receipt lookup alone does
not prove which input version was accepted; the user must inspect that Session.
Receipt recovery does not cancel execution or repeat external tool effects.

## Session environment reads

Session responses include `currentEnvironmentId` and `executionMode: "perRun"`.
`GET /api/sessions/{sessionId}/agent-runs/{agentRunId}/environment` reads the Run's
immutable logical environment binding under current Session access. It rejects query fields, performs no repair or admission, and returns
`Cache-Control: no-store`. An environment ID is not a capability or evidence of
physical process persistence. See [Session environments](../../development/SessionEnvironments.md)
for identity, authorization and migration boundaries.

## Model input images

Only authorized inputs can reach the model. The Worker converts accepted
image inputs to SDK messages for the selected route. File access remains
scoped to the requesting workspace and session.

## Trash pagination

`DELETE /api/sessions/{sessionId}` confirms permanent deletion only after Run
termination, task cleanup, controller release and physical retirement are settled.
The API records permanent deletion intent under the Session lock before
cancellation; new Run admission then returns HTTP 409 `session_delete_pending`
and restoration is unavailable. Cancellation still in progress or an unconfirmed
purge returns HTTP 503; the Session remains visible and the same deletion can be
retried. The API erases the
parent and child Session bodies atomically with the permanent Session tombstone,
retaining authorization and cleanup receipts. A repeated confirmed deletion
returns HTTP 200.

Confirmed deletion denies subsequent workspace snapshot and checkpoint
access. Physical snapshot bytes are reclaimed by `gc_deleted_resources` after
its retention cutoff; deletion does not perform filesystem enumeration in the
HTTP request. On local POSIX storage an already opened authorized download can
finish after the file name is reclaimed. The collector only considers permanently
purged Sessions, so restorable trash retains its files.

`GET /api/workspaces/{workspaceId}/trash` lists the caller’s deleted private
library files, images and saved artifacts (`kind: library`) alongside deleted
shared libraries the caller can currently manage (`kind: source`) and files
in live shared libraries the caller can write to (`kind: sourceObject`).
Shared file rows carry the original path in `title`, plus `sourceId`,
`sourceName`, `deletionGeneration`, and `canPurge`. Search matches the path or library name.
The list excludes expired and permanently deleted items. The existing
`kind=library`, private scope, original-location and deleted-by filters limit the
list to private items. Shared-library rows omit deleted-by details.

A page contains at most 50 entries, ordered by deletion time descending, then
kind and ID ascending. The cursor is bound to the workspace and filters.
Session deletion marks the Session permanently deleted and makes its workspace
file tree eligible for the existing collector.

## Batch restore and permanent deletion

`POST /api/workspaces/{workspaceId}/trash/restore` restores selected items.
`POST /api/workspaces/{workspaceId}/trash/purge` permanently deletes them.
Both require a signed-in workspace member and a valid CSRF token.

Send a JSON object with an `items` array of 1 to 1,000 entries. Copy only
the fields below from the trash listing. Each `kind` and `id` pair must be
unique within the request.

| Kind | Required fields | Restore | Permanently delete |
| --- | --- | --- | --- |
| `library` | `kind`, `id`, `deletedAt` | Owner | Owner |
| `source` | `kind`, `id`, `deletedAt` | Control | Control |
| `sourceObject` | `kind`, `id`, `sourceId`, `deletionGeneration` | Write | Control |

For a selection across pages, follow `nextCursor` and split the selected
items into batches. Query parameters, duplicate entries, and invalid request
bodies return HTTP 400 before any item changes. Missing authentication returns
HTTP 401, a failed CSRF check returns HTTP 403, and missing workspace
membership returns HTTP 404.

The server checks permissions and the deletion timestamp or generation for
each item. The listing's `canPurge` reflects access at read time only. If
someone restores and deletes an item again, the earlier selection fails.

Each item commits independently. HTTP 200 reports zero-based positions in
the request, even when some actions fail. In this example, another file
occupies the second item's original path. Both files remain intact.

```json
{"succeeded":[0,2],"failed":[{"index":1,"error":"source_import_path_conflict"}]}
```

## Transcript page and committed patch reads

`GET /api/sessions/{sessionId}/transcript` returns the
`transcript.page.v1` display read model. An initial request captures the current
Session source high-water and current projection generation on the server. A
retry of the frozen tail supplies exactly `sourceHighWater` and
`projectionGeneration`; an older-page request additionally supplies the opaque
`olderCursor`. The cursor is bound to the Session, projection version,
generation, high-water, and stable display order. Pages are ascending even
though PostgreSQL reads the page index in descending order.
`resumeCursors` contains one Session display stream (`workspace-transcript.v1`)
whose cursor is the canonical Session source sequence. It is deliberately not
an AgentRun SSE cursor, so the number of runs cannot exhaust the page cursor
budget.
Tool blocks contain exactly one of inline `summary` or bounded `summaryRef`;
large summaries use the same stable `session-event:<eventId>:<field>` reference
scheme as other transcript text and do not stall page cursors.

`GET /api/sessions/{sessionId}/transcript/content` accepts exactly
`projectionGeneration`, `refId`, `revision`, `byteLength` and `offset`. It returns
`transcript.content.range.v1` with at most 64 KiB and a UTF-8 continuation offset.
Every request rechecks ownership and membership and returns `Cache-Control: no-store`.
For `session-event:<eventId>:<field>`, the API looks up the event within
the authorized session. It resolves the visible field and verifies the reference. `tool-output:<callId>` reads serve complete inline
content from the committed tool result. Newly observed spills can also resolve
through a hosted immutable UTF-8 capture keyed by the committed event. The host
observes the successful create-only write, then publishes the matching byte range
after the fenced event commit; publication also verifies the event's Execution
against the existing execution-start ledger. Session event fields are unchanged.
Reads use at most two 64 KiB database chunks and verify each chunk's length and
SHA-256. No initial read or continuation falls back to a current workspace path
or snapshot. Old, missing, purged, corrupt, or not-yet-published captures return
HTTP 409 `transcript_content_unavailable`; the committed event and preview remain.
Archive failure, restart before publication, or exhausted capture budgets may
leave full text unavailable without changing tool success or replaying a tool.
Session deletion denies reads immediately and purges captured bytes, retaining
a tombstone. Membership loss
denies subsequent reads but does not delete shared history.
Message text loads automatically and renders as one Markdown
document. Tool detail navigation replaces the current range rather than appending
all previously loaded output.

`GET /api/sessions/{sessionId}/transcript/patches` reads committed display
patches strictly after `afterSourceHighWater` and through one frozen
`throughSourceHighWater`. The first request may omit the through-water and lets
the server capture it; continuations reuse the returned value. Results use
`transcript.patch.page.v1`, contain at most 128 patches, and never reconstruct
patches by scanning raw Session events.

Both routes recheck Session ownership and current Workspace membership on every
request and return `Cache-Control: no-store`. The Python API authorizes, binds,
and transports these contracts; it does not implement display projection.
The API reads durable events and projects the transcript for the authorized
viewer. A reconnect can reload a bounded page. The browser must preserve
its applied cursor until the corresponding updates have been accepted.

## Workspace citation presentation

The retired Session-history response is not a citation transport. Citation
summaries have exactly `citationId`, `inputRef`, `displayName`,
`sourceToolCallId`, and `sourceUrl`. Source URLs are first-party
`/api/citations/{citationId}` detail routes, not arbitrary model-supplied links.
Preview authorization is checked on every access.

`GET /api/sessions/{sessionId}/agent-runs/{agentRunId}/citations` returns a no-store
snapshot with exactly `schema: "workspace.citations.v3"`, `sessionId`, `agentRunId`,
`throughSequence`, `citations`, and `answer`. It requires the run owner and current workspace
membership; unknown query parameters fail. The snapshot rebuilds verified
projections from committed events through a captured sequence, under the run
projection lock, so it works before terminal lifecycle reconciliation.

`citations` lists all verified tool sources the caller can still access.
`answer` is `null` for runs created before migration 0080. Those runs keep their
original source cards. For new runs, `answer` contains two fields.

- `sourceSequence` is the decimal string for the final assistant message's
  Session sequence, or `null` until the message commits.
- `references` lists the selected sources in order of first use. Each entry
  contains the passage's `ref`, the verified `citationId`, and a one-based
  `number`. Repeated references keep their number. An empty array means
  the answer has no verified references.

Citation snapshots remain an independently authorized resource API and do not
advance the Session stream cursor. Transcript blocks do not embed citations.
`GET /api/sessions/{sessionId}/transcript/citations?sequence=...` accepts 1–128
canonical Session source sequences (repeated `sequence` parameters). It returns
`{sessionId, bindings: [{sourceSequence, sourceToolCallId, snapshot}]}` with no-store
caching. Only tool-call events in the authorized Session are resolved. Each
binding filters both `citations` and `answer.references` by the recorded call ID.
Numbers retain their positions in the full answer. The endpoint omits missing
and non-tool sequences and collapses duplicate requests.
Unknown parameters fail. A tool result retains the tool call's original order key.

The browser requests only loaded tool blocks, refreshes after committed transcript
changes or recovery, and discards superseded or disposed requests. Tool-source
buttons open the authorized detail and preview panel. For a citation inside the
body of a shared TXT or Markdown file, the detail locator gives the one-based
`startLine` and `endLine` in the original file, and preview returns that file.
The stored evidence locator still refers to the indexed representation.
Unavailable citations fail locally; refresh failures have an explicit retry.
Each citation summary includes `passage`. A verified sentence provides
`startLine`, `endLine`, `pageStart` and `pageEnd`. Line numbers refer to the
canonical text. Both page numbers are null when page data is unavailable.
File-level and historical summaries have `passage: null`. The browser links
each claim to the selected text and groups attachments by file version.
Workspace verifies the cited text and leaves interpretation to the reader.

`GET /api/citations/{citationId}/passage` requires the preview permission
`artifacts:read` and checks the current grant and captured revision. It returns
a no-store response containing `citationId` and consecutive `lines`. Each line
provides its one-based `number`, `text`, `highlightStart` and `highlightEnd`.
Offsets count UTF-16 code units in the returned line and exclude the end.
Both offsets are null for context. Each side includes at most 12 additional
lines and 8 KiB of context. The server checks the canonical revision and
verifies every 64 KiB block covering the window, the selected bytes and the
recorded line range. It does not read the rest of the file. Unknown query parameters return 400.
Missing or inaccessible evidence returns 404. Stale versions and inconsistent
passage boundaries return 409. File previews keep their original route.

### Material access

The API checks workspace membership and document permissions before releasing
content. The document worker registers its processing specification before
serving materials. An authorized tool call can read a cited source only while
the caller retains access. Shared read permission does not grant publication
rights. See [document processing](../operations/DocumentProcessing.md).

Nonzero Session stream cursors use the exact `v1.<base64url>` wire prefix with
payload schema `session.stream.cursor.v1`; `0-0` is the only initial sentinel.
AgentRun authorization uses `workspace.agent_run_authorization.v2` and signature
domain `workspace:agent-run-authorization:v2`, signing `environmentProfile` and
`environmentProfileDigest`, including its network policy. Historical signed
records are preserved by explicit migrations. Administrators configure defaults through
`GET/PATCH /api/workspaces/{workspaceId}/environment-settings`; see
[environment network policy](../architecture/EnvironmentNetwork.md).
GET returns, for example,
`{"network":"disabled","cpuMilli":2000,"memoryBytes":4294967296,"workspaceBytes":10737418240,"revision":2}`.
PATCH accepts any nonempty subset of the four policy fields; `revision` is not
writable. CPU uses positive integer milli-cores through `4294967295`. Memory
and workspace space use positive integer bytes through `9007199254740991`.
Nulls, booleans, fractional values and unknown fields are rejected. Only an
actual policy change advances the revision. Workspace space is a data budget,
not a live filesystem quota. Existing environment and authorization snapshots
remain unchanged.
Knowledge processing
specifications use the immutable Centaeris processor version `1.0.0`.

Secrets never belong in ordinary responses, logs, documentation, or checked-in
examples. Explicit credential-delivery endpoints are restricted to their
authenticated caller and return no-store responses.

Hosted message submission atomically enforces the Workspace initial-queue budget
and the global initial-queue budget. A full Workspace returns HTTP 429 with
`workspace_execution_queue_full`; global saturation returns HTTP 503 with
`execution_queue_full`. Concurrent admissions wait for the transaction holding
the admission lock, then check the remaining capacity. Queue-full responses carry
`Retry-After: 5`; a rejected request creates no Session, AgentRun or authorization.
An initially queued run that expires records `execution_queue_expired` and follows
Runtime's normal cancellation protocol; logical waits do not expire this way.

### Chat processing

The API authorizes and stores the accepted run. The chat worker claims it
under a PostgreSQL lease. The Worker uses provider SDK clients. Usage and
model responses retain their original identifiers across delivery retries.
See [model admission](../architecture/HostedModelAdmission.md) and
[Web presentation](../architecture/WebPresentation.md) for the recovery
boundaries.

Workspace and Session creation generate `ws_` and `session_`
identifiers followed by 16 case-sensitive Base64url characters (`A-Z`, `a-z`,
`0-9`, `-`, `_`), encoding 12 cryptographically random bytes without padding.
Other resource identifiers retain their own generation rules. Resource IDs are
opaque, immutable references: clients must not split, lowercase, or reinterpret
them. Creating these resources through the ORM retries generated primary-key
collisions up to three total attempts; explicit IDs and other integrity errors
fail. Possession of an ID does not grant access: ownership and workspace
membership checks still apply.

## Retired Agent and application transports

Agent profile/definition, coordination, private input/history, dispatch/return,
business-branch and user-app grant endpoints are no longer registered. The
`/api/v1/chats` Chat/Message/File API and its settings integration guide are
retired with those targets. Old bearer grants do not authorize the retained
Session endpoints. These routes have no compatibility aliases or replacement
embedding contract in this revision.

## BusinessApplication registration

Application records remain available through these management endpoints:

| Endpoint | Authority and result |
| --- | --- |
| `GET /api/business-apps` | Signed-in user; `{apps}` containing active records only |
| `GET /api/admin/business-apps` | Superuser; `{apps}` containing all registered records |
| `POST /api/admin/business-apps` | Superuser; `{name}` creates a pending record; HTTP 201 `{app}` |
| `PATCH /api/admin/business-apps/{appId}` | Superuser; `{status: "active"}` or `{status: "revoked"}`; `{app}` |

An app contains exactly `id`, `name` and `status`; status is `pending`, `active`
or `revoked`. Name is nonempty and at most 160 characters. Updating an unknown
record returns 404 `business_app_not_found`; updating a revoked record returns
409 `business_app_revoked`. Registration issues no access token and grants no
Session, model or file authority. See [Business API](BusinessAPI.md) for the
retired usage boundary.

## Execution recovery scheduling

A chat worker claims eligible work from PostgreSQL. Durable responses and
tool outcomes govern recovery. See [worker recovery](../architecture/Architecture.md#run-lifecycle-dispatch)
for ownership and replay semantics.

## Plugin management isolation

`GET /api/workspaces/{workspaceId}/plugins` returns the validated inventory and
per-package interface errors without starting a chat worker. `mcpServers` and `hooks`
are `null` until inspected, not empty success results. The required `errors`
array is scoped to each plugin. `GET .../plugins/{pluginName}` independently
inspects that package through the existing exact v1 MCP and Hook projections;
unavailable or invalid contributions remain `null` with explicit error codes.

Enabling validates only the target package and rejects errors with
`workspace_plugin_unavailable`. A package changed during validation requires a
new inspection. Disabling does not start a chat worker. Global catalog integrity
errors still fail the request; missing package files are isolated in management
but remain errors for execution. Enabled invalid packages are never silently
removed from AgentRun activations.

Bearer credential management loads independently. `mcpCredentialRefs` contains
deduplicated references read from digest-verified installed v1 transport metadata,
independent of full tool contract validation or chat worker availability. Unreadable
credential metadata returns `null` with `plugin_credentials_unavailable`, not an
invented reference. The UI supplies references automatically and shows one Token
input per reference; shared references do not create duplicate inputs.

Create and rotate accept either a bare Token or `Bearer <Token>`, trim surrounding
whitespace, and encrypt only the Token. Empty values, embedded whitespace/control
characters, and full `Authorization:` header lines are rejected. Saved credentials
remain manageable if declarations fail. Saving credentials does not establish
tool availability or bypass contract validation; execution remains strict v1.

### Read-only Office preview

`GET /api/office-preview/{ownerKind}/{objectId}?lang=zh-CN|en` provides an
authenticated, read-only PDF preview for a DOCX, XLSX or PPTX
`userLibraryObject`, `sourceObject` or `artifact`. If the exact content
generation, SHA-256 digest and document processing specification have already
produced a representation, the response streams it as `application/pdf`.
Otherwise the endpoint atomically queues the existing LibreOffice-backed
document processing task and returns a small `202` loading page that refreshes
until the representation is ready.

Every request repeats user and owner permission checks. A changed generation or
digest selects a new immutable representation instead of reusing stale output.
Responses are not cached; unsupported formats return 415, inaccessible objects
404, and unavailable or invalid processing configuration returns 503. The
endpoint does not expose a write or save route. Original files remain available
through their existing authenticated download endpoints.

### Bounded material tool results

`read_material` reads an authorized document from `input_ref`. Callers can
specify the expected `representation_id`, a one-based `start_line`, and
`max_lines`. A ready result includes the delivered text and locator.
Pass `page.nextCursor` as the only `cursor` argument to read the next page
of that representation. A pending response includes Run-owned processing
operations. The `delivery: "execution_file"` form accepts only an
`input_ref` and opens the original through the execution Host.

`search_materials` returns `hits`, `no_hits`, or `not_searchable`
alongside `effectiveScope` and `coverage`. Pass only `page.nextCursor`
as `cursor` for the next ranked page. Pass only `preparation.nextCursor`
as `processing_cursor` to enqueue more missing representations. Use each
hit's `readMaterial` arguments to open the same representation in context.
Locators use UTF-8 byte ranges with an exclusive end. Only returned
content can support a citation.

The platform retains result snapshots with the source SessionEvent.
Continuations recheck current source permissions, generation, processing
identity and their session bindings. A catalog rollout should deploy the
matching API and chat worker together after active Runs drain.

### Artifact publication tool

`publish_artifact` accepts one completed file by its absolute `path` under
`/mnt/data`. The tool returns a structured publication result. `published`
includes the verified artifact reference, filename, content type, size and
digest. The Worker attaches the corresponding publication to the final reply.

`failed` includes a `reasonCode`, `nextAction` and a short explanation.
`unconfirmed` includes the original `publicationId` and means that the Worker
could not establish delivery. The Worker reconciles ambiguous responses under
that original identity using the existing status endpoint. A new tool call
has a different publication identity. Only a verified receipt yields an
`artifact_published` event.

## Workspace guide

`GET /api/workspaces/{workspaceId}/guide` returns
`{ "guide": { "dismissed": false, "steps": [{ "id": "materials", "completed": false }] } }`.
Owners and administrators receive steps in this order: `models`, `materials`,
`plugins`, `connections`, `conversation`. Members receive `materials` and
`conversation`. Both methods require browser session authentication and
current membership in an active workspace; missing membership returns
`404 workspace_not_found`, including for platform operators.

`PATCH` on the same URL accepts `dismissed` and/or `manualSteps` (for example
`{ "manualSteps": { "materials": false } }`) and requires CSRF. It returns the
same envelope. Unknown fields or step IDs, query parameters, empty requests and
non-boolean values are rejected. Members cannot change administrator-only steps.
Manual values, including false, persist and override automatic completion. The user is
always the authenticated recipient. Dismissal persists independently for each
user/workspace and survives application updates. Repeated identical PATCHes
preserve the dismissal timestamp. GET never creates a state record.

Completion is recomputed from authoritative records:

- `models`: a current, enabled workspace model with an enabled, unarchived
  provider and a saved provider credential; diagnostic models do not count.
- `materials`: a non-deleted personal file/image owned by the recipient, or a
  non-deleted file in a ready workspace source that the recipient may read.
  Owner/admin source access and member group grants follow existing source rules.
- `plugins`: an installed, enabled package with readable, valid package and
  connector metadata.
- `connections`: an installed service whose declaration requires no credentials,
  or whose required credential is saved in this workspace. This indicates
  configuration only; no live service connection is tested.
- `conversation`: an interactive AgentRun by the recipient in an active session
  they own in this workspace. Empty sessions do not count.

Invalid package metadata returns `503 plugin_catalog_invalid`; an enablement
without an installation returns `409 workspace_plugin_enablement_invalid`.
Failed completion checks or persistence do not acknowledge a dismissal.


## Workspace model access

`GET /api/workspaces/{workspaceId}/models` lists models for resource
administrators. The response includes the workspace's custom `groups` with
`id` and `name`. Each model's `access` contains `chat`, `title` and
`revision`. A member's chat picker only lists models they can use.
Permission to configure a provider does not grant permission to use it.

Each audience has two fields, `allMembers` and `groupIds`.

| `allMembers` | `groupIds` | Who can use the model for this purpose |
|---|---|---|
| `true` | Empty | All current workspace members |
| `false` | One or more distinct custom group IDs in this workspace | Current members of any listed group |
| `false` | Empty | Nobody |

An audience that combines `allMembers: true` with group IDs, repeats a group
or refers to an unknown group returns `400 model_access_invalid`. Deleting
the last selected group leaves an empty audience.

Under `/api/workspaces/{workspaceId}`, administrators can save a connection
with `POST /model-provider-templates/{templateId}/instantiate`. The request
takes only `secret` and creates no models.

For a saved connection, use `/model-providers/{providerId}` under the same
workspace. Both requests require an administrator session and a CSRF token.

| Request | Body | Result |
|---|---|---|
| `POST /discover` | `{}` | A read-only preview of upstream `models` with a `configured` flag and signed `snapshot` for each model. |
| `POST /import` | `models` with 1 to 500 selections | `added` and `existing` list model names. Existing models and their permissions stay unchanged. |

Discovery lists only models returned by the upstream service. The local catalog
can supply capabilities for an exact endpoint, protocol and model ID match.
If discovery fails, the workspace keeps the existing models and permissions.

Send each selected `modelName` and its `snapshot`. Supply `contextTokens`
or `maxOutputTokens` only when the preview returns `null` for that limit.
The output limit must be lower than the context limit. Snapshots expire
after 15 minutes. On `409 model_discovery_stale`, request another preview
and confirm the selection again.

Imported models start with both audiences empty. For manual creation,
`POST /models` accepts an optional `access` with both audiences.
If you omit `access` on that request, both default to
all members. To edit either audience, send both in `PATCH /models/{modelId}`
with the current `access.revision`. Reload on `409 model_access_changed`.
An access-only update keeps the model ID. Omitting `access` on an ordinary
edit preserves the existing selection.

Changing a model's provider, protocol or endpoint preserves its audiences.
Each explicit selection must reference a current model ID. Use the updated
ID from the response or refresh the list after a provider change. Accepted
turns retain their original model ID and thinking mode. Before dispatch,
the runtime checks that the model, credentials and permissions are still
valid. Replaying a submission returns the original receipt if authorized.

## Group feature access

Workspace owners and administrators read and replace the selection at
`/api/workspaces/{workspaceId}/groups/{groupId}/features`. GET and PUT return
`{items, revision}`. PUT requires both fields and a CSRF token. A stale
revision returns 409. Reload the group before saving again.

The all-members group starts at revision zero with the existing sidebar
selection of supported features plus `agent`. Upgrading keeps existing access until an administrator
saves a selection. The group editor replaces the workspace navigation editor.
Each explicit selection contains distinct navigation IDs including `agent`.
A custom group can send `items: null` to inherit. Explicit groups replace the
baseline. Members of several explicit groups get their intersection.

Workspace summaries expose `navigationItems` for display and `featureItems`
for access. Null feature items leave existing resource permissions in force.
Owners and administrators retain management access. The available IDs are
`agent`, `library` and `extensions`. Older placeholder entries are ignored.

Library browsing and chat retrieval have separate entry points. The account
library remains available if another active workspace permits it. Search
uses the current workspace. Session uploads still work without the library.
`GET /api/workspaces/{workspaceId}/chat-sources` returns `sources` with
`id`, `name` and `status` for readable, ready sources when the member can
switch sources. A fixed selection returns an empty list. Source audiences and
chat policies still govern retrieval.

## Workspace chat policy

The following paths start with `/api/workspaces/{workspaceId}`. All use the
signed-in browser session. PUT and POST require a CSRF token.

| Request | Result |
| --- | --- |
| `GET /chat-policy` | Current member's effective `modelConfigRef`, `allowModelSwitch`, `thinkingMode`, `sourceIds`, and `allowSourceSwitch` |
| `GET /groups/{groupId}/chat-policy` | Saved `policy`, group `effective` settings, authorized `models` and `sources`, and `issues` |
| `POST /groups/{groupId}/chat-policy/preview` | The same envelope for a draft, without saving it |
| `PUT /groups/{groupId}/chat-policy` | The saved envelope with the next revision |

The group endpoints require a workspace owner or administrator. Preview
accepts an optional `membershipId` for an active member of that group.
The `models` and `sources` lists in a member preview include only the
effective model and shared Sources. The group envelope also contains
`inheritedModelConfigRef`. For custom groups this is the explicit workspace
model ID if the group and any previewed member can use it. Otherwise it
is null. Each issue has a `code` and the affected `groupIds`.

| Issue code | Cause |
| --- | --- |
| `priority_invalid` | The all-members group has a nonzero priority. |
| `model_unavailable`, `source_unavailable` | The group lacks access or the resource is unavailable. |
| `model_required`, `thinking_mode_unsupported` | The lock or effort has no target, or the model does not support the effort. |
| `model_conflict`, `thinking_mode_conflict`, `switch_conflict`, `sources_conflict` | Equal-priority groups disagree on a setting. |
| `sources_required` | A Source lock lacks an explicit or inherited list. |
| `lock_conflict`, `source_lock_conflict` | Multiple locks disagree on the model or Sources, or a group tries to override a workspace lock. |

Send all seven fields in a draft or a replacement policy.

| Field | Value |
| --- | --- |
| `revision` | Current revision, initially 0 |
| `priority` | Use an integer from 0 through 100 for previews and saves. Higher values take precedence. The all-members group uses 0. Older values above 100 remain readable until edited. |
| `modelConfigRef` | Current model ID authorized for chat for the whole group, or null |
| `allowModelSwitch` | Boolean or null. False locks both the model and thinking mode. |
| `thinkingMode` | One of the selected model's supported modes, or null |
| `sourceIds` | Up to 16 distinct ready, readable shared Source IDs, or null. An empty array clears the inherited selection. |
| `allowSourceSwitch` | Boolean or null. False locks the Source list independently of the model. |

The all-members group supplies workspace defaults. Each null field in a
custom group inherits independently. Higher priority wins for each field.
A group's Source list replaces the workspace list. A policy can select the
only available model if no model is specified. Setting a model lock or effort
requires an explicit group model or an explicit workspace model to inherit.
A single available model cannot satisfy that requirement.

A Source lock needs an explicit list in the group or its workspace.
The list can include several Sources. Use `[]` to prevent selection of any
shared Sources. A lock takes precedence over adjustable defaults. A group
cannot lift a workspace lock.

A stale write or preview returns `409 chat_policy_changed`. Invalid targets,
incompatible locks, and equal-priority disagreements for overlapping groups
return issues on preview. Saving them returns `409 chat_policy_invalid` and
keeps the previous revision. If several groups need repair, you can clear
an unavailable model or remove an unsupported thinking mode one group at
a time. Clearing the mode keeps the model and its lock in place.
You can also remove unavailable Sources while keeping the readable entries.
Keep unrelated settings unchanged. A successful repair lists any remaining
issues. Members with a broken lock cannot send until their policies agree.
Policy edits never change model audiences or Source grants.

A saved target follows new revisions of the same model family. Removing
and recreating a model under the same name creates a different family.
An unavailable target never selects another model automatically. Conflicts
that arise after publication block submission with `400 chat_policy_unavailable`.
Members who may switch models can still explicitly select an authorized
alternative when their configured model is unavailable. The member endpoint
returns `409 chat_policy_unavailable` when it cannot resolve the policy.

## Personal chat preferences

Use `GET` or `PATCH /api/workspaces/{workspaceId}/chat-preferences` with
the current member's session. A read returns `revision` zero until the
first write. A write requires CSRF protection, the last `revision`, and
at least one of the following changes.

- Send `modelConfigRef` and `thinkingMode` together. A specific effort
  requires an explicit, authorized model. A saved model choice follows
  revisions of the same model family. A member may explicitly select an
  available diagnostic model. Automatic selection and administrator defaults
  require a model with a provider.
- Send `sourceIds` with up to 16 distinct, readable, ready Sources.
  An explicit `[]` clears optional Sources across devices.

Omitted fields retain their previous values. Null restores inheritance
for the corresponding fields. A lock hides the affected personal choice
and preserves it until switching becomes available again. Sending a locked
field or an invalid selection returns `409 chat_preferences_invalid`.
A stale revision returns `409 chat_preferences_changed`. Reload before
saving again. A conflicting policy or an unavailable fixed target returns
`409 chat_policy_unavailable`.

Both operations return `revision`, `modelConfigRef`, `thinkingMode`,
`sourceIds`, and `effective` with the same shape as the
[member policy](#workspace-chat-policy). Use `effective` to populate the
composer. `unavailableSourceCount` counts inaccessible selections without
disclosing their IDs. `modelUnavailable` is true when a target needs
replacement. An authorized manual choice can replace an unavailable
adjustable default. Submission still checks the current policy and access.

The composer displays `effective` values. It submits only the member's explicit
model and effort choices. When `sourceIds` is null it sends `useDefaultSources: true`.
Queued turns preserve these choices, including inheritance, until dispatch.
Replaying an accepted operation returns its existing receipt.

## Workspace model defaults

`GET /api/workspaces/{workspaceId}/model-defaults` returns
`{defaults:{titleModelConfigRef:null,titleThinkingMode:"low"}}` when unconfigured.
`PATCH` accepts those two fields and returns the same envelope. Both operations
require current owner/admin membership and browser authentication; PATCH also
requires CSRF. References must select an available authorized current model and
supported reasoning mode. Stored selection follows the same model family's
revisions, never a different model or provider. Web exposes one optional
**Title generation** selector, using low reasoning (or no reasoning for models
without that capability), independently of chat preferences.

Null selection creates no title job or provider call. The first accepted message
can create one asynchronous job after commit; it reads at most 2048 characters
from that prompt, has no tools, and preserves its language/script. Queue wait and
model generation share the ten-second deadline. Expiry or failure retains the
initial title. Clearing the selection, losing authority or manually renaming the
session prevents pending publication. Successful title publication updates the
existing navigation stream without changing session ordering. Existing named
sessions are protected by the forward migration.

## Retrieval enhancement

Under `/api/workspaces/{workspaceId}`, the following endpoints require a current
owner or administrator session. Writes and connection tests also require CSRF.

- `GET /decision-models` lists native decision routes. Each entry in `models`
  includes `providerId`, `providerName`, `model`, `displayName`, and the matching
  workspace `credentialProviderId` if available.
- `GET /material-ranking` returns `bm25Enabled` and `ranking`. The initial
  selection has `enabled: false` and `revision: 0`. A saved selection includes
  the route, the linked credential reference or `hasApiKey`, and its revision.
  The response excludes key material.
- `PUT /material-ranking` takes the current `revision` and `enabled`. The
  setting applies to the entire workspace. To enable reranking, include
  `providerId`, `model`, and either `credentialProviderId` or
  `apiKey`. Omit both credentials to reuse the saved dedicated key for the same
  route. Disabling preserves the selection and credential. Reload after a
  `409 material_ranking_changed` response.
- `POST /material-ranking/test` accepts an enabled configuration and returns
  `{ok: boolean}`. It scores a fixed sample without saving the configuration
  or sending workspace material. If a provider and model are already
  configured, save a replacement route before testing it. A test against
  a different unsaved route returns `400 decision_model_invalid`.

When reranking is enabled, BM25 searches can send the query and complete
candidate segments to the selected provider in multiple batches. Candidates
include heading and table-header context from material the member can read.
A failed batch leaves the BM25 order intact.

The title worker runs `celery -A api.title_queue:app worker -Q session_titles`,
using `MATERIAL_BROKER_URL` and its own queue. `SESSION_TITLE_TIMEOUT_SECONDS`
defaults to 10. It requires the same database and credential-encryption settings
as the API; it does not start agent execution environments.
Outcome logs include the job ID, status, reason, queue wait and processing time;
failures include the exception class and HTTP status when available. Prompts,
generated titles, credentials and raw provider errors are excluded.

## Authorized browser resource search

`GET /api/workspaces/{workspaceId}/search?query=...&limit=20&cursor=...` searches
current personal materials and granted Workspace source objects.
Responses contain `matches` (`id`, `kind`,
`title`, bounded `snippet`, `href`) and `nextCursor`. Cursors bind caller,
Workspace, query and page size. Every page checks current authorization.
Existing private conversation search remains a separate authorized endpoint.

Body matches use existing `DerivedRepresentation` and `KnowledgeSegment` data
bound to the owner's current content generation and hash. Unindexed objects can
match names; search neither scans original files nor creates an Agent Run or a
synchronous extraction task.

`GET /api/workspaces/{workspaceId}/search/materials/{kind}/{objectId}` accepts
optional `representationId` and `offset`. It rechecks membership, ownership or
source grants and current content identity, then reads verified canonical text.
Pages contain at most 200 lines and 50 KiB, with `nextOffset`. Search links carry
real segment line offsets where available. Stale versions, denied sources and
missing representations are rejected rather than rendered from a cached result.
