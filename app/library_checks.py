"""Measure the library's FLACs for signs of a lossy or vinyl source, one file at a time."""

import logging
import os
import re
import sqlite3
import threading
import time
from contextlib import closing
from datetime import timedelta
from hashlib import sha256
from pathlib import Path

import state_store
from audio_checks import Deadline, draw_spectrum, measure, vinyl_tag, warnings
from better_copies import UNREADABLE, require_settings_database, saved_rows
from failure_backoff import now_utc, saved_time
from playlist_config import open_settings
from rejected_audio import content_digest
from runtime_paths import MEDIA_DIR
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)
RESCAN_SECONDS = 3600
UNAVAILABLE_SECONDS = 300
SAVE_SECONDS = 60
UNREADABLE_RETRY = timedelta(days=1)
FINDING_ID = re.compile(r"[a-f0-9]{64}")
MEASUREMENTS = ("cutoff_hz", "content_up_to_hz")
# Raise this when the vinyl rule changes, so that earlier findings are read again.
TAG_RULE = 2
# Raise this when the cutoff rule changes, so that every file is measured again.
CUTOFF_RULE = 2
# Set after BeetList changes library files, so the results don't wait for the hourly look at the library.
rescan = threading.Event()


def is_enabled(config_file: Path) -> bool:
    return any(enabled for (enabled,) in saved_rows(config_file, "library_check_settings", "enabled"))


def save_enabled(config_file: Path, enabled: object) -> None:
    require_settings_database(config_file)
    if type(enabled) is not bool:
        raise TypeError("Invalid library check setting.")
    with open_settings(config_file, mode="rw") as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS library_check_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1), enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)))""")
        db.execute("INSERT OR REPLACE INTO library_check_settings VALUES (1, ?)", (enabled,))


def checks_root() -> Path:
    # The dashboard only mounts some state folders, and this is one of them.
    return state_store.STATE_DIR.parent / "audio-checks" / "library"


def results_readable() -> bool:
    """Return whether the dashboard was given the folder, which only some deployments do."""
    return checks_root().parent.is_dir()


def report_path() -> Path:
    return checks_root() / "report.json"


def load_report() -> dict:
    try:
        report = _read_json(report_path())
    except ValueError:
        report = None
    return report if isinstance(report, dict) and isinstance(report.get("files"), dict) else {}


def finding_id(file: str, digest: str) -> str:
    """Name a file together with its audio, so a decision about older audio can't apply."""
    return sha256(f"{file}\0{digest}".encode()).hexdigest()


def outdated_tag(row: dict) -> bool:
    return bool(row.get("vinyl_tag")) and row.get("tag_rule") != TAG_RULE


def row_warnings(row: dict) -> list[dict]:
    if row.get("error"):
        return []
    vinyl = None if outdated_tag(row) else row["vinyl_tag"]
    return warnings({"codec": "FLAC", "cutoff_hz": row["cutoff_hz"], "vinyl_tag": vinyl}, None)


def findings(report: dict) -> dict[str, dict]:
    """Return the files with a warning by their ID."""
    return {finding_id(file, row["digest"]): {**row, "file": file, "warnings": found}
            for file, row in report.get("files", {}).items() if (found := row_warnings(row))}


def spectrum_file(key: str) -> Path | None:
    path = checks_root() / f"{key}.png"
    return path if FINDING_ID.fullmatch(key) and path.is_file() and not path.is_symlink() else None


def library_flacs() -> dict[str, dict]:
    """Return the FLACs that beets knows, by their path inside the media folder."""
    database = Path(os.environ.get("BEETLIST_BEETS_DB") or Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db")
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as db:
        rows = db.execute("SELECT path, title, artist FROM items WHERE lower(format) = 'flac' ORDER BY id").fetchall()
    found = {}
    for path, title, artist in rows:
        full = Path(os.path.normpath(MEDIA_DIR / os.fsdecode(path))) if path else MEDIA_DIR
        if full != MEDIA_DIR and full.is_relative_to(MEDIA_DIR):
            found[full.relative_to(MEDIA_DIR).as_posix()] = {"title": title or full.stem, "artist": artist or ""}
    return found


def signature(path: Path) -> list[int] | None:
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError):
        return None
    return [info.st_size, info.st_mtime_ns]


def needs_check(row: dict, signed: list[int]) -> bool:
    """A disk can fail for a while, so a file that couldn't be read gets another try."""
    if row.get("signature") != signed:
        return True
    failed = saved_time(row.get("failed_at"))
    if failed is not None:
        return now_utc() >= failed + UNREADABLE_RETRY
    return bool(row.get("error")) or outdated_tag(row) or row.get("cutoff_rule") != CUTOFF_RULE


def save_report(report: dict) -> None:
    _write_json(report_path(), report)
    checks_root().chmod(0o755)
    report_path().chmod(0o644)
    current = findings(report)
    for picture in checks_root().glob("*.png"):
        if picture.stem not in current:
            picture.unlink(missing_ok=True)


