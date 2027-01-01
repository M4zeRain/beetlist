"""Read and write the IDs of the playlist songs an audio file belongs to, and other tags of BeetList, in every format it accepts.

Other programs know SPOTIFY_TRACK_ID too, so it only holds IDs of Spotify. Those of other services have their own tag. A file can have both.
"""

import re
from pathlib import Path

from mutagen import File as MutagenFile
from mutagen.id3 import ID3, TXXX
from mutagen.mp4 import MP4Tags

from music_services import DEFAULT, of_song


NAME, OTHER_NAME = "SPOTIFY_TRACK_ID", "BEETLIST_TRACK_ID"
MP4_PREFIX = "----:com.apple.iTunes:"
# ID3v2.3 can't hold several values, so tag editors join them.
SEPARATORS = re.compile(r"[\s,;/\0]+")


def split_ids(*values: str) -> list[str]:
    """Return each ID once, in order."""
    return list(dict.fromkeys(part for value in values for part in SEPARATORS.split(value) if part))


def tag_values(tags, name: str) -> list[str]:
    if isinstance(tags, ID3):
        frame = tags.get("TSRC" if name == "ISRC" else f"TXXX:{name}")
        values = frame.text if frame else []
    elif isinstance(tags, MP4Tags):
        values = [bytes(value).decode("utf-8", "replace") for value in tags.get(MP4_PREFIX + name) or []]
    else:
        values = tags.get(name) or []
    return [str(value).strip() for value in ([values] if isinstance(values, str) else values)]


def ids_in(tags) -> list[str]:
    return split_ids(*tag_values(tags, NAME), *tag_values(tags, OTHER_NAME))


def id_tags(track_ids: list[str]) -> dict[str, list[str]]:
    """Return the tags for these IDs. One of them can be empty."""
    track_ids = split_ids(*track_ids)
    spotify = [track_id for track_id in track_ids if of_song(track_id).key == DEFAULT]
    return {NAME: spotify, OTHER_NAME: [track_id for track_id in track_ids if track_id not in spotify]}


def read_ids(path: str | Path) -> tuple[list[str], str]:
    """Return the track IDs, first those of Spotify, and the ISRC. A file that can't be read has none."""
    try:
        audio = MutagenFile(path)
        if audio is None or audio.tags is None:
            return [], ""
        return ids_in(audio.tags), next(iter(tag_values(audio.tags, "ISRC")), "")
    except Exception:
        return [], ""


def write_values(path: Path, tags: dict[str, list[str]]) -> None:
    """Replace these tags. One without values is removed."""
    audio = MutagenFile(path)
    if audio is None:
        raise ValueError(f"{path.name} can't be tagged.")
    if audio.tags is None:
        if not any(tags.values()):
            return
        audio.add_tags()
    changed = False
    for name, values in tags.items():
        key = f"TXXX:{name}" if isinstance(audio.tags, ID3) else MP4_PREFIX + name if isinstance(audio.tags, MP4Tags) else name
        if not values:
            if key not in audio.tags:
                continue
            del audio.tags[key]
        elif isinstance(audio.tags, ID3):
            audio.tags.setall(key, [TXXX(encoding=3, desc=name, text=values)])
        else:
            audio.tags[key] = [value.encode() for value in values] if isinstance(audio.tags, MP4Tags) else values
        changed = True
    if changed:
        audio.save()


def write_track_ids(path: Path, track_ids: list[str]) -> None:
    """Replace the track IDs, and leave the audio and all other tags alone."""
    tags = id_tags(track_ids)
    write_values(path, tags)
    if read_ids(path)[0] != [*tags[NAME], *tags[OTHER_NAME]]:
        raise ValueError(f"{path.name} doesn't keep its track IDs.")
