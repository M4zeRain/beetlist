"""Answer the Add music page. The dashboard can only read the import folder, so it asks the monitor for every change."""

import os
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

import own_music
from library_audio import open_file
from own_music_match import TRACK_ID, Catalog
from own_music_prepare import ACTIONS, originals_failed, originals_request, request_action, request_file, request_originals_deletion, valid_decision, valid_tags
from own_music_settings import load_settings
from own_songs import playlist_version
from playlist_additions import UNREADABLE, change_additions
from playlist_config import configured_playlist_id, is_settings_database, load_playlists
from snapshot_requests import snapshot_request_file
from state_store import _read_json, load_playlist_state
from status_api import audio_comparison, search_text
from track_manager import trash_is_managed


SONG_FIELDS = ("id", "name", "title", "artist", "album", "albumartist", "track", "disc", "year", "format", "lossless", "bit_depth", "sample_rate",
               "bitrate", "length", "size", "group", "problem", "converted")
RECORD_FIELDS = ("key", "source", "kind", "status", "problem", "detail", "error", "found_at", "updated_at", "finished_at", "originals", "size")
MAX_FOUND = 30
# What the page can ask for in each state of an import.
FITTING = {"approve": {"waiting"}, "tags": {"waiting"}, "remove": own_music.UNDECIDED, "cancel": {"approved", "ready", "failed"}, "retry": {"failed"}}
UNAVAILABLE = 503, {"error": "The import folder can't be read."}
NOT_FOUND = 404, {"error": "This import is gone. Its files were changed or removed."}
CHANGED = "This import changed. Look at it again."


def requested(key: str) -> str | None:
    """Return what the monitor was asked to do with an import and hasn't done yet."""
    file = request_file(key)
    try:
        request = _read_json(file) if file else None
    except (OSError, ValueError):
        return None
    action = request.get("action") if isinstance(request, dict) else None
    return action if action in ACTIONS else None


def summary(record: dict) -> dict:
    songs = record["songs"]
    return {**{name: record.get(name) for name in RECORD_FIELDS}, "requested": requested(record["key"]), "songs": len(songs),
            "imported": sum(bool(song.get("item_id")) for song in songs) if record.get("begun") else 0,
            "names": [[song["title"] or song["name"], song["artist"], song["album"]] for song in songs[:1]]}


def kept_originals() -> dict:
    files = [path for path in own_music.imported_folder().rglob("*") if path.is_file() and not path.is_symlink()]
    request = originals_request()
    return {"files": len(files), "size": sum(path.stat().st_size for path in files), "deleting": bool(request and request.exists()),
            "failed": bool(files) and originals_failed().exists()}


def page_response(config_file: Path) -> tuple[int, dict]:
    folder = own_music.root()
    if folder is None or not (folder / "work").is_dir():
        return 200, {"set_up": False}
    try:
        status = own_music.load_status()
        return 200, {
            "set_up": True, "folder": f"{os.environ.get('BEETLIST_OWN_MUSIC_LABEL') or folder}/inbox",
            **{name: status.get(name) for name in ("checked_at", "copying", "reading")}, "can_change": snapshot_request_file() is not None,
            "kept": kept_originals(), "settings": {**load_settings(config_file), "editable": is_settings_database(config_file)},
            "imports": [summary(record) for record in own_music.load_imports() if record["status"] != own_music.OUTDATED]}
    except UNREADABLE:
        return UNAVAILABLE


def find_import(key: str) -> dict | None:
    if own_music.root() is None or not own_music.KEY.fullmatch(key):
        return None
    record = own_music.load_import(key)
    return None if record is None or record["status"] == own_music.OUTDATED else record


def find_song(record: dict, number: int) -> dict | None:
    return next((song for song in record["songs"] if song["id"] == number), None)


def chosen_places(config_file: Path, record: dict) -> dict[int, list[dict]]:
    """Return where the user put the songs of an import, by the number that stands for each song."""
    wanted, found = {own_music.waiting_id(record["key"], song["id"]) for song in record["songs"]}, defaultdict(list)
    for playlist in load_playlists(config_file):
        entries = playlist.get("local_entries", [])
        mine = {entry["id"]: entry["beets_id"] for entry in entries if entry["beets_id"] in wanted}
        if not mine:
            continue
        playlist_id = configured_playlist_id(playlist)
        state = load_playlist_state(playlist_id) or {}
        for row in playlist_version(entries, state, {}) if isinstance(state.get("tracks"), list) else ():
            if row.get("entry_id") in mine:
                found[mine[row["entry_id"]]].append({"playlist_id": playlist_id, "name": state.get("name") or playlist["name"],
                                                     "entry_id": row["entry_id"], "number": row["number"]})
    return found


def shown_match(match: dict) -> dict:
    return {**match, "tracks": [{**{name: track[name] for name in ("track_id", "title", "artists", "album", "length", "playlists", "clear")},
                                 "missing": not track["paths"]} for track in match["tracks"]]}


def import_response(config_file: Path, key: str) -> tuple[int, dict]:
    try:
        record = find_import(key)
        if record is None:
            return NOT_FOUND
        waiting = record["status"] == "waiting"
        catalog, places = Catalog(config_file) if waiting else None, chosen_places(config_file, record)
        songs = []
        for song in record["songs"]:
            place_id = own_music.waiting_id(key, song["id"])
            row = {**{name: song.get(name) for name in SONG_FIELDS}, "place_id": place_id, "places": places.get(place_id, []),
                   "audio_url": f"/api/own-music/{key}/songs/{song['id']}/audio"}
            if waiting and song["problem"] is None:
                row["match"] = shown_match(catalog.propose(song))
                if song.get("current_file"):
                    row["compared"] = song["current_file"]
                    row["comparison"] = audio_comparison(f"own:{key}:{song['id']}", own_music.song_path(record, song), row["audio_url"] + "?preview=1", None,
                                                         since=datetime.fromisoformat(record["updated_at"]))
            elif not waiting:
                decision = (record["decision"] or {}).get("songs", {}).get(str(song["id"]))
                row["choice"], row["imported"] = decision and decision["choice"], bool(record.get("begun") and song.get("item_id"))
            songs.append(row)
        return 200, {**summary(record), "songs": songs, "ignored": record["ignored"], "images": len(record["images"]),
                     "can_replace": trash_is_managed()}
    except UNREADABLE:
        return UNAVAILABLE


