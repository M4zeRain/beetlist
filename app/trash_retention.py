"""Move confirmed orphans to recoverable trash and expire tracked archives."""

import logging
import os
import re
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE

from yaml import YAMLError

import trash_requests
from audio_formats import lyrics_sidecar_paths
from conversions import REASON as CONVERTED
from failure_backoff import now_utc
from local_playlist_tracks import configured_local_entries, local_library_paths
from orphan_maintenance import candidate_audio, leaving_songs, orphan_candidates, sidecar_paths
from orphan_settings import LeavingRule
from own_music_library import library_has_entries
from replacement_apply import COPY_PREFIX, audio_digest, copy_audio
from runtime_paths import MEDIA_DIR, TRASH_DIR
from state_store import _read_json, _write_json
from track_replacements import has_pending_replacement
from track_trash import iso


LOG = logging.getLogger(__name__)
DELETION_RECEIPT = ".retention-deletion.json"
DELETION_STARTED = {"deletion_started": True}
ORPHAN_DELETION_STARTED = {**DELETION_STARTED, "clean_orphan_index": True}
RETENTION_BY_REASON = {
    "orphan_trash": "orphan_trash_days",
    "deleted_by_user": "orphan_trash_days",
    "superseded_by_replacement": "incorrect_copy_days",
    "superseded_by_upgrade": "superseded_copy_days",
    "superseded_by_own_music": "superseded_copy_days",
    CONVERTED: "superseded_copy_days",
}
# These left the library because the user said so, and won't return to a playlist by themselves.
CHOSEN_BY_USER = ("deleted_by_user", "superseded_by_own_music", CONVERTED)


def safe_path(path: Path, root: Path) -> bool:
    return path != root and path.is_relative_to(root) and path.resolve() == path


def orphan_archive_root(trash_dir: Path) -> Path:
    return trash_dir / "orphaned"


def has_successor(row: dict) -> bool:
    """Whether the library still has the song of a converted original, as its copy or as a newer file."""
    return any(safe_path(MEDIA_DIR / row[name], MEDIA_DIR) and (MEDIA_DIR / row[name]).is_file() for name in ("replacement_file", "original_file"))


def configured_expiry(row: dict, retention: dict) -> datetime | None:
    days = retention.get(RETENTION_BY_REASON.get(row.get("archive_reason")))
    if days is None or not row.get("archived_at"):
        return None
    archived_at = datetime.fromisoformat(row["archived_at"])
    return archived_at + timedelta(days=days) if archived_at.utcoffset() is not None else None


def has_shared_lyrics(path: Path) -> bool:
    """Whether another song has the same name, and so uses the same lyrics files."""
    return path.parent.is_dir() and any(
        item != path and item.stem == path.stem and candidate_audio(str(item)) is not None
        for item in path.parent.iterdir()
    )


def files_of_song(path: Path) -> list[Path]:
    """Return a song's own lyrics files and then the song, so that an interrupted deletion still finds it."""
    own = [] if has_shared_lyrics(path) else [item for item in sidecar_paths(path) if item.resolve() == item]
    return [*own, path]


def move_orphan(path: Path, removed_at: datetime, *, trash_dir: Path = TRASH_DIR) -> bool:
    if path.exists() and has_pending_replacement(path):
        return False
    return archive_song(path, removed_at.isoformat(), {"orphaned_at": removed_at.isoformat()}, trash_dir=trash_dir)


