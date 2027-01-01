# Provision users and groups through SCIM

Use an existing OpenID Connect or SAML sign-in method. The directory supplies
account status and direct group memberships. Workspace administrators decide
which local groups grant access. First sign-in still follows the method's
link-only, automatic, or approval policy.

Keep a separate platform administrator who can sign in with a local password.
Use a different sign-in method and token for each directory. The public
endpoint must use HTTPS. Exclude authorization headers, request bodies, and
query strings from reverse proxy logs.

## Connect a directory

1. Open **Settings** → **Platform** → **Single sign-on**.
2. Select **Settings** for a saved, enabled sign-in method. Expand
   **Directory sync**.
3. Copy the **SCIM URL**. Select **Generate token** and copy the token
   before closing the panel. The service stores only a verification digest.
4. Configure the provisioning application in the same tenant as the sign-in
   method. Use the provider instructions below. Use the URL as shown,
   including `/api/scim/v2`.
5. Provision a small assigned group. Reload the panel and check the user and
   group counts. During setup the directory can receive updates. Existing
   access rules still apply.
6. Ask existing users of this method to sign in again. Their verified
   directory identifier must match the provisioned record. Resolve unmatched
   accounts and conflicts before enabling management.
7. Select **Enable directory management**. Only active directory users can
   now sign in or link an account through this method. A provisioned user
   has no local account or workspace membership until the sign-in policy
   admits them.

The server assigns each resource an `id`. Set the SCIM user's `externalId`
to the immutable directory identifier. User names, email addresses, the OIDC
subject, and the SAML NameID cannot substitute for this mapping. Keep the
login subject stable when changing a person's name.

Check `/Schemas` before enabling optional mappings. The user profile accepts
`name`, `displayName`, `nickName`, `title`, `userType`, `preferredLanguage`,
`locale`, `timezone`, `emails`, and the SCIM enterprise user extension. Remove
other mappings, including phone numbers, postal addresses, roles, and
entitlements. Push direct membership through groups. Directory fields never
grant local administrator rights.

### Microsoft Entra ID

Use a tenant-specific OIDC issuer at
`https://login.microsoftonline.com/{tenant-id}/v2.0` or a SAML identity
provider with the entity ID `https://sts.windows.net/{tenant-id}/`.

1. For an OIDC registration, set up provisioning through a separate
   non-gallery enterprise application. Use the same tenant for both apps.
2. In the provisioning settings, enter the SCIM URL and token. Select
   **Test Connection**. Scope provisioning to assigned users and groups.
3. Explicitly map user `objectId` to `externalId` and a unique sign-in
   name to `userName`. Map account status to `active`. Check the actual
   mapping before enabling provisioning. Entra may send an empty `roles`
   array when creating a user. Workspace ignores that placeholder and
   rejects role assignments.
4. Check the signed ID token for `tid` and `oid`. For SAML, send the
   single-valued attributes `http://schemas.microsoft.com/identity/claims/tenantid`
   and `http://schemas.microsoft.com/identity/claims/objectidentifier`.
   The tenant must match the configured issuer.
5. Enable group provisioning if the tenant supports it. Map a unique
   `displayName` and direct members. Run both initial and incremental
   provisioning. Test removing one member from a group with two members.
   Check the remaining membership with GET after both a filtered removal and
   a removal by value with a null `$ref`. A 204 alone cannot establish which
   memberships changed.

