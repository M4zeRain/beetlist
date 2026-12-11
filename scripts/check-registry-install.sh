#!/usr/bin/env bash
set -euo pipefail

scripts=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
bundle=$1
downloader_target=${BEETLIST_DOWNLOADER_TARGET:-downloader}
targets=(runtime dashboard)
if [[ "$downloader_target" != none ]]; then targets+=(downloader); fi
revision=$(git -C "$scripts" rev-parse --verify HEAD)
python3 - "$bundle" "$revision" <<'PYTHON'
import sys
from zipfile import ZipFile

with ZipFile(sys.argv[1]) as archive:
    if archive.comment != sys.argv[2].encode("ascii"):
        raise SystemExit("The Compose ZIP was not built from this checkout's commit.")
PYTHON
version=${revision:0:12}
image_revision() {
  docker image inspect --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$1"
}
for target in "${targets[@]}"; do
  image="beetlist-$target:rehearsal"
  if [[ "$(image_revision "$image")" != "$revision" ]]; then
    printf 'Rebuild %s from %s before running the registry rehearsal.\n' "$image" "$revision" >&2
    exit 1
  fi
done

work=$(mktemp -d)
registry=
legacy_image=
refs=()
cleanup() {
  for ref in "${refs[@]}"; do
    docker image rm "$ref" >/dev/null 2>&1 || true
  done
  if [[ -n "$legacy_image" ]]; then
    docker image rm "$legacy_image" >/dev/null 2>&1 || true
  fi
  if [[ -n "$registry" ]]; then
    docker container rm -f "$registry" >/dev/null 2>&1 || true
  fi
  rm -rf -- "$work"
}
trap cleanup EXIT

unzip -q "$bundle" -d "$work"
unzip -q "$bundle" -d "$work/upgrade"
cd "$work/beetlist-compose"
registry=$(docker run --rm -d --publish 127.0.0.1::5000 \
  registry:3@sha256:66d78699d82f4e3d727920a71d4eea2fca96629a9179a92e3e5374c93283fdf5)
address=$(docker port "$registry" 5000/tcp)
[[ "$address" =~ ^127\.0\.0\.1:[0-9]+$ ]]
curl --silent --show-error --fail --retry 10 --retry-connrefused --retry-max-time 30 \
  --max-time 3 "http://$address/v2/" >/dev/null

for target in "${targets[@]}"; do
  image="beetlist-$target:rehearsal"
  ref="$address/beetlist/$target:$version"
  docker image tag "$image" "$ref"
  refs+=("$ref")
  docker image push "$ref"
  docker image rm "$ref"
done

cat > .env <<EOF
BEETLIST_RUNTIME_IMAGE=$address/beetlist/runtime:$version
BEETLIST_DASHBOARD_IMAGE=$address/beetlist/dashboard:$version
BEETLIST_CONFIG_HOST_DIR=./beetlist-data/config
BEETLIST_STATE_HOST_DIR=./beetlist-data/state
BEETLIST_BEETS_HOST_DIR=./beetlist-data/beets
BEETLIST_MEDIA_HOST_DIR=./beetlist-data/media
BEETLIST_PLAYLIST_HOST_DIR=./beetlist-data/playlists
BEETLIST_MORNYE_BUNDLE_DIR=./bundles
BEETLIST_DASHBOARD_HOSTS=beetlist.test
BEETLIST_DASHBOARD_SECRET_HOST_FILE=./dashboard-secret
BEETLIST_DASHBOARD_ACCOUNT_HOST_DIR=./accounts
BEETLIST_DASHBOARD_PROXY_NETWORK=beetlist-registry-rehearsal
EOF
unset BEETLIST_STARTER_IMAGE BEETLIST_RUNTIME_IMAGE BEETLIST_DOWNLOADER_IMAGE BEETLIST_DASHBOARD_IMAGE
docker compose --env-file .env -f compose.starter.yaml pull --policy always beetlist
docker compose --env-file .env -f compose.yaml pull --policy always
if [[ "$downloader_target" != none ]]; then
  BEETLIST_DOWNLOADER_IMAGE="$address/beetlist/downloader:$version" \
    docker compose --env-file .env -f compose.deploy.yaml pull --policy always downloader
fi

for target in "${targets[@]}"; do
  image="beetlist-$target:rehearsal"
  ref="$address/beetlist/$target:$version"
  test "$(docker image inspect --format '{{.Id}}' "$image")" = \
    "$(docker image inspect --format '{{.Id}}' "$ref")"
  test "$(image_revision "$ref")" = "$revision"
  docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$ref" |
    grep -F "$address/beetlist/$target@sha256:" >/dev/null
done
printf 'Compose ZIP and the %s pulled images identify commit %s.\n' "${#targets[@]}" "$revision"

bash "$scripts/check-starter-install.sh" "$PWD" "$address/beetlist/runtime:$version"
legacy_image="beetlist-legacy-beets:rehearsal-$$"
docker build --tag "$legacy_image" - <<'DOCKERFILE'
FROM beetlist-runtime:rehearsal
USER root
RUN python -m venv /opt/beets-legacy \
    && /opt/beets-legacy/bin/pip install --no-cache-dir beets==2.9.0
ENV PATH="/opt/beets-legacy/bin:${PATH}"
USER beetlist
DOCKERFILE

bash "$scripts/check-starter-install.sh" "$work/upgrade/beetlist-compose" \
  "$address/beetlist/runtime:$version" "$legacy_image"
legacy_data="$work/upgrade/beetlist-compose/beetlist-data"
TMPDIR="$work" bash "$scripts/check-existing-library.sh" "$address/beetlist/runtime:$version" \
  "$legacy_data/beets/library.before-upgrade.db" "$legacy_data/media" \
  "$legacy_data/state/playlists/fixture-playlist.json" "$legacy_data/playlists/Example.m3u8"
bash "$scripts/check-dashboard-install.sh" "$PWD" "$address/beetlist/dashboard:$version" "$address/beetlist/runtime:$version"
printf 'Registry rehearsal passed for %s. The starter exported both libraries and the dashboard signed in.\n' "${targets[*]}"
