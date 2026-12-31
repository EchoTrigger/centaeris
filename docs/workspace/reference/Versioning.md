# Product versions and source identity

The product version comes from the root [package manifest](../../../package.json).
API, Worker and installer builds use the same full checkout SHA. Public
schemas retain independent version fields.

A Workspace release uses the tag `workspace-v<version>`. Candidate builds
do not publish a release. Publication requires approval, matching signed
assets, host acceptance and successful CI on the exact main revision.
See [release steps](../../development/ReleaseProcess.md).

The [snapshot manifest](../source-snapshot/manifest.json) records historical
import revisions and paths.
