"""Answer the Add music page. The dashboard can only read the import folder, so it asks the monitor for every change."""

import os
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import BinaryIO

from mediafile import ImageType, MediaFile, UnreadableFileError
from mutagen import MutagenError

import own_music
import own_music_archive
import own_music_link
import own_music_upload
import wanted_songs
from download_sources import refusal
from library_audio import open_file, open_song, reported_paths
from own_music_match import TRACK_ID, Catalog, wanted_track
from orphan_settings import protect_kept_songs
from own_music_prepare import ACTIONS, cover_image, originals_failed, originals_request, request_action, request_file, request_originals_deletion, valid_decision, valid_tags
from own_music_settings import load_settings
from own_music_upload import UploadProblem, WrongOffset
from own_songs import playlist_version
from playlist_additions import UNREADABLE, change_additions
from provider_outcomes import MAX_PROVIDER_COVER_BYTES
from playlist_config import configured_playlist_id, is_settings_database, load_playlists
from snapshot_requests import snapshot_request_file
from song_links import chosen
from state_store import _read_json, load_playlist_state
from status_api import audio_comparison, search_text
from track_manager import trash_is_managed
from ytptube_fallback import manual_source_help


SONG_FIELDS = ("id", "name", "title", "artist", "album", "albumartist", "track", "disc", "year", "format", "lossless", "bit_depth", "sample_rate",
               "bitrate", "length", "size", "group", "problem", "converted")
RECORD_FIELDS = ("key", "source", "kind", "status", "problem", "detail", "error", "found_at", "updated_at", "finished_at", "originals", "size")
MAX_FOUND = 30
LARGEST_PICTURE = MAX_PROVIDER_COVER_BYTES * 4
# What the page can ask for in each state of an import.
FITTING = {"approve": {"waiting"}, "tags": {"waiting"}, "remove": own_music.UNDECIDED, "cancel": {"approved", "ready", "failed"}, "retry": {"failed"}}
UNAVAILABLE = 503, {"error": "The import folder can't be read."}
NOT_FOUND = 404, {"error": "This import is gone. Its files were changed or removed."}
CHANGED = "This import changed. Look at it again."


PICTURES = {b"\xff\xd8\xff": "image/jpeg", b"\x89PNG\r\n\x1a\n": "image/png"}
# The browser sends 8 MB at once.
MAX_PIECE = 16 * 1024 * 1024
UPLOAD_ERRORS = {
    "name": "The name “{name}” can't be used. Rename the file, or put the files into a ZIP file.",
    "twice": "“{name}” is there twice, apart from capital letters or accents. Rename one of them.",
    "kind": "BeetList can't use one of these files.", "no_music": "There is no music among these files.",
    "too_many_open": "Too many uploads are unfinished. Cancel one of them first.", "one_song": "Choose one song for this track.",
    "cover": "Choose one JPEG or PNG image of up to 5 MB.", "no_space": "There is too little space. BeetList keeps 5 GB free.",
    "busy": "This file is still being received.", "finished": "This upload is complete already.", "incomplete": "A part of the files is missing."}


# Why the monitor doesn't take a complete upload.
TAKE_PROBLEMS = {
    "name": "The disk of the import folder can't hold one of the names. Discard the upload, rename the files and upload them again.",
    "damaged": "A part of the files is missing or damaged. Discard the upload, and upload the files again.",
    "too_large": "It is larger than the monitor allows. Give the monitor and the dashboard the same limits. BeetList tries again every minute.",
    "too_many": "It has more files than the monitor allows. Discard the upload, and upload fewer files at once.",
    "no_space": "There is too little space in the import folder. BeetList tries again every minute.",
    "failed": "BeetList couldn't move the files into the import folder, and tries again every minute. Check that it can write there. The log says more."}


