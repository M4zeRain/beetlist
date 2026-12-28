"""Read and write the lyrics of a song, beside its file and inside it."""

import re
import unicodedata
from datetime import timedelta
from pathlib import Path
from stat import S_IMODE

from mediafile import MediaFile
from mutagen import File as MutagenFile
from mutagen.id3 import ID3
from mutagen.mp4 import MP4Tags

import state_store
from audio_formats import AUDIO_EXTS, lyrics_sidecar_paths
from failure_backoff import now_utc, saved_time
from replacement_apply import write_file


LONGEST = 200_000
TIMED_LINE = re.compile(r"^[ \t]*\[\d{1,3}:\d{1,2}(?:[.:]\d{1,3}){0,2}\]", re.MULTILINE)
# Programs don't agree on one name. The first ones are for lyrics with times.
NAMES = ("SYNCEDLYRICS", "LYRICS", "UNSYNCEDLYRICS", "UNSYNCED LYRICS")
MP4_LYRICS, MP4_PREFIX = "\xa9lyr", "----:com.apple.iTunes:"
# How long the lyrics of a download wait until its song is in the library.
KEPT_FOR = timedelta(days=90)


class SharedLyrics(ValueError):
    """Another song has the same name, and so uses the same lyrics file."""


# Text


def is_synced(text: str) -> bool:
    return TIMED_LINE.search(text) is not None


def clean(text: object) -> str:
    """Return lyrics that can be saved, and nothing for what is none."""
    if not isinstance(text, str) or len(text) > LONGEST:
        return ""
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = "".join(sign for sign in text if sign in "\n\t" or unicodedata.category(sign) not in ("Cc", "Cs"))
    # A mark for the encoding can hide behind spaces, and the other way around.
    while (shorter := text.strip().strip("\ufeff")) != text:
        text = shorter
    return text