def archive_song(path: Path, since: str, details: dict, *, trash_dir: Path = TRASH_DIR) -> bool:
    """Move a song to the trash and return whether anything was left to do. The same time continues an interrupted move."""
    root = orphan_archive_root(trash_dir)
    key = sha256(f"{path}\0{since}".encode()).hexdigest()
    folder = root / key
    receipt = folder / "archive.json"
    if not safe_path(receipt, root):
        raise ValueError("The orphan archive path is not a regular path within trash.")

    journal = _read_json(receipt)
    relative = path.relative_to(MEDIA_DIR).as_posix()
    if journal is not None:
        if journal.get("original_file") != relative or path.name not in journal.get("files", {}):
            raise ValueError("The orphan archive record does not match the library file.")
        if journal.get("archived_at"):
            return False

    # An interrupted move may resume after another copy has started sharing the lyrics.
    shared_sidecars = has_shared_lyrics(path)
    if journal is None:
        if candidate_audio(str(path)) is None or path.resolve() != path:
            return False
        sources = files_of_song(path)
        if folder.exists():
            if any(folder.iterdir()):
                raise ValueError("The orphan archive destination is already occupied.")
        else:
            folder.mkdir(mode=0o700, parents=True)
        journal = {"original_file": relative, **details,
                   "files": {item.name: audio_digest(item) for item in sources}}
        _write_json(receipt, journal)

    original_paths = []
    archived_files = {}
    sidecar_names = {item.name for item in lyrics_sidecar_paths(path)}
    for name, digest in journal["files"].items():
        source, archive = path.parent / name, folder / name
        if not safe_path(source, MEDIA_DIR) or not safe_path(archive, folder) or Path(name).name != name:
            raise ValueError("An orphan archive file is outside the expected directory.")
        shared = shared_sidecars and name in sidecar_names
        if not archive.exists():
            if shared:
                continue
            copy_audio(source, archive, mode=S_IMODE(source.stat().st_mode))
        if not archive.is_file() or audio_digest(archive) != digest:
            raise ValueError("An orphan archive file differs from its recorded checksum.")
        archived_files[name] = digest
        if not shared:
            if source.exists() and (not source.is_file() or audio_digest(source) != digest):
                raise ValueError("The original changed during orphan archiving.")
            original_paths.append(source)

    for source in sorted(original_paths, key=lambda source: source == path):
        source.unlink(missing_ok=True)
    # A copy that was cut off would keep this folder from being emptied later.
    for unfinished in folder.glob(COPY_PREFIX + "*"):
        unfinished.unlink(missing_ok=True)
    _write_json(receipt, {**journal, "files": archived_files, "archived_at": now_utc().isoformat()})
    return True


def prepare_orphan_trash(trash_dir: Path) -> None:
    root = orphan_archive_root(trash_dir)
    if not safe_path(root, trash_dir):
        raise ValueError("The orphan trash directory is a symbolic link.")
    if not root.is_dir():
        root.mkdir()
    marker = root / ".ndignore"
    if not safe_path(marker, root):
        raise ValueError("The orphan trash ignore marker is a symbolic link.")
    try:
        with marker.open("xb"):
            pass
    except FileExistsError:
        if not marker.is_file() or marker.read_bytes().strip():
            raise ValueError("The orphan trash directory needs an empty Navidrome ignore marker.")


def move_due_orphans(config_file: Path, rule: LeavingRule, *, trash_dir: Path = TRASH_DIR) -> int:
    now = now_utc()
    due = [(Path(path), removed) for path, (removed, moves_at) in leaving_songs(rule, orphan_candidates(config_file)).items()
           if moves_at is not None and moves_at <= now]
    if not due:
        return 0
    if not library_has_entries():
        LOG.warning("No song moves to the trash, because the beets library is missing or empty.")
        return 0
    prepare_orphan_trash(trash_dir)

    moved = 0
    for path, removed in due:
        try:
            # The dashboard can add a song to a playlist while the files before it are copied.
            chosen = [entry for entries in configured_local_entries(config_file).values() for entry in entries]
            if path in local_library_paths(chosen).values():
                continue
            moved += move_orphan(path, removed, trash_dir=trash_dir)
        except (OSError, sqlite3.Error, KeyError, ValueError, RuntimeError, YAMLError):
            LOG.exception("Could not move an eligible orphan into recoverable trash.")
    return moved


