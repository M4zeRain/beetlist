"""What the playlists want for their songs: lossless files, or lossy ones that stay as they are.

A lossless playlist goes first, so a song only stays lossy if every enabled playlist that has it is lossy.
"""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from beets_query import normalize
from playlist_config import LOSSLESS_DOWNLOADS, configured_playlist_id, load_enabled_playlists, lossless_downloads
from runtime_paths import MEDIA_DIR
from state_store import load_playlist_state, state_file_for_playlist


LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Goals:
    """Only what stays lossy, with what happens to a lossless download for it: "convert", "keep" or "skip"."""
    tracks: dict[str, str] = field(default_factory=dict)
    lossy_files: dict[Path, str] = field(default_factory=dict)
    names: dict[Path, list[str]] = field(default_factory=dict)
    # Whether every playlist could be read.
    known: bool = True

    def for_track(self, track_id: str | None) -> str | None:
        return self.tracks.get(track_id)

    def for_file(self, path: Path) -> str | None:
        return self.lossy_files.get(path)

    def for_replacement(self, path: Path, track_id: str, *, shared: bool) -> str | None:
        """A song that shares its file gets one of its own, so only its own playlists count."""
        return self.for_track(track_id) if shared else self.for_file(path)


def file_path(saved: str) -> Path:
    return Path(os.path.normpath(MEDIA_DIR / saved))


@dataclass(frozen=True)
class Songs:
    """The songs of a saved playlist, with the names that they are known by: the ID in the service, and the ISRC of the recording."""
    name: str | None = None
    tracks: dict[str, set[str]] = field(default_factory=dict)
    files: set[Path] = field(default_factory=set)
    users: dict[Path, set[str]] = field(default_factory=dict)


def song_names(track: dict) -> set[str]:
    isrc = normalize(track.get("isrc"))
    return {track["spotify_track_id"], *([f"isrc:{isrc}"] if isrc else [])}


def named_tracks(tracks: list[dict]) -> dict[str, set[str]]:
    return {track["spotify_track_id"]: song_names(track) for track in tracks if track.get("spotify_track_id")}


# The dashboard asks every few seconds, and large playlists take a while to read.
_saved_songs: dict[Path, tuple[tuple, Songs]] = {}


def saved_songs(playlist_id: str) -> Songs:
    file = state_file_for_playlist(playlist_id)
    try:
        stat = file.stat()
    except FileNotFoundError:
        return Songs()
    version = stat.st_ino, stat.st_mtime_ns, stat.st_size, MEDIA_DIR
    known = _saved_songs.get(file)
    if known is not None and known[0] == version:
        return known[1]
    state = load_playlist_state(playlist_id) or {}
    resolved, own, users = state.get("resolved") or [], state.get("local_tracks") or [], {}
    for track in resolved:
        if track.get("path") and track.get("spotify_track_id"):
            users.setdefault(file_path(track["path"]), set()).update(song_names(track))
    songs = Songs(state.get("name"), named_tracks([*(state.get("tracks") or []), *resolved, *(state.get("missing") or [])]),
                  {file_path(track["path"]) for track in (*resolved, *own) if track.get("path")}, users)
    _saved_songs[file] = version, songs
    return songs


def load_goals(config_file: Path, *, current: dict[str, list[dict]] | None = None, as_lossy: str | None = None) -> Goals:
    """Return what stays lossy. The current tracks are those of a playlist whose new list isn't saved yet.

    With as_lossy, the answer is for the case that this playlist is lossy.

    If a playlist can't be read, nobody knows whether it needs a song as lossless, so every song counts as that.
    """
    try:
        playlists = [(playlist_id := configured_playlist_id(playlist), playlist,
                      lossless_downloads({**playlist, "quality": "lossy"} if playlist_id == as_lossy else playlist))
                     for playlist in load_enabled_playlists(config_file)]
        if not any(handling for _, _, handling in playlists):
            return Goals()
        lossless_songs, lossless_files, tracks, files, names, users, known = set(), set(), {}, {}, {}, {}, {}
        for playlist_id, playlist, handling in playlists:
            songs = saved_songs(playlist_id)
            listed = {**songs.tracks, **named_tracks((current or {}).get(playlist_id, []))}
            for path, song in songs.users.items():
                users.setdefault(path, set()).update(song)
            if handling is None:
                lossless_songs.update(*listed.values())
                lossless_files |= songs.files
                continue
            name = songs.name or playlist["name"]
            for track_id, song in listed.items():
                known.setdefault(track_id, set()).update(song)
            for found, keys in ((tracks, listed), (files, songs.files)):
                for key in keys:
                    found[key] = strongest(found.get(key), handling)
            for path in songs.files:
                names.setdefault(path, []).append(name)
        # A lossless playlist can have a song whose file it didn't match yet.
        lossless_files |= {path for path, song in users.items() if song & lossless_songs}
        files = {path: handling for path, handling in files.items() if path not in lossless_files}
        return Goals({key: handling for key, handling in tracks.items() if not known[key] & lossless_songs}, files,
                     {path: names[path] for path in files})
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        LOG.warning("Every song counts as lossless for now, because a playlist can't be read (%s)", type(error).__name__)
        return Goals(known=False)


def strongest(*choices: str | None) -> str:
    """Return what counts if several lossy playlists have a song. Keeping a file loses nothing, and skipping can leave a song missing."""
    return min(filter(None, choices), key=("keep", "convert", "skip").index)


def converts(handling: str | None) -> bool:
    """Return whether a FLAC becomes Opus on its way into the library. One that arrived before "skip" was chosen does too."""
    return handling in LOSSLESS_DOWNLOADS and handling != "keep"