# Why a link gives no song. The page adds what YTPTube or the site said.
LINK_PROBLEMS = {
    "several": "This link has more than one song. Use the link of a single song.",
    "live": "This is a live stream. BeetList can only take finished recordings.",
    "page": "YTPTube couldn't read the page.",
    "download": "The download failed.",
    "cancelled": "The download was stopped in YTPTube.",
    "refused": "YTPTube refused the download.",
    "busy": "YTPTube is downloading this link for something else. Try again when it has finished.",
    "lost": "The download is no longer in YTPTube. It was probably removed there.",
    "unreachable": "YTPTube didn't answer for ten minutes. Check that it runs, and try again.",
    "key": "YTPTube refused BeetList's key. Check the file that BEETLIST_YTPTUBE_API_KEY_FILE names.",
    "setup": "BeetList's connection to YTPTube isn't set up correctly. The log says more.",
    "not_allowed": "BeetList no longer allows links to this site.",
    "format": "BeetList can't use the file that came from this site.",
    "too_large": "The file is larger than BeetList allows.",
    "no_space": "There is too little space. BeetList keeps 5 GB free.",
    "name": "The disk can't hold the name of this song.",
    "failed": "BeetList couldn't save the song. The log says more."}


def requested(key: str) -> str | None:
    """Return what the monitor was asked to do with an import and hasn't done yet."""
    file = request_file(key)
    try:
        request = _read_json(file) if file else None
    except (OSError, ValueError):
        return None
    action = request.get("action") if isinstance(request, dict) else None
    return action if action in ACTIONS else None


def downloaded_from(record: dict) -> dict | None:
    """Return the link or the wanted song that brought a file here, or None for the user's own files."""
    goal = record.get("goal") or {}
    return goal.get("link") or goal.get("song")


def summary(record: dict) -> dict:
    songs = record["songs"]
    return {**{name: record.get(name) for name in RECORD_FIELDS}, "requested": requested(record["key"]), "songs": len(songs),
            "imported": sum(bool(song.get("item_id")) for song in songs) if record.get("begun") else 0,
            "site": (downloaded_from(record) or {}).get("site"),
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
        status, records = own_music.load_status(), own_music.load_imports()
        return 200, {
            "set_up": True, "folder": f"{os.environ.get('BEETLIST_OWN_MUSIC_LABEL') or folder}/inbox",
            **{name: status.get(name) for name in ("checked_at", "copying", "reading")}, "can_change": snapshot_request_file() is not None,
            "kept": kept_originals(), "uploads": upload_overview(), "links": link_overview(), "songs": song_overview(config_file, records),
            "settings": {**load_settings(config_file), "editable": is_settings_database(config_file)},
            "imports": [summary(record) for record in records if record["status"] != own_music.OUTDATED]}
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
    return {**match, "tracks": [{**{name: track[name] for name in ("track_id", "title", "artists", "album", "length", "playlists", "clear", "wanted")},
                                 "missing": not track["paths"]} for track in match["tracks"]]}


def shown_goal(config_file: Path, record: dict) -> dict | None:
    """Return the playlist that the user uploaded the songs for."""
    wanted = (record.get("goal") or {}).get("playlist")
    playlist = next((row for row in load_playlists(config_file) if configured_playlist_id(row) == wanted), None) if wanted else None
    return playlist and {"playlist_id": wanted, "name": (load_playlist_state(wanted) or {}).get("name") or playlist["name"]}


def shown_link(record: dict) -> dict | None:
    """Return where a song was downloaded. Names that the user corrected need no warning."""
    if song := (record.get("goal") or {}).get("song"):
        return {"site": song["site"], "url": song.get("url"), "artist_from": "page", "length_known": song["length_known"]}
    link = (record.get("goal") or {}).get("link")
    edited = any({"title", "artist"} & (song.get("edited") or {}).keys() for song in record["songs"])
    return link and {**link, "artist_from": "page" if edited else link["artist_from"]}


def cover_kind(record: dict, song: dict) -> str | None:
    """Say where the cover of a song comes from."""
    if song.get("cover"):
        return "chosen"
    # Imports from before the uploads don't say whether there is one.
    if song.get("has_cover", True):
        return "file"
    return "folder" if song.get("group") and cover_image(record, own_music.disc_parent(song["name"])) else None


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
                   "cover": cover_kind(record, song), "cover_url": f"/api/own-music/{key}/songs/{song['id']}/cover?of={song.get('cover') or 'file'}",
                   "audio_url": f"/api/own-music/{key}/songs/{song['id']}/audio"}
            if waiting and song["problem"] is None:
                row["match"] = shown_match(catalog.propose(song, wanted=wanted_track(record)))
                if song.get("current_file"):
                    row["compared"] = song["current_file"]
                    row["comparison"] = audio_comparison(f"own:{key}:{song['id']}", own_music.song_path(record, song), row["audio_url"] + "?preview=1", None,
                                                         since=datetime.fromisoformat(record["updated_at"]))
            elif not waiting:
                decision = (record["decision"] or {}).get("songs", {}).get(str(song["id"]))
                row["choice"], row["imported"] = decision and decision["choice"], bool(record.get("begun") and song.get("item_id"))
            songs.append(row)
        return 200, {**summary(record), "songs": songs, "ignored": record["ignored"], "images": len(record["images"]), "goal": shown_goal(config_file, record),
                     "link": shown_link(record),
                     "can_replace": trash_is_managed()}
    except UNREADABLE:
        return UNAVAILABLE


