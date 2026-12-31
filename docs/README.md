# Centaeris documentation

## Install and use Workspace

- [Verify a release and install it on Debian 13 amd64](workspace/operations/SelfHosting.md).
- [Sign in, choose a language and connect a model](workspace/Product.md).
- [Manage access to resources](workspace/operations/WorkspaceResourceAdministration.md).
- [Configure identity providers, model access and storage](workspace/reference/Configuration.md).
- [Review the upgrade and recovery steps](workspace/operations/SelfHosting.md#upgrade-an-existing-installation--升级已有实例).

## Develop and verify a change

- [Architecture](workspace/architecture/Architecture.md) follows a chat request
  from the browser to the API and Worker.
- [Source layout](development/SourceUnification.md) identifies code owners and dependencies.
- [Building](development/Building.md) lists the toolchain and image targets.
- [Testing](development/Testing.md) covers focused checks, CI routing and integration tests.
- [Frontend foundations](development/FrontendFoundations.md) covers layout,
  input, motion and copy.
- [Acceptance](development/Acceptance.md) describes end-to-end evidence.
- [Release process](development/ReleaseProcess.md) covers candidate verification
  and publication.

The [Workspace index](workspace/README.md) lists operational references.
Historical pages identify their source revision. The frozen
[import manifest](workspace/source-snapshot/manifest.json) records provenance.