def forget_replaced_files() -> None:
    """Drop findings about earlier audio. This doesn't measure anything, so it also runs while the check is off."""
    report = load_report()
    found = findings(report).values()
    try:
        present = {row["file"] for row in found if signature(MEDIA_DIR / row["file"])}
        gone = [row["file"] for row in found
                if row["file"] not in present or content_digest(MEDIA_DIR / row["file"]) != row["digest"]]
    except UNREADABLE as error:
        LOG.warning("Could not look for replaced files (%s)", type(error).__name__)
        return
    if not present or not gone:
        return
    for file in gone:
        del report["files"][file]
    save_report({**report, "total": report["total"] - len(gone), "checked": report["checked"] - len(gone)})


class LibraryCheck:
    """Walk through the library. Progress is saved at least once a minute, so a restart continues."""

    def __init__(self):
        self.files: dict[str, dict] = {}
        self.pending: dict[str, dict] = {}
        self.next_listing = 0.0
        self.saved_at = 0.0

    def check_next_file(self, config_file: Path) -> bool:
        if not is_enabled(config_file):
            if self.pending:
                self.save()
            self.files, self.pending, self.next_listing = {}, {}, 0.0
            if rescan.is_set():
                rescan.clear()
                forget_replaced_files()
            return False
        if rescan.is_set() or time.monotonic() >= self.next_listing:
            rescan.clear()
            self.list_files()
        if not self.pending:
            return False
        file = next(iter(self.pending))
        found = self.check(file, self.pending.pop(file))
        if found or not self.pending or time.monotonic() - self.saved_at >= SAVE_SECONDS:
            self.save()
        return True

    def list_files(self) -> None:
        self.pending, self.next_listing = {}, time.monotonic() + UNAVAILABLE_SECONDS
        try:
            tracks = library_flacs()
            present = {file: signed for file in tracks if (signed := signature(MEDIA_DIR / file))}
        except (OSError, sqlite3.Error) as error:
            LOG.warning("The library check waits, because the library can't be read (%s)", type(error).__name__)
            return
        if tracks and not present:
            LOG.warning("The library check waits, because none of the library's files are there")
            return
        self.next_listing = time.monotonic() + RESCAN_SECONDS
        known = load_report().get("files", {}) | self.files
        self.files = {file: {**known[file], **tracks[file]} for file in present if file in known}
        waiting = [file for file in present if file not in self.files or needs_check(self.files[file], present[file])]
        # A new rule can queue the whole library, so new and changed files go first.
        waiting.sort(key=lambda file: self.files.get(file, {}).get("signature") == present[file])
        self.pending = {file: tracks[file] for file in waiting}
        self.save()

    def check(self, file: str, track: dict) -> bool:
        """Measure one file and return whether it has a warning."""
        path, known = MEDIA_DIR / file, self.files.get(file, {})
        signed = signature(path)
        if signed is None:
            self.files.pop(file, None)
            return False
        row = {**track, "signature": signed}
        try:
            row["digest"] = content_digest(path)
            if known.get("digest") == row["digest"] and not known.get("error") and known.get("cutoff_rule") == CUTOFF_RULE:
                measured = {**known, "vinyl_tag": vinyl_tag(path)}
            else:
                measured = measure(path)
                # With the levels, a later rule can be tried on the whole library without measuring it again.
                measured["levels"] = list((measured["bands"] or {}).values())
            row.update({name: measured[name] for name in (*MEASUREMENTS, "levels", "vinyl_tag")},
                       tag_rule=TAG_RULE, cutoff_rule=CUTOFF_RULE)
        except UNREADABLE as error:
            LOG.warning("Could not check a library file (%s)", type(error).__name__)
            same_audio = known.get("digest") == row["digest"] if "digest" in row else known.get("signature") == signed
            if known and not known.get("error") and same_audio:
                row = {**known, **row}
            else:
                row["error"] = True
            row["failed_at"] = now_utc().isoformat()
        self.files[file] = row
        if not row_warnings(row):
            return False
        picture = checks_root() / f"{finding_id(file, row['digest'])}.png"
        if not picture.is_file():
            try:
                draw_spectrum(path, picture, Deadline())
                picture.chmod(0o644)
            except UNREADABLE as error:
                LOG.warning("Could not draw the spectrum of a library file (%s)", type(error).__name__)
                picture.unlink(missing_ok=True)
        return True

    def save(self) -> None:
        waiting = sum(file not in self.files for file in self.pending)
        report = {"generated_at": now_utc().isoformat(), "total": len(self.files) + waiting,
                  "checked": len(self.files) + waiting - len(self.pending), "complete": not self.pending, "files": self.files}
        save_report(report)
        self.saved_at = time.monotonic()
