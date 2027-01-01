"""Show BeetList's version of a playlist beside the source, and place the operator's own songs in it."""

import logging
import sqlite3
from collections import Counter
from pathlib import Path

from yaml import YAMLError

from music_services import of_playlist
from own_music import waiting_songs
from own_music_match import CLEAR_SECONDS, plain_title, same_artist, seconds
from local_playlist_tracks import NotEditable, change_entries, entry_place, is_reconciled, next_change, source_files, with_songs
from own_songs import current_places, is_exported, playlist_version, save_order
from playlist_config import configured_playlist_id, is_settings_database, load_playlists
from playlist_places import arranged, insert
from song_deletion import saved_requests
from snapshot_requests import export_request_file, request_pending, request_snapshot, snapshot_request_file
from state_store import (
    load_library_songs, load_playlist_checks, load_playlist_state, load_spotify_check_outcomes, load_track_file_report,
)
from status_api import epoch_timestamp, saved_text


LOG = logging.getLogger(__name__)
MAX_SONGS = 100
UNREADABLE = (OSError, KeyError, TypeError, ValueError, AttributeError, sqlite3.Error, YAMLError)


class NotPossible(Exception):
    """The playlist or the library is no longer what the operator saw."""


def saved_playlist(config_file: Path, playlist_id: str) -> tuple[dict, dict] | None:
    playlist = next((row for row in load_playlists(config_file) if configured_playlist_id(row) == playlist_id), None)
    return None if playlist is None else (playlist, load_playlist_state(playlist_id) or {})


def library_songs() -> dict[int, dict]:
    """Return the names of the library songs. The monitor writes a damaged list again."""
    try:
        return load_library_songs()
    except (OSError, ValueError):
        return {}


def file_facts(path: str, report: dict) -> tuple[dict, float | None]:
    """Return the saved tags and the length of a file."""
    details = report.get(path)
    metadata = details.get("metadata") if isinstance(details, dict) else None
    if not isinstance(metadata, dict):
        return {}, None
    tags = metadata.get("tags")
    return tags if isinstance(tags, dict) else {}, seconds(metadata.get("duration_seconds"))


def other_version(track: dict, tags: dict, length: float | None) -> dict | None:
    """Describe a file that holds another recording. A new release of the same recording often has its own code."""
    code, wanted = saved_text(tags.get("isrc")), saved_text(track.get("isrc"))
    if not code or not wanted or code.casefold() == wanted.casefold():
        return None
    title, artist = saved_text(tags.get("title")), saved_text(tags.get("artist"))
    artists, expected = track.get("artists") or [], seconds(track.get("duration_ms"))
    differs = [name for name, other in (
        ("title", title and plain_title(title) != plain_title(track["title"])),
        ("artist", artist and artists and not same_artist(artist, artists[0]) and not same_artist(artists[0], artist)),
        ("length", length and expected and abs(length - expected / 1000) > CLEAR_SECONDS)) if other]
    if not differs:
        return None
    return {"title": title, "artist": artist, "album": saved_text(tags.get("album")), "length": length, "differs": differs}


def compared_song(track: dict, file: dict | None, uses: Counter, report: dict) -> dict:
    row = {"track_id": track.get("spotify_track_id"), "title": track["title"], "artists": track.get("artists") or [],
           "album": track.get("album") or "", "marks": []}
    if file is None:
        return {**row, "marks": ["missing"]}
    if other := other_version(track, *file_facts(file["path"], report)):
        row["marks"].append("other_version")
        row["file"] = other
        if "length" in other["differs"]:
            row["length"] = track["duration_ms"] / 1000
    if uses[file["path"]] > 1:
        row["marks"].append("same_file")
    return row


def playlist_version_response(config_file: Path, playlist_id: str) -> tuple[int, dict]:
    try:
        found = saved_playlist(config_file, playlist_id)
        if found is None:
            return 404, {"error": "Playlist not found"}
        playlist, state = found
        checked = load_playlist_checks().get(playlist_id)
        last = load_spotify_check_outcomes().get(playlist_id)
        failed = isinstance(last, dict) and last.get("outcome") in ("failed", "rate_limited") and (checked is None or last["at"] >= checked)
        view = {"name": state.get("name") or playlist["name"], "service": of_playlist(playlist).name, "saved": is_reconciled(state), "editable": False,
                "updating": False, "checked_at": epoch_timestamp(checked) if type(checked) in (int, float) else None, "check_failed": failed,
                "rows": [], "counts": {}}
        if not view["saved"]:
            return 200, view
        source, entries = state["tracks"], playlist.get("local_entries", [])
        files = source_files(source, state["resolved"])
        uses = Counter(file["path"] for file in files if file is not None)
        report = load_track_file_report()
        for row in playlist_version(entries, state, library_songs()):
            if "position" in row:
                row |= compared_song(source[row["position"] - 1], files[row["position"] - 1], uses, report)
            else:
                del row["path"]
                row["marks"] = ["added"]
            view["rows"].append(row)
        marks = Counter(mark for row in view["rows"] for mark in row["marks"])
        view["counts"] = {"source": len(source), "total": len(view["rows"]),
                          **{mark: marks[mark] for mark in ("added", "missing", "other_version", "same_file")}}
        marker = export_request_file(playlist_id)
        view["editable"] = marker is not None and is_settings_database(config_file) and playlist.get("enabled", True)
        view["updating"] = view["editable"] and (request_pending(marker) or not is_exported(entries, state))
        return 200, view
    except UNREADABLE:
        return 503, {"error": "The saved playlist can't be read."}


