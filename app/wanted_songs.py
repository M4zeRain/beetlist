"""Songs that someone chose from a search, and that BeetList looks for without a playlist track.

The dashboard only leaves a request, which stays until the song has arrived or is cancelled. The monitor keeps what it knows beside its other state.
"""

import logging
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

from failure_backoff import iso, now_utc, record_search, saved_time, search_due
from own_music_link import check_goal
from own_music_match import Catalog
from playlist_additions import UNREADABLE
from rejected_audio import record_path
from snapshot_requests import snapshot_request_file
from song_details import valid_tags
from song_search import LONGEST, answer_file, search_result
from soulseek_match import words
import state_store
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)
MAX_WANTED = 50
KEY = re.compile(r"[0-9a-f]{32}")
REQUEST = re.compile(r"wanted-song-([0-9a-f]{32})\.json")
# What a search result says about a song, without how well it fit the search.
DETAILS = ("id", "title", "artist", "artists", "album", "albumartist", "year", "track", "disc", "length", "cover")
EARLIEST = datetime.min.replace(tzinfo=timezone.utc)
GONE = 404, {"error": "This song is no longer on the list."}
_damaged: set[str] = set()


def folder() -> Path:
    return state_store.STATE_DIR / ".wanted-songs"


def request_file(name: str) -> Path | None:
    marker = snapshot_request_file()
    return marker.with_name(f"wanted-song-{name}.json") if marker and KEY.fullmatch(name) else None


# What a request can say


def valid_names(names: object) -> dict:
    """Return a song that no service knows. Only its title and artist are needed."""
    if not isinstance(names, dict) or names.keys() != {"title", "artist", "album", "length"}:
        raise ValueError("Invalid request.")
    length = names["length"]
    if length is not None and (type(length) not in (int, float) or not 0 < length < LONGEST):
        raise ValueError("Invalid length.")
    tags = valid_tags({name: names[name] for name in ("title", "artist", "album")})
    tags = {name: " ".join(value.split()) for name, value in tags.items()}
    if not words(tags["title"]) or not words(tags["artist"]):
        raise ValueError("Enter a title and an artist.")
    return {**dict.fromkeys(DETAILS), **tags, "artists": [tags["artist"]], "albumartist": "", "length": length}


def valid_request(body: object) -> dict:
    if not isinstance(body, dict):
        raise ValueError("Invalid request.")
    playlist = body.get("playlist")
    goal = check_goal(None if playlist is None else {"playlist": playlist})
    if "names" in body:
        wish = {"names": valid_names(body["names"])}
    else:
        wish = {name: body.get(name) for name in ("search", "part", "number")}
        if not isinstance(wish["search"], str) or not KEY.fullmatch(wish["search"]) or any(
                type(wish[name]) is not int or wish[name] < 0 for name in ("part", "number")):
            raise ValueError("Invalid request.")
    return {**wish, "playlist": goal and goal["playlist"]}


def chosen_song(request: dict) -> dict | None:
    """Return the song from the monitor's own answer to the search, or None if that was deleted."""
    if "names" in request:
        return request["names"]
    try:
        song = _read_json(answer_file(request["search"]))["parts"][request["part"]]["songs"][request["number"]]
        return {name: song[name] for name in DETAILS}
    except (IndexError, KeyError, TypeError, ValueError):
        return None


def load_request(path: Path) -> dict:
    saved = _read_json(path)
    if saved is None:
        raise FileNotFoundError(path)
    if not isinstance(saved, dict):
        raise ValueError("This request is damaged.")
    if isinstance(saved.get("names"), dict):
        saved["names"] = {name: saved["names"].get(name) for name in ("title", "artist", "album", "length")}
    return {**valid_request(saved), "id": REQUEST.fullmatch(path.name)[1], "started_at": str(saved.get("started_at") or ""), "again_at": saved.get("again_at")}


def load_requests() -> list[dict]:
    """Return every song that is wanted, oldest first."""
    marker, found = snapshot_request_file(), []
    for path in marker.parent.glob("wanted-song-*.json") if marker else ():
        if not REQUEST.fullmatch(path.name):
            continue
        try:
            found.append(load_request(path))
        except FileNotFoundError:
            continue
        except ValueError:
            if path.name not in _damaged:
                _damaged.add(path.name)
                LOG.warning("Left out a damaged request for a song")
    return sorted(found, key=lambda request: (request["started_at"], request["id"]))


