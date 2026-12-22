"""Apply a reviewed candidate while preserving the original and the beets item ID."""

import os
import shutil
import sqlite3
from contextlib import closing
from hashlib import file_digest
from pathlib import Path
from stat import S_IMODE
from tempfile import NamedTemporaryFile

from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

import state_store
from runtime_paths import MEDIA_DIR, PLAYLIST_DIR


class ReplacementIndexError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def audio_digest(path: Path) -> str:
    with path.open("rb") as audio:
        return file_digest(audio, "sha256").hexdigest()


def write_file(path: Path, writer, *, mode: int, overwrite: bool) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=".beetlist-replacement-", delete=False) as pending:
        temporary = Path(pending.name)
        try:
            writer(pending)
            pending.flush()
            os.fsync(pending.fileno())
            temporary.chmod(mode)
            if overwrite:
                temporary.replace(path)
            else:
                path.hardlink_to(temporary)
        finally:
            temporary.unlink(missing_ok=True)


def copy_audio(source: Path, destination: Path, *, mode: int, overwrite: bool = False) -> None:
    def write(output):
        with source.open("rb") as original:
            shutil.copyfileobj(original, output)

    write_file(destination, write, mode=mode, overwrite=overwrite)


def playlist_updates(original: Path, target: Path, track_id: str) -> tuple[dict, dict]:
    states, exports = {}, {}
    referenced = False
    for path in state_store.STATE_DIR.glob("*.json"):
        if path.name.startswith("."):
            continue
        saved = state_store._read_json(path) or {}
        matches = [row for row in saved.get("resolved", []) if row.get("path") in (str(original), str(target))]
        local_matches = [row for row in saved.get("local_tracks", []) if row.get("path") in (str(original), str(target))]
        if not matches and not local_matches:
            continue
        if any(row.get("spotify_track_id") != track_id for row in matches):
            raise ValueError("A different source track also uses this library path.")
        referenced = referenced or bool(matches)
        if original == target:
            continue
        if path.is_symlink():
            raise ValueError("Saved playlist state is a symbolic link.")
        export = Path(saved["m3u_path"])
        if export.parent != PLAYLIST_DIR or export.resolve() != export or not export.is_file():
            raise ValueError("A saved playlist export is unavailable.")
        old_line = os.path.relpath(original, export.parent)
        new_line = os.path.relpath(target, export.parent)
        lines = export.read_text(encoding="utf-8").splitlines(keepends=True)
        changed = []
        references = 0
        for line in lines:
            entry = line.rstrip("\r\n")
            if entry in (old_line, str(original)):
                replacement = str(target) if entry == str(original) else new_line
                line = replacement + line[len(entry):]
                references += 1
            elif entry in (new_line, str(target)):
                references += 1
            changed.append(line)
        if references != len(matches) + len(local_matches):
            raise ValueError("A playlist export differs from its saved tracks.")
        updated = "".join(changed)
        if updated != "".join(lines):
            exports[export] = updated.encode()
        for row in [*matches, *local_matches]:
            row["path"] = str(target)
        for entry_id, known_path in saved.get("local_last_seen", {}).items():
            if known_path == str(original):
                saved["local_last_seen"][entry_id] = str(target)
        history = saved.get("resolved_history", {})
        if str(original) in history:
            previous = history.pop(str(original))
            current = history.setdefault(str(target), previous)
            if current is not previous:
                current.setdefault("memberships", {}).update(previous.get("memberships", {}))
        states[path] = saved
    if not referenced:
        raise ValueError("The reviewed copy is no longer referenced by a saved playlist.")
    return states, exports


def apply_candidate(candidate: Path, original: Path, archive: Path, track_id: str, approved_digest: str) -> Path:
    suffix = candidate.suffix
    target = original if suffix == original.suffix.lower() else original.with_suffix(suffix)
    for path in {original, target, archive}:
        if path.resolve() != path or path.is_symlink():
            raise ValueError("A replacement path is a symbolic link.")
    if not original.is_relative_to(MEDIA_DIR) or ".." in original.parts or not target.parent.is_dir():
        raise ValueError("The original is outside the configured media directory.")
    if audio_digest(candidate) != approved_digest:
        raise ValueError("The review candidate changed after approval.")

    audio = FLAC(candidate) if suffix == ".flac" else OggOpus(candidate)
    if audio.get("spotify_track_id") != [track_id] or not audio.info.length > 0:
        raise ValueError("The candidate does not match the reviewed track.")
    fmt = "FLAC" if suffix == ".flac" else "Opus"
    rate = audio.info.sample_rate if suffix == ".flac" else 48000
    bits = audio.info.bits_per_sample if suffix == ".flac" else 0
    bitrate = round(candidate.stat().st_size * 8 / audio.info.length)

    database = Path(os.environ.get("BEETLIST_BEETS_DB") or Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db")
    states, exports = playlist_updates(original, target, track_id)
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db:
        with db:
            db.execute("BEGIN IMMEDIATE")
            rows = db.execute(
                "SELECT id, path FROM items WHERE CAST(path AS BLOB) IN (?, ?, ?, ?)",
                tuple(os.fsencode(path) for path in (original, target, original.relative_to(MEDIA_DIR), target.relative_to(MEDIA_DIR))),
            ).fetchall()
            if not rows:
                raise ReplacementIndexError("index_missing", "No beets item points to the approved library path.")
            if len(rows) != 1:
                raise ReplacementIndexError("index_ambiguous", "Multiple beets items use the original or replacement path.")
            item_id, stored_path = rows[0]
            indexed_path = Path(os.fsdecode(stored_path))
            if not archive.exists() and MEDIA_DIR / indexed_path != original:
                raise ReplacementIndexError("indexed_destination", "A beets item already uses the replacement path.")

            if not archive.exists():
                if target != original and target.exists():
                    raise ValueError("The replacement path is already occupied.")
                copy_audio(original, archive, mode=S_IMODE(original.stat().st_mode))
            old_digest = audio_digest(archive)
            if original.exists() and audio_digest(original) not in (
                (old_digest, approved_digest) if target == original else (old_digest,)
            ):
                raise ValueError("The current file changed after the original was archived.")
            if target != original and target.exists() and audio_digest(target) != approved_digest:
                raise ValueError("The replacement path is already occupied.")
            if target == original or not target.exists():
                if not target.exists() or audio_digest(target) != approved_digest:
                    copy_audio(candidate, target, mode=S_IMODE(archive.stat().st_mode), overwrite=target == original)

            new_path = stored_path
            if target != original:
                target_path = target if indexed_path.is_absolute() else target.relative_to(MEDIA_DIR)
                new_path = str(target_path) if isinstance(stored_path, str) else os.fsencode(target_path)
            db.execute(
                "UPDATE items SET path=?, format=?, length=?, bitrate=?, bitdepth=?, samplerate=?, channels=?, mtime=? WHERE id=?",
                (new_path, fmt, audio.info.length, bitrate, bits, rate, audio.info.channels, target.stat().st_mtime, item_id),
            )

    for path, data in exports.items():
        write_file(path, lambda output: output.write(data), mode=S_IMODE(path.stat().st_mode), overwrite=True)
    for path, data in states.items():
        state_store._write_json(path, data)
    if target != original and original.exists():
        if audio_digest(original) != old_digest:
            raise ValueError("The old file changed during replacement.")
        original.unlink()
    return target