def match_response(config_file: Path, key: str, number: int, track_ids: list[str]) -> tuple[int, dict]:
    """Return what a song does if it is used for these tracks."""
    if len(track_ids) > 20 or not all(TRACK_ID.fullmatch(track_id) for track_id in track_ids):
        return 400, {"error": "Invalid tracks."}
    try:
        record = find_import(key)
        song = record and find_song(record, number)
        if not song:
            return NOT_FOUND
        catalog = Catalog(config_file)
        if any(track_id not in catalog.tracks for track_id in track_ids):
            return 409, {"error": "This track is no longer in a playlist."}
        return 200, shown_match(catalog.propose(song, track_ids))
    except UNREADABLE:
        return UNAVAILABLE


def track_search(config_file: Path, query: str) -> tuple[int, dict]:
    """Find playlist tracks by name, so that the user can correct a match."""
    terms = search_text(query[:160]).split()
    try:
        found = [track for track in Catalog(config_file).tracks.values()
                 if terms and all(term in search_text(" ".join((track["title"], *track["artists"], track["album"]))) for term in terms)]
    except UNREADABLE:
        return 503, {"error": "The saved tracks can't be read."}
    found.sort(key=lambda track: (bool(track["paths"]), search_text(track["title"])))
    return 200, {"total": len(found), "tracks": shown_match({"tracks": [{**track, "clear": False} for track in found[:MAX_FOUND]]})["tracks"]}


def checked_request(config_file: Path, record: dict, body: dict) -> dict:
    """Return the request for the monitor, or raise an error with a text for the user."""
    action = body["action"]
    if action == "tags":
        songs = body.get("songs")
        known = {str(song["id"]) for song in record["songs"] if song["problem"] in (None, "names")}
        if not isinstance(songs, dict) or not songs or not songs.keys() <= known:
            raise ValueError("Invalid names.")
        return {"action": action, "songs": {number: valid_tags(tags) for number, tags in songs.items()}}
    if action == "approve":
        decision, catalog = valid_decision(record, body), Catalog(config_file)
        for number, choice in decision["songs"].items():
            plan = catalog.plan(find_song(record, int(number)), choice)
            if plan is None or not plan["replaces"]:
                continue
            if set(plan["replaces"]) != set(choice["replaces"]):
                raise LookupError("The library changed in the meantime. Look at the songs again.")
            if not trash_is_managed():
                raise LookupError("The trash isn't set up, so BeetList can't replace a file. Choose Keep both or Skip this song.")
        return {"action": action, **decision}
    return {"action": action}


def forget_places(config_file: Path, record: dict, numbers: set[int]) -> None:
    """Take songs that won't be imported out of the playlists that they were meant for."""
    wanted, entries = {own_music.waiting_id(record["key"], number) for number in numbers}, defaultdict(list)
    for playlist in load_playlists(config_file) if wanted else ():
        for entry in playlist.get("local_entries", []):
            if entry["beets_id"] in wanted:
                entries[configured_playlist_id(playlist)].append(entry["id"])
    for playlist_id, names in entries.items():
        for start in range(0, len(names), 100):
            change_additions(config_file, playlist_id, {"action": "remove", "entries": names[start:start + 100]})


def act(config_file: Path, key: str, body: object) -> tuple[int, dict]:
    action = body.get("action") if isinstance(body, dict) else None
    if action not in ACTIONS:
        return 400, {"error": "Invalid request."}
    if snapshot_request_file() is None:
        return 503, {"error": "The monitor can't be asked to import music."}
    try:
        record = find_import(key)
        if record is None:
            return NOT_FOUND
        if record["status"] not in FITTING[action]:
            return 409, {"error": CHANGED}
        try:
            request = checked_request(config_file, record, body)
        except LookupError as problem:
            return 409, {"error": str(problem)}
        except ValueError as problem:
            text = str(problem)
            return 400 if text.startswith("Invalid") or action == "tags" else 409, {"error": text}
        if not request_action(key, request):
            return 409, {"error": "The monitor is still working on your last choice. Try again in a few seconds."}
        if action in ("approve", "remove"):
            left = {song["id"] for song in record["songs"]
                    if action == "remove" or request["songs"].get(str(song["id"]), {"choice": "skip"})["choice"] == "skip"}
            forget_places(config_file, record, left)
        return 202, {"requested": action}
    except UNREADABLE:
        return 503, {"error": "Could not save your choice."}


def delete_originals() -> tuple[int, dict]:
    try:
        request_originals_deletion()
    except OSError:
        return 503, {"error": "The monitor can't be asked to delete files."}
    return 202, {"requested": True}


def open_import_song(key: str, number: int) -> tuple[BinaryIO, str] | None:
    """Open a song of the import folder and return it with its name. Return None if a link leads to it."""
    record = find_import(key)
    song = record and find_song(record, number)
    if not song or record["status"] == "done":
        return None
    folder = own_music.root()
    file = open_file(folder, own_music.song_path(record, song).relative_to(folder).as_posix())
    return file and (file, Path(song["name"]).name)
