"""Remember which FLACs should be replaced by a better copy, and compare the files that turn up."""

import subprocess
from datetime import datetime
from pathlib import Path
from typing import NamedTuple

from mediafile import UnreadableFileError
from mutagen import MutagenError

from music_services import TRACK_ID
import rejected_audio
import state_store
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


# The monitor renames files but may only read the settings, so it notes their new names in its own folder.
def renamed_files() -> dict[str, dict]:
    try:
        saved = state_store._read_json(state_store.STATE_DIR / ".renamed-files.json")
    except (OSError, ValueError):
        saved = None
    return saved if isinstance(saved, dict) else {}


def present_name(path: str, digest: str, renamed: dict[str, dict]) -> str:
    """Return the present name of a file with this audio. Another file can have its old name by now."""
    seen = set()
    while path not in seen and renamed.get(path, {}).get("digest") == digest:
        seen.add(path)
        path = renamed[path]["path"]
    return path


def follow_file(config_file: Path, old: Path, new: Path) -> None:
    """Keep what was decided about a file that gets another name."""
    if old not in {path for path, _ in saved_marks(config_file).values()} and str(old) not in accepted_copies(config_file):
        return
    renamed = renamed_files()
    renamed.pop(str(new), None)
    state_store._write_json(state_store.STATE_DIR / ".renamed-files.json",
                            {**renamed, str(old): {"path": str(new), "digest": rejected_audio.content_digest(old)}})


def saved_marks(config_file: Path) -> dict[str, tuple[Path, str]]:
    """Return each marked track's file and the checksum of its audio."""
    renamed = renamed_files()
    return {track_id: (Path(present_name(path, digest, renamed)), digest)
            for track_id, path, digest in saved_rows(config_file, "better_copy_marks", "track_id, path, digest")}


def mark_times(config_file: Path) -> dict[tuple[str, Path], datetime]:
    """Return when each mark was made, by track and file."""
    renamed = renamed_files()
    return {(track_id, Path(present_name(path, digest, renamed))): datetime.fromisoformat(marked_at)
            for track_id, path, digest, marked_at in saved_rows(config_file, "better_copy_marks", "track_id, path, digest, marked_at")}


def accepted_copies(config_file: Path) -> dict[str, str]:
    """Return the files that are fine as they are, with the checksum of their audio."""
    renamed = renamed_files()
    return {present_name(path, digest, renamed): digest for path, digest in saved_rows(config_file, "accepted_copies", "path, digest")}


def accepted_rows(config_file: Path, paths: set[str]) -> list[tuple[str]]:
    """Return the names under which these files were accepted."""
    renamed = renamed_files()
    return [(path,) for path, digest in saved_rows(config_file, "accepted_copies", "path, digest") if {path, present_name(path, digest, renamed)} & paths]


def review_refused(config_file: Path) -> bool:
    """Whether the operator wants to judge the best file when none is clearly better."""
    return any(enabled for (enabled,) in saved_rows(config_file, "better_copy_settings", "review_refused"))


def save_review_refused(config_file: Path, enabled: object) -> None:
    require_settings_database(config_file)
    if type(enabled) is not bool:
        raise TypeError("Invalid better copy setting.")
    with open_settings(config_file, mode="rw") as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS better_copy_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1), review_refused INTEGER NOT NULL CHECK (review_refused IN (0, 1)))""")
        db.execute("INSERT OR REPLACE INTO better_copy_settings VALUES (1, ?)", (enabled,))


def require_settings_database(config_file: Path) -> None:
    if not is_settings_database(config_file):
        raise ValueError("Looking for better copies needs the settings database.")


def mark(config_file: Path, track_id: str, path: Path, digest: str) -> None:
    require_settings_database(config_file)
    if not TRACK_ID.fullmatch(track_id) or path.suffix.casefold() != ".flac" or not digest:
        raise ValueError("Only the FLAC of a saved track can be marked.")
    reset(config_file, path)
    with open_settings(config_file, mode="rw") as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS better_copy_marks (
            track_id TEXT PRIMARY KEY, path TEXT NOT NULL, digest TEXT NOT NULL, marked_at TEXT NOT NULL)""")
        db.execute("INSERT OR REPLACE INTO better_copy_marks VALUES (?, ?, ?, ?)",
                   (track_id, str(path), digest, now_utc().isoformat()))


