"""Place existing beets items in an export without changing its source snapshot."""

import argparse
from collections.abc import Callable
from contextlib import closing
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import sqlite3
import unicodedata
from uuid import uuid4

from yaml import YAMLError

from audio_formats import AUDIO_EXTS
from playlist_config import configured_playlist_id, find_imported, is_settings_database, load_enabled_playlists, load_playlists, open_settings
from file_choices import saved_choices
from music_services import of_playlist
from own_music_library import owned_songs
from own_songs import current_places, is_exported, save_order
from playlist_places import arranged, settle
from playlist_writer import write_m3u8
from replacement_apply import EDITS
from runtime_paths import MEDIA_DIR, PLAYLIST_CONFIG
from snapshot_requests import queued_export_requests, request_snapshot
from song_details import NO_NAME
from state_store import load_library_songs, load_playlist_state, reconciliation_lock, save_library_songs, save_playlist_state


LOG = logging.getLogger(__name__)
missing_named = False


class NotEditable(ValueError):
    """The playlist settings don't allow own songs."""


def configured_local_entries(config: Path) -> dict[str, list[dict]]:
    return {
        configured_playlist_id(playlist): playlist["local_entries"]
        for playlist in load_playlists(config)
        if playlist.get("local_entries")
    }


def library_database() -> Path:
    return Path(os.environ.get("BEETLIST_BEETS_DB") or Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db")


def open_library() -> closing:
    return closing(sqlite3.connect(library_database().resolve().as_uri() + "?mode=ro", uri=True, timeout=5))


def playable_path(saved: bytes | str | None) -> Path | None:
    """Return the file of a library entry if it can be in a playlist, whether or not it is there now."""
    if not saved:
        return None
    path = MEDIA_DIR / os.fsdecode(saved)
    # A line break would start another line in the playlist file. Wide spaces, as in Japanese titles, are fine.
    if (not path.is_relative_to(MEDIA_DIR) or ".." in path.parts or path.suffix.casefold() not in AUDIO_EXTS
            or any(unicodedata.category(letter) in NO_NAME for letter in str(path))):
        return None
    return path


def exportable_file(path: Path | None, folders: dict[Path, bool]) -> bool:
    """Whether a file is there and not behind a link. The answer for each folder is kept in `folders`."""
    if path is None or path.is_symlink() or not path.is_file():
        return False
    folder = path.parent
    if folder not in folders:
        folders[folder] = folder.resolve() == MEDIA_DIR.resolve() / folder.relative_to(MEDIA_DIR)
    return folders[folder]


def local_library_paths(entries: list[dict]) -> dict[int, Path]:
    item_ids = {entry["beets_id"] for entry in entries}
    if not item_ids:
        return {}
    paths, folders = {}, {}
    with open_library() as connection:
        for item_id in item_ids:
            row = connection.execute("SELECT path FROM items WHERE id = ?", (item_id,)).fetchone()
            path = playable_path(row[0]) if row else None
            if exportable_file(path, folders):
                paths[item_id] = path
    return paths


def restorable_songs(connection: sqlite3.Connection) -> dict[int, bool]:
    """Return the songs whose last change of metadata can be taken back, and whether that includes the file name."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_attributes'").fetchone() is None:
        return {}
    return {song: bool(renamed) for song, renamed in connection.execute(
        "SELECT entity_id, json_type(value, '$.earlier.path') = 'text' FROM item_attributes "
        "WHERE key = ? AND json_valid(value) AND json_type(value, '$.earlier') = 'object'", (EDITS,))}


def decided_lyrics(connection: sqlite3.Connection) -> dict[int, str]:
    """Return the songs whose lyrics the user chose or removed, so that BeetList doesn't look for others."""
    if connection.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_attributes'").fetchone() is None:
        return {}
    return {song: "chosen" if text else "removed" for song, text in connection.execute(
        "SELECT entity_id, json_extract(value, '$.lyrics.text') FROM item_attributes "
        "WHERE key = ? AND json_valid(value) AND json_type(value, '$.lyrics.text') = 'text'", (EDITS,))}


def publish_library_songs() -> None:
    """Save the names of all library songs for the dashboard, which can't read the beets database."""
    global missing_named
    if not library_database().is_file():
        if not missing_named:
            LOG.warning("There is no beets database at %s. Without it, BeetList can't edit, find lyrics for or remove songs. "
                        "It appears with your first import, or set BEETLIST_BEETS_DB if yours has another name", library_database())
        missing_named = True
        return
    missing_named = False
    songs, folders, own, choices = {}, {}, owned_songs(), saved_choices()
    with open_library() as connection:
        restorable, decided = restorable_songs(connection), decided_lyrics(connection)
        for item_id, saved, title, artist, album, added in connection.execute("SELECT id, path, title, artist, album, added FROM items ORDER BY id"):
            path = playable_path(saved)
            if exportable_file(path, folders):
                title, artist, album = (value if isinstance(value, str) else "" for value in (title, artist, album))
                songs[item_id] = {"path": str(path), "title": title or path.stem, "artist": artist, "album": album,
                                  "added": int(added) if isinstance(added, (int, float)) and 0 < added < 1e11 else None,
                                  **({"own": {"upgrades": own[item_id][1]}} if item_id in own else {}),
                                  **({"choice": choices[item_id][1]} if item_id in choices else {}),
                                  **({"restorable": True} if item_id in restorable else {}),
                                  **({"renamed": True} if restorable.get(item_id) else {}),
                                  **({"lyrics": decided[item_id]} if item_id in decided else {})}
    try:
        saved = load_library_songs()
    except (OSError, ValueError):
        saved = None
    if songs != saved:
        save_library_songs(songs)


def export_tracks(source: list[dict], resolved: list[dict], entries: list[dict], places: list[dict]) -> tuple[list[dict], list[dict]]:
    if not entries:
        return resolved, []

    files = source_files(source, resolved)
    items = local_library_paths(entries)
    chosen = {entry["id"]: entry["beets_id"] for entry in entries}
    export, local_tracks = [], []
    for position, place in arranged(source, places):
        if place is None:
            if files[position - 1] is not None:
                export.append(files[position - 1])
        elif path := items.get(chosen[place["id"]]):
            local = {"id": place["id"], "beets_id": chosen[place["id"]], "path": str(path), "title": path.stem}
            export.append(local)
            local_tracks.append(local)
    return export, local_tracks


def source_files(source: list[dict], resolved: list[dict]) -> list[dict | None]:
    """Return the saved match of every source song, or None for a song without a file."""
    pending = iter(resolved)
    current = next(pending, None)
    files = []
    for track in source:
        found = current is not None and all(current.get(key) == track.get(key)
                                            for key in ("spotify_track_id", "title", "artists", "album", "isrc"))
        files.append(current if found else None)
        if found:
            current = next(pending, None)
    if current is not None:
        raise ValueError("The saved matches no longer follow the source playlist. Reconcile the playlist first.")
    return files


def export_with_own_songs(
    previous: dict | None, entries: list[dict], source: list[dict], resolved: list[dict],
) -> tuple[list[dict], dict]:
    """Return the files of the export, and what to save about the operator's songs together with the source list."""
    previous = previous or {}
    before = previous.get("tracks")
    places = settle(entries, previous.get("local_places"), before if isinstance(before, list) else source, source)
    export, local = export_tracks(source, resolved, entries, places)
    return export, local_export_state(previous, entries, local, places)


def local_export_state(previous: dict, entries: list[dict], local: list[dict], places: list[dict]) -> dict:
    history = dict(previous.get("local_release_history", {}))
    known = dict(previous.get("local_last_seen", {}))
    known.update((track["id"], track["path"]) for track in previous.get("local_tracks", []))
    known.update((track["id"], track["path"]) for track in local)
    configured = {entry["id"] for entry in entries}
    for entry_id in known.keys() - configured:
        history[known.pop(entry_id)] = datetime.now(timezone.utc).isoformat()
    result = {"local_tracks": local, "local_last_seen": known, "local_places": places} if entries or "local_tracks" in previous else {}
    if history:
        result["local_release_history"] = history
    return result


def entry_place(source: list[dict], position: int | None, after_entry: str | None = None) -> dict:
    """Describe a place in the playlist settings: after a number of source songs, or at the end."""
    place: dict = {"after": None, "occurrence": 1}
    if position == 0:
        place.update(after="", position=0)
    elif position is not None:
        anchor = source[position - 1].get("spotify_track_id")
        copies = sum(track.get("spotify_track_id") == anchor for track in source[:position])
        place.update(after=anchor, occurrence=copies, position=position)
    if after_entry is not None:
        place["after_entry"] = after_entry
    return place


def next_change(entries: list[dict]) -> int:
    return max((entry.get("change", 0) for entry in entries), default=0) + 1


def with_songs(
    entries: list[dict], beets_ids: list[int], source: list[dict], position: int | None, after_entry: str | None = None,
) -> list[dict]:
    """Add library songs at one place, in the given order, and return their entries."""
    added = []
    for beets_id in beets_ids:
        entry = {"id": uuid4().hex, "beets_id": beets_id, "change": next_change(entries), **entry_place(source, position, after_entry)}
        entries.append(entry)
        added.append(entry)
        after_entry = entry["id"]
    return added


def change_entries(config: Path, playlist_id: str, change: Callable[[list[dict]], list[dict]]) -> list[dict]:
    """Let a function edit the operator's songs of an enabled playlist, and return what it returns."""
    if not is_settings_database(config):
        raise NotEditable("Editing local entries requires SQLite playlist settings.")
    with open_settings(config, mode="rw") as db, db:
        db.execute("BEGIN IMMEDIATE")
        row = db.execute("SELECT config FROM playlists WHERE spotify_id = ? AND COALESCE(json_extract(config, '$.enabled'), 1) = 1",
                         (playlist_id,)).fetchone()
        if row is None:
            raise NotEditable("The playlist was disabled or removed.")
        entries = find_imported(json.loads(row[0])).get("local_entries", [])
        result = change(entries)
        db.execute("UPDATE playlists SET config = json_set(config, '$.local_entries', json(?)) WHERE spotify_id = ?",
                   (json.dumps(entries), playlist_id))
    return result


def export_saved_playlist(playlist: dict, state: dict) -> None:
    """Write the export again from the saved source matches and the operator's present songs."""
    playlist_id = configured_playlist_id(playlist)
    export, local = export_with_own_songs(state, playlist.get("local_entries", []), state["tracks"], state["resolved"])
    source_url = of_playlist(playlist).playlist_link(playlist_id)
    path = write_m3u8(playlist["m3u_name"], export, source_id=playlist_id, source_url=source_url)
    save_playlist_state(playlist_id, {**state, "m3u_path": str(path), **local})


def is_reconciled(state: dict | None) -> bool:
    return isinstance(state, dict) and isinstance(state.get("tracks"), list) and isinstance(state.get("resolved"), list)


def is_outdated(playlist: dict, state: dict) -> bool:
    """Whether the playlist file lacks a choice of the operator, or an own file came, went, or moved."""
    entries = playlist.get("local_entries", [])
    if not entries and not state.get("local_tracks"):
        return False
    if not is_exported(entries, state):
        return True
    paths = local_library_paths(entries)
    present = {entry["id"]: str(paths[entry["beets_id"]]) for entry in entries if entry["beets_id"] in paths}
    return present != {track["id"]: track["path"] for track in state.get("local_tracks", [])}


def repair_exports(config: Path) -> None:
    """Write the playlist files again that don't have the operator's songs as chosen."""
    if not is_settings_database(config) or not MEDIA_DIR.is_dir():
        return
    playlists = load_enabled_playlists(config)
    with reconciliation_lock():
        for playlist in playlists:
            playlist_id = configured_playlist_id(playlist)
            try:
                state = load_playlist_state(playlist_id)
                if state is not None and is_reconciled(state) and is_outdated(playlist, state):
                    export_saved_playlist(playlist, state)
                    LOG.info("Updated the playlist file of %s with your own songs", state.get("name") or playlist["name"])
            except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
                LOG.exception("Could not update the playlist file of %s", playlist_id)


def process_export_requests(config: Path) -> None:
    """Rebuild the exports whose own songs were changed in the dashboard."""
    requests = queued_export_requests()
    if not requests:
        return
    with reconciliation_lock():
        for playlist_id, request in requests:
            # A change that comes in from now on asks again.
            request.unlink(missing_ok=True)
            try:
                playlists = load_enabled_playlists(config)
            except (OSError, ValueError, YAMLError):
                request_snapshot(request)
                raise
            playlist = next((row for row in playlists if configured_playlist_id(row) == playlist_id), None)
            if playlist is None:
                continue
            try:
                state = load_playlist_state(playlist_id)
                # Without a saved list, the first check of the playlist places the songs.
                if state is not None and is_reconciled(state):
                    export_saved_playlist(playlist, state)
                    LOG.info("Updated the playlist file of %s with your own songs", state.get("name") or playlist["name"])
            except (OSError, sqlite3.Error, KeyError, TypeError, ValueError):
                LOG.exception("Could not update the playlist file of %s", playlist_id)


def edit_playlist(config: Path, alias: str, *, beets_id: int | None, after_position: int | None,
                  remove: str | None) -> str | None:
    if not is_settings_database(config):
        raise NotEditable("Editing local entries requires SQLite playlist settings.")

    def chosen_playlist() -> dict:
        playlist = next((row for row in load_enabled_playlists(config) if row["name"] == alias), None)
        if playlist is None:
            raise ValueError("Choose an enabled playlist.")
        return playlist

    def without_removed(entries: list[dict]) -> list[dict]:
        removed = [entry for entry in entries if entry["id"] == remove]
        if not removed:
            raise ValueError("That local entry is not in this playlist.")
        left = [place for place in current_places(entries, state) if place["id"] != remove]
        entries[:] = [entry for entry in entries if entry["id"] != remove]
        save_order(entries, left, state)
        return removed

    with reconciliation_lock():
        playlist_id = configured_playlist_id(chosen_playlist())
        state = load_playlist_state(playlist_id)
        if state is None or not is_reconciled(state):
            raise ValueError("Reconcile the source playlist before editing local entries.")
        source, entry_id = state["tracks"], None
        if beets_id is not None:
            if not 0 < beets_id < 2**63:
                raise ValueError("Choose a positive beets item ID.")
            if after_position is not None and not 0 <= after_position <= len(source):
                raise ValueError("Choose a position from the saved source playlist.")
            if not local_library_paths([{"beets_id": beets_id}]):
                raise ValueError("The beets item has no playable file inside the media library.")
            entry_id = change_entries(config, playlist_id, lambda entries: with_songs(entries, [beets_id], source, after_position))[0]["id"]
        elif remove is not None:
            change_entries(config, playlist_id, without_removed)
        export_saved_playlist(chosen_playlist(), state)
        return entry_id


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=PLAYLIST_CONFIG)
    commands = parser.add_subparsers(dest="command", required=True)
    for command in ("list", "add", "remove", "export"):
        subcommand = commands.add_parser(command)
        subcommand.add_argument("playlist", help="Playlist CLI alias")
        if command == "add":
            subcommand.add_argument("beets_id", type=int)
            subcommand.add_argument("--after-position", type=int, help="Source track number, 0 to prepend, or omit to append")
        elif command == "remove":
            subcommand.add_argument("entry_id")
    args = parser.parse_args()
    try:
        if args.command == "list":
            playlist = next((row for row in load_playlists(args.config) if row["name"] == args.playlist), None)
            if playlist is None:
                raise ValueError("Playlist not found.")
            print(json.dumps(playlist.get("local_entries", []), indent=2))
            return
        entry_id = edit_playlist(args.config, args.playlist, beets_id=getattr(args, "beets_id", None),
                                 after_position=getattr(args, "after_position", None), remove=getattr(args, "entry_id", None))
    except (OSError, sqlite3.Error, ValueError, RuntimeError) as error:
        parser.exit(1, f"Could not update the playlist export: {error}\n")
    print(f"Added local entry {entry_id} and exported the playlist." if entry_id else "Playlist exported.")


if __name__ == "__main__":
    main()