def managed_orphan(file: Path, trash_dir: Path) -> dict | None:
    root = orphan_archive_root(trash_dir)
    if not file.is_relative_to(root) or not safe_path(file, root):
        return None
    relative = file.relative_to(root)
    if len(relative.parts) != 2 or len(relative.parts[0]) != 64:
        return None
    if not all(char in "0123456789abcdef" for char in relative.parts[0]):
        return None
    receipt = file.parent / "archive.json"
    if not safe_path(receipt, root):
        return None
    try:
        record = _read_json(receipt)
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    original = record.get("original_file")
    if (not isinstance(original, str) or Path(original).name != file.name
            or not safe_path(MEDIA_DIR / original, MEDIA_DIR) or not record.get("archived_at")
            or file.name not in record.get("files", {})):
        return None
    return record


def remove_orphan_index_entry(original: Path) -> None:
    default = Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db"
    database = Path(os.environ.get("BEETLIST_BEETS_DB") or default)
    paths = (os.fsencode(original), os.fsencode(original.relative_to(MEDIA_DIR)))
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if not safe_path(original, MEDIA_DIR) or original.exists() or original.is_symlink():
            return
        rows = db.execute("SELECT id, album_id FROM items WHERE CAST(path AS BLOB) IN (?, ?)", paths).fetchall()
        if len(rows) == 1 and rows[0][1] is None:
            item_id = rows[0][0]
            db.execute("DELETE FROM item_attributes WHERE entity_id = ?", (item_id,))
            db.execute("DELETE FROM items WHERE id = ?", (item_id,))
        elif rows:
            LOG.warning("Kept beets index entries for an expired orphan with a duplicate path or an album record.")


def finish_archive_deletion(
    marker: Path, *, trash_dir: Path | None = None, confirmed: dict[str, datetime] | None = None,
) -> None:
    receipt = marker.parent / "archive.json"
    if receipt.is_symlink() or (receipt.exists() and not receipt.is_file()):
        return
    if any(member not in (marker, receipt) for member in marker.parent.iterdir()):
        return
    if trash_dir is not None and receipt.exists():
        manifest = _read_json(receipt)
        if not isinstance(manifest, dict) or not isinstance(manifest.get("original_file"), str):
            raise ValueError("Invalid orphan archive receipt during index cleanup.")
        original = MEDIA_DIR / manifest["original_file"]
        archive = receipt.parent / original.name
        record = managed_orphan(archive, trash_dir)
        if record is None:
            raise ValueError("Could not verify the orphan archive receipt during index cleanup.")
        removed_at = (confirmed or {}).get(str(original))
        # The existing deletion marker keeps the receipt available if the database is temporarily busy.
        if removed_at is not None and removed_at.isoformat() == record["orphaned_at"]:
            if not original.exists() and not original.is_symlink():
                remove_orphan_index_entry(original)
    receipt.unlink(missing_ok=True)
    marker.unlink()
    marker.parent.rmdir()


def resume_archive_deletions(trash_dir: Path, state_root: Path, config_file: Path | None = None) -> None:
    for root, folders, folder_pattern in (
        (orphan_archive_root(trash_dir), "*", r"[a-f0-9]{64}"),
        (state_root / "replacement-originals", "*/*", r"[a-f0-9]{64}/[a-f0-9]{32}"),
    ):
        for marker in root.glob(f"{folders}/{DELETION_RECEIPT}"):
            try:
                folder = marker.parent.relative_to(root).as_posix()
                if not re.fullmatch(folder_pattern, folder) or not safe_path(marker, root) or not marker.is_file():
                    continue
                deletion = _read_json(marker)
                if deletion == DELETION_STARTED:
                    finish_archive_deletion(marker)
                elif deletion == ORPHAN_DELETION_STARTED and root == orphan_archive_root(trash_dir):
                    finish_archive_deletion(marker, trash_dir=trash_dir, confirmed=orphan_candidates(config_file))
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error):
                LOG.exception("Could not clear the receipt for an expired archive.")


