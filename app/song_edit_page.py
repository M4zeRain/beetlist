"""What the dashboard shows and saves when someone edits the metadata of library songs."""

from hashlib import sha256
from pathlib import Path
from typing import BinaryIO

from mutagen import File as MutagenFile
from PIL import Image

import song_deletion
from audio_formats import lyrics_sidecar_paths
import lyrics
from library_audio import open_file
from lossless_upgrades import files_in_review
from music_services import of_song, song_link
from library_artwork import usable_cover
from provider_outcomes import MAX_PROVIDER_COVER_BYTES
from replacement_apply import users_of_files, write_file
from runtime_paths import MEDIA_DIR
from snapshot_requests import snapshot_request_file
from song_details import FIELDS, valid_tags
from song_edits import COVER, reason_to_wait, request_edit, requested_cover, saved_requests
from song_links import chosen
from state_store import load_library_songs, load_track_file_report
from track_manager import UNREADABLE, library_path, media_path


MAX_SONGS = 100


class Songs:
    """What is saved about the library's songs, read once for each request."""

    def __init__(self, config_file: Path):
        self.config_file = config_file
        self.songs = load_library_songs()
        self.files = {media_path(path): details for path, details in load_track_file_report().items() if isinstance(details, dict)}
        self.requests = saved_requests()
        self.deletions = song_deletion.saved_requests()
        self.reviewed = files_in_review(config_file)

    def metadata(self, beets_id: int) -> dict | None:
        metadata = self.files.get(media_path(self.songs[beets_id]["path"]), {}).get("metadata")
        return metadata if isinstance(metadata, dict) else None

    def state(self, beets_id: int) -> dict:
        """Return whether a song can be edited now, and how the last change went."""
        return {"id": beets_id, "restorable": self.songs[beets_id].get("restorable") is True, "renamed": self.songs[beets_id].get("renamed") is True,
                "reason": self.reason(beets_id), "failed": self.request(beets_id).get("failed")}

    def request(self, beets_id: int) -> dict:
        request = self.requests.get(beets_id, {})
        # beets can give the number of a deleted song to a new one. During renaming, the song has two paths.
        return request if "from" in request or request.get("path") == self.songs[beets_id]["path"] else {}

    def reason(self, beets_id: int) -> str | None:
        path = media_path(self.songs[beets_id]["path"])
        request, deletion = self.request(beets_id), self.deletions.get(beets_id, {})
        if request and not request.get("failed"):
            return "editing"
        if deletion and not deletion.get("failed") and media_path(deletion["path"]) == path:
            return "deleting"
        return reason_to_wait(path, self.reviewed) or (None if self.metadata(beets_id) else "unread")


def file_state(config_file: Path, saved: str) -> dict | None:
    """Return the song of a library file and whether it can be edited. None if the monitor can't be asked."""
    if snapshot_request_file() is None:
        return None
    try:
        songs, path = Songs(config_file), media_path(saved)
        found = next((beets_id for beets_id, song in songs.songs.items() if media_path(song["path"]) == path), None)
        return None if found is None else songs.state(found)
    except UNREADABLE:
        return None


def from_playlist(track_id: str, track: dict) -> dict:
    """Return a saved playlist track in the fields of a file, the name of its service, and the link to look up the rest."""
    def number(value: object) -> int | None:
        return int(value) if str(value or "").isdecimal() and 0 < int(value) <= 9999 else None

    artists = [name for name in track.get("artists") or () if isinstance(name, str)]
    return {"title": track.get("title") or "", "artist": ", ".join(artists), "album": track.get("album") or "",
            "year": number(track.get("year")), "track": number(track.get("track_number")), "disc": number(track.get("disc_number")),
            "service": of_song(track_id).name, "link": song_link(track_id)}


def edit_response(config_file: Path, ids: list[str]) -> tuple[int, dict]:
    if not 0 < len(ids) <= MAX_SONGS or not all(key.isdecimal() and len(key) <= 18 for key in ids):
        return 400, {"error": f"Choose up to {MAX_SONGS} songs."}
    if snapshot_request_file() is None:
        return 503, {"error": "The monitor can't be asked to change songs."}
    try:
        songs, users, found = Songs(config_file), users_of_files(), []
        for beets_id in dict.fromkeys(map(int, ids)):
            if (song := songs.songs.get(beets_id)) is None:
                continue
            path, metadata = media_path(song["path"]), songs.metadata(beets_id) or {}
            tags = metadata.get("tags") or {}
            tracks = users.get(str(path), ({}, False))[0]
            preview = metadata.get("artwork_preview")
            found.append({
                **songs.state(beets_id), "name": library_path(path), "song": song["title"], **{name: tags.get(name) for name in FIELDS},
                "cover_url": f"/api/track-artwork/{preview}" if preview else None, "length": metadata.get("duration_seconds") or None,
                "spotify": from_playlist(*next(iter(tracks.items()))) if tracks else None})
        return 200, {"songs": found}
    except UNREADABLE:
        return 503, {"error": "The metadata of these songs is unavailable."}


