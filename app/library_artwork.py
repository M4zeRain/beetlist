"""Reuse unambiguous front artwork from the local beets library."""

from contextlib import closing
from io import BytesIO
import logging
import os
from pathlib import Path
import shutil
import sqlite3
from tempfile import TemporaryDirectory

from mediafile import Image, ImageType, MediaFile, UnreadableFileError
from PIL import Image as PillowImage
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

from beets_query import normalize
from provider_outcomes import MAX_PROVIDER_COVER_BYTES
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


def tagged_artwork_details(audio: MediaFile) -> tuple[str, str | None]:
    images = [image for image in audio.images or () if image.data]
    if not images:
        return "none", None
    if has_ytptube_artwork(audio):
        return "thumbnail", None
    if not any(image.type == ImageType.front for image in images):
        return "other", None
    if isinstance(audio.mgfile, (FLAC, OggOpus)):
        source = audio.mgfile.get(ARTWORK_SOURCE)
        if source and len(source) == 1 and source[0] in {
            "provider-file", "library-flac", "beets-album", "library", "verified",
        }:
            return "front", source[0]
    return "front", None


def artwork_details(path: Path) -> tuple[str | None, str | None]:
    try:
        return tagged_artwork_details(MediaFile(path))
    except (OSError, ValueError, UnreadableFileError):
        return None, None


def embedded_artwork(path: Path) -> str | None:
    return artwork_details(path)[0]


def set_artwork_source(audio: MediaFile, source: str) -> None:
    if isinstance(audio.mgfile, (FLAC, OggOpus)):
        audio.mgfile[ARTWORK_SOURCE] = [source]


def album_identity(audio: MediaFile) -> tuple[str, str]:
    return normalize(audio.album), normalize(audio.albumartist or audio.artist)


def library_cover(database: Path, audio: MediaFile) -> tuple[Image, str] | None:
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
    if covers:
        return next(iter(covers.values())), "library-flac"
    cover = registered_album_cover(database, audio, media, target_release, releases)
    return (cover, "beets-album") if cover is not None else None


def registered_album_cover(
    database: Path, audio: MediaFile, media: Path, release: str, sibling_releases: set[str],
) -> Image | None:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=1)) as connection:
        rows = connection.execute(
            "SELECT artpath, mb_albumid FROM albums WHERE album = ? COLLATE NOCASE "
            "AND albumartist = ? COLLATE NOCASE",
            (audio.album.strip(), (audio.albumartist or audio.artist).strip()),
        ).fetchall()

    albums = [(path, normalize(album_release)) for path, album_release in rows
              if not release or normalize(album_release) == release]
    if len(albums) != 1:
        return None
    artpath, album_release = albums[0]
    if not artpath or (sibling_releases and album_release not in sibling_releases):
        return None

    path = media / os.fsdecode(artpath)
    try:
        if path.is_symlink() or not path.resolve().is_relative_to(media):
            return None
        return read_separate_cover(path)
    except (OSError, RuntimeError, ValueError, SyntaxError, PillowImage.DecompressionBombError):
        LOG.debug("Could not read the artwork registered for the beets album.", exc_info=True)
        return None


def is_primary_artwork(image: Image) -> bool:
    # Containers such as MP4 can store album art without a picture type.
    return image.type in (None, ImageType.front, ImageType.other)


def write_staged_cover(path: Path, cover: Image, source: str) -> bool:
    with TemporaryDirectory(prefix=".artwork-", dir=path.parent) as work:
        staged = Path(work) / path.name
        shutil.copy2(path, staged)
        staged_audio = MediaFile(staged)
        images = [image for image in staged_audio.images or () if image.data]
        if any(is_primary_artwork(image) for image in images) and not has_ytptube_artwork(staged_audio):
            return False
        staged_audio.images = [cover, *(image for image in images if not is_primary_artwork(image))]
        set_artwork_source(staged_audio, source)
        staged_audio.save()
        staged.replace(path)
        return True


def read_separate_cover(path: Path) -> Image | None:
    if path.is_symlink() or not path.is_file():
        return None
    with path.open("rb") as source:
        return usable_cover(source.read(MAX_PROVIDER_COVER_BYTES + 1))


def usable_cover(data: bytes) -> Image | None:
    if not data or len(data) > MAX_PROVIDER_COVER_BYTES:
        return None
    with PillowImage.open(BytesIO(data)) as image:
        if image.format not in {"JPEG", "PNG"} or max(image.size) > 4000:
            return None
        image.verify()
    return Image(data, type=ImageType.front)


def embed_provider_cover(path: Path, sidecar: Path) -> bool:
    try:
        cover = read_separate_cover(sidecar)
        if cover is None:
            return False
        return write_staged_cover(path, cover, "provider-file")
    except (OSError, ValueError, SyntaxError, UnreadableFileError, PillowImage.DecompressionBombError):
        LOG.debug("Could not embed the provider's separate cover file.", exc_info=True)
        return False


def reuse_library_cover(path: Path) -> None:
    default = Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db"
    database = Path(os.environ.get("BEETLIST_BEETS_DB") or default)
    try:
        if path.is_symlink() or not database.is_file():
            return
        audio = MediaFile(path)
        if any(image.data and is_primary_artwork(image) for image in audio.images or ()) and not has_ytptube_artwork(audio):
            return
        result = library_cover(database, audio)
        if result is not None:
            cover, source = result
            write_staged_cover(path, cover, source)
    except (OSError, ValueError, UnreadableFileError, sqlite3.Error):
        LOG.debug("Could not reuse local album artwork. Continuing the audio import.", exc_info=True)
