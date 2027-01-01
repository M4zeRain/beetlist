"""Apply a reviewed candidate while preserving the original and the beets item ID."""

import os
import shutil
import sqlite3
import threading
import time
from contextlib import closing
from hashlib import file_digest
from pathlib import Path
from stat import S_IMODE
from tempfile import NamedTemporaryFile, TemporaryDirectory

from mediafile import MediaFile
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

import state_store
from runtime_paths import MEDIA_DIR, PLAYLIST_DIR
from track_ids import id_tags, read_ids, write_track_ids


COPY_PREFIX = ".beetlist-replacement-"
# What the operator changed in a song. Beets saves both with it.
EDITS, EDITS_DUE = "beetlist_edits", "beetlist_edits_due"
# Whether to look for a better copy of a lossy file. This is about the file and not the song.
CHOICE = "beetlist_choice"
edits_due = threading.Event()
edits_due.set()
ITEM_TAGS = ("title", "artist", "album", "albumartist", "track", "disc", "year", "month", "day", "isrc")


class ReplacementIndexError(ValueError):
    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def audio_digest(path: Path) -> str:
    with path.open("rb") as audio:
        return file_digest(audio, "sha256").hexdigest()


def write_file(path: Path, writer, *, mode: int, overwrite: bool) -> None:
    with NamedTemporaryFile(dir=path.parent, prefix=COPY_PREFIX, delete=False) as pending:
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


def playlist_updates(original: Path, target: Path, track_id: str, *, shared: bool = False, required: bool = True) -> tuple[dict, dict]:
    """Point the playlists at the new file. Only an approval for all songs may change those of another track."""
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
        if not shared and any(row.get("spotify_track_id") != track_id for row in matches):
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
    if required and not referenced:
        raise ValueError("The reviewed copy is no longer referenced by a saved playlist.")
    return states, exports


def audio_details(candidate: Path, track_id: str | None) -> dict:
    """Return the beets fields that describe the audio of a candidate for this track. Without one, the file isn't for a certain track."""
    lossless = candidate.suffix == ".flac"
    audio = FLAC(candidate) if lossless else OggOpus(candidate)
    if track_id is not None and track_id not in (audio.get("spotify_track_id") or []) or not audio.info.length > 0:
        raise ValueError("The candidate does not match the reviewed track.")
    return {
        "format": "FLAC" if lossless else "Opus",
        "length": audio.info.length,
        "bitrate": round(candidate.stat().st_size * 8 / audio.info.length),
        "bitdepth": audio.info.bits_per_sample if lossless else 0,
        "samplerate": audio.info.sample_rate if lossless else 48000,
        "channels": audio.info.channels,
    }


def open_library() -> sqlite3.Connection:
    database = Path(os.environ.get("BEETLIST_BEETS_DB") or Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db")
    return sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)


def start_over(db: sqlite3.Connection, item_id: int) -> None:
    """Forget what the user chose for the old file, and ask for the edits that the new one still needs."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_attributes'").fetchone():
        db.execute("DELETE FROM item_attributes WHERE entity_id = ? AND key = ?", (item_id, CHOICE))
    ask_for_edits(db, item_id)


def ask_for_edits(db: sqlite3.Connection, item_id: int) -> None:
    """Note that a new file still needs what the operator changed in the old one."""
    if db.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'item_attributes'").fetchone() and db.execute(
            "SELECT 1 FROM item_attributes WHERE entity_id = ? AND key = ?", (item_id, EDITS)).fetchone():
        db.execute("DELETE FROM item_attributes WHERE entity_id = ? AND key = ?", (item_id, EDITS_DUE))
        db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, '1')", (item_id, EDITS_DUE))
        edits_due.set()


def save_playlists(states: dict, exports: dict) -> None:
    for path, data in exports.items():
        write_file(path, lambda output: output.write(data), mode=S_IMODE(path.stat().st_mode), overwrite=True)
    for path, data in states.items():
        state_store._write_json(path, data)


def users_of_files() -> dict[str, tuple[dict[str, dict], bool]]:
    """Return the source tracks whose saved playlist entries use each file, and whether the operator added it to a playlist too."""
    tracks, added = {}, set()
    for path in sorted(state_store.STATE_DIR.glob("*.json")):
        if path.name.startswith("."):
            continue
        saved = state_store._read_json(path) or {}
        added |= {row["path"] for row in saved.get("local_tracks", []) if row.get("path")}
        for row in saved.get("resolved", []):
            if row.get("path") and row.get("spotify_track_id"):
                tracks.setdefault(row["path"], {}).setdefault(row["spotify_track_id"], row)
    return {path: (tracks.get(path, {}), path in added) for path in tracks.keys() | added}


def file_users(original: Path) -> tuple[dict[str, dict], bool]:
    return users_of_files().get(str(original), ({}, False))


def other_tracks(original: Path, track_id: str) -> set[str]:
    return file_users(original)[0].keys() - {track_id}


def keep_identity(candidate: Path, original: Path, prepared: Path) -> str:
    """Save a copy of the candidate that carries the old file's IDs, so that every song that uses the file still finds it."""
    track_ids, isrc = read_ids(original)
    # A file without IDs leaves those of the candidate alone.
    known = {**(id_tags(track_ids) if track_ids else {}), **({"ISRC": [isrc]} if isrc else {})}
    with TemporaryDirectory(dir=prepared.parent) as folder:
        tagged = Path(folder) / prepared.name
        shutil.copyfile(candidate, tagged)
        audio = FLAC(tagged)
        audio.update(known)
        audio.save()
        copy_audio(tagged, prepared, mode=0o600, overwrite=True)
    return track_ids[0] if track_ids else ""


