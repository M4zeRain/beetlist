"""Report orphan eligibility and recoverable trash without moving audio."""

import argparse
import fcntl
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from stat import S_ISREG

import own_music
from audio_formats import AUDIO_EXTS
from conversions import REASON as CONVERTED
from orphan_maintenance import candidate_audio, leaving_rule, leaving_songs, now_utc, orphan_candidates, playlist_states
from orphan_settings import load_trash_retention
from playlist_config import CONFIG_FILE
from rejected_audio import content_digest
from runtime_paths import MEDIA_DIR, PLAYLIST_STATE_DIR, TRASH_DIR
from state_store import _read_json, _write_json, load_orphan_report, save_orphan_report
from track_replacements import replacement_queue, saved_requests
from trash_retention import (
    CHOSEN_BY_USER, RETENTION_BY_REASON, configured_expiry, has_successor, managed_orphan, move_due_orphans, orphan_archive_root, purge_expired_archives, safe_path,
)


def playlist_history() -> dict:
    by_path = {}
    for state_file in sorted(PLAYLIST_STATE_DIR.glob("*.json")):
        try:
            state = json.loads(state_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if not isinstance(state, dict):
            continue
        name = state.get("name")
        if not isinstance(name, str) or not name:
            continue
        entries = dict(state.get("resolved_history", {}))
        for track in [*state.get("resolved", []), *state.get("local_tracks", [])]:
            if track.get("path"):
                entries[track["path"]] = track
        for path, track in entries.items():
            entry = by_path.setdefault(path, {"playlists": [], "title": None, "artists": []})
            if name not in entry["playlists"]:
                entry["playlists"].append(name)
            if not entry["title"] and isinstance(track.get("title"), str):
                entry["title"] = track["title"]
                artists = track.get("artists")
                if isinstance(artists, list):
                    entry["artists"] = [artist for artist in artists if isinstance(artist, str)]
    return by_path


def describe(relative_path: Path, history: dict) -> dict:
    matched = history.get(str(MEDIA_DIR / relative_path), {})
    return {
        "file": relative_path.as_posix(),
        "title": matched.get("title") or relative_path.stem,
        "artists": matched.get("artists", []),
        "playlists": matched.get("playlists", []),
    }


def upgrade_archives(history: dict) -> dict[Path, dict]:
    archives = {}
    upgraded = TRASH_DIR / "upgraded-lossy"
    journal = PLAYLIST_STATE_DIR.parent / "lossless-upgrades"
    for status_file in [*journal.glob("*/applied-*.json"), *journal.glob("*/retry.json")]:
        try:
            record = json.loads(status_file.read_text(encoding="utf-8"))
            if (
                not isinstance(record, dict)
                or record.get("status") != "applied"
                or record.get("archive_reason") != "superseded_by_upgrade"
            ):
                continue
            archived = Path(record["archived_path"])
            replacement = Path(record["replacement_path"])
            moved_at = datetime.fromisoformat(record["archived_at"])
        except (OSError, ValueError, KeyError, TypeError):
            continue
        if (
            not archived.is_relative_to(upgraded) or ".." in archived.parts
            or not replacement.is_relative_to(MEDIA_DIR) or ".." in replacement.parts
            or archived.suffix.lower() not in AUDIO_EXTS or replacement.suffix.lower() not in (".flac", ".opus")
            or moved_at.utcoffset() is None
        ):
            continue
        matched = describe(replacement.relative_to(MEDIA_DIR), history)
        title, artist = record.get("title"), record.get("artist")
        suffix = archived.suffix[1:]
        archives[archived] = {
            "title": title if isinstance(title, str) and title else matched["title"],
            "artists": [artist] if isinstance(artist, str) and artist else matched["artists"],
            "playlists": matched["playlists"],
            "archive_reason": "superseded_by_upgrade",
            "archived_at": moved_at.isoformat(),
            "archived_format": "Opus" if suffix.casefold() == "opus" else suffix.upper(),
            "replacement_file": replacement.relative_to(MEDIA_DIR).as_posix(),
        }
    return archives


def follow_leaving_song(old: Path, new: Path | None = None) -> None:
    """Rename a song in the saved report, or take it out after it was deleted, because the next report can take a while."""
    try:
        report = load_orphan_report()
    except ValueError:
        return
    rows = report.get("tracks") if isinstance(report, dict) else None
    if not isinstance(rows, list) or not old.is_relative_to(MEDIA_DIR):
        return
    found = [row for row in rows if isinstance(row, dict) and row.get("status") in ("waiting", "eligible", "kept") and row.get("file") == old.relative_to(MEDIA_DIR).as_posix()]
    if not found:
        return
    if new is None:
        rows[:] = [row for row in rows if all(row is not gone for gone in found)]
    for row in found if new is not None else ():
        row["file"] = new.relative_to(MEDIA_DIR).as_posix()
    save_orphan_report(report)


def forget_trash(files: set[tuple[str, str]]) -> None:
    """Take files that left the trash out of the saved report, because the next report can take a while."""
    try:
        report = load_orphan_report()
    except ValueError:
        return
    rows = report.get("tracks") if isinstance(report, dict) else None
    if isinstance(rows, list):
        save_orphan_report({**report, "tracks": [row for row in rows if not isinstance(row, dict) or (row.get("storage_location"), row.get("file")) not in files]})


def is_writable(folder: Path) -> bool:
    return os.access(folder, os.W_OK | os.X_OK)


@lru_cache(maxsize=4096)
def audio_of(path: Path, size: int, changed: int) -> str:
    return content_digest(path)


def is_converted_copy(record: dict, file: Path) -> bool:
    """Whether a file still has the audio that was made from the original. New metadata doesn't matter."""
    try:
        info = file.stat()
        return file.suffix == ".opus" and bool(record.get("replacement_audio")) and (
            [info.st_size, info.st_mtime_ns] == record.get("replacement_signature") or audio_of(file, info.st_size, info.st_mtime_ns) == record["replacement_audio"])
    except (OSError, ValueError, subprocess.SubprocessError):
        return False


def place_to_return(record: dict | None) -> Path | None:
    """Return where a file can go back to directly, or None if the user has to compare it with the one that replaced it."""
    if not record:
        return None
    original, replacement = MEDIA_DIR / record["original_file"], record.get("replacement_file")
    if record.get("reason") == CONVERTED:
        # It is the same recording, so it takes the place of its copy. The user compares it with any other file.
        copy = MEDIA_DIR / replacement
        if not copy.is_file():
            return original
        return copy.with_suffix(original.suffix) if is_converted_copy(record, copy) else None
    return None if replacement else original


def describe_choices(row: dict, archive: Path, original: Path | None = None) -> dict:
    """Say what the user can do with a file in the trash. A copy that another file replaced goes through the import folder."""
    if not is_writable(archive.parent) or row["archive_reason"] not in RETENTION_BY_REASON:
        return {}
    compare = "import" if own_music.root() is not None and archive.suffix.lower() in own_music.AUDIO else None
    if original is None:
        back = compare
    elif original.exists() or original.is_symlink():
        back = compare if compare and row["archive_reason"] == CONVERTED else "taken"
    else:
        back = "library"
    return {"erasable": True, **({"restore": back} if back else {})}


def replacement_receipts() -> dict:
    return {(path.stem.removeprefix("replacement-"), job["approval_id"]): job for path, job in saved_requests()
            if job.get("status") == "applied" and isinstance(job.get("approval_id"), str)}


def follow_replacement(old: Path, new: Path) -> None:
    """Tell the records of replaced copies the new name of the file in their place. They stay in the trash until it is found."""
    root, names = PLAYLIST_STATE_DIR.parent, (str(old), str(new))
    relative = tuple(path.relative_to(MEDIA_DIR).as_posix() for path in (old, new))
    for folder, pattern, field, (before, after) in (
        (root / "lossless-upgrades", "*/applied-*.json", "replacement_path", names), (root / "lossless-upgrades", "*/retry.json", "replacement_path", names),
        (root / "replacement-originals", "*/*/archive.json", "replacement_path", names),
        (orphan_archive_root(TRASH_DIR), "*/archive.json", "replacement_file", relative),
    ):
        for file in folder.glob(pattern):
            try:
                record = _read_json(file)
            except ValueError:
                continue
            if isinstance(record, dict) and record.get(field) == before:
                _write_json(file, {**record, field: after})
    if (queue := replacement_queue()) is not None and any(job.get("replacement_path") == str(old) for _, job in saved_requests()):
        with (queue / ".replacement-queue.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            for file, job in saved_requests():
                if job.get("replacement_path") == str(old):
                    _write_json(file, {**job, "replacement_path": str(new)})


def replacement_archives(history: dict) -> list[dict]:
    root = PLAYLIST_STATE_DIR.parent / "replacement-originals"
    receipts = replacement_receipts()
    unfinished = {(path.stem.removeprefix("replacement-"), job.get("approval_id")) for path, job in saved_requests() if job.get("status") == "approved"}
    rows = []
    for path in sorted(root.glob("*/*/*")):
        copy_id, approval_id, filename = path.relative_to(root).parts
        if (filename == "archive.json" or filename.startswith(".")
                or not re.fullmatch(r"[a-f0-9]{64}", copy_id)
                or not re.fullmatch(r"[a-f0-9]{32}", approval_id)):
            continue
        try:
            if path.resolve() != path or not path.is_file():
                continue
            stat = path.stat()
        except (OSError, RuntimeError):
            continue
        receipt = receipts.get((copy_id, approval_id), {})
        try:
            manifest = _read_json(path.parent / "archive.json") or {}
            if manifest.get("file") != filename:
                manifest = {}
        except (OSError, ValueError, AttributeError):
            manifest = {}
        try:
            replacement = Path(manifest.get("replacement_path") or receipt["replacement_path"])
            moved_at = datetime.fromisoformat(manifest.get("archived_at") or receipt["applied_at"])
            complete = replacement.is_relative_to(MEDIA_DIR) and ".." not in replacement.parts and moved_at.tzinfo is not None
        except (KeyError, TypeError, ValueError):
            complete = False
        row = describe(replacement.relative_to(MEDIA_DIR) if complete else Path(filename), history)
        suffix = path.suffix.removeprefix(".")
        rows.append({
            **row,
            "file": path.relative_to(root.parent).as_posix(),
            "status": "archived",
            "orphaned_at": None,
            "eligible_at": None,
            "archive_reason": "superseded_by_replacement" if complete else "replacement_backup",
            "archived_at": (moved_at if complete else datetime.fromtimestamp(stat.st_mtime, timezone.utc)).isoformat(),
            "archived_format": "Opus" if suffix.casefold() == "opus" else suffix.upper(),
            "storage_location": "beetlist_state",
            "size_bytes": stat.st_size,
            "replacement_file": replacement.relative_to(MEDIA_DIR).as_posix() if complete else None,
        })
        if (copy_id, approval_id) not in unfinished:
            rows[-1] |= describe_choices(rows[-1], path)
    return rows


def build_report(grace_days: int | None = None, *, config_file: Path | None = None, maintain: bool = False) -> dict:
    if not MEDIA_DIR.is_dir():
        raise ValueError(f"Media directory is unavailable: {MEDIA_DIR}")
    reported_at = now_utc()
    config = config_file or CONFIG_FILE
    rule = leaving_rule(config, grace_days)
    retention = load_trash_retention(config)
    history = playlist_history()
    tracks = []
    candidates = orphan_candidates(config_file)
    for path, (orphaned_at, eligible_at) in leaving_songs(rule, candidates).items():
        audio = candidate_audio(path)
        if audio is None:
            continue
        row = {
            **describe(audio.relative_to(MEDIA_DIR), history),
            "status": "kept" if eligible_at is None else "eligible" if reported_at >= eligible_at else "waiting",
            "orphaned_at": orphaned_at.isoformat(),
            "eligible_at": eligible_at and eligible_at.isoformat(),
        }
        days_in_trash = retention["orphan_trash_days"]
        if days_in_trash is not None and eligible_at is not None:
            row["delete_earliest_at"] = (max(eligible_at, reported_at) + timedelta(days=days_in_trash)).isoformat()
        tracks.append(row)

    upgrades = upgrade_archives(history)
    for audio in sorted(TRASH_DIR.rglob("*")):
        if audio.suffix.lower() not in AUDIO_EXTS:
            continue
        try:
            file_stat = audio.lstat()
        except FileNotFoundError:
            continue
        if not S_ISREG(file_stat.st_mode):
            continue
        info = upgrades.get(audio, {})
        relative = audio.relative_to(TRASH_DIR)
        record = managed_orphan(audio, TRASH_DIR)
        original = Path(record["original_file"]) if record else relative
        orphaned_at = candidates.get(str(MEDIA_DIR / relative)) if not info else None
        if record:
            chosen = record.get("reason") in CHOSEN_BY_USER
            info = {
                "archive_reason": record["reason"] if chosen else "orphan_trash", "archived_at": record["archived_at"],
                "original_file": original.as_posix(),
                **({"replacement_file": record["replacement_file"]} if isinstance(record.get("replacement_file"), str) else {}),
            }
            if chosen:
                info |= {name: value for name, value in (("title", record.get("title")), ("artists", [record.get("artist")])) if value and value != [""]}
        tracks.append({
            **describe(original, history),
            **info,
            "file": relative.as_posix(),
            "status": "in_trash",
            "storage_location": "library_trash",
            "size_bytes": file_stat.st_size,
            "orphaned_at": (None if info["archive_reason"] in CHOSEN_BY_USER else record["orphaned_at"]) if record else orphaned_at.isoformat() if orphaned_at else None,
            "eligible_at": None,
        })
        if record or audio in upgrades:
            tracks[-1] |= describe_choices(tracks[-1], audio, place_to_return(record))
    tracks.extend(replacement_archives(history))
    for row in tracks:
        if expiry := configured_expiry(row, retention):
            row["delete_at"] = expiry.isoformat()
            if row["archive_reason"] == CONVERTED and not has_successor(row):
                row["deletion_blocked"] = "replacement_unavailable"
            if row["archive_reason"] in CHOSEN_BY_USER:
                continue
            if row["archive_reason"] == "orphan_trash":
                original = MEDIA_DIR / row["original_file"]
                removal = candidates.get(str(original))
                if original.exists() or removal is None or removal.isoformat() != row["orphaned_at"]:
                    row["deletion_blocked"] = "orphan_restored_or_unconfirmed"
            else:
                replacement = MEDIA_DIR / row["replacement_file"]
                if not safe_path(replacement, MEDIA_DIR) or not replacement.is_file():
                    row["deletion_blocked"] = "replacement_unavailable"
    return {"generated_at": reported_at.isoformat(), "grace_days": rule.grace_days, "tracks": tracks,
            # Songs that leave are unknown until every playlist was checked once.
            "leaving_known": playlist_states(config_file) is not None,
            "retention": retention, "maintenance_enabled": maintain}


def publish_report(grace_days: int | None = None, *, config_file: Path | None = None, maintain: bool = False) -> dict:
    if not TRASH_DIR.is_dir():
        raise ValueError(f"Trash directory is unavailable: {TRASH_DIR}")
    config = config_file or CONFIG_FILE
    if maintain:
        move_due_orphans(config, leaving_rule(config, grace_days), trash_dir=TRASH_DIR)
    report = build_report(grace_days, config_file=config_file, maintain=maintain)
    if maintain and purge_expired_archives(report, load_trash_retention(config), config_file=config,
                                           trash_dir=TRASH_DIR, state_root=PLAYLIST_STATE_DIR.parent):
        report = build_report(grace_days, config_file=config_file, maintain=maintain)
    save_orphan_report(report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--grace-days", type=int)
    parser.add_argument("--publish", action="store_true", help="Write the report for the dashboard")
    args = parser.parse_args()
    if args.grace_days is not None and args.grace_days < 0:
        parser.error("--grace-days must be nonnegative")
    if args.publish:
        report = publish_report(args.grace_days)
        print(f"Published orphan report with {len(report['tracks'])} tracks. Audio files were unchanged.")
    else:
        print(json.dumps(build_report(args.grace_days), indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