def unmark(config_file: Path, track_id: str, path: Path | None = None) -> None:
    """Forget a track's mark, or only the one for this file. A track can have another file in another playlist."""
    marked = saved_marks(config_file).get(track_id)
    if marked is not None and path in (None, marked[0]):
        with open_settings(config_file, mode="rw") as db, db:
            db.execute("DELETE FROM better_copy_marks WHERE track_id = ?", (track_id,))


def accept(config_file: Path, path: Path, digest: str, *, track_id: str | None = None) -> None:
    """Stop looking, and remember that this file is fine while it holds the same audio."""
    require_settings_database(config_file)
    if track_id:
        unmark(config_file, track_id, path)
    with open_settings(config_file, mode="rw") as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS accepted_copies (path TEXT PRIMARY KEY, digest TEXT NOT NULL)")
        db.execute("INSERT OR REPLACE INTO accepted_copies VALUES (?, ?)", (str(path), digest))


def reset(config_file: Path, path: Path, *, track_id: str | None = None) -> None:
    """Forget what was decided about a file."""
    if track_id:
        unmark(config_file, track_id, path)
    if accepted := accepted_rows(config_file, {str(path)}):
        with open_settings(config_file, mode="rw") as db, db:
            db.executemany("DELETE FROM accepted_copies WHERE path = ?", accepted)


def forget_files(config_file: Path, paths: set[Path]) -> None:
    """Forget what was decided about files that leave the library."""
    marks = [track_id for track_id, (path, _) in saved_marks(config_file).items() if path in paths]
    accepted = accepted_rows(config_file, set(map(str, paths)))
    if marks or accepted:
        with open_settings(config_file, mode="rw") as db, db:
            if marks:
                db.executemany("DELETE FROM better_copy_marks WHERE track_id = ?", [(name,) for name in marks])
            if accepted:
                db.executemany("DELETE FROM accepted_copies WHERE path = ?", accepted)


def is_marked(path: Path, saved: tuple[Path, str] | None) -> bool:
    """New tags or artwork don't end a mark, but other audio does."""
    if saved is None or saved[0] != path:
        return False
    try:
        return rejected_audio.content_digest(path) == saved[1]
    except UNREADABLE:
        return False


class Verdict(NamedTuple):
    # Why the file is no better than the current copy, or None if it is.
    reason: str | None
    # How much a refused file deserves to be heard, or None if it doesn't.
    rank: tuple[float, ...] | None = None


def compare_copy(current: Path, candidate: Path, *, from_soulseek: bool = False) -> Verdict:
    if rejected_audio.content_digest(current) == rejected_audio.content_digest(candidate):
        return Verdict("same")
    alike = similarity(fingerprint(current), fingerprint(candidate))
    measured = measure(candidate, release_format=from_soulseek)
    found = {warning["code"] for warning in warnings(measured, alike)}
    # The current copy can be the wrong recording, so other audio is the most interesting.
    if found == {"different"}:
        return Verdict("different", (2, alike))
    # Nobody knows where the current copy came from, and somebody wants it replaced, so every sign counts.
    own = measure(current, release_format=True)
    if not found:
        return Verdict(None if warnings(own, None) else "no_gain")
    reaches, own_reach = measured["content_up_to_hz"] or 0, own["content_up_to_hz"] or 0
    reason = next(code for code in ("different", "transcode", "vinyl") if code in found)
    return Verdict(reason, (1, reaches) if reaches > own_reach else None)