def match_response(config_file: Path, key: str, number: int, track_ids: list[str], files: list[str] = ()) -> tuple[int, dict]:
    """Return what a song does if it is used for these tracks and replaces these library songs."""
    if max(len(track_ids), len(files)) > 20 or not all(TRACK_ID.fullmatch(track_id) for track_id in track_ids):
        return 400, {"error": "Invalid tracks."}
    try:
        record = find_import(key)
        song = record and find_song(record, number)
        if not song:
            return NOT_FOUND
        catalog = Catalog(config_file)
        if any(track_id not in catalog.tracks for track_id in track_ids):
            return 409, {"error": "This track is no longer in a playlist."}
        if any(path not in catalog.files for path in files):
            return 409, {"error": "This song is no longer in the library."}
        return 200, shown_match(catalog.propose(song, track_ids, wanted=wanted_track(record), files=files))
    except UNREADABLE:
        return UNAVAILABLE


def track_search(config_file: Path, query: str) -> tuple[int, dict]:
    """Find playlist tracks and other library songs by name, so that the user can correct a match."""
    terms = search_text(query[:160]).split()

    def fits(*names: str) -> bool:
        return bool(terms) and all(term in search_text(" ".join(names)) for term in terms)

    try:
        catalog = Catalog(config_file)
        found = [track for track in catalog.tracks.values() if fits(track["title"], *track["artists"], track["album"])]
        # A file of a playlist track is found through the track.
        files = [file for file in catalog.files.values() if not file["track_ids"] and fits(file["title"], file["artist"], file["album"])]
    except UNREADABLE:
        return 503, {"error": "The saved tracks can't be read."}
    found.sort(key=lambda track: (bool(track["paths"]), search_text(track["title"])))
    files.sort(key=lambda file: search_text(file["title"]))
    # Library songs come first, because there are few of them.
    files, total = files[:MAX_FOUND], len(files) + len(found)
    return 200, {"total": total, "files": files, "tracks": shown_match({"tracks": [{**track, "clear": False, "wanted": False} for track in found[:MAX_FOUND - len(files)]]})["tracks"]}


