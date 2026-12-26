import logging
import sqlite3
import subprocess
import sys
from pathlib import Path

from mediafile import MediaFile, UnreadableFileError

from library_artwork import reuse_library_cover
from local_playlist_tracks import open_library, playable_path
from runtime_paths import BEET_CMD, DOWNLOAD_DIR
from song_deletion import NotDeletable, forget_library_entry, library_is_there

LOG = logging.getLogger(__name__)
# Downloads always move into the library, also when the beets settings index files in place.
IMPORT = [*BEET_CMD, "import", "-A", "-s", "--move"]


def run_import(paths: list[str]) -> None:
    if sys.stdin is not None and sys.stdin.isatty():
        # Beets can ask what to do with a duplicate, and somebody is there to answer.
        subprocess.run([*IMPORT, *paths], check=True)
        return
    result = subprocess.run([*IMPORT, *paths], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                            encoding="utf-8", errors="replace")
    if result.returncode:
        LOG.error("Beets could not import the files (exit code %s).", result.returncode, extra={"details": result.stdout})
        raise subprocess.CalledProcessError(result.returncode, result.args)
    LOG.debug("Beets imported the files", extra={"details": result.stdout})


def forget_missing_files(download: Path) -> None:
    """Remove library entries of the same song whose file is gone. Beets would take the download for a duplicate and skip it."""
    try:
        song = MediaFile(download)
        if not song.title or not song.artist or not library_is_there():
            return
        with open_library() as db:
            saved = [path for path, in db.execute("SELECT path FROM items WHERE title = ? AND artist = ?", (song.title, song.artist))]
        for path in sorted({playable_path(path) for path in saved} - {None}):
            if not path.exists() and not path.is_symlink():
                forget_library_entry(path)
                LOG.info("Removed the library entry of %s, because its file is gone", path.name)
    except (OSError, sqlite3.Error, NotDeletable, UnreadableFileError) as error:
        LOG.warning("Could not look for old library entries of %s: %s", download.name, error)


def import_downloads(files: list[Path] | None = None) -> None:
    if files is not None:
        if files:
            for path in files:
                reuse_library_cover(path)
                forget_missing_files(path)
            run_import([*map(str, files)])
        return

    if not DOWNLOAD_DIR.exists():
        return

    has_files = any(p.is_file() for p in DOWNLOAD_DIR.rglob("*"))
    if not has_files:
        LOG.debug("No downloaded files to import.")
        return

    run_import([str(DOWNLOAD_DIR)])
