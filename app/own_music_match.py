"""Compare imported songs with the playlists and the library."""

import os
import re
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path

from audio_quality import LOSSY_FORMATS
import download_sources
from playlist_config import configured_playlist_id, load_playlists, playlist_library_only
from runtime_paths import MEDIA_DIR
from song_source import source_of
import soulseek_match
from soulseek_match import core_title
from state_store import load_library_songs, load_playlist_state, load_track_file_report
from track_replacements import is_reported_copy, library_copy_id, reported_library_copies


CLEAR_SECONDS = 3
CHOICES = ("use", "both", "skip")
NEAR_TITLE, NEAR_FILES = 0.8, 3
# What an import can edit.
METADATA = ("title", "artist", "album", "albumartist", "track", "disc", "year")
TRACK_ID = re.compile(r"[A-Za-z0-9]{22}")
LOSSLESS_SUFFIXES = {".flac", ".wav", ".aif", ".aiff"}
GUEST = re.compile(r"\s*(?:[(\[](?:feat|ft|with)\b[^)\]]*[)\]]|\b(?:feat|ft|featuring)\.?\s.*$)", re.IGNORECASE)
BRACKETS = re.compile(r"\s*(?:\([^)]*\)|\[[^\]]*\])")
CREDITS = re.compile(r"\s*(?:[,;/&]|\b(?:feat|ft|featuring|and|with|x)\b\.?)\s*", re.IGNORECASE)

__all__ = ["CHOICES", "Catalog", "library_copy_id"]


# Each song is compared with every track and file.
words = lru_cache(maxsize=50_000)(soulseek_match.words)


def readable(source, fallback):
    try:
        return source()
    except (OSError, ValueError):
        return fallback


def text(value: object) -> str:
    return value if isinstance(value, str) else ""


def seconds(value: object) -> float | None:
    return float(value) if type(value) in (int, float) and value > 0 else None


def plain_title(title: str) -> str:
    """Leave out the guests, which some tags put into the title."""
    return words(GUEST.sub("", title) or title)


@lru_cache(maxsize=50_000)
def credited(credit: str) -> frozenset[str]:
    return frozenset({words(credit), *map(words, CREDITS.split(credit))})


def same_artist(credit: str, artist: str) -> bool:
    """Whether the main artist of a track is in the credit of a file."""
    wanted = words(artist)
    return bool(wanted) and wanted in credited(credit)


def compare(song: dict, title: str, artist: str, length: float | None, isrc: str) -> bool | None:
    """Return True for the same recording, False if it could be, and None for another song."""
    if isrc and text(song["isrc"]).casefold().replace("-", "") == isrc.casefold().replace("-", ""):
        return True
    if not same_artist(text(song["artist"]), artist) and not same_artist(artist, text(song["artist"])):
        return None
    own = text(song["title"])
    if words(core_title(own)) != words(core_title(title)):
        return None
    near = length is None or song["length"] is None or abs(length - song["length"]) <= CLEAR_SECONDS
    return near and plain_title(own) == plain_title(title)


@lru_cache(maxsize=50_000)
def near_title(first: str, second: str) -> bool:
    """Whether two titles could be spellings of one song. Other numbers mean another song."""
    if re.findall(r"\b\d+\b", words(core_title(first))) != re.findall(r"\b\d+\b", words(core_title(second))):
        return False
    # Web pages add notes such as “(Official Video)”.
    pairs = [(words(core_title(first)), words(core_title(second))), (words(BRACKETS.sub("", first)), words(BRACKETS.sub("", second)))]
    return any(one and two and SequenceMatcher(None, one, two, autojunk=False).ratio() >= NEAR_TITLE for one, two in pairs)


def wanted_track(record: dict) -> str | None:
    """Return the track that the user uploaded a file for."""
    return (record.get("goal") or {}).get("track")


