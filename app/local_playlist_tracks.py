"""Place existing beets items in an export without changing its source snapshot."""

import argparse
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import sqlite3
from uuid import uuid4

from audio_formats import AUDIO_EXTS
from playlist_config import configured_playlist_id, is_settings_database, load_playlists, open_settings
from playlist_writer import write_m3u8
from runtime_paths import MEDIA_DIR, PLAYLIST_CONFIG
from state_store import load_playlist_state, reconciliation_lock, save_playlist_state


def configured_local_entries(config: Path) -> dict[str, list[dict]]:
    return {
        configured_playlist_id(playlist): playlist["local_entries"]
        for playlist in load_playlists(config)
        if playlist.get("local_entries")
    }


def local_library_paths(entries: list[dict]) -> dict[int, Path]:
    item_ids = {entry["beets_id"] for entry in entries}
    if not item_ids:
        return {}
    database = Path(os.environ.get("BEETLIST_BEETS_DB") or
                    Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db")
    paths = {}
    root = MEDIA_DIR.resolve()
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as connection:
        for item_id in item_ids:
            row = connection.execute("SELECT path FROM items WHERE id = ?", (item_id,)).fetchone()
            if row is None or not row[0]:
                continue
            path = MEDIA_DIR / os.fsdecode(row[0])
            if not path.is_relative_to(MEDIA_DIR) or ".." in path.parts or path.suffix.casefold() not in AUDIO_EXTS:
                continue
            if (path.is_symlink() or not path.is_file() or path.resolve() != root / path.relative_to(MEDIA_DIR)
                    or not str(path).isprintable()):
                continue
            paths[item_id] = path
    return paths


def export_tracks(source: list[dict], resolved: list[dict], entries: list[dict]) -> tuple[list[dict], list[dict]]:
    if not entries:
        return resolved, []

    anchors = defaultdict(list)
    for position, track in enumerate(source, 1):
        anchors[track.get("spotify_track_id")].append(position)

    items = local_library_paths(entries)
    local_by_position = defaultdict(list)
    local_tracks = []
    end = len(source) + 1
    for entry in entries:
        item_id = entry["beets_id"]
        path = items.get(item_id)
        if path is None:
            continue
        anchor = entry["after"]
        occurrence = entry["occurrence"]
        if anchor == "":
            position = 0
        elif anchor is None or occurrence > len(anchors[anchor]):
            position = end
        else:
            position = anchors[anchor][occurrence - 1]
        local = {"id": entry["id"], "beets_id": item_id, "path": str(path), "title": path.stem}
        local_by_position[position].append(local)
        local_tracks.append(local)

    export = list(local_by_position[0])
    pending = iter(resolved)
    current = next(pending, None)
    for position, track in enumerate(source, 1):
        if current is not None and all(current.get(key) == track.get(key)
                                       for key in ("spotify_track_id", "title", "artists", "album", "isrc")):
            export.append(current)
            current = next(pending, None)
        export.extend(local_by_position[position])
    if current is not None:
        raise ValueError("The saved matches no longer follow the source playlist. Reconcile the playlist first.")
    export.extend(local_by_position[end])
    return export, local_tracks


def local_export_state(previous: dict | None, entries: list[dict], local: list[dict]) -> dict:
    previous = previous or {}
    history = dict(previous.get("local_release_history", {}))
    known = dict(previous.get("local_last_seen", {}))
    known.update((track["id"], track["path"]) for track in previous.get("local_tracks", []))
    known.update((track["id"], track["path"]) for track in local)
    configured = {entry["id"] for entry in entries}
    for entry_id in known.keys() - configured:
        history[known.pop(entry_id)] = datetime.now(timezone.utc).isoformat()
    result = {"local_tracks": local, "local_last_seen": known} if entries or "local_tracks" in previous else {}
    if history:
        result["local_release_history"] = history
    return result


def edit_playlist(config: Path, alias: str, *, beets_id: int | None, after_position: int | None,
                  remove: str | None) -> str | None:
    if not is_settings_database(config):
        raise ValueError("Editing local entries requires SQLite playlist settings.")
    with reconciliation_lock():
        playlist = next((row for row in load_playlists(config) if row["name"] == alias), None)
        if playlist is None or playlist.get("enabled") is False:
            raise ValueError("Choose an enabled playlist.")
        playlist_id = configured_playlist_id(playlist)
        state = load_playlist_state(playlist_id)
        if not state or not isinstance(state.get("tracks"), list) or not isinstance(state.get("resolved"), list):
            raise ValueError("Reconcile the source playlist before editing local entries.")

        source = state["tracks"]
        entries = list(playlist.get("local_entries", []))
        entry_id = None
        if beets_id is not None:
            if not 0 < beets_id < 2**63:
                raise ValueError("Choose a positive beets item ID.")
            if after_position is None:
                anchor, occurrence = None, 1
            elif after_position == 0:
                anchor, occurrence = "", 1
            elif 0 < after_position <= len(source):
                anchor = source[after_position - 1].get("spotify_track_id")
                if not anchor:
                    raise ValueError("That source track has no stable identifier.")
                occurrence = sum(track.get("spotify_track_id") == anchor for track in source[:after_position])
            else:
                raise ValueError("Choose a position from the saved source playlist.")
            entry_id = uuid4().hex
            entries.append({"id": entry_id, "beets_id": beets_id, "after": anchor, "occurrence": occurrence})
        elif remove is not None:
            remaining = [entry for entry in entries if entry["id"] != remove]
            if len(remaining) == len(entries):
                raise ValueError("That local entry is not in this playlist.")
            entries = remaining

        tracks, local = export_tracks(source, state["resolved"], entries)
        if entry_id is not None and all(row["id"] != entry_id for row in local):
            raise ValueError("The beets item has no playable file inside the media library.")
        if beets_id is not None or remove is not None:
            with open_settings(config, mode="rw") as db, db:
                db.execute("BEGIN IMMEDIATE")
                result = db.execute(
                    "UPDATE playlists SET config = json_set(config, '$.local_entries', json(?)) "
                    "WHERE spotify_id = ? AND COALESCE(json_extract(config, '$.enabled'), 1) = 1",
                    (json.dumps(entries), playlist_id),
                )
                if result.rowcount != 1:
                    raise ValueError("The playlist was disabled or removed.")

        source_url = "https://open.spotify.com/playlist/" + playlist_id
        path = write_m3u8(playlist["m3u_name"], tracks, source_id=playlist_id, source_url=source_url)
        save_playlist_state(playlist_id, {**state, "m3u_path": str(path), **local_export_state(state, entries, local)})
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
