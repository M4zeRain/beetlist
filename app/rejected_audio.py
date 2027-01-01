"""Remember audio an operator rejected, so the same recording isn't offered for that track again."""

import logging
import re
import subprocess
from pathlib import Path

from mutagen import MutagenError
from mutagen.flac import FLAC

from music_services import TRACK_ID
import state_store
from snapshot_requests import queued_forget_requests
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)
HISTORY_LIMIT = 50


def content_digest(path: Path) -> str:
    """Identify the audio itself, so new tags or artwork don't change the result."""
    if path.suffix.casefold() == ".flac":
        checksum = FLAC(path).info.md5_signature
        if checksum:
            return f"flac:{checksum:032x}"
    return packet_digest(path)


def packet_digest(path: Path) -> str:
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
    if not TRACK_ID.fullmatch(track_id):
        raise ValueError("Invalid source track ID.")
    return state_store.STATE_DIR.parent / "rejected-audio" / f"{track_id}.json"


def rejected_digests(track_id: str) -> list[str]:
    return (_read_json(record_path(track_id)) or {}).get("digests", [])


def rejected_sources(track_id: str) -> set[str]:
    return set((_read_json(record_path(track_id)) or {}).get("sources", []))


def remember_values(track_id: str, key: str, values: list[str]) -> None:
    record = _read_json(record_path(track_id)) or {}
    others = [known for known in record.get(key, []) if known not in values]
    _write_json(record_path(track_id), {**record, key: [*others, *values][-HISTORY_LIMIT:]})


def remember(track_id: str, path: Path, *, sources: set[str] = frozenset()) -> None:
    # Save the sources first, because they help even when the audio can't be identified.
    if sources:
        remember_values(track_id, "sources", sorted(sources))
    remember_values(track_id, "digests", [content_digest(path)])


def forget_requested() -> None:
    """Allow the files again that an operator wants to hear after all."""
    for track_id, request in queued_forget_requests():
        try:
            record_path(track_id).unlink(missing_ok=True)
            request.unlink(missing_ok=True)
        except OSError:
            LOG.exception("Could not allow the refused files for %s again", track_id)


def is_rejected(track_id: str, path: Path) -> bool:
    known = rejected_digests(track_id)
    return bool(known) and content_digest(path) in known


def remember_or_warn(track_id: str, path: Path, *, sources: set[str] = frozenset()) -> None:
    """Unreadable audio can't be recognized again, but the operator still wants it gone."""
    try:
        remember(track_id, path, sources=sources)
    except (ValueError, FileNotFoundError, subprocess.SubprocessError, MutagenError):
        LOG.warning("Could not identify the rejected audio for %s. It might be offered again.", track_id)