def shared_copy_path(original: Path, track_id: str, suffix: str) -> Path:
    """Name the separate file that one of several tracks sharing a file receives."""
    name = f"{original.stem} [{track_id}]{suffix}"
    return original.with_name(name if len(os.fsencode(name)) <= 255 else f"{track_id}{suffix}")


def shared_playlist_updates(original: Path, target: Path, track_id: str) -> tuple[dict, dict]:
    """Point only this track's playlist entries at the separate file."""
    states, exports = {}, {}
    referenced = False
    for path in state_store.STATE_DIR.glob("*.json"):
        if path.name.startswith("."):
            continue
        saved = state_store._read_json(path) or {}
        shared = [row for row in saved.get("resolved", []) if row.get("path") in (str(original), str(target))]
        if not any(row.get("spotify_track_id") == track_id for row in shared):
            continue
        referenced = True
        if path.is_symlink():
            raise ValueError("Saved playlist state is a symbolic link.")
        if any(row.get("path") in (str(original), str(target)) for row in saved.get("local_tracks", [])):
            raise ValueError("A local playlist entry also uses this library path.")
        export = Path(saved["m3u_path"])
        if export.parent != PLAYLIST_DIR or export.resolve() != export or not export.is_file():
            raise ValueError("A saved playlist export is unavailable.")
        known = {os.path.relpath(file, export.parent): False for file in (original, target)}
        known |= {str(file): True for file in (original, target)}
        lines = export.read_text(encoding="utf-8").splitlines(keepends=True)
        positions = [number for number, line in enumerate(lines) if line.rstrip("\r\n") in known]
        if len(positions) != len(shared):
            raise ValueError("A playlist export differs from its saved tracks.")
        # Exports list these entries in the same order as the saved tracks.
        for number, row in zip(positions, shared):
            entry = lines[number].rstrip("\r\n")
            file = target if row.get("spotify_track_id") == track_id else original
            row["path"] = str(file)
            lines[number] = (str(file) if known[entry] else os.path.relpath(file, export.parent)) + lines[number][len(entry):]
        exports[export] = "".join(lines).encode()
        states[path] = saved
    if not referenced:
        raise ValueError("The reviewed copy is no longer referenced by a saved playlist.")
    return states, exports


def assign_track(path: Path, track_id: str) -> None:
    """Change which source track a library file belongs to, leaving its audio and other tags alone."""
    if read_ids(path)[0] == [track_id]:
        return
    with TemporaryDirectory(dir=path.parent, prefix=COPY_PREFIX) as folder:
        tagged = Path(folder) / path.name
        shutil.copyfile(path, tagged)
        write_track_ids(tagged, [track_id])
        copy_audio(tagged, path, mode=S_IMODE(path.stat().st_mode), overwrite=True)