def checked_request(config_file: Path, record: dict, body: dict) -> dict:
    """Return the request for the monitor, or raise an error with a text for the user."""
    action = body["action"]
    if action == "tags":
        songs = body.get("songs")
        known = {str(song["id"]) for song in record["songs"] if song["problem"] in (None, "names")}
        if not isinstance(songs, dict) or not songs or not songs.keys() <= known:
            raise ValueError("Invalid names.")
        links = body.get("links", {})
        if not isinstance(links, dict) or not links.keys() <= songs.keys():
            raise ValueError("Invalid link.")
        return {"action": action, "songs": {number: valid_tags(tags) for number, tags in songs.items()}, "links": {number: chosen(results) for number, results in links.items()}}
    if action == "approve":
        decision, catalog = valid_decision(record, body), Catalog(config_file)
        for number, choice in decision["songs"].items():
            plan = catalog.plan(find_song(record, int(number)), choice)
            if plan is None:
                continue
            if set(plan["replaces"]) != set(choice["replaces"] if choice["choice"] == "use" else []):
                raise LookupError("The library changed in the meantime. Look at the songs again.")
            if plan["replaces"] and not trash_is_managed():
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
        if action == "approve":
            protect_kept_songs(config_file)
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


def embedded_picture(file: BinaryIO) -> bytes:
    try:
        images = [image for image in MediaFile(file).images or () if image.data]
    except (MutagenError, UnreadableFileError, ValueError):
        return b""
    return next((image.data for image in sorted(images, key=lambda image: image.type != ImageType.front)), b"")


def import_cover(key: str, number: int) -> tuple[bytes, str] | None:
    """Return the picture that a song gets in the library, with its type."""
    record = find_import(key)
    song = record and find_song(record, number)
    if not song or record["status"] == "done" or not cover_kind(record, song):
        return None
    folder, places = own_music.root(), []
    if song.get("cover"):
        places.append((own_music.work_folder(key) / "covers" / song["cover"], False))
    else:
        if song.get("has_cover", True):
            places.append((own_music.song_path(record, song), True))
        if song.get("group") and (image := cover_image(record, own_music.disc_parent(song["name"]))):
            places.append((own_music.song_path(record, image), False))
    for path, embedded in places:
        file = open_file(folder, path.relative_to(folder).as_posix())
        if file is None:
            continue
        with file:
            data = embedded_picture(file) if embedded else file.read(LARGEST_PICTURE + 1)
        if picture := usable_picture(data):
            return picture
    return None


def usable_picture(data: bytes) -> tuple[bytes, str] | None:
    """Return a picture with its type. Files can hold anything there."""
    kind = next((name for start, name in PICTURES.items() if data.startswith(start)), None)
    return (data, kind) if kind and len(data) <= LARGEST_PICTURE else None


def library_cover(library_path: str) -> tuple[bytes, str] | None:
    """Return the cover inside a library song."""
    file = open_song(library_path) if library_path in reported_paths() else None
    if file is None:
        return None
    with file:
        return usable_picture(embedded_picture(file))


# Links


def shown_download(link: dict) -> dict:
    problem = link["problem"] and LINK_PROBLEMS.get(link["problem"], LINK_PROBLEMS["failed"])
    if problem and link["step"] == "arrived":
        problem += " BeetList tries again every minute."
    return {**link, "problem": problem}


def link_overview() -> dict:
    enabled = own_music_link.is_enabled()
    return {"enabled": enabled, "help": manual_source_help(), "list": [shown_download(link) for link in own_music_link.load_links()] if enabled else []}


def start_link(body: object) -> tuple[int, dict]:
    if not own_music_link.is_enabled():
        return 503, {"error": "Downloads from links aren't set up."}
    if not isinstance(body, dict):
        return 400, {"error": manual_source_help()}
    try:
        goal = own_music_link.check_goal(body.get("goal"))
    except ValueError:
        return 400, {"error": "Invalid playlist."}
    try:
        return 202, shown_download(own_music_link.start(body.get("url"), goal))
    except own_music_link.TooManyLinks:
        return 409, {"error": f"BeetList takes {own_music_link.MAX_LINKS} links at once. Wait for some of them, or discard one."}
    except ValueError:
        return 400, {"error": manual_source_help()}
    except OSError:
        return UNAVAILABLE


def cancel_link(link_id: str) -> tuple[int, dict]:
    try:
        own_music_link.cancel(link_id)
    except (LookupError, OSError):
        return UNAVAILABLE
    return 200, {"cancelled": True}