def decode(data: bytes, *, guess: bool = False) -> str:
    """Return the text of a lyrics file. Nothing for another encoding, unless a guess with replaced letters is good enough."""
    try:
        return clean(data.decode("utf-16" if data.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8"))
    except UnicodeDecodeError:
        return clean(data.decode("utf-8", "replace")) if guess else ""


# Beside the file


def shares_name(song: Path) -> bool:
    return song.parent.is_dir() and any(
        item != song and item.stem == song.stem and item.suffix.casefold() in AUDIO_EXTS for item in song.parent.iterdir())


def read_beside(song: Path) -> str | None:
    """Return the lyrics that players would use. The ones with times come first."""
    for file in lyrics_sidecar_paths(song):
        try:
            if file.is_file() and not file.is_symlink() and (text := decode(file.read_bytes())):
                return text
        except OSError:
            continue
    return None


def own_files(song: Path) -> list[Path]:
    files = [file for file in lyrics_sidecar_paths(song) if file.exists() or file.is_symlink()]
    if any(file.is_symlink() or not file.is_file() for file in files):
        raise ValueError(f"The lyrics of {song.name} are behind a link.")
    return files


def write_beside(song: Path, text: str) -> Path:
    synced, plain = lyrics_sidecar_paths(song)
    target = synced if is_synced(text) else plain
    others = [file for file in own_files(song) if file != target]
    write_file(target, lambda output: output.write((text + "\n").encode()), mode=S_IMODE(song.stat().st_mode) & 0o666, overwrite=True)
    for file in others:
        file.unlink(missing_ok=True)
    return target


def remove_beside(song: Path) -> None:
    files = own_files(song)
    if files and shares_name(song):
        raise SharedLyrics(song.name)
    for file in files:
        file.unlink(missing_ok=True)


# Inside the file


def names_in(tags) -> dict[str, list[str]]:
    """Return the tags with lyrics and their texts."""
    found = {}
    if isinstance(tags, ID3):
        for key, frame in tags.items():
            if key.startswith(("USLT", "SYLT")) or key.upper() in {"TXXX:" + name for name in NAMES}:
                text = getattr(frame, "text", "")
                # The lines of a SYLT frame have times, which the text of the others can have too.
                found[key] = [] if key.startswith("SYLT") else [text] if isinstance(text, str) else [str(value) for value in text]
    elif isinstance(tags, MP4Tags):
        for key, values in tags.items():
            if key == MP4_LYRICS or key.startswith(MP4_PREFIX) and key.removeprefix(MP4_PREFIX).upper() in NAMES:
                found[key] = [value.decode("utf-8", "replace") if isinstance(value, bytes) else str(value) for value in values]
    elif tags is not None:
        for key in dict.fromkeys(tags.keys()):
            if key.upper() in NAMES:
                found[key] = [str(value) for value in tags[key]]
    return found


def kind(text: str | None) -> str | None:
    return None if text is None else "synced" if is_synced(text) else "plain"


def kind_inside(tags) -> str | None:
    """Say which lyrics a file has, also if BeetList can't show them. A tag without any text is none."""
    if isinstance(tags, ID3) and any(key.startswith("SYLT") for key in tags):
        return "synced"
    return kind(inside(tags)) or ("plain" if any(value.strip() for values in names_in(tags).values() for value in values) else None)


def inside(tags) -> str | None:
    texts = [text for values in names_in(tags).values() for value in values if (text := clean(value))]
    return next((text for text in texts if is_synced(text)), texts[0] if texts else None)


def remove(tags) -> None:
    for key in names_in(tags):
        del tags[key]


def read_inside(song: Path) -> str | None:
    try:
        audio = MutagenFile(song)
        return inside(audio.tags) if audio is not None else None
    except Exception:
        return None


def has_any_inside(song: Path) -> bool:
    audio = MutagenFile(song)
    return audio is not None and kind_inside(audio.tags) is not None


def read_length(song: Path) -> float | None:
    """Return how long a song is, for formats that the file report can't describe."""
    try:
        return MutagenFile(song).info.length
    except Exception:
        return None


def write_inside(song: Path, text: str) -> None:
    """Replace the lyrics in a file. No text removes them."""
    audio = MediaFile(song)
    if audio.mgfile.tags is not None:
        remove(audio.mgfile.tags)
    if text:
        audio.lyrics = text
    audio.save()


# What was looked up without success


def searches_file() -> Path:
    return state_store.STATE_DIR / ".lyrics-searches.json"


def load_searches() -> dict[str, dict]:
    try:
        saved = state_store._read_json(searches_file())
    except (OSError, ValueError):
        saved = None
    return {key: row for key, row in saved.items() if isinstance(row, dict)} if isinstance(saved, dict) else {}


# Lyrics that a download brings


def downloads_file() -> Path:
    return state_store.STATE_DIR / ".lyrics-from-downloads.json"


def saved_downloads() -> dict[str, dict]:
    try:
        saved = state_store._read_json(downloads_file())
    except (OSError, ValueError):
        saved = None
    return {track_id: row for track_id, row in saved.items() if isinstance(row, dict) and clean(row.get("text"))
            and (at := saved_time(row.get("at"))) and now_utc() - at < KEPT_FOR} if isinstance(saved, dict) else {}


def from_download(track_id: str) -> str | None:
    return clean(saved_downloads().get(track_id, {}).get("text")) or None


def forget_download(track_id: str) -> None:
    saved = saved_downloads()
    if saved.pop(track_id, None) or downloads_file().is_file():
        state_store._write_json(downloads_file(), saved)


def fit_download(song: Path, track_id: str, settings) -> None:
    """Take the lyrics out of a download that must not have any, and keep them for the file beside the song."""
    if settings.leave_inside:
        return
    audio = MutagenFile(song)
    if audio is None or not names_in(audio.tags):
        return
    text = inside(audio.tags)
    if text and settings.beside and track_id:
        state_store._write_json(downloads_file(), {**saved_downloads(), track_id: {"text": text, "at": now_utc().isoformat()}})
    remove(audio.tags)
    audio.save()
