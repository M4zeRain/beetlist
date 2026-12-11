import os
from pathlib import Path


def _path(name: str, default: str) -> Path:
    return Path(os.environ.get(name) or default)


PLAYLIST_CONFIG = _path("BEETLIST_PLAYLIST_CONFIG", "/opt/appdata/music-sync/config/playlists.yaml")
STATE_ROOT = _path("BEETLIST_STATE_DIR", "/opt/appdata/music-sync/state")
PLAYLIST_STATE_DIR = STATE_ROOT / "playlists"
ORPHAN_STATE_FILE = STATE_ROOT / "orphans.json"

MEDIA_DIR = _path("BEETLIST_MEDIA_DIR", "/mnt/media/library/music/beets/media")
PLAYLIST_DIR = _path("BEETLIST_PLAYLIST_DIR", "/mnt/media/library/music/beets/playlists")
TRASH_DIR = _path("BEETLIST_TRASH_DIR", "/mnt/media/library/music/beets/_trash")
DOWNLOAD_DIR = _path("BEETLIST_DOWNLOAD_DIR", "/mnt/media/external/music/import/spotiflac/run")

BEETS_CONFIG = _path("BEETLIST_BEETS_CONFIG", "/opt/appdata/beets/config.yaml")
BEET_CMD = [
    os.environ.get("BEETLIST_BEET_EXECUTABLE") or "/opt/appdata/beets/venv/bin/beet",
    "-c",
    str(BEETS_CONFIG),
]
