"""What the playlists want for their songs: lossless files, or lossy ones that stay as they are.

A lossless playlist goes first, so a song only stays lossy if every enabled playlist that has it is lossy.
"""

import logging
import os
from dataclasses import dataclass, field
from pathlib import Path

from playlist_config import LOSSLESS_DOWNLOADS, configured_playlist_id, load_enabled_playlists, lossless_downloads
from runtime_paths import MEDIA_DIR
from state_store import load_playlist_state, playlist_track_ids


LOG = logging.getLogger(__name__)


@dataclass(frozen=True)
class Goals:
    """Only what stays lossy, with what happens to a lossless download for it: "convert", "keep" or "skip"."""
    tracks: dict[str, str] = field(default_factory=dict)
    lossy_files: dict[Path, str] = field(default_factory=dict)
    names: dict[Path, list[str]] = field(default_factory=dict)

    def for_track(self, track_id: str | None) -> str | None:
        return self.tracks.get(track_id)

    def for_file(self, path: Path) -> str | None:
        return self.lossy_files.get(path)

    def for_replacement(self, path: Path, track_id: str, *, shared: bool) -> str | None:
        """A song that shares its file gets one of its own, so only its own playlists count."""
        return self.for_track(track_id) if shared else self.for_file(path)


def file_path(saved: str) -> Path:
    return Path(os.path.normpath(MEDIA_DIR / saved))


def load_goals(config_file: Path, *, current: dict[str, set[str]] | None = None, as_lossy: str | None = None) -> Goals:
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
        lossless_tracks, lossless_files, tracks, files, names, owners = set(), set(), {}, {}, {}, {}
        for playlist_id, playlist, handling in playlists:
            state = load_playlist_state(playlist_id) or {}
            resolved, own = state.get("resolved") or [], state.get("local_tracks") or []
            track_ids = playlist_track_ids([*(state.get("tracks") or []), *resolved, *(state.get("missing") or [])]) | (current or {}).get(playlist_id, set())
            used = {file_path(track["path"]) for track in (*resolved, *own) if track.get("path")}
            for track in resolved:
                if track.get("path") and track.get("spotify_track_id"):
                    owners.setdefault(file_path(track["path"]), set()).add(track["spotify_track_id"])
            if handling is None:
                lossless_tracks |= track_ids
                lossless_files |= used
                continue
            name = state.get("name") or playlist["name"]
            for found, keys in ((tracks, track_ids), (files, used)):
                for key in keys:
                    found[key] = strongest(found.get(key), handling)
            for path in used:
                names.setdefault(path, []).append(name)
        # A lossless playlist can have a song whose file it didn't match yet.
        lossless_files |= {path for path, users in owners.items() if users & lossless_tracks}
        files = {path: handling for path, handling in files.items() if path not in lossless_files}
        return Goals({key: handling for key, handling in tracks.items() if key not in lossless_tracks}, files,
                     {path: names[path] for path in files})
    except (OSError, ValueError, KeyError, TypeError, AttributeError) as error:
        LOG.warning("Every song counts as lossless for now, because a playlist can't be read (%s)", type(error).__name__)
        return Goals()


def strongest(*choices: str | None) -> str:
    """Return what counts if several lossy playlists have a song. Keeping a file loses nothing, and skipping can leave a song missing."""
    return min(filter(None, choices), key=("keep", "convert", "skip").index)


def converts(handling: str | None) -> bool:
    """Return whether a FLAC becomes Opus on its way into the library. One that arrived before "skip" was chosen does too."""
    return handling in LOSSLESS_DOWNLOADS and handling != "keep"
