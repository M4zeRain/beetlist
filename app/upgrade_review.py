"""Find staged FLAC reviews that still match saved playlist copies."""

import fcntl
import os
import re
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import better_copies
import state_store
from failure_backoff import now_utc
from playlist_config import configured_playlist_id, load_playlists
from rejected_audio import content_digest
from runtime_paths import MEDIA_DIR
from snapshot_requests import snapshot_request_file


def staged_lossless_reviews(
    config_file: Path, *, track_id: str | None = None, enabled_only: bool = False,
) -> Iterator[tuple[str, Path, Path]]:
    root = state_store.STATE_DIR.parent / "lossless-upgrades"
    if not root.is_dir() or root.is_symlink():
        return
    if track_id is not None and not re.fullmatch(r"[A-Za-z0-9]{22}", track_id):
        return

    reviews = {}
    folders = [root / track_id] if track_id is not None else root.iterdir()
    for folder in folders:
        identifier = folder.name
        if not re.fullmatch(r"[A-Za-z0-9]{22}", identifier) or folder.is_symlink():
            continue
        record_path = folder / "retry.json"
        candidate = folder / "candidate.flac"
        if record_path.is_symlink() or candidate.is_symlink() or not candidate.is_file():
            continue
        try:
            if rejection_pending(identifier, candidate):
                continue
            record = state_store._read_json(record_path)
        except ValueError:
            continue
        if (isinstance(record, dict) and record.get("status") == "staged"
                and record.get("spotify_track_id") == identifier
                and record.get("candidate") == candidate.name):
            reviews[identifier] = (record.get("current_path"), candidate)

    if not reviews:
        return
    for playlist in load_playlists(config_file):
        if enabled_only and not playlist.get("enabled", True):
            continue
        saved = state_store.load_playlist_state(configured_playlist_id(playlist)) or {}
        for track in saved.get("resolved", []):
            identifier, current = track.get("spotify_track_id"), track.get("path")
            if not isinstance(identifier, str) or not isinstance(current, str) or not current:
                continue
            review = reviews.get(identifier)
            if review and review[0] == current:
                yield identifier, Path(os.path.normpath(MEDIA_DIR / current)), review[1]
                del reviews[identifier]
                if not reviews:
                    return


def review_duration_warning(candidate: Path) -> dict | None:
    record = (state_store._read_json(candidate.with_name("retry.json")) or {})
    return record.get("duration_warning")


def upgrade_approval_path(track_id: str) -> Path | None:
    if not re.fullmatch(r"[A-Za-z0-9]{22}", track_id):
        return None
    marker = snapshot_request_file()
    if marker is not None:
        return marker.parent / f"approve-upgrade-{track_id}.json"
    return None


def upgrade_rejection_path(track_id: str) -> Path | None:
    approval = upgrade_approval_path(track_id)
    return approval.with_name(f"reject-upgrade-{track_id}.json") if approval is not None else None


def file_signature(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_size, info.st_mtime_ns]


def rejection_pending(track_id: str, candidate: Path) -> bool:
    request = upgrade_rejection_path(track_id)
    saved = state_store._read_json(request) if request is not None else None
    return bool(saved) and saved.get("signature") == file_signature(candidate)


def reject_lossless_upgrade(config_file: Path, track_id: str) -> bool:
    from replacement_apply import audio_digest

    approval, request = upgrade_approval_path(track_id), upgrade_rejection_path(track_id)
    if approval is None or request is None:
        raise OSError("The monitor request directory is unavailable.")
    with (request.parent / ".upgrade-approvals.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        review = next(staged_lossless_reviews(config_file, track_id=track_id), None)
        if review is None or approval.is_file():
            return False
        candidate = review[2]
        state_store._write_json(request, {
            "track_id": track_id, "signature": file_signature(candidate), "sha256": audio_digest(candidate),
            "rejected_at": now_utc().isoformat(),
        })
        return True


def approve_lossless_upgrade(config_file: Path, track_id: str, *, keep_looking: bool = False, automatic: bool = False) -> bool:
    """Queue the approval and save what to look for next, because the monitor may only read the settings.

    The monitor's own approval leaves a mark in place. It names the old audio, so it ends when the file is replaced.
    """
    from replacement_apply import audio_digest

    if keep_looking:
        better_copies.require_settings_database(config_file)
    request = upgrade_approval_path(track_id)
    if request is None:
        raise OSError("The monitor request directory is unavailable.")
    with (request.parent / ".upgrade-approvals.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        review = next(staged_lossless_reviews(config_file, track_id=track_id, enabled_only=True), None)
        if review is None:
            return False
        _, original, candidate = review
        existing = state_store._read_json(request) if request.is_file() else None
        if existing and (automatic or not existing.get("automatic")):
            return True
        try:
            digest = content_digest(candidate) if keep_looking else None
        except better_copies.UNREADABLE as error:
            raise ValueError("The new file's audio can't be identified.") from error
        # The operator's own approval takes over an automatic one, which can have started already.
        state_store._write_json(request, {key: value for key, value in existing.items() if key != "automatic"} if existing else {
            "track_id": track_id,
            "original_path": str(original),
            "approved_sha256": audio_digest(candidate),
            "approval_id": uuid4().hex,
            "approved_at": now_utc().isoformat(),
            **({"automatic": True} if automatic else {}),
        })
        if automatic:
            return True
        try:
            if keep_looking:
                target = original if original.suffix.casefold() == ".flac" else original.with_suffix(".flac")
                better_copies.mark(config_file, track_id, target, digest)
            else:
                better_copies.unmark(config_file, track_id, original)
        except (OSError, ValueError):
            if existing:
                state_store._write_json(request, existing)
            else:
                request.unlink(missing_ok=True)
            raise
        return True