See Microsoft's [SCIM provisioning guide](https://learn.microsoft.com/en-us/entra/identity/app-provisioning/use-scim-to-provision-users-and-groups),
[application restrictions](https://learn.microsoft.com/en-us/entra/identity/app-provisioning/known-issues),
[SCIM compatibility options](https://learn.microsoft.com/en-us/entra/identity/app-provisioning/application-provisioning-config-problem-scim-compatibility),
[ID token claims](https://learn.microsoft.com/en-us/entra/identity-platform/id-token-claims-reference)
and [SAML claims](https://learn.microsoft.com/en-us/entra/identity-platform/reference-saml-tokens).

### Okta

1. Configure a private **SCIM 2.0 Test App (Header Auth)** integration with
   the SCIM URL. Configure its authentication so each request carries
   `Authorization: Bearer <token>`. Select **Test API Credentials**.
2. Send the stable Okta user ID as `externalId`. Configure a single-valued
   `scimId` claim in the signed ID token or signed SAML assertion with the
   same value. Okta Expression Language provides
   `user.getInternalProperty("id")`. Verify the values for this integration
   before enabling management. The ID that Okta records for the downstream
   resource can differ from its internal user ID.
3. Enable creation, updates, and deactivation. Check `userName` and
   `active`. Keep password synchronization off. A placeholder password
   supplied on creation is discarded.
4. Assign the application to one group. Use a separate group for
   **Group Push**. Push that group and its members, then remove one person
   from the pushed group while keeping the app assignment.
5. Unassign or deactivate a test user. Check that Centaeris received
   `active=false`. Suspending a user in Okta alone does not send this update.

Check the selected app template. Some integrations send a complete PUT
when another template sends PATCH. See Okta's
[connection guide](https://developer.okta.com/docs/guides/scim-provisioning-integration-connect/main/),
[SCIM requests](https://developer.okta.com/docs/api/openapi/okta-scim/guides/scim-20),
[expression language](https://developer.okta.com/docs/reference/okta-expression-language/)
and [group assignment guidance](https://help.okta.com/en-us/content/topics/users-groups-profiles/app-assignments-group-push.htm).

## Map and verify access

Open **Rules** beside **Groups** in the workspace settings. Add a rule,
enter a name and select the identity source. Choose **Directory group**,
pick the source group and select the local groups to assign. To preview
the condition, choose a member with a verified directory binding.
Save the rule, then select **Activate** in its menu.

A rule stores the directory group's ID.
Renaming a group keeps the rule. Deleting a group and creating another
with the same name requires a new choice.

Use accounts that can safely lose access. Record the app type, revision,
provider event time, receipt time, and observed result for each tenant.
Keep credentials and personal attributes out of the evidence.

| Action | Expected result |
| --- | --- |
| Assign a new user and sign in | The existing admission policy applies. Approval stays mandatory when configured. |
| Rename the user | The directory ID and local account remain unchanged. |
| Remove one direct member | That group stops granting access. Other grants and the browser session remain valid. |
| Re-add the member | New activity can use the group while the verified identity remains current. Earlier revoked work cannot reuse the grant. |
| Deactivate the user | Sessions for this identity end. Memberships created by it are suspended. Independent invitations remain valid. |
| Reactivate and sign in again | The verified identity can regain current grants. Earlier sessions and deleted workspace memberships stay closed. |

Access changes take effect after a valid update commits. An upstream delay
affects when that happens. A group change does not renew a sign-in.
Previously sent model requests cannot be recalled.

## Maintain the connection

- **Rotate token** invalidates the previous token immediately. Update the
  provisioning application with the new value.
- **Revoke token** pauses requests. Existing directory restrictions remain
  in force. Generate a new token to reconnect.
- **Stop directory management** revokes the token and removes grants from
  directory groups. It retains previous account suspensions. Review the
  sign-in policy before allowing users outside the directory to sign in.
- A managed source accepts personnel writes through SCIM. The
  [Django roster command](../reference/Configuration.md#personnel-changes)
  can preview changes. After stopping management, obtain a fresh export
  before applying changes through that command.

| Symptom | What to check |
| --- | --- |
| Unmatched users | Confirm the signed claim and stable ID mapping. Have users sign in again through this method. |
| Conflicts | Check suspended identities, inactive directory entries, and pending or approved applications that are still valid. |
| 401 or 403 | Verify the current token, the enabled sign-in method, and the registered issuer. Send no browser cookies. |
| 400 | Check required mappings, direct member IDs, attribute names, and the supported filters. |
| 409 | Query the existing resource before retrying a create. Reload stale settings before saving. |
| 412 | Read the latest resource and reapply the change with its current ETag. |

## Supported requests

The endpoint exposes `/ServiceProviderConfig`, `/ResourceTypes`, `/Schemas`,
`/Users`, and `/Groups`. Use GET and POST on the user and group collections. Use GET, PUT,
PATCH, and DELETE on individual users and groups. A disabled user remains
queryable. DELETE removes the directory resource from queries and retains
the local account. Reassignment creates a new directory resource.

Queries support equality predicates joined by `and`, index-based pagination,
and attribute projection. Use `userName` or `externalId` for user lookups
and `displayName` for groups. The page limit is 200. Each group represents
direct user membership only. An explicit empty `members` list clears a
group. A name-only PUT preserves the members. A null `members` value in
a replacement is rejected.

When creating a user again after DELETE, send `active` explicitly. A
profile update without `active` keeps the stored account status.

The service implements incoming provisioning. It does not write back to
the provider, change local passwords, process bulk requests, or grant local
roles from a profile. Preserve the database and its directory history on
upgrade. A downgrade that would discard revocations is blocked.