def valid_place(place: object) -> bool:
    if place in ("start", "end"):
        return True
    if not isinstance(place, dict):
        return False
    if place.keys() == {"entry_id"}:
        return isinstance(place["entry_id"], str)
    return (place.keys() == {"track_id", "position"} and type(place["position"]) is int and place["position"] > 0
            and (place["track_id"] is None or isinstance(place["track_id"], str)))


def chosen_place(place: str | dict, source: list[dict], places: list[dict]) -> tuple[int | None, str | None]:
    """Find the operator's choice in the present list: the source songs before it, and the own song before it."""
    if isinstance(place, str):
        return (0, None) if place == "start" else (None, None)
    if "entry_id" in place:
        for own in places:
            if own["id"] == place["entry_id"]:
                return own["position"], own["id"]
    else:
        copies = [number for number, track in enumerate(source, 1) if track.get("spotify_track_id") == place["track_id"]]
        # The list can have moved since the page showed it. A song without an ID can't be recognized elsewhere.
        if copies and (place["track_id"] is not None or place["position"] in copies):
            return min(copies, key=lambda number: abs(number - place["position"])), None
    raise NotPossible("The playlist changed and the song before this place is gone. Choose another place.")


def change_additions(config_file: Path, playlist_id: str, body: object) -> tuple[int, dict]:
    """Add library songs to a playlist, or move or remove own songs."""
    action = body.get("action") if isinstance(body, dict) else None
    # Songs to add are known by their beets ID, and own songs in the playlist by their entry.
    names = body.get("songs" if action == "add" else "entries") if action in ("add", "move", "remove") else None
    place = body.get("place") if names is not None else None
    if action == "add" and names is None and "ids" in body:
        return 409, {"error": "BeetList was updated. Reload this page to add songs."}
    if (not isinstance(names, list) or not 0 < len(names) <= MAX_SONGS
            or not all(type(name) is (int if action == "add" else str) for name in names)
            or len(set(names)) != len(names) or action != "remove" and not valid_place(place)
            or action == "move" and isinstance(place, dict) and place.get("entry_id") in names):
        return 400, {"error": "Invalid request."}
    if snapshot_request_file() is None:
        return 503, {"error": "The monitor can't be asked to change the playlist."}
    try:
        library = load_library_songs() if action == "add" else {}
        if any(name < 0 for name in names if action == "add"):
            # A song of the import folder gets its place before the library has it.
            library |= {number: {"path": "", **{name: song[name] or "" for name in ("title", "artist", "album")}}
                        for number, song in waiting_songs().items()}
        # A song that is being deleted is as good as gone. After a failed deletion it can be added.
        leaving = {beets_id: request["path"] for beets_id, request in saved_requests().items() if not request.get("failed")} if action == "add" else {}
        songs = [name for name in names if name in library and leaving.get(name) != library[name]["path"]] if action == "add" else []
        found = saved_playlist(config_file, playlist_id)
        if found is None:
            return 404, {"error": "Playlist not found"}
        state = found[1]
        if not is_reconciled(state):
            return 409, {"error": f"BeetList hasn't saved this playlist yet. Check {of_playlist(found[0]).name} for it first."}
        source = state["tracks"]
        if action == "add" and not songs:
            raise NotPossible("This song is no longer in the library." if len(names) == 1 else "These songs are no longer in the library.")
        order = []

        def change(entries: list[dict]) -> list[dict]:
            known = {entry["id"]: entry for entry in entries}
            chosen = [known[name] for name in names if name in known] if action != "add" else []
            if action != "add" and not chosen:
                raise NotPossible("This song is no longer one of your additions.")
            places = current_places(entries, state)
            order[:] = [place for place in places if place["id"] not in names]
            if action == "remove":
                entries[:] = [entry for entry in entries if entry not in chosen]
            else:
                position, after_entry = chosen_place(place, source, places)
                if action == "add":
                    chosen = with_songs(entries, songs, source, position, after_entry)
                    for entry in chosen:
                        # The name is for a song that later leaves the library.
                        entry.update({name: library[entry["beets_id"]][name] for name in ("title", "artist", "album")})
                for entry in chosen:
                    if action == "move":
                        for name in ("position", "after_entry"):
                            entry.pop(name, None)
                        entry.update(entry_place(source, position, after_entry), change=next_change(entries))
                        after_entry = entry["id"]
                    insert(order, entry, source)
            save_order(entries, order, state)
            return chosen

        changed = change_entries(config_file, playlist_id, change)
        try:
            request_snapshot(export_request_file(playlist_id))
        except OSError:
            # The choice is saved. The monitor also finds it when it checks the playlist files.
            LOG.exception("Could not ask the monitor to update a playlist file")
        own = {entry["id"] for entry in changed} if action != "remove" else set()
        numbers = [number for number, (_, spot) in enumerate(arranged(source, order), 1) if spot is not None and spot["id"] in own]
        return 200, {"done": len(changed), "skipped": len(names) - len(changed), "numbers": numbers}
    except (NotEditable, NotPossible) as problem:
        return 409, {"error": str(problem)}
    except UNREADABLE:
        return 503, {"error": "Could not save the change."}
