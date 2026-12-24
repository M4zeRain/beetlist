"""Remember which FLACs should be replaced by a better copy, and compare the files that turn up."""

import re
import subprocess
from pathlib import Path

from mediafile import UnreadableFileError
from mutagen import MutagenError

import rejected_audio
from audio_checks import fingerprint, measure, similarity, warnings
from failure_backoff import now_utc
from playlist_config import is_settings_database, open_settings


UNREADABLE = (OSError, ValueError, subprocess.SubprocessError, MutagenError, UnreadableFileError)


def saved_rows(config_file: Path, table: str, columns: str) -> list[tuple]:
    if not is_settings_database(config_file):
        return []
    with open_settings(config_file) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            return []
        return db.execute(f"SELECT {columns} FROM {table}").fetchall()


def saved_marks(config_file: Path) -> dict[str, tuple[Path, str]]:
    """Return each marked track's file and the checksum of its audio."""
    return {track_id: (Path(path), digest)
            for track_id, path, digest in saved_rows(config_file, "better_copy_marks", "track_id, path, digest")}


def accepted_copies(config_file: Path) -> dict[str, str]:
    """Return the files that are fine as they are, with the checksum of their audio."""
    return dict(saved_rows(config_file, "accepted_copies", "path, digest"))


def require_settings_database(config_file: Path) -> None:
    if not is_settings_database(config_file):
        raise ValueError("Looking for better copies needs the settings database.")


def mark(config_file: Path, track_id: str, path: Path, digest: str) -> None:
    require_settings_database(config_file)
    if not re.fullmatch(r"[A-Za-z0-9]{22}", track_id) or path.suffix.casefold() != ".flac" or not digest:
        raise ValueError("Only the FLAC of a saved track can be marked.")
    reset(config_file, path)
    with open_settings(config_file, mode="rw") as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS better_copy_marks (
            track_id TEXT PRIMARY KEY, path TEXT NOT NULL, digest TEXT NOT NULL, marked_at TEXT NOT NULL)""")
        db.execute("INSERT OR REPLACE INTO better_copy_marks VALUES (?, ?, ?, ?)",
                   (track_id, str(path), digest, now_utc().isoformat()))


def unmark(config_file: Path, track_id: str) -> None:
    if track_id in saved_marks(config_file):
        with open_settings(config_file, mode="rw") as db, db:
            db.execute("DELETE FROM better_copy_marks WHERE track_id = ?", (track_id,))


def accept(config_file: Path, path: Path, digest: str, *, track_id: str | None = None) -> None:
    """Stop looking, and remember that this file is fine while it holds the same audio."""
    require_settings_database(config_file)
    if track_id:
        unmark(config_file, track_id)
    with open_settings(config_file, mode="rw") as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS accepted_copies (path TEXT PRIMARY KEY, digest TEXT NOT NULL)")
        db.execute("INSERT OR REPLACE INTO accepted_copies VALUES (?, ?)", (str(path), digest))


def reset(config_file: Path, path: Path, *, track_id: str | None = None) -> None:
    """Forget what was decided about a file."""
    if track_id:
        unmark(config_file, track_id)
    if str(path) in accepted_copies(config_file):
        with open_settings(config_file, mode="rw") as db, db:
            db.execute("DELETE FROM accepted_copies WHERE path = ?", (str(path),))


def is_marked(path: Path, saved: tuple[Path, str] | None) -> bool:
    """New tags or artwork don't end a mark, but other audio does."""
    if saved is None or saved[0] != path:
        return False
    try:
        return rejected_audio.content_digest(path) == saved[1]
    except UNREADABLE:
        return False


def compare_copy(current: Path, candidate: Path, *, from_soulseek: bool = False) -> str | None:
    """Return why a file is no better than the current copy, or None if it is."""
    if rejected_audio.content_digest(current) == rejected_audio.content_digest(candidate):
        return "same"
    alike = similarity(fingerprint(current), fingerprint(candidate))
    found = {warning["code"] for warning in warnings(measure(candidate, release_format=from_soulseek), alike)}
    for reason in ("different", "transcode", "vinyl"):
        if reason in found:
            return reason
    # Nobody knows where the current copy came from, and somebody wants it replaced, so every sign counts.
    return None if warnings(measure(current, release_format=True), None) else "no_gain"
