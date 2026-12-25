# Release process

Hosted Workspace and Windows TUI have separate manual release workflows.
Each calls [the shared workflow](../../.github/workflows/release-product.yml)
with a fixed product. Both default to `publish=false`. An Actions artifact
is a candidate for review. Only an explicit publication from `main` with
passing CI on the same commit may create a public GitHub pre-release.

## Hosted Workspace

### Build a candidate

Dispatch [Workspace Release](../../.github/workflows/release-workspace.yml)
with `publish=false` and leave both promotion inputs empty. This stages
six GHCR images without creating a Git tag or GitHub Release. For a candidate intended
for publication, select `main`. Record the run ID and full commit SHA.

The workflow builds and exercises the candidate. Cosign signs `release.json`
with the workflow identity and verifies the signature. Actions stores two
artifacts for that SHA.

| Artifact | Contents |
| --- | --- |
| `centaeris-workspace-<sha>` | Linux amd64 installation bundle, corresponding source ZIP, `release.json` and `release.sigstore.json` |
| `workspace-oci-<sha>` | OCI archives for staging, retained for 14 days |

The staging job verifies the signed assets, OCI checksums, manifests and
revision labels. It uses `candidate-<sha>-<run>-<attempt>` in each image
repository. Only the digest in the signed manifest is an installation
reference. Keep these tags and packages until acceptance and promotion
finish. If the job stops partway through, do not install from that run.
Retry the failed staging job while its original artifacts remain available.
Follow [clean-host acceptance](../workspace/operations/Candidate.md).

Check the manifest against the expected repository, version, revision, run
and platform. For a candidate from the official main branch, verify the
signature in the downloaded artifact directory. Use a trusted installation
of Cosign, Bash, jq and sha256sum. Leave the installation bundle compressed.

```sh
set -euo pipefail
cosign verify-blob --bundle release.sigstore.json \
  --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity https://github.com/EchoTrigger/centaeris/.github/workflows/release-product.yml@refs/heads/main \
  release.json
jq -r '.sha256 | to_entries[] | "\(.value)  \(.key)"' release.json | sha256sum -c -
```

Stop on any error or mismatch. Confirm the installation
bundle contains the matching Compose definition, installer, native host
components, license and notices. The [self-hosting guide](../workspace/operations/SelfHosting.md)
describes the host checks and installation flow.

### Publish the reviewed candidate

After review and explicit release approval, dispatch Workspace Release on
`main` with `publish=true` and `candidate_run` set to the original successful
run ID. Supply `accepted_manifest`, the lowercase SHA-256 of the exact
`release.json` recorded by the operator after successful host acceptance.
This is a manual attestation. CI cannot establish that the host checks ran.
The candidate must match the current tip of `main`, with a successful
push CI run for that SHA. If the revision has changed or the
installation artifacts have expired, build and test a new candidate on a clean
host. A branch test never qualifies a main build. A new run or changed digest
invalidates the earlier acceptance even at the same commit.

Publication verifies the signed manifest and promotes the original image
bytes from GHCR by digest to the product tag without rebuilding. Before
approved publication, arrange public read access for all six packages.
Anonymous digest verification must succeed before release creation.
The GitHub pre-release uses the title `Centaeris Workspace v<version>`.
The [bilingual release notes](../../scripts/workspace/distribution/workspace-release.md)
include the product tag and full source commit for installer verification.
The release carries the
`centaeris-<tag>-linux-amd64.tar.gz`, `centaeris-source.zip`, manifest and
signature bundle. Verify anonymous pulls at the recorded digests and
compare the public attachments
with the signed hashes. If a step fails, check which images, tags and
attachments exist before attempting recovery.

Keep the README download link unpublished until a clean host has passed
installation from the public assets, administrator sign-in, model setup,
PDF retrieval and citation checks, isolated execution, access control,
cleanup, restart and upgrade recovery. Record the host version, image
digests, source SHA and results. Source-based CI and candidate checks alone
do not establish platform support.

## Windows TUI

Run the local gate from a clean Windows x64 checkout:

```powershell
.\scripts\ci.ps1
```

The archive at `packages/cli/dist/centaeris-windows-x64.zip` contains
`cet.exe`, System Skills, third-party notices and a file manifest.
Dispatch [TUI Release](../../.github/workflows/release-tui.yml) with
`publish=false` to check the Windows archive and `centaeris-source.zip`
for one revision. Follow the [Windows checks](../getting-started/Windows.md)
and [release gate](../eval/ReleaseGate.md).

To publish an approved Preview, select `main` and explicitly set
`publish=true`. TUI builds its own archives in that run. Verify the published
tag, target SHA, ZIPs and exact-tag installation on Windows x64 before
linking the download.

See [versioning](../reference/Versioning.md) for product tags and protocol
compatibility.