def load_state(name: str) -> dict | None:
    """Return what the monitor knows about a song, or None if it hasn't looked at the request yet."""
    try:
        state = _read_json(folder() / f"{name}.json")
    except ValueError:
        return None
    return state if isinstance(state, dict) and isinstance(state.get("step"), str) else None


def save_state(name: str, state: dict) -> None:
    folder().mkdir(parents=True, exist_ok=True)
    _write_json(folder() / f"{name}.json", state)


# What the dashboard does


def describe(request: dict) -> dict:
    state = load_state(request["id"]) or {"step": "waiting"}
    song = state.get("song") or chosen_song(request) or dict.fromkeys(DETAILS)
    return {**song, "id": request["id"], "song": song["id"], "playlist": request["playlist"], "started_at": request["started_at"],
            "step": state["step"], "source": state.get("source"), "site": state.get("site"), "problem": state.get("problem"),
            "outcomes": state.get("outcomes") or [], "next_try": state.get("next_search_after"),
            "asked_again": state["step"] in ("waiting", "removed") and not state.get("problem") and asked_again(request, state) is not None}


def load_songs() -> list[dict]:
    return [describe(request) for request in load_requests()]


def same_song(one: dict, other: dict) -> bool:
    if one["song"] or other["song"]:
        return one["song"] == other["song"]
    return all(words(one[name]) == words(other[name]) for name in ("title", "artist", "album")) and one["length"] == other["length"]


def known_song(song: dict, catalog: Catalog, wanted: list[dict]) -> dict | None:
    """Return where a result is already: in the library, missing in a playlist or on the list of wanted songs."""
    recording = {**song, "isrc": None}
    tracks = [track for track in catalog.matching_tracks(recording) if track["clear"]]
    service, _, identifier = song["id"].partition(":")
    if service == "spotify" and identifier in catalog.tracks:
        tracks.insert(0, catalog.tracks[identifier])
    if files := catalog.current_files(recording, [track["track_id"] for track in tracks]):
        file = files[0]
        return {"state": "library", "title": file["title"], "artist": file["artist"], "path": file["library_path"],
                "track_id": next(iter(file["track_ids"]), None), "playlists": file["playlists"]}
    if request := next((other for other in wanted if same_song({**song, "song": song["id"]}, other)), None):
        return {"state": "wanted", "id": request["id"]}
    # BeetList doesn't download for every playlist.
    track = next((track for track in tracks if track["downloads"]), None)
    return track and {"state": "missing", "title": track["title"], "artist": next(iter(track["artists"]), ""), "path": None,
                      "track_id": track["track_id"], "playlists": track["playlists"]}


def known_results(config_file: Path, identifier: str) -> tuple[int, dict]:
    """Return the answer to a search, with a mark at the songs that nobody has to look for."""
    status, answer = search_result(identifier)
    if status != 200 or not answer["parts"]:
        return status, answer
    try:
        catalog, wanted = Catalog(config_file), load_songs()
    except UNREADABLE:
        return 503, {"error": "The saved tracks can't be read."}
    return 200, {**answer, "parts": [{**part, "songs": [{**song, "known": known_song(song, catalog, wanted)} for song in part["songs"]]}
                                     for part in answer["parts"]]}


def start_song(body: object) -> tuple[int, dict]:
    """Ask for a song. One that is wanted already isn't added twice."""
    try:
        request = valid_request(body)
    except (TypeError, ValueError) as error:
        return 400, {"error": str(error)}
    if snapshot_request_file() is None:
        return 503, {"error": "The monitor can't be asked for songs."}
    try:
        song = chosen_song(request)
        if song is None:
            return 404, {"error": "This search is gone. Search again."}
        known = load_songs()
        if same := next((other for other in known if same_song({**song, "song": song["id"]}, other)), None):
            return 202, same
        if len(known) >= MAX_WANTED:
            return 429, {"error": f"BeetList can look for up to {MAX_WANTED} songs at once. Cancel one first."}
        path = request_file(uuid4().hex)
        _write_json(path, {**request, "started_at": now_utc().isoformat()})
        return 202, describe(load_request(path))
    except OSError:
        return 503, {"error": "Could not save the song. Try again."}


