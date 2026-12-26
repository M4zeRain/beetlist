"""Save in which order the dashboard lists the playlists. The monitor keeps its own order of work."""

import json
import sqlite3
import unicodedata
from pathlib import Path

from playlist_config import configured_playlist_id, is_settings_database, load_playlists, open_settings


SORTS = ("oldest", "newest", "name", "custom")
MAX_PLAYLISTS = 10000


def load_order(config_file: Path) -> tuple[str, list[str] | None]:
    """Return the chosen order, and the operator's own order if there is one."""
    if not is_settings_database(config_file):
        return SORTS[0], None
    with open_settings(config_file) as db:
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='playlist_order' AND type='table'").fetchone() is None:
            return SORTS[0], None
        sort, saved = db.execute("SELECT sort, custom FROM playlist_order WHERE id=1").fetchone() or (SORTS[0], None)
    try:
        custom = json.loads(saved) if saved else None
    except ValueError:
        custom = None
    return sort if sort in SORTS else SORTS[0], custom if valid_order(custom) else None


def valid_order(names: object) -> bool:
    return (isinstance(names, list) and len(names) <= MAX_PLAYLISTS and all(isinstance(name, str) for name in names)
            and len(set(names)) == len(names))


def name_key(name: str) -> str:
    return "".join(letter for letter in unicodedata.normalize("NFKD", name) if not unicodedata.combining(letter)).casefold()


def arranged(rows: list[dict], sort: str, custom: list[str] | None) -> list[dict]:
    """Sort the dashboard's playlists, which come in the order they were added."""
    if sort == "name":
        return sorted(rows, key=lambda row: name_key(row["display_name"]))
    if sort == "oldest":
        return rows
    places = {name: place for place, name in enumerate(custom or [])} if sort == "custom" else {}
    # A playlist that the operator's order doesn't know is new, so it goes to the top.
    return sorted(reversed(rows), key=lambda row: places.get(row["playlist_id"], -1))


def change_order(config_file: Path, body: object) -> tuple[int, dict]:
    if (not isinstance(body, dict) or not {"sort"} <= body.keys() <= {"sort", "order"} or not isinstance(body["sort"], str)
            or body["sort"] not in SORTS or "order" in body and not valid_order(body["order"])):
        return 400, {"error": "Invalid request."}
    if not is_settings_database(config_file):
        return 503, {"error": "Changing the order requires SQLite settings."}
    try:
        _, custom = load_order(config_file)
        if "order" in body:
            present = {configured_playlist_id(playlist) for playlist in load_playlists(config_file)}
            custom = [name for name in body["order"] if name in present]
        with open_settings(config_file, mode="rw") as db, db:
            db.execute("CREATE TABLE IF NOT EXISTS playlist_order (id INTEGER PRIMARY KEY CHECK (id = 1), sort TEXT NOT NULL, custom TEXT)")
            db.execute("INSERT OR REPLACE INTO playlist_order VALUES (1, ?, ?)", (body["sort"], None if custom is None else json.dumps(custom)))
        # Only the dashboard's list has the names that it shows.
        from status_api import playlist_status

        return 200, {"sort": body["sort"], "custom": custom is not None,
                     "order": [row["playlist_id"] for row in playlist_status(config_file)["playlists"]]}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, sqlite3.Error):
        return 503, {"error": "Could not save the order."}