# Songs to look for


def song_overview(config_file: Path, records: list[dict]) -> dict:
    """Return the wanted songs. One whose file is among the imports is shown only there."""
    imported = {(downloaded_from(record) or {}).get("id") for record in records}
    return {"problem": refusal(config_file, "missing"), "list": [song for song in wanted_songs.load_songs() if song["step"] != "arrived" or song["id"] not in imported]}


def start_song(config_file: Path, body: object) -> tuple[int, dict]:
    if own_music.root() is None:
        return 503, {"error": "BeetList needs an import folder to look for songs."}
    if problem := refusal(config_file, "missing"):
        return 409, {"error": problem}
    return wanted_songs.start_song(body)


# Uploads


def upload_overview() -> dict:
    enabled = own_music_upload.is_enabled()
    listed = [{**upload, "problem": upload["problem"] and TAKE_PROBLEMS.get(upload["problem"], TAKE_PROBLEMS["failed"])}
              for upload in (own_music_upload.load_uploads() if enabled else ())]
    return {"enabled": enabled, "list": listed, "max_file": own_music_archive.MAX_FILE_BYTES,
            "max_total": own_music_archive.MAX_TOTAL_BYTES, "max_files": own_music_archive.MAX_FILES, "kinds": sorted(own_music_upload.KINDS)}


def gigabytes(size: int) -> str:
    return f"{size / 1024 ** 3:.3g} GB"


def upload_answer(change, *args) -> tuple[int, dict]:
    """Do something with an upload, and explain to the browser why it isn't possible."""
    if not own_music_upload.is_enabled():
        return 503, {"error": "Uploads aren't set up."}
    try:
        return change(*args)
    except WrongOffset as problem:
        return 409, {"error": "The upload is at another place.", "code": "offset", "received": problem.received}
    except UploadProblem as problem:
        text = UPLOAD_ERRORS.get(problem.code)
        if problem.code == "too_large":
            text = (f"An upload can have {gigabytes(own_music_archive.MAX_TOTAL_BYTES)}, and a file {gigabytes(own_music_archive.MAX_FILE_BYTES)}. "
                    "Copy larger ones into the import folder.")
        elif problem.code == "too_many":
            text = f"An upload can have {own_music_archive.MAX_FILES} files. Copy more into the import folder."
        elif problem.name:
            text = text.format(name=problem.name[-80:])
        return 409, {"error": text, "code": problem.code}
    except LookupError:
        return 404, {"error": "This upload is gone."}
    except (KeyError, TypeError, ValueError):
        return 400, {"error": "Invalid upload."}
    except OSError as error:
        # A connection that breaks off has no number, unlike a problem with the disk.
        return (400, {"error": "The connection was lost."}) if error.errno is None else (503, {"error": "The upload can't be saved."})


def start_upload(body: object) -> tuple[int, dict]:
    if not isinstance(body, dict):
        return 400, {"error": "Invalid upload."}
    return upload_answer(lambda: (201, own_music_upload.start(body.get("files"), body.get("goal"))))


def upload_response(upload_id: str) -> tuple[int, dict]:
    return upload_answer(lambda: (200, own_music_upload.describe(*own_music_upload.open_upload(upload_id))))


def receive_piece(upload_id: str, number: int, offset: str, stream: BinaryIO, length: int) -> tuple[int, dict]:
    if not offset.isdecimal() or not offset.isascii() or length < 1:
        return 400, {"error": "Invalid piece."}
    if length > MAX_PIECE:
        return 413, {"error": "The piece is too large."}
    return upload_answer(lambda: (200, {"received": own_music_upload.receive(upload_id, number, int(offset), stream, length)}))


def end_upload(upload_id: str, action: str) -> tuple[int, dict]:
    if action == "cancel":
        return upload_answer(lambda: (200, {"cancelled": own_music_upload.cancel(upload_id) is None}))
    return upload_answer(lambda: (202, {"finished": own_music_upload.finish(upload_id) is None}))
