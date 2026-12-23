"""Remember audio an operator rejected, so the same recording isn't offered for that track again."""

import logging
import re
import subprocess
from pathlib import Path

from mutagen import MutagenError
from mutagen.flac import FLAC

import state_store
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)
HISTORY_LIMIT = 50


def content_digest(path: Path) -> str:
    """Identify the audio itself, so new tags or artwork don't change the result."""
    if path.suffix.casefold() == ".flac":
        checksum = FLAC(path).info.md5_signature
        if checksum:
            return f"flac:{checksum:032x}"
    output = subprocess.run(
        ["ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", "-i", f"file:{path}",
         "-map", "0:a:0", "-c", "copy", "-f", "md5", "pipe:1"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=60, text=True,
    ).stdout
    match = re.fullmatch(r"MD5=([a-f0-9]{32})", output.strip())
    if match is None:
        raise ValueError("FFmpeg did not report an audio checksum.")
    return f"packets:{match[1]}"


def record_path(track_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9]{22}", track_id):
        raise ValueError("Invalid source track ID.")
    return state_store.STATE_DIR.parent / "rejected-audio" / f"{track_id}.json"


def rejected_digests(track_id: str) -> list[str]:
    return (_read_json(record_path(track_id)) or {}).get("digests", [])


def remember(track_id: str, path: Path) -> None:
    digest = content_digest(path)
    others = [known for known in rejected_digests(track_id) if known != digest]
    _write_json(record_path(track_id), {"digests": [*others, digest][-HISTORY_LIMIT:]})


def is_rejected(track_id: str, path: Path) -> bool:
    known = rejected_digests(track_id)
    return bool(known) and content_digest(path) in known


def remember_or_warn(track_id: str, path: Path) -> None:
    """Unreadable audio can't be recognized again, but the operator still wants it gone."""
    try:
        remember(track_id, path)
    except (ValueError, FileNotFoundError, subprocess.SubprocessError, MutagenError):
        LOG.warning("Could not identify the rejected audio for %s. It might be offered again.", track_id)