def save_edits(config_file: Path, body: object) -> tuple[int, dict]:
    """Ask the monitor for changes. A song that can't be changed now doesn't stop the others."""
    try:
        songs, cover, rename, restore = body["songs"], body.get("cover"), body.get("rename", False), body.get("restore", False)
        links = chosen(body.get("links", []))
        if not isinstance(songs, dict) or not 0 < len(songs) <= MAX_SONGS or any(type(choice) is not bool for choice in (rename, restore)):
            raise ValueError("Choose what to change.")
        changes = {int(key): valid_tags(tags) for key, tags in songs.items() if key.isdecimal() and len(key) <= 18}
        if len(changes) != len(songs) or cover is not None and not isinstance(cover, str) or restore and (cover or rename or links or any(changes.values())) or links and len(changes) != 1:
            raise ValueError("Choose what to change.")
        if any(tags.get(name) == "" for tags in changes.values() for name in ("title", "artist")):
            raise ValueError("A song needs a title and an artist.")
        if not restore and not cover and not rename and not links and not all(changes.values()):
            raise ValueError("Choose what to change.")
    except (AttributeError, KeyError, TypeError, ValueError) as error:
        return 400, {"error": str(error) if type(error) is ValueError else "Invalid request."}
    if snapshot_request_file() is None:
        return 503, {"error": "The monitor can't be asked to change songs."}
    try:
        if cover and not (COVER.fullmatch(cover) and requested_cover(cover).is_file()):
            return 409, {"error": "The cover didn't arrive. Choose it again."}
        library, skipped, saved = Songs(config_file), {}, 0
        for beets_id, tags in changes.items():
            song = library.songs.get(beets_id)
            reason = "gone" if song is None else library.reason(beets_id) or ("nothing" if restore and song.get("restorable") is not True else None)
            if reason is None and not request_edit(beets_id, song, tags=tags, cover=cover, links=links, rename=rename, restore=restore):
                reason = "editing"
            if reason:
                skipped[beets_id] = reason
            else:
                saved += 1
        return 200, {"done": saved, "skipped": skipped}
    except UNREADABLE:
        return 503, {"error": "Could not save the metadata. Try again."}


def read_lyrics(song: Path) -> dict[str, dict | None]:
    """Return the lyrics of a file. The dashboard only opens what is inside the library, and follows no links."""
    def describe(text: str | None) -> dict | None:
        return None if text is None else {"text": text, "synced": lyrics.is_synced(text)}

    found = {"beside": None, "inside": None}
    for file in lyrics_sidecar_paths(song):
        if found["beside"] is None and (opened := open_file(MEDIA_DIR, library_path(file))) is not None:
            with opened:
                found["beside"] = describe(lyrics.decode(opened.read(lyrics.LONGEST * 4), guess=True) or None)
    if (opened := open_file(MEDIA_DIR, library_path(song))) is not None:
        with opened:
            try:
                audio = MutagenFile(opened)
                found["inside"] = describe(lyrics.inside(audio.tags) if audio is not None else None)
            except Exception:
                # Damaged files can fail in many ways. What is beside them is still shown.
                pass
    return found


def lyrics_response(config_file: Path, identifier: str) -> tuple[int, dict]:
    try:
        song = load_library_songs().get(int(identifier)) if identifier.isdecimal() and len(identifier) <= 18 else None
    except (OSError, ValueError):
        return 503, {"error": "Could not read the lyrics. Try again."}
    if song is None:
        return 404, {"error": "This song has left your library."}
    if not MEDIA_DIR.is_dir():
        return 409, {"error": "To read lyrics here, the dashboard needs read-only access to your library, which compose.dashboard.library.yaml adds."}
    found = read_lyrics(media_path(song["path"]))
    known = lyrics.load_searches().get(str(int(identifier)), {})
    return 200, {**found, "removed": song.get("lyrics") == "removed",
                 "instrumental": known.get("instrumental") is True and not any(found.values())}


def save_lyrics(config_file: Path, body: object) -> tuple[int, dict]:
    """Ask the monitor to save lyrics for a song. Empty ones remove what is there."""
    beets_id, text = (body.get("id"), body.get("lyrics")) if isinstance(body, dict) else (None, None)
    if type(beets_id) is not int or not isinstance(text, str) or bool(text) != bool(lyrics.clean(text)):
        return 400, {"error": "Choose lyrics to save."}
    if snapshot_request_file() is None:
        return 503, {"error": "The monitor can't be asked to change songs."}
    try:
        songs = Songs(config_file)
        if beets_id not in songs.songs:
            return 404, {"error": "This song has left your library."}
        reason = songs.reason(beets_id)
        if reason or not request_edit(beets_id, songs.songs[beets_id], tags={}, lyrics=lyrics.clean(text)):
            return 409, {"error": "This song can't be changed right now.", "reason": reason or "editing"}
        return 200, {"saved": True}
    except UNREADABLE:
        return 503, {"error": "Could not save the lyrics. Try again."}


def receive_cover(stream: BinaryIO, length: int) -> tuple[int, dict]:
    """Keep an image for the request that follows. The monitor removes what no request names."""
    if snapshot_request_file() is None:
        return 503, {"error": "The monitor can't be asked to change songs."}
    data = stream.read(MAX_PROVIDER_COVER_BYTES + 1) if 0 < length <= MAX_PROVIDER_COVER_BYTES else b""
    try:
        usable = len(data) == length and usable_cover(data) is not None
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        usable = False
    if not usable:
        return 400, {"error": "Choose a JPEG or PNG image of up to 5 MB and 4000 × 4000 pixels."}
    name = sha256(data).hexdigest()
    try:
        # A repeated upload counts as new, so that it isn't removed before its request arrives.
        write_file(requested_cover(name), lambda output: output.write(data), mode=0o600, overwrite=True)
    except OSError:
        return 503, {"error": "Could not save the cover. Try again."}
    return 200, {"cover": name}
