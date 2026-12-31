"""Turn a lossless download into an Opus file for a lossy playlist."""

import base64
import logging
import subprocess
from pathlib import Path

from mutagen import MutagenError
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

from song_source import read_source, write_source


LOG = logging.getLogger(__name__)
BITRATE = "160k"
LENGTH_TOLERANCE_SECONDS = 0.5
CONVERTED = " (converted)"
PROBLEMS = (OSError, ValueError, MutagenError, subprocess.SubprocessError)


def make_copy(audio: Path, copy: Path) -> None:
    """Write an Opus copy of a FLAC with its tags, lyrics and pictures. Without a complete copy, nothing is left of it."""
    try:
        subprocess.run(
            ["nice", "-n", "15", "ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file,pipe", "-i", f"file:{audio}",
             "-map", "0:a:0", "-map_metadata", "-1", "-c:a", "libopus", "-b:a", BITRATE, "-f", "ogg", f"file:{copy}"],
            check=True, capture_output=True, timeout=600)
        original, opus = FLAC(audio), OggOpus(copy)
        if abs(original.info.length - opus.info.length) > LENGTH_TOLERANCE_SECONDS:
            raise ValueError("The converted file has another length.")
        for name in {name.casefold() for name, _ in original.tags or ()} - {"encoder"}:
            opus[name] = original[name]
        if original.pictures:
            opus["metadata_block_picture"] = [base64.b64encode(picture.write()).decode("ascii") for picture in original.pictures]
        opus.save()
        if source := read_source(audio):
            write_source(copy, f"{source['name']}{CONVERTED}", source.get("url", ""), source.get("date"))
    except BaseException:
        copy.unlink(missing_ok=True)
        raise


def is_converted(audio: Path) -> bool:
    try:
        return audio.suffix.casefold() == ".opus" and (read_source(audio) or {}).get("name", "").endswith(CONVERTED)
    except PROBLEMS:
        return False


def replace_with_lossy(audio: Path) -> Path:
    """Replace a downloaded FLAC with an Opus copy and return that. If that fails, the FLAC stays, so that the song isn't missing."""
    if audio.suffix.casefold() != ".flac":
        return audio
    copy = audio.with_suffix(".opus")
    try:
        make_copy(audio, copy)
    except PROBLEMS as error:
        LOG.warning("Could not convert %s to Opus, so it stays lossless (%s)", audio.name, type(error).__name__)
        return audio
    audio.unlink()
    return copy