def delete_archive(
    archive: Path, reason: str, managed_root: Path, *, record: dict | None = None, confirmed: dict[str, datetime] | None = None,
) -> None:
    """Delete a file from the trash with everything that was moved with it. An interrupted deletion can be repeated.

    With `confirmed`, the entry of an orphan that is still outside every playlist leaves beets too.
    """
    # Keep the audio until all of its sidecars have been removed.
    members = sorted((archive.parent / name for name in (record or {}).get("files", {archive.name: None})), key=lambda member: member == archive)
    if any(member.parent != archive.parent or not safe_path(member, archive.parent) for member in members):
        raise ValueError("An archive lists a file outside its folder.")
    marker = None
    if reason != "superseded_by_upgrade":
        marker = archive.parent / DELETION_RECEIPT
        if not safe_path(marker, managed_root):
            raise ValueError("The deletion marker is not a regular path within trash.")
        expected = ORPHAN_DELETION_STARTED if confirmed is not None else DELETION_STARTED
        saved = _read_json(marker) if marker.exists() else None
        if saved is None or reason == "orphan_trash" and saved == ORPHAN_DELETION_STARTED:
            _write_json(marker, expected)
        elif saved not in (DELETION_STARTED, expected):
            raise ValueError("Unexpected archive deletion marker.")
    for member in members:
        member.unlink(missing_ok=True)
    if marker is not None:
        if _read_json(marker) == ORPHAN_DELETION_STARTED:
            finish_archive_deletion(marker, trash_dir=managed_root.parent, confirmed=confirmed)
        else:
            finish_archive_deletion(marker)


def purge_expired_archives(report: dict, retention: dict, *, config_file: Path, trash_dir: Path, state_root: Path) -> int:
    resume_archive_deletions(trash_dir, state_root, config_file)
    confirmed = orphan_candidates(config_file) if retention.get("orphan_trash_days") is not None else {}
    deleted = 0
    for row in report.get("tracks", []):
        try:
            expiry = configured_expiry(row, retention)
            if expiry is None or expiry > now_utc():
                continue
            reason = row["archive_reason"]
            root = state_root if reason == "superseded_by_replacement" else trash_dir
            archive = root / row["file"]
            managed_root = {
                "orphan_trash": trash_dir / "orphaned",
                "deleted_by_user": trash_dir / "orphaned",
                "superseded_by_own_music": trash_dir / "orphaned",
                CONVERTED: trash_dir / "orphaned",
                "superseded_by_upgrade": trash_dir / "upgraded-lossy",
                "superseded_by_replacement": state_root / "replacement-originals",
            }[reason]
            if not safe_path(archive, managed_root) or not archive.is_file():
                continue

            if reason == "orphan_trash" or reason in CHOSEN_BY_USER:
                record = managed_orphan(archive, trash_dir)
                # If the track has been restored to the library, keep its recoverable copy.
                if record is None or reason == CONVERTED and not has_successor(record):
                    continue
                # A deleted song has left the library for good, but an orphan can still return to a playlist.
                original = MEDIA_DIR / record["original_file"]
                removed_at = confirmed.get(str(original))
                if reason == "orphan_trash" and (original.exists() or removed_at is None or removed_at.isoformat() != record["orphaned_at"]):
                    continue
                for name, digest in record["files"].items():
                    member = archive.parent / name
                    if Path(name).name != name or not safe_path(member, archive.parent) or (
                        member.exists() and (not member.is_file() or audio_digest(member) != digest)
                    ):
                        raise ValueError("An expired orphan archive differs from its recorded files.")
            else:
                record = None
                replacement = MEDIA_DIR / row["replacement_file"]
                if not safe_path(replacement, MEDIA_DIR) or not replacement.is_file():
                    continue

            # The user can ask for a file until the moment it goes.
            request = trash_requests.saved_requests().get(trash_requests.trash_key(row.get("storage_location"), row["file"]), {})
            if request.get("action") == "restore" and not request.get("failed") and request.get("moved_at") == iso(row.get("archived_at")):
                continue
            try:
                delete_archive(archive, reason, managed_root, record=record, confirmed=confirmed if reason == "orphan_trash" else None)
            finally:
                # The next check finishes what is left after the audio.
                deleted += not archive.exists()
        except (OSError, ValueError, KeyError, TypeError, RuntimeError, sqlite3.Error):
            LOG.exception("Could not finish expiring an archive.")
    return deleted