class Catalog:
    """The playlist tracks and library files that a song can belong to, read once."""

    def __init__(self, config_file: Path):
        self.tracks: dict[str, dict] = {}
        self.files: dict[str, dict] = {}
        report = readable(load_track_file_report, {})
        for song in readable(load_library_songs, {}).values():
            self.add_file(song["path"], report, song)
        reports = reported_library_copies()
        for playlist in load_playlists(config_file):
            state = readable(lambda: load_playlist_state(configured_playlist_id(playlist)), None)
            if not isinstance(state, dict):
                continue
            name = text(state.get("name")).strip() or playlist["name"]
            downloads = playlist.get("enabled", True) and not playlist_library_only(playlist) and not download_sources.library_only()
            for track in self.valid(state.get("tracks")):
                known = self.tracks.setdefault(track["spotify_track_id"], {
                    "track_id": track["spotify_track_id"], "title": track["title"], "artists": track["artists"], "album": text(track.get("album")),
                    "isrc": text(track.get("isrc")), "length": (seconds(track.get("duration_ms")) or 0) / 1000 or None, "playlists": [], "paths": [], "downloads": False})
                known["downloads"] |= downloads
                if name not in known["playlists"]:
                    known["playlists"].append(name)
            for track in self.valid(state.get("resolved")):
                if not text(track.get("path")):
                    continue
                file = self.add_file(track["path"], report, {"title": track["title"], "artist": track["artists"][0]})
                if track["spotify_track_id"] not in file["track_ids"]:
                    file["track_ids"].append(track["spotify_track_id"])
                if name not in file["playlists"]:
                    file["playlists"].append(name)
                file["reported"] |= is_reported_copy(track, reports)
                known = self.tracks.get(track["spotify_track_id"])
                if known and file["path"] not in known["paths"]:
                    known["paths"].append(file["path"])
            for track in state.get("local_tracks") or ():
                if isinstance(track, dict) and text(track.get("path")):
                    file = self.add_file(track["path"], report, {"title": text(track.get("title")), "artist": ""})
                    if name not in file["playlists"]:
                        file["playlists"].append(name)

    @staticmethod
    def valid(tracks: object) -> list[dict]:
        return [track for track in (tracks if isinstance(tracks, list) else ())
                if isinstance(track, dict) and isinstance(track.get("title"), str) and isinstance(track.get("spotify_track_id"), str)
                and TRACK_ID.fullmatch(track["spotify_track_id"]) and isinstance(track.get("artists"), list) and track["artists"]
                and all(isinstance(artist, str) for artist in track["artists"])]

    def add_file(self, saved: str, report: dict, names: dict) -> dict:
        path = os.path.normpath(MEDIA_DIR / saved)
        if path in self.files:
            return self.files[path]
        details = report.get(saved)
        details = details if isinstance(details, dict) else {}
        metadata = details.get("metadata")
        metadata = metadata if isinstance(metadata, dict) else {}
        codec, tags = text(metadata.get("codec")), metadata.get("tags")
        tags = tags if isinstance(tags, dict) else names
        kind = codec or Path(path).suffix[1:].upper()
        # Without details, only an .m4a file could be either.
        lossless = (codec.casefold() not in LOSSY_FORMATS if codec
                    else None if Path(path).suffix.lower() == ".m4a" else Path(path).suffix.lower() in LOSSLESS_SUFFIXES)
        self.files[path] = {
            "path": path, "library_path": os.path.relpath(path, MEDIA_DIR), "title": text(names.get("title")), "artist": text(names.get("artist")),
            "album": text(names.get("album")), "format": kind, "lossless": lossless, "length": seconds(metadata.get("duration_seconds")),
            "bit_depth": metadata.get("bit_depth"), "sample_rate": metadata.get("sample_rate_hz"), "bitrate": metadata.get("bitrate_bps"),
            "size": details.get("size_bytes"), "source": source_of(details), "isrc": text(tags.get("isrc")),
            "tags": {name: tags[name] for name in METADATA if tags.get(name)},
            "playlists": [], "track_ids": [], "reported": False}
        return self.files[path]

    def matching_tracks(self, song: dict) -> list[dict]:
        found = []
        for track in self.tracks.values():
            clear = compare(song, track["title"], track["artists"][0], track["length"], track["isrc"])
            if clear is not None:
                found.append({**track, "clear": clear})
        return sorted(found, key=lambda track: not track["clear"])

    def near_files(self, song: dict) -> list[dict]:
        """Return library songs without a playlist track that could be this one under another name."""
        title, artist = text(song["title"]), text(song["artist"])
        return [file for file in self.files.values() if not file["track_ids"] and title and file["title"]
                and (same_artist(artist, file["artist"]) or same_artist(file["artist"], artist)) and near_title(title, file["title"])][:NEAR_FILES]

    def current_files(self, song: dict, track_ids: list[str], files: list[str] = ()) -> list[dict]:
        """Return the files that the song would replace or stand beside. The user can choose some."""
        paths = [*files, *(path for track_id in track_ids for path in self.tracks[track_id]["paths"])]
        paths += [path for path, file in self.files.items() if compare(song, file["title"], file["artist"], file["length"], file["isrc"])]
        return [self.files[path] for path in dict.fromkeys(paths)]

    def propose(self, song: dict, track_ids: list[str] | None = None, *, wanted: str | None = None, files: list[str] = ()) -> dict:
        """Return the tracks a song fits, the files it would replace, and what BeetList suggests. The user can want it for a certain track."""
        tracks = self.matching_tracks(song)
        wanted = wanted if wanted in self.tracks else None
        chosen = [track["track_id"] for track in tracks if track["clear"] or track["track_id"] == wanted] if track_ids is None else track_ids
        if track_ids is None and wanted and wanted not in chosen:
            chosen.append(wanted)
        tracks += [{**self.tracks[track_id], "clear": False} for track_id in dict.fromkeys([*chosen, *([wanted] if wanted else [])])
                   if track_id in self.tracks and all(track["track_id"] != track_id for track in tracks)]
        tracks = [{**track, "wanted": track["track_id"] == wanted} for track in tracks]
        same = set(song.get("same_audio") or ())
        known = {file["path"] for file in self.current_files(song, [name for name in chosen if name in self.tracks])}
        current = [{**file, "same": file["path"] in same} for file in self.current_files(song, [name for name in chosen if name in self.tracks], files)]
        near = [*(self.files[path] for path in files), *(file for file in self.near_files(song) if file["path"] not in known and file["path"] not in files)]
        warnings = []
        if current and not song["lossless"] and any(file["lossless"] for file in current):
            warnings.append("lossy")
        if song["length"] and any(file["length"] and abs(file["length"] - song["length"]) > CLEAR_SECONDS for file in current):
            warnings.append("length")
        choice = None
        if any(file["same"] for file in current):
            choice = "skip"
        elif any(file["reported"] for file in current):
            choice = "use"
        elif current and "lossy" not in warnings and all(
                file["path"] in files or wanted in chosen and file["path"] in self.tracks[wanted]["paths"] for file in current):
            choice = "use"
        elif current and song["lossless"] and all(file["lossless"] is False for file in current):
            choice = "use"
        return {"tracks": tracks, "chosen": chosen, "files": [{**file, "chosen": file["path"] in files} for file in near],
                "current": current, "choice": choice, "warnings": warnings}

    def plan(self, song: dict, decision: dict) -> dict | None:
        """Turn a decision into what happens to the playlists and old files. None leaves the song out."""
        if decision["choice"] == "skip":
            return None
        chosen = list(dict.fromkeys(decision["tracks"]))
        if any(track_id not in self.tracks for track_id in chosen):
            raise ValueError("A chosen track is no longer in a playlist.")
        # Approvals from before this choice have no files.
        files = list(dict.fromkeys(decision.get("files", ())))
        if any(path not in self.files for path in files):
            raise ValueError("A chosen song is no longer in the library.")
        current = self.current_files(song, chosen, files)
        if current and decision["choice"] not in CHOICES:
            raise ValueError("You have this song already, so choose what to do with it.")
        proposed = [track["track_id"] for track in self.matching_tracks(song)]
        if current and decision["choice"] == "both":
            # A track without a file can still have this one.
            used = [track_id for track_id in chosen if not self.tracks[track_id]["paths"]]
            return {"track_ids": used, "replaces": [],
                    "declined": [track_id for track_id in dict.fromkeys([*proposed, *chosen]) if track_id not in used]}
        # Every song that uses a replaced file has to find the new one.
        used = list(dict.fromkeys([*chosen, *(track_id for file in current for track_id in file["track_ids"])]))
        return {"track_ids": used, "replaces": [file["path"] for file in current],
                "declined": [track_id for track_id in proposed if track_id not in used]}
