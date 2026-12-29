"""Look after the library entries of files that the user supplied."""

import os
import shutil
import sqlite3
from contextlib import closing
from pathlib import Path

from own_music import library_folder, save_import
from replacement_apply import open_library as open_writable
from runtime_paths import MEDIA_DIR


OWNED, UPGRADES = "own_music", "own_music_upgrade"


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
