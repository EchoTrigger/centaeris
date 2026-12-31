# Versioning

> Historical reference for [revision c306564a](https://github.com/EchoTrigger/centaeris/blob/c306564ab97a3f02417230ab156855dc10220f73/docs/reference/Versioning.md).
> For current setup and contracts, use the [Workspace documentation](../README.md).

Centaeris uses separate identities for product releases, package releases,
protocols, and stored schemas. None of them silently selects an older shape for
another contract.

## Source and product version

The Rust workspace and root Node package currently declare `0.1.0`. The
release workflows read the numeric version from the root `package.json`
and prefix it with the selected product. A release of one product leaves
the other product's release history unchanged.

| Product | Planned first tag | Candidate target |
| --- | --- | --- |
| Hosted Workspace | `workspace-v0.1.0` | Debian 13 amd64 bundle and OCI images |
| Windows TUI | `tui-v0.1.0` | Windows x64 standalone archive |

The first Workspace release uses the title `Centaeris Workspace v0.1.0`.
The Windows setup guide calls its first release a Preview. Both workflows mark their initial
GitHub releases as **pre-releases** and exclude them from the stable latest
channel. Use the full product tag to identify a release. Source versions
and Actions candidates do not imply that public downloads exist.

The tag, release notes, packaged code, corresponding source and notices
must identify the same reviewed revision. For Workspace, the signed
`release.json` binds that revision to the product version, platform,
installation files, source archive and image digests. For TUI, check the
Windows package manifest and source archive against the release commit.
A changed build requires fresh verification. See the
[release process](../development/ReleaseProcess.md).

Platform support requires an explicit build target, packaging rules,
license assembly and passing end-user acceptance. Rust crates and Node
workspaces are repository components with no implied crates.io or npm release.

## Plugin package version

`plugin.json.version` is the Plugin's release version. Runtime v1 accepts the
exact numeric `major.minor.patch` form without leading zeroes. The field does
not select a manifest parser and is not the Plugin's Activation identity by
itself; package and resource digests bind the actual bytes.

A Host may use a package version to present update information. It must still
stage, validate, digest, and freeze the complete replacement. Equal versions
with different bytes are different package generations and cannot mutate an
active AgentRun.

## Protocol and schema identities

The current public identities include:

| Contract | Current identity |
| --- | --- |
| Core protocol | `1.0.0` |
| Local Runtime protocol | `centaeris.runtime`, `protocolVersion: 1` |
| Session manifest | `session.manifest.v1` |
| Session event | `session.event.v1`, `eventVersion: 1` |
| Runtime event projection | `version: v1` |
| Plugin manifest | `.centaeris-plugin/plugin.json` with the current manifest contract |
| Plugin Activation | `plugin_activation_snapshot_v1` |
| MCP declaration | `mcp_servers_v1` |
| MCP model contract | `mcp_model_contract_v1` |
| Hook declaration | `plugin_hooks_v1` |

The product version and protocol identities change independently. A patch
release can preserve every protocol. Conversely, changing a public JSON shape,
field meaning, ordering rule, digest preimage, replay rule, or lifecycle
invariant is a protocol change even if a package version was not bumped.

## Clean-slate v1 policy

For every current contract:

- one exact v1 shape is supported;
- exact serialized types reject unknown fields, types, schemas, and unsupported
  versions; any current transport-decoder tolerance is documented in its owning
  protocol reference rather than generalized to other contracts;
- renamed fields do not retain compatibility aliases;
- a reader never guesses a schema from nearby fields;
- an adapter does not translate old persisted semantics into Core behind the
  public contract.

The Plugin manifest has no serialized schema field. Its exact path and the
published manifest contract identify its parser independently of product versions.

## Stored data

Storage adapters own physical schemas. Runtime initializes an empty database
with the current schema and validates an existing database before using it.
Configuration loading validates the current schema and its model identities.
Unsupported formats fail explicitly; readers do not guess or rewrite them.

Session logs and observation content are authoritative. Derived transcript
projections can be rebuilt without rewriting source records or replaying tools.
See [persistence acceptance](../eval/PersistenceAcceptance.md) for validation.

## Release change rule

A public contract change updates, in the same candidate revision:

1. the owning Core or Host type and validator;
2. exact serialization, rejection, replay, and reduction tests;
3. the public reference and code-navigation index;
4. the local release gate and checked-in CI;
5. every artifact or package manifest that advertises the changed identity.

A new protocol version, release tag, remote branch change, or published asset
requires an explicit project decision. It is not inferred from editing source
metadata.
