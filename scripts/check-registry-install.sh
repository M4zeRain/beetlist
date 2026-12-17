#!/usr/bin/env bash
set -euo pipefail

scripts=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")" && pwd)
archive=${1:-}
report=${BEETLIST_REGISTRY_REPORT:-}
layout_archive=${BEETLIST_IMAGE_LAYOUT_ARCHIVE:-}
downloader_target=${BEETLIST_DOWNLOADER_TARGET:-downloader}
targets=(runtime dashboard)
if [[ "$downloader_target" != none ]]; then targets+=(downloader); fi
revision=$(git -C "$scripts/.." rev-parse --verify HEAD)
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
declare -A pinned_refs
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

if [[ -z "$archive" ]]; then
  archive="$work/source.zip"
  git -C "$scripts/.." archive --format=zip --prefix=beetlist-source/ "$revision" > "$archive"
fi
source_directory=$(python3 - "$archive" "$revision" <<'PYTHON'
import sys
from zipfile import ZipFile

with ZipFile(sys.argv[1]) as archive:
    if archive.comment != sys.argv[2].encode("ascii"):
        raise SystemExit("The source ZIP was not built from this checkout's commit.")
    names = set(archive.namelist())
    roots = {name.split("/", 1)[0] for name in names}
    if len(roots) != 1:
        raise SystemExit("Expected one source directory in the ZIP.")
    root = roots.pop()
    required = ("compose.yaml", "compose.starter.yaml", "examples/playlists.starter.yaml")
    if any(f"{root}/{name}" not in names for name in required):
        raise SystemExit("The source ZIP is missing the Compose installation files.")
    print(root)
PYTHON
)
unzip -q "$archive" -d "$work/fresh"
unzip -q "$archive" -d "$work/upgrade"
cd "$work/fresh/$source_directory"
registry=$(docker run --rm -d --publish 127.0.0.1::5000 \
  registry:3@sha256:66d78699d82f4e3d727920a71d4eea2fca96629a9179a92e3e5374c93283fdf5)
address=$(docker port "$registry" 5000/tcp)
[[ "$address" =~ ^127\.0\.0\.1:[0-9]+$ ]]
# The published port can reset connections while the registry is starting.
curl --silent --show-error --fail --retry 10 --retry-all-errors --retry-max-time 30 \
  --max-time 3 "http://$address/v2/" >/dev/null

for target in "${targets[@]}"; do
  image="beetlist-$target:rehearsal"
  ref="$address/beetlist/$target:$version"
  docker image tag "$image" "$ref"
  refs+=("$ref")
  docker image push "$ref"
  image_id=$(docker image inspect --format '{{.Id}}' "$image")
  platform=$(docker image inspect --format '{{.Os}}/{{.Architecture}}' "$image")
  digest=$(python3 - "$address" "$target" "$version" "$revision" "$image_id" "$platform" "$work/$target.json" <<'PYTHON'
import hashlib
import json
import sys
from pathlib import Path
from urllib.request import Request, urlopen

address, target, version, revision, image_id, platform, report = sys.argv[1:]
repository = f"beetlist/{target}"
formats = ", ".join((
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
))


def manifest(reference):
    request = Request(f"http://{address}/v2/{repository}/manifests/{reference}", headers={"Accept": formats})
    with urlopen(request, timeout=10) as response:
        data = response.read()
        digest = f"sha256:{hashlib.sha256(data).hexdigest()}"
        if response.headers.get("Docker-Content-Digest") != digest:
            raise SystemExit(f"Registry digest does not match the manifest for {repository}:{reference}")
    return digest, json.loads(data)


tag_digest, data = manifest(version)
pinned_digest = tag_digest
if "manifests" in data:
    os_name, architecture = platform.split("/")
    matches = [entry["digest"] for entry in data["manifests"]
               if entry.get("platform", {}).get("os") == os_name
               and entry.get("platform", {}).get("architecture") == architecture]
    if len(matches) != 1:
        raise SystemExit(f"Expected a single {platform} manifest for {repository}")
    pinned_digest = matches[0]
resolved_digest, data = manifest(pinned_digest)
if resolved_digest != pinned_digest or data.get("config", {}).get("digest") != image_id:
    raise SystemExit(f"Registry manifest does not describe the tested image for {repository}")
Path(report).write_text(json.dumps({
    "target": target,
    "platform": platform,
    "image_id": image_id,
    "tag_digest": tag_digest,
    "manifest_digest": pinned_digest,
    "source_revision": revision,
}, indent=2) + "\n", encoding="utf-8")
print(pinned_digest)
PYTHON
  )
  pinned_refs[$target]="$address/beetlist/$target@$digest"
  docker image rm "$ref"
  refs+=("${pinned_refs[$target]}")