def cancel_song(name: str) -> tuple[int, dict]:
    """Withdraw a request. The monitor ends what it does for a song without one."""
    path = request_file(name)
    if path is None:
        return GONE
    try:
        path.unlink(missing_ok=True)
    except OSError:
        return 503, {"error": "Could not cancel. Try again."}
    return 200, {"id": name}


def try_again(name: str) -> tuple[int, dict]:
    """Skip the current wait."""
    path = request_file(name)
    try:
        if path is None or not isinstance(saved := _read_json(path), dict):
            return GONE
        _write_json(path, {**saved, "again_at": now_utc().isoformat()})
        return 202, describe(load_request(path))
    except (OSError, ValueError):
        return 503, {"error": "Could not save this. Try again."}


# What the monitor does


def take_requests() -> None:
    """Keep the details of new songs, because searches are deleted, and forget the songs that were cancelled or arrived."""
    if snapshot_request_file() is None:
        return
    for request in load_requests():
        if load_state(request["id"]) is None:
            song = chosen_song(request)
            save_state(request["id"], {"step": "waiting", "song": song} if song else {"step": "failed", "problem": "gone"})
    for path in folder().glob("*.json"):
        if (request := request_file(path.stem)) is None or not request.exists():
            path.unlink(missing_ok=True)
            if KEY.fullmatch(path.stem):
                record_path(short_id(path.stem)).unlink(missing_ok=True)


def asked_again(request: dict, state: dict) -> datetime | None:
    """Return when someone asked for another search, unless there was one since."""
    again, last = saved_time(request["again_at"]), saved_time(state.get("last_search_at"))
    return again if again and (last is None or again > last) else None


def due_songs(limit: timedelta) -> list[str]:
    """Return the songs whose round goes on or can start, those that someone asked for again first."""
    found = []
    for request in load_requests():
        state = load_state(request["id"])
        if state is None or state["step"] not in ("searching", "waiting", "removed"):
            continue
        again, going_on = asked_again(request, state), state["step"] == "searching"
        if going_on or again or state["step"] == "waiting" and search_due(state, limit):
            found.append((not going_on, again is None, again or EARLIEST, request["id"]))
    return [name for *_, name in sorted(found, key=lambda row: row[:3])]


def short_id(name: str) -> str:
    """Return the name in the form of a track ID, as the Soulseek work and the refused files need it."""
    return name[:22]


def find_song(track_id: str) -> tuple[str, dict] | None:
    """Return the name and the state of a song that is still wanted."""
    marker = snapshot_request_file()
    for path in marker.parent.glob(f"wanted-song-{track_id}*.json") if marker else ():
        if (match := REQUEST.fullmatch(path.name)) and (state := load_state(match[1])):
            return match[1], state
    return None


def track_of(name: str, song: dict) -> dict:
    """Describe a song like a playlist track, for the searches that both use. The ID isn't Spotify's."""
    return {"spotify_track_id": short_id(name), "title": song["title"], "artists": song["artists"], "album": song["album"],
            "duration_ms": round(song["length"] * 1000) if song["length"] else None}


def still_wanted(name: str) -> bool:
    path = request_file(name)
    return path is not None and path.exists()


def finish_round(name: str, outcomes: list[dict], limit: timedelta, *, problem: str | None = None, paused_until: str | None = None) -> None:
    """Note that no source had the song, and wait longer each time. A song that was cancelled meanwhile stays forgotten.

    If the only source was paused, nobody was asked, so the song just waits for the end of the pause.
    """
    state = load_state(name)
    if state is None or not still_wanted(name):
        return
    if paused_until:
        state.update(last_search_at=iso(now_utc()), next_search_after=paused_until)
    else:
        record_search(state, limit)
    save_state(name, {**state, "step": "waiting", "source": None, "round": None, "problem": problem, "outcomes": outcomes})
