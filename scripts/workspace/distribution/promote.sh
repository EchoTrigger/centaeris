#!/usr/bin/env bash
# Promotion is manual, from main only, and never invokes the builder.
set -euo pipefail
test "$GITHUB_REF" = refs/heads/main
[[ "$CANDIDATE_RUN" =~ ^[0-9]+$ ]]
test "$(gh api "repos/$GITHUB_REPOSITORY/branches/main" --jq .commit.sha)" = "$GITHUB_SHA"
test "$(gh run list --workflow ci.yml --event push --branch main --commit "$GITHUB_SHA" --limit 1 --json conclusion --jq '.[0].conclusion')" = success
gh api "repos/$GITHUB_REPOSITORY/actions/runs/$CANDIDATE_RUN" | jq -e --arg sha "$GITHUB_SHA" '
  .head_sha == $sha and .head_branch == "main" and .event == "workflow_dispatch" and
  .path == ".github/workflows/release-workspace.yml" and .conclusion == "success"' >/dev/null
sudo apt-get update -qq
sudo apt-get install -y skopeo
gh run download "$CANDIDATE_RUN" -n "centaeris-workspace-$GITHUB_SHA" -D dist/release-candidate
gh run download "$CANDIDATE_RUN" -n "workspace-oci-$GITHUB_SHA" -D dist/oci
cd dist/release-candidate
cosign verify-blob --bundle release.sigstore.json --certificate-oidc-issuer https://token.actions.githubusercontent.com \
  --certificate-identity "https://github.com/$GITHUB_REPOSITORY/.github/workflows/release-product.yml@refs/heads/main" release.json
version=workspace-v$(jq -r .version ../../package.json)
jq -e --arg version "$version" --arg sha "$GITHUB_SHA" --arg run "$CANDIDATE_RUN" \
  '.version == $version and .revision == $sha and .runId == $run and (.images|length == 6)' release.json >/dev/null
jq -r '.sha256|to_entries[]|"\(.value)  \(.key)"' release.json | sha256sum -c -
jq -r '.ociArchives|to_entries[]|"\(.value)  ../oci/\(.key)"' release.json | sha256sum -c -
test -z "$(git ls-remote --tags origin "refs/tags/$version")"
printf '%s' "$GH_TOKEN" | skopeo login ghcr.io --username "$GITHUB_ACTOR" --password-stdin
for role in postgres runtime api workspace-general web document-processor; do
  image=$(jq -er --arg key "$role" '.images[$key]' release.json)
  target="${image%@*}:$version"
  if skopeo inspect --raw "docker://$target" >../existing.json 2>../lookup-error; then
    test "sha256:$(sha256sum ../existing.json | cut -d' ' -f1)" = "${image#*@}"
  else
    grep -Eqi "manifest unknown|name unknown|manifest_unknown|name_unknown" ../lookup-error || exit 1
    skopeo copy --preserve-digests "oci-archive:../oci/$role.tar" "docker://$target"
  fi
  skopeo inspect --raw "docker://$image" >/dev/null
done
skopeo logout ghcr.io
for image in $(jq -r '.images[]' release.json); do
  skopeo inspect --no-creds --raw "docker://$image" >/dev/null
done
gh release create "$version" --target "$GITHUB_SHA" --prerelease --latest=false --title "Workspace $version Preview" \
  --notes "Source: https://github.com/$GITHUB_REPOSITORY/commit/$GITHUB_SHA" \
  release.json release.sigstore.json centaeris-source.zip "centaeris-$version-linux-amd64.tar.gz"
