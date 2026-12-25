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
version=workspace-v$(jq -er .version package.json)
test -z "$(git ls-remote --tags origin "refs/tags/$version")"
bash scripts/workspace/distribution/registry.sh promote
root="https://github.com/$GITHUB_REPOSITORY"
notes="$RUNNER_TEMP/workspace-release.md"
sed -e "s|@TAG@|$version|g" -e "s|@SHA@|$GITHUB_SHA|g" \
    -e "s|@GUIDE@|$root/blob/$GITHUB_SHA/docs/workspace/operations/SelfHosting.md|g" \
    -e "s|@LICENSE@|$root/blob/$GITHUB_SHA/LICENSE|g" \
    -e "s|@ROOT@|$root/tree/$GITHUB_SHA|g" scripts/workspace/distribution/workspace-release.md > "$notes"
cd dist/release-candidate
for image in $(jq -r '.images[]' release.json); do
  skopeo inspect --no-creds --raw "docker://$image" >/dev/null
done
gh release create "$version" --target "$GITHUB_SHA" --prerelease --latest=false --title "Centaeris Workspace ${version#workspace-}" \
  --notes-file "$notes" \
  release.json release.sigstore.json centaeris-source.zip "centaeris-$version-linux-amd64.tar.gz"
