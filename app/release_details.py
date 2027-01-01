"""Remember which release a staged file came from, because staging gives it the tags from the playlist."""

import re
from pathlib import Path

from mutagen.flac import FLAC

from soulseek_match import words
from state_store import _read_json, _write_json


ISRC = re.compile(r"[A-Z0-9]{12}")


def _codes(values: list[str]) -> list[str]:
    parts = (part.replace("-", "") for value in values for part in re.split(r"[;,/\s]+", value.upper()))
    return [part for part in parts if ISRC.fullmatch(part)]


def release_details(track: dict, audio: Path) -> dict:
    """Return the recording code and album of a FLAC where they differ from the track's."""
    tags, found = FLAC(audio), {}
    [expected, *_], received = _codes([track.get("isrc") or ""]) or [None], _codes(tags.get("isrc", []))
    if expected and received and expected not in received:
        found["isrc"] = {"expected": expected, "received": received[0]}
    album = track.get("album") or ""
    other = " ".join("".join(char if char.isprintable() else " " for char in next(iter(tags.get("album", [])), "")).split())[:200]
    if words(album) and words(other) and words(album) != words(other):
        found["album"] = {"expected": album, "received": other}
    return found


def isrc_warning(details: dict, service: str) -> str | None:
    if not (isrc := details.get("isrc")):
        return None
    return (f"Different recording code (ISRC): the file has {isrc['received']} and {service} has {isrc['expected']}. "
            "It can be another release of the same recording, or another recording.")


def _file(candidate: Path) -> Path:
    return candidate.with_suffix(".release.json")


def _signature(candidate: Path) -> list[int]:
    info = candidate.stat()
    return [info.st_size, info.st_mtime_ns]


def save(candidate: Path, details: dict, staged: Path | None = None) -> None:
    """Save the details beside a candidate, or beside the place where the staged file will become one."""
    if details:
        _write_json(_file(candidate), {"candidate_signature": _signature(staged or candidate), "details": details})
    else:
        _file(candidate).unlink(missing_ok=True)


def load(candidate: Path) -> dict:
    """Return the details of this file. A version that doesn't know them can leave those of an earlier file."""
    path = _file(candidate)
    try:
        saved = _read_json(path) if not path.is_symlink() else None
        details = saved["details"] if saved and saved["candidate_signature"] == _signature(candidate) else {}
    except (OSError, ValueError, KeyError, TypeError):
        return {}
    return details if isinstance(details, dict) else {}
