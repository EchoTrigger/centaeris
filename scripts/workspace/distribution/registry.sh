#!/usr/bin/env bash
# Stage only run-scoped tags. Promotion copies the already staged digest in GHCR.
set -euo pipefail
version=workspace-v$(jq -er .version package.json)
case "$1" in
  stage)
    run=$GITHUB_RUN_ID
    tag="candidate-$GITHUB_SHA-$run-$GITHUB_RUN_ATTEMPT"
    checks=(--archives dist/oci)
    ;;
  promote)
    test "$GITHUB_REF" = refs/heads/main
    run=${CANDIDATE_RUN:?}
    tag=$version
    checks=(--accepted "${ACCEPTED_MANIFEST:?}")
    ;;
  *) exit 64 ;;
esac
[[ "$run" =~ ^[0-9]+$ ]]
assets=dist/release-candidate
gh run download "$run" -n "centaeris-workspace-$GITHUB_SHA" -D "$assets"
if [[ $1 == stage ]]; then
  gh run download "$run" -n "workspace-oci-$GITHUB_SHA" -D dist/oci
fi
python3 scripts/workspace/distribution/verify.py "$assets" "$GITHUB_REPOSITORY" "$GITHUB_REF" \
  "$GITHUB_SHA" "$run" "$version" "${checks[@]}"
sudo apt-get update -qq
sudo apt-get install -y skopeo
printf '%s' "$GH_TOKEN" | skopeo login ghcr.io --username "$GITHUB_ACTOR" --password-stdin
trap 'skopeo logout ghcr.io' EXIT

check_digest() {
  local actual
  actual=$(skopeo inspect --raw "$1" | sha256sum)
  test "sha256:${actual%% *}" = "$2"
}

for role in postgres runtime api workspace-general web document-processor; do
  image=$(jq -er --arg role "$role" '.images[$role]' "$assets/release.json")
  target="docker://${image%@*}:$tag"
  digest=${image#*@}
  if [[ $1 == stage ]]; then
    source="oci-archive:dist/oci/$role.tar"
    check_digest "$source" "$digest"
    skopeo copy --preserve-digests "$source" "$target"
  else
    check_digest "docker://$image" "$digest"
    if ! skopeo inspect --raw "$target" >/dev/null 2>dist/lookup-error; then
      grep -Eqi "manifest unknown|name unknown|manifest_unknown|name_unknown" dist/lookup-error || exit 1
      skopeo copy --preserve-digests "docker://$image" "$target"
    fi
  fi
  check_digest "$target" "$digest"
  check_digest "docker://$image" "$digest"
  skopeo inspect --config "docker://$image" | jq -e --arg sha "$GITHUB_SHA" '
    .architecture == "amd64" and .os == "linux" and .config.Labels["org.opencontainers.image.revision"] == $sha' >/dev/null
done
if [[ $1 == stage ]]; then
  {
    printf '### GHCR candidate `%s`\n' "$tag"
    echo "Run $run · $GITHUB_REF · $GITHUB_SHA · $version"
    sha256sum "$assets/release.json"
    jq -r '.images[] | "- " + .' "$assets/release.json"
  } >>"$GITHUB_STEP_SUMMARY"
fi
