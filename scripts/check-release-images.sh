#!/usr/bin/env bash
set -euo pipefail

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
inventory_dir=${BEETLIST_INVENTORY_DIR:-}
downloader_target=${BEETLIST_DOWNLOADER_TARGET:-downloader}
targets=(runtime dashboard)
if [[ "$downloader_target" != none ]]; then targets+=(downloader); fi
if [[ -n "${BEETLIST_MORNYE_IMAGE:-}" && "$downloader_target" != downloader ]]; then
  echo "BEETLIST_MORNYE_IMAGE only works with the usual downloader image." >&2
  exit 2
fi
cd "$repo"
revision=$(git rev-parse --verify HEAD)
if [[ -n "$inventory_dir" && "$inventory_dir" != /* ]]; then
  inventory_dir="$repo/$inventory_dir"
fi

source_dir=$(mktemp -d)
trap 'rm -rf -- "$source_dir"' EXIT
git archive "$revision" | tar -xf - -C "$source_dir"
cd "$source_dir"

docker compose -f compose.starter.yaml config --quiet
python3 scripts/check-compose-files.py
build=(docker build --label "org.opencontainers.image.revision=$revision")
"${build[@]}" --target runtime -t beetlist-runtime:rehearsal .
"${build[@]}" --target dashboard -t beetlist-dashboard:rehearsal .
if [[ "$downloader_target" != none ]]; then
  mornye=()
  if [[ -n "${BEETLIST_MORNYE_IMAGE:-}" ]]; then
    mornye=(--build-arg "MORNYE_IMAGE=$BEETLIST_MORNYE_IMAGE")
  fi
  "${build[@]}" "${mornye[@]}" --target "$downloader_target" -t beetlist-downloader:rehearsal .
fi

docker run --rm --network none --read-only \
  --tmpfs /tmp:exec,nosuid,nodev,mode=1777,size=64m \
  --mount "type=bind,src=$source_dir/tests,dst=/app/tests,readonly" \
  beetlist-runtime:rehearsal python -m unittest discover -s /app/tests -p 'test_*.py' -q

docker run --rm --network none --read-only \
  --tmpfs /tmp:nosuid,nodev,mode=1777,size=64m \
  --mount "type=bind,src=$source_dir/app/dashboard_auth/tests.py,dst=/app/app/dashboard_auth/tests.py,readonly" \
  -e BEETLIST_DASHBOARD_SECRET_FILE=/tmp/fixture-secret \
  -e BEETLIST_DASHBOARD_HOSTS=testserver \
  -e BEETLIST_DASHBOARD_AUTH_DB=/tmp/auth.sqlite3 \
  -e BEETLIST_STATE_DIR=/tmp/fixture-state \
  beetlist-dashboard:rehearsal sh -ec '
    printf "%060d\n" 0 > "$BEETLIST_DASHBOARD_SECRET_FILE"
    python -m django test dashboard_auth --verbosity 0
    python -c "import django; django.setup(); from django.test import Client; response = Client().get(\"/favicon.svg\", secure=True); assert response.status_code == 200 and b\"<svg\" in response.content"
  '

if [[ "$downloader_target" != none ]]; then
  docker run --rm -i --network none --read-only \
    --tmpfs /tmp:nosuid,nodev,mode=1777,size=64m \
    -e HOME=/tmp -e MORNYE_DATA_DIR=/tmp/mornye \
    beetlist-downloader:rehearsal python - <<'PYTHON'
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory

from mornye.extensions import ExtensionManager
from mornye_worker import __file__ as worker_script

assert shutil.which("mornye"), "Mornye executable is missing from the downloader image"
with TemporaryDirectory() as temporary:
    env = {**os.environ, "BEETLIST_DOWNLOAD_EXCHANGE_DIR": temporary}
    socket_path = Path(temporary) / "download.sock"
    with subprocess.Popen([sys.executable, worker_script, "--serve"], env=env) as worker:
        try:
            # The worker checks its Mornye first.
            deadline = time.monotonic() + 90
            while not socket_path.is_socket():
                if worker.poll() is not None or time.monotonic() >= deadline:
                    raise SystemExit("The downloader did not open its fixture socket.")
                time.sleep(0.05)
            subprocess.run([sys.executable, worker_script, "--healthy"], env=env, check=True)
            found = json.loads((Path(temporary) / "mornye.json").read_text())
            if found["problem"] or not found["version"]:
                raise SystemExit(f"This Mornye version doesn't fit: {found}")
            print(f"Mornye {found['version']} has what BeetList needs.")
        finally:
            worker.terminate()
print("The built downloader opened its private socket and passed its health check.")
PYTHON
fi

docker compose -f compose.smoke.yaml run --build --rm smoke

(
  install_dir=$(mktemp -d)
  trap 'rm -rf -- "$install_dir"' EXIT
  cp -R compose.starter.yaml examples "$install_dir/"
  bash scripts/check-starter-install.sh "$install_dir" beetlist-runtime:rehearsal
)

if [[ -n "$inventory_dir" ]]; then
  mkdir -p -- "$inventory_dir"
  for target in "${targets[@]}"; do
    image="beetlist-$target:rehearsal"
    image_details=$(docker image inspect --format '{{.Id}} {{.Os}}/{{.Architecture}}' "$image")
    read -r image_id platform <<< "$image_details"
    docker run --rm -i --network none --read-only --entrypoint python "$image_id" \
      - "$image" "$image_id" "$platform" "$revision" < scripts/inventory-release-image.py > "$inventory_dir/$target.json"
    docker run --rm -i --network none --read-only --entrypoint python "$image_id" \
      -c "$(< scripts/inventory-release-image.py)" --notices \
      < "$inventory_dir/$target.json" > "$inventory_dir/$target-notices.tar.gz"
  done
fi