done

cat > .env <<EOF
BEETLIST_RUNTIME_IMAGE=${pinned_refs[runtime]}
BEETLIST_DASHBOARD_IMAGE=${pinned_refs[dashboard]}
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
  BEETLIST_DOWNLOADER_IMAGE="${pinned_refs[downloader]}" \
    docker compose --env-file .env -f compose.deploy.yaml pull --policy always downloader
fi

for target in "${targets[@]}"; do
  image="beetlist-$target:rehearsal"
  ref=${pinned_refs[$target]}
  test "$(docker image inspect --format '{{.Id}}' "$image")" = \
    "$(docker image inspect --format '{{.Id}}' "$ref")"
  test "$(image_revision "$ref")" = "$revision"
  docker image inspect --format '{{range .RepoDigests}}{{println .}}{{end}}' "$ref" |
    grep -Fx "$ref" >/dev/null
done
printf 'Source ZIP and the %s pulled images identify commit %s.\n' "${#targets[@]}" "$revision"

bash "$scripts/check-starter-install.sh" "$PWD" "${pinned_refs[runtime]}"
legacy_image="beetlist-legacy-beets:rehearsal-$$"
docker build --tag "$legacy_image" - <<'DOCKERFILE'
FROM beetlist-runtime:rehearsal
USER root
RUN python -m venv /opt/beets-legacy \
    && /opt/beets-legacy/bin/pip install --no-cache-dir beets==2.9.0
ENV PATH="/opt/beets-legacy/bin:${PATH}"
USER beetlist
DOCKERFILE

bash "$scripts/check-starter-install.sh" "$work/upgrade/$source_directory" \
  "${pinned_refs[runtime]}" "$legacy_image"
legacy_data="$work/upgrade/$source_directory/beetlist-data"
TMPDIR="$work" bash "$scripts/check-existing-library.sh" "${pinned_refs[runtime]}" \
  "$legacy_data/beets/library.before-upgrade.db" "$legacy_data/media" \
  "$legacy_data/state/playlists/fixture-playlist.json" "$legacy_data/playlists/Example.m3u8"
bash "$scripts/check-dashboard-install.sh" "$PWD" "${pinned_refs[dashboard]}" "${pinned_refs[runtime]}"
if [[ -n "$layout_archive" ]]; then
  layout="$work/image-layout"
  for target in "${targets[@]}"; do
    ref=${pinned_refs[$target]}
    oras cp --from-plain-http --to-oci-layout "$ref" "$layout:$target"
    oras manifest fetch --oci-layout --output "$work/$target.manifest" "$layout:$target"
    printf '%s  %s\n' "${ref##*@sha256:}" "$work/$target.manifest" | sha256sum --check
  done
  tar -C "$layout" -cf "$layout_archive" oci-layout index.json blobs
fi
if [[ -n "$report" ]]; then
  python3 - "$report" "$work" "${targets[@]}" <<'PYTHON'
import json
import sys
from pathlib import Path

report, directory, *targets = sys.argv[1:]
images = [json.loads((Path(directory) / f"{target}.json").read_text(encoding="utf-8")) for target in targets]
Path(report).write_text(json.dumps({"images": images}, indent=2) + "\n", encoding="utf-8")
PYTHON
fi
printf 'Registry rehearsal passed for %s. The starter exported both libraries and the dashboard signed in.\n' "${targets[*]}"
