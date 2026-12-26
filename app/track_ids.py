"""Read and write the Spotify track IDs an audio file belongs to, and the link it came from, in every format BeetList accepts."""

import re
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen.id3 import ID3, TXXX
from mutagen.mp4 import MP4Tags


NAME = "SPOTIFY_TRACK_ID"
LINK_NAME = "BEETLIST_SOURCE_URL"
MP4_PREFIX = "----:com.apple.iTunes:"
# ID3v2.3 can't hold several values, so tag editors join them.
SEPARATORS = re.compile(r"[\s,;/\0]+")


def split_ids(*values: str) -> list[str]:
    """Return each ID once, in order."""
    return list(dict.fromkeys(part for value in values for part in SEPARATORS.split(value) if part))


def _values(tags, name: str) -> list[str]:
    if isinstance(tags, ID3):
        frame = tags.get("TSRC" if name == "ISRC" else f"TXXX:{name}")
        values = frame.text if frame else []
    elif isinstance(tags, MP4Tags):
        values = [bytes(value).decode("utf-8", "replace") for value in tags.get(MP4_PREFIX + name) or []]
    else:
        values = tags.get(name) or []
    return [str(value).strip() for value in ([values] if isinstance(values, str) else values)]


def read_ids(path: str | Path) -> tuple[list[str], str]:
    """Return the Spotify track IDs and the ISRC. A file that can't be read has none."""
    try:
        audio = MutagenFile(path)
        if audio is None or audio.tags is None:
            return [], ""
        return split_ids(*_values(audio.tags, NAME)), next(iter(_values(audio.tags, "ISRC")), "")
    except Exception:
        return [], ""


def link_in(tags) -> str:
    """Return the web address that BeetList saved in these tags."""
    return next(iter(_values(tags, LINK_NAME)), "") if tags is not None else ""


def read_link(path: Path) -> str:
    audio = MutagenFile(path)
    return link_in(audio.tags) if audio is not None else ""


def _write_values(path: Path, name: str, values: list[str]) -> None:
    audio = MutagenFile(path)
    if audio is None:
        raise ValueError(f"{path.name} can't be tagged.")
    if audio.tags is None:
        if not values:
            return
        audio.add_tags()
    key = f"TXXX:{name}" if isinstance(audio.tags, ID3) else MP4_PREFIX + name if isinstance(audio.tags, MP4Tags) else name
    if not values:
        if key not in audio.tags:
            return
        del audio.tags[key]
    elif isinstance(audio.tags, ID3):
        audio.tags.setall(key, [TXXX(encoding=3, desc=name, text=values)])
    else:
        audio.tags[key] = [value.encode() for value in values] if isinstance(audio.tags, MP4Tags) else values
    audio.save()


def write_link(path: Path, link: str) -> None:
    _write_values(path, LINK_NAME, [link])


def write_track_ids(path: Path, track_ids: list[str]) -> None:
    """Replace the Spotify track IDs, and leave the audio and all other tags alone."""
    track_ids = split_ids(*track_ids)
    _write_values(path, NAME, track_ids)
    if read_ids(path)[0] != track_ids:
        raise ValueError(f"{path.name} doesn't keep its track IDs.")