def add_library_item(db: sqlite3.Connection, target: Path, original: Path, details: dict) -> None:
    """Add the separate file to beets, or finish without changes if an earlier try added it."""
    def rows(path: Path) -> list:
        return db.execute("SELECT id, path FROM items WHERE CAST(path AS BLOB) IN (?, ?)",
                          (os.fsencode(path), os.fsencode(path.relative_to(MEDIA_DIR)))).fetchall()

    current = rows(original)
    if not current:
        raise ReplacementIndexError("index_missing", "No beets item points to the approved library path.")
    if len(current) != 1:
        raise ReplacementIndexError("index_ambiguous", "Multiple beets items use the original path.")
    item_id, stored_path = current[0]
    db.execute("UPDATE items SET mtime=? WHERE id=?", (original.stat().st_mtime, item_id))
    if rows(target):
        return
    path = target if Path(os.fsdecode(stored_path)).is_absolute() else target.relative_to(MEDIA_DIR)
    tags = MediaFile(target)
    now = time.time()
    values = {name: getattr(tags, name) for name in ITEM_TAGS}
    values.update(details, path=str(path) if isinstance(stored_path, str) else os.fsencode(path),
                  mtime=target.stat().st_mtime, added=now)
    columns = {row[1] for row in db.execute("PRAGMA table_info(items)")}
    values = {name: value for name, value in values.items() if name in columns and value is not None}
    db.execute(f"INSERT INTO items ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()))


def apply_shared_candidate(candidate: Path, original: Path, track_id: str, approved_digest: str) -> Path:
    """Give one track its own file while the other track keeps the shared one. Safe to repeat after an interruption."""
    target = shared_copy_path(original, track_id, candidate.suffix)
    for path in (original, target):
        if path.resolve() != path or path.is_symlink():
            raise ValueError("A replacement path is a symbolic link.")
    if not original.is_relative_to(MEDIA_DIR) or ".." in original.parts or not original.is_file():
        raise ValueError("The original is outside the configured media directory.")
    others = other_tracks(original, track_id)
    if len(others) > 1:
        raise ReplacementIndexError("shared_file", "More than one other source track uses this library path.")
    if audio_digest(candidate) != approved_digest:
        raise ValueError("The review candidate changed after approval.")
    if target.exists() and audio_digest(target) != approved_digest:
        raise ValueError("The replacement path is already occupied.")

    details = audio_details(candidate, track_id)
    states, exports = shared_playlist_updates(original, target, track_id)
    with closing(open_library()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not target.exists():
            copy_audio(candidate, target, mode=S_IMODE(original.stat().st_mode))
        # Both files can have the same title, so each needs its own track ID to be matched on the next sync.
        for other in others:
            assign_track(original, other)
        add_library_item(db, target, original, details)
    save_playlists(states, exports)
    return target


def apply_candidate(candidate: Path, original: Path, archive: Path, track_id: str, approved_digest: str, *,
                    shared_as: str | None = None, own_copy: bool = False) -> Path:
    """Replace a library file. For a file of several songs, shared_as names the track in the new file's tags.

    An own copy is the same recording in another format, so it can take the place of the file for everyone who uses it.
    """
    suffix = candidate.suffix
    target = original if suffix == original.suffix.lower() else original.with_suffix(suffix)
    for path in {original, target, archive}:
        if path.resolve() != path or path.is_symlink():
            raise ValueError("A replacement path is a symbolic link.")
    if not original.is_relative_to(MEDIA_DIR) or ".." in original.parts or not target.parent.is_dir():
        raise ValueError("The original is outside the configured media directory.")
    if audio_digest(candidate) != approved_digest:
        raise ValueError("The review candidate changed after approval.")

    details = audio_details(candidate, None if own_copy else shared_as or track_id)
    states, exports = playlist_updates(original, target, track_id, shared=own_copy or shared_as is not None, required=not own_copy)
    with closing(open_library()) as db:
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
            values = {"path": new_path, **details, "mtime": target.stat().st_mtime}
            db.execute(f"UPDATE items SET {', '.join(f'{name}=?' for name in values)} WHERE id=?", (*values.values(), item_id))
            start_over(db, item_id)

    save_playlists(states, exports)
    if target != original and original.exists():
        if audio_digest(original) != old_digest:
            raise ValueError("The old file changed during replacement.")
        original.unlink()
    return target
