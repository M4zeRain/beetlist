from math import isfinite
from pathlib import Path
from stat import S_ISREG

from mediafile import MediaFile, UnreadableFileError
from mutagen import MutagenError

from audio_formats import lyrics_sidecar_paths
from library_artwork import tagged_artwork_details
from playlist_config import configured_playlist_id, load_playlists
from runtime_paths import MEDIA_DIR
from state_store import load_playlist_state, load_track_file_report, save_track_file_report


TEXT_TAGS = ("title", "artist", "album", "albumartist", "genre", "isrc", "mb_trackid", "mb_albumid")
NUMBER_TAGS = ("year", "track", "tracktotal", "disc", "disctotal")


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
        return {
            "codec": audio.format, "artwork": artwork, "tags": tags,
            **{name: value for name, value in fields.items()
               if type(value) in (int, float) and value > 0 and isfinite(value)},
        }
    except (OSError, ValueError, KeyError, TypeError, MutagenError, UnreadableFileError):
        return None


def publish_track_files(config_file: Path) -> None:
    paths = set()
    for playlist in load_playlists(config_file):
        state = load_playlist_state(configured_playlist_id(playlist)) or {}
        for track in state.get("resolved") or ():
            path = track.get("path")
            if isinstance(path, str) and path:
                paths.add(path)

    root = MEDIA_DIR.resolve()
    try:
        previous = load_track_file_report()
    except (OSError, ValueError):
        previous = {}
    report = {}
    for saved_path in sorted(paths):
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
        if (isinstance(cached, dict) and cached.get("library_path") == library_path
                and cached.get("fingerprint") == fingerprint and isinstance(cached.get("metadata"), dict)):
            metadata = cached["metadata"]
        else:
            metadata = audio_metadata(resolved)
        report[saved_path] = {
            "format": path.suffix[1:].upper(), "lyrics": lyrics, "library_path": library_path,
            "size_bytes": stat.st_size,
            **({"fingerprint": fingerprint, "metadata": metadata} if metadata is not None else {}),
        }
    save_track_file_report(report)
