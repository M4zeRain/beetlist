import fcntl
from hashlib import sha256
from io import BytesIO
from math import isfinite
import os
from pathlib import Path
import re
from stat import S_ISREG
import time

from mediafile import ImageType, MediaFile, UnreadableFileError
from PIL import Image
from mutagen import MutagenError

import state_store
from audio_formats import lyrics_sidecar_paths
from library_artwork import tagged_artwork_details
from playlist_config import configured_playlist_id, load_playlists
from playlist_cover_cache import read_jpeg
from playlist_writer import write_cover_jpeg
from provider_outcomes import MAX_PROVIDER_COVER_BYTES
from runtime_paths import MEDIA_DIR
from state_store import load_library_songs, load_playlist_state, load_track_file_report, save_track_file_report
from track_ids import link_in


TEXT_TAGS = ("title", "artist", "album", "albumartist", "genre", "isrc", "mb_trackid", "mb_albumid")
NUMBER_TAGS = ("year", "track", "tracktotal", "disc", "disctotal")

PREVIEW_NAME = re.compile(r"[a-f0-9]{64}\.jpg")
PREVIEW_SIZE = (320, 320)
MAX_ARTWORK_PIXELS = 4096 * 4096
# Songs outside the playlists can be many, so reading their tags may take several rounds.
LIBRARY_READ_SECONDS = 20


def track_artwork_preview(name: str) -> bytes | None:
    directory = state_store.STATE_DIR / ".track-artwork"
    if PREVIEW_NAME.fullmatch(name) and not directory.is_symlink():
        return read_jpeg(directory / name)
    return None


def cache_artwork_preview(audio: MediaFile, artwork: str) -> str | None:
    if artwork == "none":
        return None
    images = [image for image in audio.images or () if image.data]
    cover = next((image.data for image in images if image.type == ImageType.front), None)
    if cover is None and len(images) == 1 and images[0].type in (None, ImageType.other):
        cover = images[0].data
    if not cover or len(cover) > MAX_PROVIDER_COVER_BYTES:
        return None
    name = sha256(cover).hexdigest() + ".jpg"
    path = state_store.STATE_DIR / ".track-artwork" / name
    if path.parent.is_symlink() or path.is_symlink():
        return None
    if path.is_file():
        return name

    preview = BytesIO()
    try:
        with Image.open(BytesIO(cover), formats=("JPEG", "PNG", "WEBP")) as image:
            if image.width * image.height > MAX_ARTWORK_PIXELS:
                return None
            image.thumbnail(PREVIEW_SIZE)
            image.convert("RGB").save(preview, format="JPEG", quality=85)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
        return None
    path.parent.mkdir(parents=True, exist_ok=True)
    write_cover_jpeg(path, preview.getvalue())
    return name


def audio_metadata(path: Path) -> dict | None:
    try:
        audio = MediaFile(path)
        fields = {
            "duration_seconds": audio.length, "bitrate_bps": audio.bitrate, "sample_rate_hz": audio.samplerate,
            "bit_depth": audio.bitdepth, "channels": audio.channels,
        }
        tags = {}
        for field in TEXT_TAGS:
            value = getattr(audio, field)
            if isinstance(value, str) and value.strip():
                tags[field] = value.strip()[:500]
        for field in NUMBER_TAGS:
            value = getattr(audio, field)
            if type(value) is int and value > 0:
                tags[field] = value
        artwork, _ = tagged_artwork_details(audio)
        link = link_in(audio.mgfile.tags)
        metadata = {
            "codec": audio.format, "artwork": artwork, "tags": tags,
            **{name: value for name, value in fields.items()
               if type(value) in (int, float) and value > 0 and isfinite(value)},
            # The file can come from anywhere, and the page makes this a link.
            **({"source_url": link} if re.fullmatch(r"https?://[^\s]{1,2000}", link) else {}),
        }
    except (OSError, ValueError, KeyError, TypeError, MutagenError, UnreadableFileError):
        return None
    try:
        metadata["artwork_preview"] = cache_artwork_preview(audio, artwork)
    except (OSError, ValueError):
        # Keep the audio metadata and retry a failed cache write next time.
        pass
    return metadata


def is_current(saved: object, library_path: str, fingerprint: list[int]) -> bool:
    """Return whether the saved details still describe this file and its cover preview still exists."""
    metadata = saved.get("metadata") if isinstance(saved, dict) else None
    if not isinstance(metadata, dict) or saved.get("library_path") != library_path or saved.get("fingerprint") != fingerprint:
        return False
    if metadata.get("artwork") not in ("front", "thumbnail", "other"):
        return True
    preview = metadata.get("artwork_preview", "")
    return preview is None or (isinstance(preview, str) and PREVIEW_NAME.fullmatch(preview) is not None
                               and (state_store.STATE_DIR / ".track-artwork" / preview).is_file())


def publish_track_files(config_file: Path) -> None:
    directory = state_store.STATE_DIR
    directory.mkdir(parents=True, exist_ok=True)
    with (directory / ".track-files.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        _publish_track_files(config_file)


def _publish_track_files(config_file: Path) -> None:
    paths = set()
    for playlist in load_playlists(config_file):
        state = load_playlist_state(configured_playlist_id(playlist)) or {}
        for track in [*(state.get("resolved") or ()), *state.get("local_tracks", ())]:
            path = track.get("path")
            if isinstance(path, str) and path:
                paths.add(path)

    root = MEDIA_DIR.resolve()
    listed = {os.path.normpath(MEDIA_DIR / path) for path in paths}
    try:
        others = sorted({song["path"] for song in load_library_songs().values()
                         if os.path.normpath(MEDIA_DIR / song["path"]) not in listed})
    except (OSError, ValueError):
        others = []
    try:
        previous = load_track_file_report()
    except (OSError, ValueError):
        previous = {}
    report = {}
    previews = set()
    reading_ends = None
    for saved_path in [*sorted(paths), *others]:
        path = root / saved_path if not Path(saved_path).is_absolute() else Path(saved_path)
        try:
            resolved = path.resolve(strict=True)
            if not resolved.is_relative_to(root) or not path.suffix:
                continue
            stat = resolved.stat()
            if not S_ISREG(stat.st_mode):
                continue
            lyrics = [sidecar.suffix[1:] for sidecar in lyrics_sidecar_paths(path) if sidecar.is_file()]
        except (OSError, RuntimeError, ValueError):
            continue
        library_path = resolved.relative_to(root).as_posix()
        fingerprint = [stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns]
        cached = previous.get(saved_path)
        metadata = cached["metadata"] if is_current(cached, library_path, fingerprint) else None
        outside = saved_path not in paths
        if metadata is None and (not outside or reading_ends is None or time.monotonic() < reading_ends):
            if outside and reading_ends is None:
                reading_ends = time.monotonic() + LIBRARY_READ_SECONDS
            metadata = audio_metadata(resolved)
        if metadata and metadata.get("artwork_preview"):
            previews.add(metadata["artwork_preview"])
        report[saved_path] = {
            "format": path.suffix[1:].upper(), "lyrics": lyrics, "library_path": library_path,
            "size_bytes": stat.st_size,
            **({"fingerprint": fingerprint, "metadata": metadata} if metadata is not None else {}),
        }
    save_track_file_report(report)
    directory = state_store.STATE_DIR / ".track-artwork"
    if not directory.is_symlink():
        for path in directory.glob("*.jpg"):
            if PREVIEW_NAME.fullmatch(path.name) and path.name not in previews:
                path.unlink(missing_ok=True)
