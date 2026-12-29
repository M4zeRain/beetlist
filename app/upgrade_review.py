"""Find staged FLAC reviews that still match saved playlist copies."""

import fcntl
import os
import re
from collections.abc import Iterator
from pathlib import Path
from uuid import uuid4

import better_copies
import state_store
from beets_query import normalize
from failure_backoff import now_utc
from playlist_config import configured_playlist_id, load_playlists
from rejected_audio import content_digest
from runtime_paths import MEDIA_DIR
from snapshot_requests import snapshot_request_file


SAME_LENGTH_MS = 3000
SHARED_REASON = "another track uses your current copy too"


class ChoiceNeeded(ValueError):
    """Other songs use the file too, and nobody chose what happens to them."""


def sharing(original: Path, track_id: str, users: dict | None = None) -> dict | None:
    """Return the other songs that use a file, and what an approval can do about them. None if there are no others.

    For several files, read their users once.
    """
    from replacement_apply import users_of_files

    known, added = (users_of_files() if users is None else users).get(str(original), ({}, False))
    track, tracks = known.get(track_id, {}), {name: row for name, row in known.items() if name != track_id}
    if not tracks:
        return None

    def name(row: dict) -> tuple[str, str]:
        return normalize(row.get("title")), normalize(", ".join(row.get("artists") or []))

    def alike(other: dict) -> bool:
        lengths = track.get("duration_ms"), other.get("duration_ms")
        return name(track) == name(other) and all(type(length) is int for length in lengths) and abs(lengths[0] - lengths[1]) <= SAME_LENGTH_MS

    # An own addition is tied to the library entry, and more than two songs can't be told apart by one more file.
    scopes = ["all", "one"] if len(tracks) == 1 and not added else ["all"]
    return {
        "shared_with": [{"title": row.get("title"), "artists": row.get("artists") or [], "album": row.get("album"),
                         "duration_ms": row.get("duration_ms")} for row in tracks.values()],
        "scopes": scopes,
        "suggested_scope": "all" if all(map(alike, tracks.values())) else "one" if "one" in scopes else None,
    }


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


def reject_lossless_upgrade(config_file: Path, track_id: str, *, keep_copy: bool = False) -> bool:
    """Turn a new file down. With keep_copy, the current file is marked as fine, so BeetList stops looking."""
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
        if keep_copy:
            # This module is part of the list of findings.
            from possible_transcodes import KeepableFiles

            KeepableFiles(config_file).keep(review[1])
        state_store._write_json(request, {
            "track_id": track_id, "signature": file_signature(candidate), "sha256": audio_digest(candidate),
            "rejected_at": now_utc().isoformat(),
        })
        return True


def approve_lossless_upgrade(config_file: Path, track_id: str, *, keep_looking: bool = False, automatic: bool = False,
                             scope: object = None) -> bool:
    """Queue the approval and save what to look for next, because the monitor may only read the settings.

    If other songs use the current file, the scope says whether "all" of them or only this "one" gets the new file.
    The monitor's own approval leaves a mark in place. It names the old audio, so it ends when the file is replaced.
    """
    from replacement_apply import audio_digest, shared_copy_path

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
        shared = sharing(original, track_id)
        if shared is None:
            scope = None
        elif automatic:
            return False
        elif scope not in shared["scopes"]:
            raise ChoiceNeeded("Other songs use this file too.")
        try:
            digest = content_digest(candidate) if keep_looking else None
        except better_copies.UNREADABLE as error:
            raise ValueError("The new file's audio can't be identified.") from error
        # The operator's own approval takes over an automatic one, which can have started already.
        state_store._write_json(request, {**{key: value for key, value in existing.items() if key != "automatic"},
                                          **({"scope": scope} if scope else {})} if existing else {
            "track_id": track_id,
            "original_path": str(original),
            "approved_sha256": audio_digest(candidate),
            "approval_id": uuid4().hex,
            "approved_at": now_utc().isoformat(),
            **({"automatic": True} if automatic else {}), **({"scope": scope} if scope else {}),
        })
        if automatic:
            return True
        try:
            if keep_looking:
                target = (shared_copy_path(original, track_id, ".flac") if scope == "one"
                          else original if original.suffix.casefold() == ".flac" else original.with_suffix(".flac"))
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
