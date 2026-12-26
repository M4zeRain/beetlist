"""Open songs for the dashboard's player. The dashboard needs their folder mounted read-only for this."""

import os
from pathlib import Path, PurePosixPath
from stat import S_ISREG
from typing import BinaryIO

import state_store
from runtime_paths import MEDIA_DIR


FOLDER = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC
# Without O_NONBLOCK, opening a named pipe would wait for a writer.
FILE = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK | os.O_CLOEXEC
_reported: tuple[tuple, frozenset[str]] | None = None


def reported_paths() -> frozenset[str]:
    """Return the songs in the saved file report. A song plays in many requests, so the last report stays in memory."""
    global _reported
    try:
        stat = (state_store.STATE_DIR / ".track-files.json").stat()
    except FileNotFoundError:
        return frozenset()
    version = (str(state_store.STATE_DIR), stat.st_ino, stat.st_size, stat.st_mtime_ns)
    saved = _reported
    if saved is None or saved[0] != version:
        paths = frozenset(path for details in state_store.load_track_file_report().values()
                          if isinstance(details, dict) and isinstance(path := details.get("library_path"), str))
        saved = _reported = (version, paths)
    return saved[1]


def open_song(library_path: str) -> BinaryIO | None:
    """Open a song of the saved report."""
    return open_file(MEDIA_DIR, library_path)


def open_file(root: Path, path: str) -> BinaryIO | None:
    """Open a file below a folder. Return None if it isn't a regular file, or if a link leads to it."""
    *folders, name = PurePosixPath(path).parts
    try:
        folder = os.open(root, FOLDER)
        try:
            for part in folders:
                inner = os.open(part, FOLDER | os.O_NOFOLLOW, dir_fd=folder)
                os.close(folder)
                folder = inner
            file = os.open(name, FILE, dir_fd=folder)
        finally:
            os.close(folder)
    except OSError:
        return None
    if not S_ISREG(os.fstat(file).st_mode):
        os.close(file)
        return None
    return os.fdopen(file, "rb")


def can_play(library_path: str) -> bool | None:
    """Return whether the player can open this song. None means that this dashboard has no access to the library."""
    if not os.path.isdir(MEDIA_DIR):
        return None
    file = open_song(library_path)
    if file is None:
        return False
    file.close()
    return True
