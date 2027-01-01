# Security model

This document describes implemented trust boundaries. It does not publish a
security-reporting channel.

## Browser and API

The browser is untrusted input. Django owns authentication, CSRF, workspace
membership, resource authorization, administrative roles, and credential
management. Browser clients receive masked metadata and authorized file or
event projections, never internal service tokens or decrypted credentials.

## Workspace member administration

Workspace roles are `owner`, `admin`, and `member`. The owner can manage and
invite administrators and members. Administrators can remove ordinary members
and issue, reissue, or revoke member invitations. They cannot change or remove
peer administrators, promote members to administrator, or manage administrator
invitations. Ordinary members cannot use these administration endpoints.

Role changes check both the target's current role and the requested role.
Replacing an unexpired pending invitation also checks its existing role, so
issuing a member invitation cannot replace an administrator invitation without
owner authority. Rejected operations leave memberships and invitations intact.
These checks use the current actor membership inside the existing transaction;
the Web controls reflect the same hierarchy.

The owner remains unique and changes only through the password-confirmed
ownership-transfer flow. Member-management operations cannot target oneself.
Platform superuser status is separate from Workspace membership roles.

Already-issued invitations remain grants until accepted, revoked, or expired;
their acceptance does not depend on the issuer's current membership or role.
Narrowing invitation-management authority does not invalidate existing links.

## Internal services

Internal service credentials stay on the server.
AgentRun authorization is signed and binds the exact run, workspace, model,
execution profile, files, and Plugin activation. Internal network placement is
not a replacement for token and identity validation.

## Durable and transient data

PostgreSQL stores session events, grants and usage receipts. Storage volumes hold
file bytes. Redis contains bounded transient state and may be evicted without
becoming authorization or history truth.

Credential values are encrypted at rest by the API and resolved only at the
adapter that needs them. They must not enter logs, prompts, Plugin packages,
AgentRun authorization, Session events, or browser payloads.

## Execution

The chat service has no Docker socket. With local tools enabled, only
`chat-worker` can reach the dedicated local service socket. The host
starts a private scope on the first local command. Its processes share the
Linux kernel. Use a dedicated unprivileged account, restrict the toolchain
to trusted files and keep credentials out of guest input.

The document worker uses the local Docker daemon to start the registered
processor image under `runc`. Each container shares the host kernel.
It runs as UID 10001 with a read-only root, no network and all capabilities dropped.
Only the worker and its installation probe mount the Docker socket.
Treat access to either service as privileged host access.
See [document processing](../operations/DocumentProcessing.md).

## Plugins

An installed Plugin is trusted executable content selected by an administrator.
Validation protects package structure and declared contracts; it is not proof
that arbitrary CLI, Hook, or MCP code is benign. Package source, provenance,
licenses, credentials, and reviewed capabilities remain release
responsibilities.

Each AgentRun freezes exact package bytes and contract identities. A package
cannot silently add tools after authorization, and one package failure must not
invalidate unrelated catalog entries.

## Operational boundary

The production Compose override expects an external HTTPS reverse proxy.
Backups, host access, TLS keys, monitoring, secret injection, incident response,
and a private vulnerability-reporting channel remain deployment responsibilities
until the project publishes an implemented process.
