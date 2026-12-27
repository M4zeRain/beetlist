"""Songs outside the playlists that the user wants to keep in the library. The mark is on the beets entry, so it follows a renamed file."""

import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime
from pathlib import Path

from failure_backoff import iso, now_utc
from own_music_library import library_database
from replacement_apply import open_library, write_file
from runtime_paths import MEDIA_DIR
from snapshot_requests import snapshot_request_file
from state_store import _read_json, reconciliation_lock


LOG = logging.getLogger(__name__)
KEPT = "beetlist_kept"
REQUEST_NAME = re.compile(r"keep-song-([0-9]{1,18})\.json")


def date(value: object) -> datetime | None:
    try:
        found = datetime.fromisoformat(value)
        return found if found.utcoffset() is not None else None
    except (TypeError, ValueError):
        return None


def kept_songs() -> dict[str, datetime]:
    """Return since when each file is kept. A later removal from a playlist counts again."""
    if not library_database().is_file():
        return {}
    with closing(sqlite3.connect(library_database().resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_attributes'").fetchone() is None:
            return {}
        rows = db.execute("SELECT items.path, mark.value FROM items JOIN item_attributes AS mark ON mark.entity_id = items.id AND mark.key = ?", (KEPT,)).fetchall()
    return {os.path.normpath(MEDIA_DIR / os.fsdecode(path)): since for path, value in rows if path and (since := date(value))}


def mark_kept(db: sqlite3.Connection, item_id: int) -> None:
    db.execute("DELETE FROM item_attributes WHERE entity_id = ? AND key = ?", (item_id, KEPT))
    db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, ?)", (item_id, KEPT, iso(now_utc())))


def request_file(beets_id: int) -> Path | None:
    marker = snapshot_request_file()
    return marker and marker.with_name(f"keep-song-{beets_id}.json")


def requested() -> dict[int, str]:
    """Return the files that the user wants to keep, and that the monitor hasn't marked yet."""
    marker, found = snapshot_request_file(), {}
    for file in marker.parent.glob("keep-song-*.json") if marker is not None else ():
        match = REQUEST_NAME.fullmatch(file.name)
        try:
            request = _read_json(file) if match else None
        except (OSError, ValueError):
            continue
        if isinstance(request, dict) and isinstance(request.get("path"), str):
            found[int(match[1])] = os.path.normpath(MEDIA_DIR / request["path"])
    return found


def request_keep(beets_id: int, path: str) -> None:
    file = request_file(beets_id)
    if file is None:
        raise OSError("The monitor can't be asked to keep songs.")
    write_file(file, lambda output: output.write(json.dumps({"path": path}).encode()), mode=0o600, overwrite=True)


def follow_kept_song(old: Path, new: Path) -> None:
    """Let a request that still waits follow its renamed file."""
    for beets_id, path in requested().items():
        if path == str(old):
            request_keep(beets_id, str(new))


def process_requests() -> list[Path]:
    """Mark the songs that the user keeps, and return their files."""
    waiting, marked = requested(), []
    if not waiting:
        return []
    with reconciliation_lock():
        with closing(open_library()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for beets_id, path in waiting.items():
                row = db.execute("SELECT path FROM items WHERE id = ?", (beets_id,)).fetchone()
                # beets can give the number of a deleted song to a new one.
                if row and row[0] and os.path.normpath(MEDIA_DIR / os.fsdecode(row[0])) == path:
                    mark_kept(db, beets_id)
                    marked.append(Path(path))
        for beets_id in waiting:
            request_file(beets_id).unlink(missing_ok=True)
    if marked:
        LOG.info("Keeping %s %s outside the playlists", len(marked), "song" if len(marked) == 1 else "songs")
    return marked
