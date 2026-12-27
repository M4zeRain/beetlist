"""Look after the library entries of files that the user supplied."""

import json
import logging
import os
import re
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from own_music import library_folder, save_import
from replacement_apply import open_library as open_writable, write_file
from runtime_paths import MEDIA_DIR
from snapshot_requests import snapshot_request_file
from state_store import _read_json, reconciliation_lock


LOG = logging.getLogger(__name__)
OWNED, UPGRADES = "own_music", "own_music_upgrade"
REQUEST_NAME = re.compile(r"own-song-upgrades-([0-9]{1,18})\.json")


def library_database() -> Path:
    return Path(os.environ.get("BEETLIST_BEETS_DB") or Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db")


def library_has_entries() -> bool:
    """Return whether beets knows any song. Without its entries, nobody knows which songs the user added or keeps."""
    if not library_database().is_file():
        return False
    with closing(sqlite3.connect(library_database().resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        return (db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'items'").fetchone() is not None
                and db.execute("SELECT 1 FROM items").fetchone() is not None)


def owned_songs() -> dict[int, tuple[Path, bool]]:
    """Return the file of each imported song by its beets ID, and whether BeetList may look for a better one."""
    if not library_database().is_file():
        return {}
    with closing(sqlite3.connect(library_database().resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_attributes'").fetchone() is None:
            return {}
        rows = db.execute("""SELECT items.id, items.path, EXISTS (SELECT 1 FROM item_attributes WHERE entity_id = items.id AND key = ? AND value = '1')
                             FROM items JOIN item_attributes AS mark ON mark.entity_id = items.id AND mark.key = ?""", (UPGRADES, OWNED)).fetchall()
    return {item_id: (Path(os.path.normpath(MEDIA_DIR / os.fsdecode(path))), bool(upgrades)) for item_id, path, upgrades in rows if path}


def owned_files() -> set[Path]:
    return {path for path, _ in owned_songs().values()}


def files_to_leave_alone() -> set[Path]:
    """Return the imported files that BeetList must not look for better ones for, unless the user asks."""
    return {path for path, upgrades in owned_songs().values() if not upgrades}


def rows_of(db: sqlite3.Connection, path: Path) -> list[tuple[int, int | None]]:
    names = (os.fsencode(path), os.fsencode(os.path.relpath(path, MEDIA_DIR)))
    return db.execute("SELECT id, album_id FROM items WHERE CAST(path AS BLOB) IN (?, ?) ORDER BY id", names).fetchall()


def delete_rows(db: sqlite3.Connection, rows: list[tuple[int, int | None]]) -> None:
    for item_id, album_id in rows:
        db.execute("DELETE FROM item_attributes WHERE entity_id = ?", (item_id,))
        db.execute("DELETE FROM items WHERE id = ?", (item_id,))
        if album_id is not None and db.execute("SELECT 1 FROM items WHERE album_id = ?", (album_id,)).fetchone() is None:
            db.execute("DELETE FROM album_attributes WHERE entity_id = ?", (album_id,))
            db.execute("DELETE FROM albums WHERE id = ?", (album_id,))


def undo_library(record: dict) -> dict:
    """Take everything back that an import added to the library. This fits only until it replaces the first file."""
    if record.get("begun"):
        raise ValueError("This import replaced files already.")
    folder = library_folder(record["key"])
    with closing(open_writable()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows = db.execute("""SELECT id, album_id, path FROM items WHERE instr(CAST(path AS BLOB), ?) > 0
                             OR id IN (SELECT entity_id FROM item_attributes WHERE key = ? AND value = ?)""",
                          (os.fsencode(folder.name), OWNED, record["key"])).fetchall()
        for *_, saved in rows:
            path = MEDIA_DIR / os.fsdecode(saved)
            if ".." in path.parts or not path.is_relative_to(MEDIA_DIR):
                continue
            path.unlink(missing_ok=True)
            for parent in path.parents:
                if parent == MEDIA_DIR or not parent.is_dir() or next(parent.iterdir(), None) is not None:
                    break
                parent.rmdir()
        if folder.is_dir():
            shutil.rmtree(folder)
        delete_rows(db, [row[:2] for row in rows])
    songs = [{name: value for name, value in song.items() if name not in ("item_id", "library_path", "old_ids", "heir", "placed")}
             for song in record["songs"]]
    return save_import({**{name: value for name, value in record.items() if name != "leftovers"}, "songs": songs})


def request_file(beets_id: int) -> Path | None:
    marker = snapshot_request_file()
    return marker and marker.with_name(f"own-song-upgrades-{beets_id}.json")


def requested_changes() -> dict[int, bool]:
    """Return the changes that the monitor hasn't made yet."""
    marker, found = snapshot_request_file(), {}
    for path in marker.parent.glob("own-song-upgrades-*.json") if marker is not None else ():
        match = REQUEST_NAME.fullmatch(path.name)
        try:
            request = _read_json(path) if match else None
        except (OSError, ValueError):
            continue
        if isinstance(request, dict) and type(request.get("allowed")) is bool:
            found[int(match[1])] = request["allowed"]
    return found


def request_upgrades(beets_id: int, path: str, allowed: bool) -> None:
    file = request_file(beets_id)
    if file is None:
        raise OSError("The monitor can't be asked to change songs.")
    write_file(file, lambda output: output.write(json.dumps({"path": path, "allowed": allowed}).encode()), mode=0o600, overwrite=True)


def process_upgrade_requests() -> int:
    """Save what the user chose for single songs. Return how many changed."""
    marker = snapshot_request_file()
    files = [path for path in marker.parent.glob("own-song-upgrades-*.json") if REQUEST_NAME.fullmatch(path.name)] if marker is not None else []
    if not files:
        return 0
    changed = 0
    with reconciliation_lock():
        songs = owned_songs()
        with closing(open_writable()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for file in files:
                item_id = int(REQUEST_NAME.fullmatch(file.name)[1])
                try:
                    request = _read_json(file)
                    fits = type(request["allowed"]) is bool and songs[item_id][0] == Path(request["path"])
                except (KeyError, TypeError, ValueError):
                    fits = False
                if not fits:
                    continue
                db.execute("DELETE FROM item_attributes WHERE entity_id = ? AND key = ?", (item_id, UPGRADES))
                if request["allowed"]:
                    db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, '1')", (item_id, UPGRADES))
                changed += 1
        for file in files:
            file.unlink(missing_ok=True)
    return changed
