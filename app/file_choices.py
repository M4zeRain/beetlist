"""What the user chose for a lossy file: look for a better copy, or keep this one. The mark is on the beets entry, so it follows a renamed file."""

import json
import logging
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from own_music_library import library_database
from replacement_apply import CHOICE, open_library, write_file
from runtime_paths import MEDIA_DIR
from snapshot_requests import snapshot_request_file
from state_store import _read_json, load_library_songs, reconciliation_lock, save_library_songs


LOG = logging.getLogger(__name__)
CHOICES = ("look", "fine")
REQUEST_NAME = re.compile(r"file-choice-([0-9]{1,18})\.json")


def saved_choices() -> dict[int, tuple[Path, str]]:
    """Return the file and the choice of each song that has one, by its beets ID."""
    if not library_database().is_file():
        return {}
    with closing(sqlite3.connect(library_database().resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_attributes'").fetchone() is None:
            return {}
        rows = db.execute("SELECT items.id, items.path, mark.value FROM items JOIN item_attributes AS mark ON mark.entity_id = items.id AND mark.key = ?",
                          (CHOICE,)).fetchall()
    return {item_id: (Path(os.path.normpath(MEDIA_DIR / os.fsdecode(path))), choice) for item_id, path, choice in rows if path and choice in CHOICES}


def request_file(beets_id: int) -> Path | None:
    marker = snapshot_request_file()
    return marker and marker.with_name(f"file-choice-{beets_id}.json")


def read_request(file: Path) -> tuple[Path, str | None] | None:
    try:
        request = _read_json(file)
    except (OSError, ValueError):
        return None
    if isinstance(request, dict) and isinstance(request.get("path"), str) and request.get("choice") in (*CHOICES, None):
        return Path(os.path.normpath(MEDIA_DIR / request["path"])), request.get("choice")
    return None


def requested() -> dict[int, tuple[Path, str | None]]:
    """Return the choices that the monitor hasn't saved yet. None takes one back."""
    marker, found = snapshot_request_file(), {}
    for file in marker.parent.glob("file-choice-*.json") if marker is not None else ():
        match = REQUEST_NAME.fullmatch(file.name)
        if match and (request := read_request(file)) is not None:
            found[int(match[1])] = request
    return found


def file_choices() -> dict[Path, str]:
    """Return what counts for each file now, including what the monitor still has to save."""
    chosen = dict(saved_choices().values())
    for path, choice in requested().values():
        chosen.pop(path, None)
        if choice is not None:
            chosen[path] = choice
    return chosen


def request_choice(beets_id: int, path: str, choice: str | None) -> None:
    if choice not in (*CHOICES, None):
        raise ValueError("Unknown choice for a file.")
    file = request_file(beets_id)
    if file is None:
        raise OSError("The monitor can't be asked to change songs.")
    write_file(file, lambda output: output.write(json.dumps({"path": path, "choice": choice}).encode()), mode=0o600, overwrite=True)


def follow_file(old: Path, new: Path) -> None:
    """Let a choice that still waits follow its renamed file."""
    for beets_id, (path, choice) in requested().items():
        if path == old:
            request_choice(beets_id, str(new), choice)


def show_choices(changed: dict[int, str | None]) -> None:
    """Tell the dashboard at once. Otherwise a file would lose its mark until the next report about the library."""
    try:
        songs = load_library_songs()
    except (OSError, ValueError):
        return
    for beets_id, choice in changed.items():
        if beets_id in songs:
            songs[beets_id].pop("choice", None)
            if choice is not None:
                songs[beets_id]["choice"] = choice
    save_library_songs(songs)


def process_requests() -> int:
    """Save what the user chose for single files. Return how many changed."""
    marker = snapshot_request_file()
    files = [file for file in marker.parent.glob("file-choice-*.json") if REQUEST_NAME.fullmatch(file.name)] if marker is not None else []
    if not files:
        return 0
    changed = {}
    with reconciliation_lock():
        waiting = requested()
        with closing(open_library()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            for beets_id, (path, choice) in waiting.items():
                row = db.execute("SELECT path FROM items WHERE id = ?", (beets_id,)).fetchone()
                # beets can give the number of a deleted song to a new one.
                if not row or not row[0] or Path(os.path.normpath(MEDIA_DIR / os.fsdecode(row[0]))) != path:
                    continue
                db.execute("DELETE FROM item_attributes WHERE entity_id = ? AND key = ?", (beets_id, CHOICE))
                if choice is not None:
                    db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, ?)", (beets_id, CHOICE, choice))
                changed[beets_id] = choice
        if changed:
            show_choices(changed)
        for file in files:
            # A choice that arrived in the meantime has its own turn.
            if read_request(file) == waiting.get(int(REQUEST_NAME.fullmatch(file.name)[1])):
                file.unlink(missing_ok=True)
    return len(changed)
