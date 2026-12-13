#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd "$repo"
revision=$(git rev-parse --verify --end-of-options "${1:-HEAD}^{commit}")

files=(
  compose.yaml
  compose.starter.yaml
  compose.deploy.yaml
  compose.full-example.yaml
  compose.dashboard.yaml
  compose.dashboard.covers.yaml
  compose.dashboard.review.yaml
  compose.lossless-approval.yaml
  compose.orphan-report.yaml
  compose.playlist-settings.yaml
  compose.playlist-cover-management.yaml
  compose.trash-maintenance.yaml
  docs/getting-started.md
  docs/deployment.md
  docs/downloads-and-review.md
  docs/playlists-and-library.md
  examples/beets.starter.yaml
  examples/full-deployment.env.example
  examples/library-deployment.env.example
  examples/playlists.starter.yaml
)

for notice in LICENSE LICENSE.txt LICENSE.md NOTICE NOTICE.txt THIRD_PARTY_NOTICES.md; do
  if git cat-file -e "$revision:$notice" 2>/dev/null; then
    files+=("$notice")
  fi
done

git archive --format=zip --prefix=beetlist-compose/ "$revision" -- "${files[@]}"
