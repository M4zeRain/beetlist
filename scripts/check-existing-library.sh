#!/usr/bin/env bash
set -euo pipefail

if (( $# != 5 )); then
  printf 'Usage: %s RUNTIME_IMAGE LIBRARY_DB MEDIA_DIR PLAYLIST_STATE_JSON PLAYLIST_M3U8\n' "$0" >&2
  exit 2
fi

repo=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
image=$1
database=$(realpath -e -- "$2")
media=$(realpath -e -- "$3")
snapshot=$(realpath -e -- "$4")
playlist=$(realpath -e -- "$5")
test -r "$database"
test -d "$media"
test -r "$snapshot"
test -r "$playlist"

umask 077
work=$(mktemp -d "${TMPDIR:-/tmp}/beetlist-library-check.XXXXXX")
printf 'Private rehearsal files: %s\n' "$work"
mkdir -p "$work"/{beets,config,playlists,state/playlists}
cp "$repo/examples/beets.starter.yaml" "$work/beets/config.yaml"
cp "$repo/examples/playlists.starter.yaml" "$work/config/playlists.yaml"
cp "$snapshot" "$work/baseline.json"
cp "$playlist" "$work/baseline.m3u8"
playlist_id=$(python3 - "$work" "$database" <<'PYTHON'
import json
import re
import sys
from contextlib import closing
from pathlib import Path
from sqlite3 import connect

work, database = map(Path, sys.argv[1:])
snapshot = (work / "baseline.json").read_bytes()
state = json.loads(snapshot)
playlist_id = state["playlist_id"]
if not re.fullmatch(r"[a-zA-Z0-9-]+", playlist_id) or not state.get("tracks"):
    raise SystemExit("Supply a saved playlist state with an ID and at least one track.")
(work / "state/playlists" / f"{playlist_id}.json").write_bytes(snapshot)
with closing(connect(database.as_uri() + "?mode=ro", uri=True)) as source, closing(
    connect(work / "beets/library.db")
) as copy:
    source.backup(copy)
    item_ids = [str(row[0]) for row in copy.execute("SELECT id FROM items ORDER BY id")]
    (work / "item-ids.txt").write_text("\n".join(item_ids), encoding="utf-8")
print(playlist_id)
PYTHON
)

cat > "$work/offline.yaml" <<'YAML'
services:
  beetlist:
    network_mode: none
YAML

BEETLIST_STARTER_IMAGE="$image" BEETLIST_STARTER_DIR="$work" \
  BEETLIST_MEDIA_HOST_DIR="$media" BEETLIST_PLAYLIST_HOST_DIR="$work/playlists" \
  BEETLIST_UID="$(id -u)" BEETLIST_GID="$(id -g)" \
  docker compose --env-file /dev/null -p "beetlist-library-check-$$" \
  -f "$repo/compose.starter.yaml" -f "$work/offline.yaml" \
  run --rm --pull never -T beetlist python - "$playlist_id" <<'PYTHON'
import sys
from pathlib import Path

from runtime_paths import PLAYLIST_DIR
from sync_playlist import sync_playlist

sync_playlist(sys.argv[1], "rehearsal.m3u8", cached_only=True, library_only=True)
export = PLAYLIST_DIR / "rehearsal.m3u8"
entries = [line for line in export.read_text(encoding="utf-8").splitlines() if line and not line.startswith("#")]
if not entries or any(not (export.parent / Path(entry)).is_file() for entry in entries):
    raise SystemExit("Expected the rehearsal export to reference existing audio.")
PYTHON

python3 - "$work" <<'PYTHON'
import sys
from contextlib import closing
from pathlib import Path
from sqlite3 import connect

work = Path(sys.argv[1])
with closing(connect((work / "beets/library.db").as_uri() + "?mode=ro", uri=True)) as database:
    if database.execute("PRAGMA integrity_check").fetchall() != [("ok",)]:
        raise SystemExit("The migrated library did not pass SQLite's integrity check.")
    item_ids = [str(row[0]) for row in database.execute("SELECT id FROM items ORDER BY id")]
if item_ids != (work / "item-ids.txt").read_text(encoding="utf-8").splitlines():
    raise SystemExit("The migrated library's item IDs differ from the backup.")

before, after = (
    [line for line in path.read_text(encoding="utf-8-sig").splitlines() if line and not line.startswith("#")]
    for path in (work / "baseline.m3u8", work / "playlists/rehearsal.m3u8")
)
if before != after:
    raise SystemExit(f"Playlist entries or order changed ({len(before)} before, {len(after)} after).")
print(f"Existing library rehearsal passed with {len(item_ids)} preserved item IDs and {len(after)} unchanged playlist entries.")
PYTHON
