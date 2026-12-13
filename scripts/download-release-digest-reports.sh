#!/usr/bin/env bash
set -euo pipefail

amd64_run=$1
arm64_run=$2
output=$3
if [[ ! "$amd64_run" =~ ^[0-9]+$ || ! "$arm64_run" =~ ^[0-9]+$ || "$amd64_run" == "$arm64_run" ]]; then
  printf 'Provide two different numeric Release build check run IDs.\n' >&2
  exit 1
fi

revision_for_run() {
  gh api "repos/$GITHUB_REPOSITORY/actions/runs/$1" |
    jq -er 'select((.path | split("@")[0]) == ".github/workflows/release-build-check.yml"
      and .event == "workflow_dispatch" and .conclusion == "success") | .head_sha'
}

if ! revision=$(revision_for_run "$amd64_run") || ! arm64_revision=$(revision_for_run "$arm64_run"); then
  printf 'Both runs must be successful manual runs of Release build check.\n' >&2
  exit 1
fi
if [[ ! "$revision" =~ ^[0-9a-f]{40}$ || "$revision" != "$arm64_revision" ]]; then
  printf 'Both release rehearsals must use the same Git commit.\n' >&2
  exit 1
fi
mkdir -p "$output"/{amd64,arm64}

download() {
  local arch=$1 run=$2 artifact report
  artifact=$(gh api "repos/$GITHUB_REPOSITORY/actions/runs/$run/artifacts" |
    jq -er '[.artifacts[] | select(.name == "release-registry-digests.json" and .expired == false)]
      | select(length == 1) | .[0].id')
  report="$output/$arch/release-registry-digests.json"
  gh api "repos/$GITHUB_REPOSITORY/actions/artifacts/$artifact/zip" > "$report"
  if ! jq -e --arg revision "$revision" --arg platform "linux/$arch" \
    '.images | length == 2 and all(.source_revision == $revision and .platform == $platform)' \
    "$report" >/dev/null; then
    printf 'Run %s did not provide two Linux %s image records for the rehearsed commit.\n' "$run" "$arch" >&2
    exit 1
  fi
}

download amd64 "$amd64_run"
download arm64 "$arm64_run"
