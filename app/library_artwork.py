"""Reuse unambiguous embedded front artwork from the local beets library."""

from contextlib import closing
import logging
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory

from mediafile import ImageType, MediaFile, UnreadableFileError
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

from beets_query import normalize
from runtime_paths import MEDIA_DIR


LOG = logging.getLogger(__name__)
ARTWORK_SOURCE = "BEETLIST_ARTWORK_SOURCE"


def has_ytptube_artwork(audio: MediaFile) -> bool:
    tags = audio.mgfile
    if isinstance(tags, (FLAC, OggOpus)):
        source = tags.get(ARTWORK_SOURCE)
        if source:
            return source == ["ytptube"]
        return tags.get("BEETLIST_DOWNLOAD_SOURCE") == ["ytptube"]
    return False


def embedded_artwork(path: Path) -> str | None:
    try:
        audio = MediaFile(path)
        images = [image for image in audio.images or () if image.data]
        if not images:
            return "none"
        if has_ytptube_artwork(audio):
            return "thumbnail"
        return "front" if any(image.type == ImageType.front for image in images) else "other"
    except (OSError, ValueError, UnreadableFileError):
        return None


def set_artwork_source(audio: MediaFile, source: str) -> None:
    if isinstance(audio.mgfile, (FLAC, OggOpus)):
        audio.mgfile[ARTWORK_SOURCE] = [source]


def album_identity(audio: MediaFile) -> tuple[str, str]:
    return normalize(audio.album), normalize(audio.albumartist or audio.artist)


def library_cover(database: Path, audio: MediaFile):
    album, artist = album_identity(audio)
    if not album or not artist:
        return None

    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as connection:
        paths = connection.execute(
            "SELECT path FROM items WHERE album = ? COLLATE NOCASE "
            "AND coalesce(nullif(albumartist, ''), artist) = ? COLLATE NOCASE",
            (audio.album.strip(), (audio.albumartist or audio.artist).strip()),
        ).fetchall()

    media = MEDIA_DIR.resolve()
    target_release = normalize(audio.mb_albumid)
    covers = {}
    releases = set()
    for (indexed_path,) in paths:
        if not indexed_path:
            continue
        path = media / os.fsdecode(indexed_path)
        try:
            path = path.resolve()
            if not path.is_relative_to(media) or path.suffix.casefold() != ".flac" or not path.is_file():
                continue
            sibling = MediaFile(path)
            if not isinstance(sibling.mgfile, FLAC) or has_ytptube_artwork(sibling) or album_identity(sibling) != (album, artist):
                continue
            release = normalize(sibling.mb_albumid)
            if target_release and release != target_release:
                continue
            if release:
                releases.add(release)
            for image in sibling.images or ():
                if image.type == ImageType.front and image.data:
                    covers[image.data] = image
            if len(covers) > 1 or len(releases) > 1:
                return None
        except (OSError, RuntimeError, ValueError, UnreadableFileError):
            LOG.debug("Could not read a possible album artwork source.", exc_info=True)
    return next(iter(covers.values()), None)


def reuse_library_cover(path: Path) -> None:
    default = Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db"
    database = Path(os.environ.get("BEETLIST_BEETS_DB") or default)
    try:
        if path.is_symlink() or not database.is_file():
            return
        audio = MediaFile(path)
        if any(image.data for image in audio.images or ()) and not has_ytptube_artwork(audio):
            return
        cover = library_cover(database, audio)
        if cover is None:
            return

        with TemporaryDirectory(prefix=".artwork-", dir=path.parent) as work:
            staged = Path(work) / path.name
            shutil.copy2(path, staged)
            staged_audio = MediaFile(staged)
            staged_audio.images = [cover]
            set_artwork_source(staged_audio, "library-flac")
            staged_audio.save()
            staged.replace(path)
    except (OSError, ValueError, UnreadableFileError, sqlite3.Error):
        LOG.debug("Could not reuse local album artwork. Continuing the audio import.", exc_info=True)
