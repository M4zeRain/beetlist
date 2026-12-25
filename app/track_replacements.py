"""Queue reviewed replacements for incorrect library tracks."""

import fcntl
import logging
import re
import sqlite3
import subprocess
from collections.abc import Iterator
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from mutagen import MutagenError

from download_history import (
    audio_settings_for_history, download_attempt, record_audio_successes, success_entry, success_playlists,
)
from failure_backoff import now_utc, record_search, saved_time, search_due
import download_sources
from playlist_config import CONFIG_FILE, configured_playlist_id, load_playlists, playlist_library_only
from provider_cooldowns import ProvidersPaused, every_provider_paused
from rejected_audio import remember_or_warn
import release_details
from runtime_paths import MEDIA_DIR, STATE_ROOT
from snapshot_requests import snapshot_request_file
from spotiflac_download import DurationMismatch, validate_audio
from state_store import _read_json, _write_json, active_audio, load_playlist_state, reconciliation_lock


LOG = logging.getLogger(__name__)
_unreadable: set[str] = set()


def replacement_queue() -> Path | None:
    marker = snapshot_request_file()
    return marker.parent if marker is not None else None


def warn_once(request: Path, problem: str) -> None:
    """Log a request that can't be used. Open pages read the requests every few seconds."""
    if request.name not in _unreadable:
        _unreadable.add(request.name)
        LOG.warning("Skipped a replacement request that %s: %s", problem, request.name)


def read_request(request: Path) -> dict:
    """Return a saved request, or an empty one if it's missing. A damaged one lets its file be reported again."""
    try:
        job = _read_json(request)
    except ValueError:
        job = False
    if job is None or isinstance(job, dict):
        _unreadable.discard(request.name)
        return job or {}
    warn_once(request, "is damaged")
    # It may have been a rejection. A new report keeps this mark, so a known wrong recording stays protected.
    return {"rejected": True}


def saved_requests() -> Iterator[tuple[Path, dict]]:
    """List the saved requests. One that can't be read must not hold up the others."""
    queue = replacement_queue()
    for request in sorted(queue.glob("replacement-*.json")) if queue is not None else ():
        if not re.fullmatch(r"replacement-[a-f0-9]{64}\.json", request.name):
            continue
        try:
            yield request, read_request(request)
        except OSError as error:
            warn_once(request, f"can't be opened ({type(error).__name__})")


def library_copy_id(path: Path) -> str:
    return sha256(str(path).encode()).hexdigest()


def reported_library_copies() -> dict[str, set[str]]:
    """Index reported copy IDs by source track without exposing library paths."""
    reports = {}
    for request, job in saved_requests():
        if job.get("status") not in ("queued", "staged", "approved", "rejected", "failed", "stale"):
            continue
        track_id = job.get("track_id")
        if isinstance(track_id, str) and track_id:
            reports.setdefault(track_id, set()).add(request.stem.removeprefix("replacement-"))
    return reports


def is_reported_copy(track: dict, reports: dict[str, set[str]]) -> bool:
    track_id, path = track.get("spotify_track_id"), track.get("path")
    if not isinstance(track_id, str) or not isinstance(path, str) or not path:
        return False
    copies = reports.get(track_id)
    return bool(copies and library_copy_id(Path(path)) in copies)


def has_pending_replacement(path: Path) -> bool:
    """Whether a replacement still needs this file. One that can't be read may."""
    queue = replacement_queue()
    if queue is None:
        return False
    try:
        job = _read_json(queue / f"replacement-{library_copy_id(path)}.json")
    except (OSError, ValueError):
        return True
    if job is None:
        return False
    if not isinstance(job, dict):
        return True
    # A rejected replacement leaves the known wrong recording in place, so it still blocks upgrades.
    return (job.get("status") in ("queued", "staged", "approved", "rejected")
            or (job.get("status") == "failed" and job.get("rejected") is True))


def replacement_copies(
    config: Path, track_id: str, playlist_id: str | None = None, *,
    include_disabled: bool = False, require_sync: bool = False,
) -> dict:
    """Find exact current copies and every playlist that references them."""
    copies = {}
    memberships = {}
    for playlist in load_playlists(config):
        identifier = configured_playlist_id(playlist)
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
            raise ValueError("Invalid configured playlist ID")
        state = load_playlist_state(identifier) or {}
        title = state.get("name") or playlist["name"]
        enabled = include_disabled or playlist.get("enabled", True)
        can_stage = not require_sync or not playlist_library_only(playlist)
        for track in state.get("resolved", []):
            value = track.get("path")
            if not isinstance(value, str) or not value:
                continue
            path = Path(value)
            if path == MEDIA_DIR or not path.is_relative_to(MEDIA_DIR) or ".." in path.parts:
                continue
            memberships.setdefault(path, {})[identifier] = title
            if (track.get("spotify_track_id") == track_id and enabled and can_stage
                    and (playlist_id is None or identifier == playlist_id)
                    and type(track.get("duration_ms")) is int and track["duration_ms"] > 0):
                copies.setdefault(path, track)

    return {
        library_copy_id(path): (track, path, list(memberships[path].values()))
        for path, track in copies.items()
    }


def replacement_attempts(job: dict) -> list[dict]:
    if "attempts" in job:
        return job["attempts"]
    if job.get("finished_at") and job.get("status") in ("failed", "staged"):
        return [{"finished_at": job["finished_at"], "status": job["status"], "providers": []}]
    return []


def waits_for_provider(job: dict) -> bool:
    return job.get("status") == "queued" and bool(job.get("provider_retry_at"))


def source_editable(job: dict) -> bool:
    return job.get("status") in ("failed", "stale", "staged") or waits_for_provider(job)


def provider_wait(job: dict) -> str | None:
    """When a waiting replacement tries again. A saved link is used without waiting."""
    until = saved_time(job.get("provider_retry_at"))
    waiting = waits_for_provider(job) and not job.get("source_url") and until is not None and now_utc() < until
    return job["provider_retry_at"] if waiting else None


def replacement_status(config: Path, track_id: str, playlist_id: str | None) -> list[dict] | None:
    from replacement_apply import other_tracks

    queue = replacement_queue()
    if queue is None:
        return None
    results = []
    ready = replacement_copies(config, track_id, require_sync=True)
    limit = audio_settings_for_history(config).replacement_history_limit
    for copy_id, (_, path, playlists) in replacement_copies(config, track_id, playlist_id).items():
        job = read_request(queue / f"replacement-{copy_id}.json")
        status = job.get("status", "available")
        if job.get("track_id") != track_id:
            status = "occupied" if status in ("queued", "staged", "approved", "rejected") else "available"
            job = {}
        waits_for_sync = copy_id not in ready
        if status == "queued" and waits_for_sync:
            status = "waiting_for_sync"
        candidate = review_candidate_path(job, track_id, copy_id) if status == "staged" else None
        release = release_details.load(candidate) if candidate is not None else {}
        results.append({
            "copy_id": copy_id,
            "file": path.relative_to(MEDIA_DIR).as_posix(),
            "playlists": playlists,
            "other_tracks": len(other_tracks(path, track_id)),
            "status": status,
            "waits_for_sync": waits_for_sync,
            "review_file": job.get("review_file") if status == "staged" else None,
            "review_available": candidate is not None,
            "release_warning": release_details.isrc_warning(release),
            "other_album": release.get("album"),
            "source_url": job.get("source_url"),
            "source_editable": source_editable(job),
            "provider_retry_at": provider_wait(job),
            "duration_warning": job.get("duration_warning") if status in ("staged", "approved") else None,
            "apply_retry_at": job.get("apply_retry_at") if status == "approved" else None,
            "apply_failed": bool(job.get("apply_retry_at")) if status == "approved" else False,
            "apply_error": job.get("apply_error") if status == "approved" else None,
            "attempts": replacement_attempts(job)[:limit],
        })
    return results


def review_folder(job: dict, track_id: str, copy_id: str) -> Path:
    folder = Path("track-replacements") / copy_id / track_id
    generation = job.get("generation")
    if generation is not None:
        if not isinstance(generation, str) or not re.fullmatch(r"[a-f0-9]{32}", generation):
            raise ValueError("Invalid replacement generation.")
        folder /= generation
    return folder


def review_candidate_path(job: dict, track_id: str, copy_id: str) -> Path | None:
    if job.get("status") not in ("staged", "approved"):
        return None
    return saved_candidate_path(job, track_id, copy_id)


def saved_candidate_path(job: dict, track_id: str, copy_id: str) -> Path | None:
    if job.get("track_id") != track_id:
        return None
    folder = review_folder(job, track_id, copy_id)
    for name in ("candidate.flac", "candidate.opus"):
        relative = folder / name
        if job.get("review_file") != relative.as_posix():
            continue
        candidate = STATE_ROOT / relative
        if candidate.resolve() == STATE_ROOT.resolve() / relative and candidate.is_file():
            return candidate
    return None


def replacement_review(config: Path, track_id: str, copy_id: str) -> tuple[Path, str] | None:
    queue = replacement_queue()
    if queue is None:
        return None
    copy = replacement_copies(config, track_id).get(copy_id)
    if copy is None:
        return None
    job = read_request(queue / f"replacement-{copy_id}.json")
    path = review_candidate_path(job, track_id, copy_id)
    if path is None:
        return None
    _, original, _ = copy
    return path, f"{original.stem} (review){path.suffix}"


def queue_replacement(
    config: Path, track_id: str, copy_id: str, playlist_id: str | None, *, source_url: str | None = None,
) -> str:
    queue = replacement_queue()
    if queue is None:
        return "unavailable"
    if not re.fullmatch(r"[a-f0-9]{64}", copy_id):
        return "stale"

    request = queue / f"replacement-{copy_id}.json"
    with (queue / ".replacement-queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        if copy_id not in replacement_copies(config, track_id, playlist_id):
            return "stale"
        existing = read_request(request)
        if existing.get("status") in ("queued", "staged", "approved", "rejected"):
            if source_url and existing.get("track_id") == track_id and waits_for_provider(existing):
                _write_json(request, {**existing, "source_url": source_url})
            return existing["status"] if existing.get("track_id") == track_id else "occupied"

        # The file stays a known wrong copy, even when it's reported through another track that uses it.
        rejected = existing.get("rejected") is True
        if existing.get("track_id") != track_id:
            existing = {}
        generation = existing.get("generation") if existing.get("status") == "failed" else None
        job = {
            "status": "queued",
            "track_id": track_id,
            "queued_at": now_utc().isoformat(),
            "attempts": replacement_attempts(existing)[:audio_settings_for_history(config).replacement_history_limit],
            "generation": generation or uuid4().hex,
        }
        source = existing.get("source_url") if source_url is None else source_url
        if source:
            job["source_url"] = source
        if rejected:
            job["rejected"] = True
        _write_json(request, job)
        return "queued"


def save_replacement_source(
    config: Path, track_id: str, copy_id: str, playlist_id: str | None, source_url: str,
) -> str:
    queue = replacement_queue()
    if queue is None:
        return "unavailable"
    if not re.fullmatch(r"[a-f0-9]{64}", copy_id):
        return "stale"
    request = queue / f"replacement-{copy_id}.json"
    with (queue / ".replacement-queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = read_request(request)
        if job.get("track_id") != track_id or copy_id not in replacement_copies(config, track_id, playlist_id):
            return "stale"
        if not source_editable(job):
            return "occupied"
        if source_url:
            job["source_url"] = source_url
        else:
            job.pop("source_url", None)
        _write_json(request, job)
        return "saved"


def approve_replacement(config: Path, track_id: str, copy_id: str, playlist_id: str | None) -> str:
    from replacement_apply import audio_digest

    queue = replacement_queue()
    if queue is None:
        return "unavailable"
    if not re.fullmatch(r"[a-f0-9]{64}", copy_id):
        return "stale"
    request = queue / f"replacement-{copy_id}.json"
    with (queue / ".replacement-queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = read_request(request)
        if job.get("track_id") == track_id and job.get("status") in ("approved", "applied"):
            return job["status"]
        copy = replacement_copies(config, track_id, playlist_id).get(copy_id)
        candidate = review_candidate_path(job, track_id, copy_id)
        if copy is None or candidate is None:
            return "stale"
        track, original, _ = copy
        _write_json(request, {
            **job, "status": "approved", "original_path": str(original),
            "title": track.get("title"), "artists": track.get("artists") or [],
            "approved_sha256": audio_digest(candidate), "approval_id": uuid4().hex,
            "approved_at": now_utc().isoformat(),
        })
        return "approved"


def reject_replacement(config: Path, track_id: str, copy_id: str) -> str:
    queue = replacement_queue()
    if queue is None:
        return "unavailable"
    if not re.fullmatch(r"[a-f0-9]{64}", copy_id):
        return "stale"
    request = queue / f"replacement-{copy_id}.json"
    with (queue / ".replacement-queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = read_request(request)
        if (job.get("status") != "staged" or review_candidate_path(job, track_id, copy_id) is None
                or copy_id not in replacement_copies(config, track_id)):
            return "stale"
        _write_json(request, {**job, "status": "rejected"})
        return "rejected"


def apply_rejected_replacements() -> bool:
    """Discard rejected candidates and leave their reports open. The caller holds the reconciliation lock."""
    from ytptube_fallback import original_fallback_sources

    changed = False
    for request, _ in saved_requests():
        try:
            with (request.parent / ".replacement-queue.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                job = read_request(request)
                if job.get("status") != "rejected":
                    continue
                track_id = job["track_id"]
                candidate = saved_candidate_path(job, track_id, request.stem.removeprefix("replacement-"))
                if candidate is not None:
                    remember_or_warn(track_id, candidate, sources=original_fallback_sources(candidate))
                    candidate.unlink()
                for key in ("review_file", "duration_warning"):
                    job.pop(key, None)
                _write_json(request, {**job, "status": "failed", "rejected": True})
                changed = True
                LOG.info("Discarded the rejected replacement for %s", track_id)
        except (OSError, ValueError, KeyError, TypeError):
            LOG.exception("Could not discard a rejected replacement")
    return changed


def clean_applied_replacement(request: Path, job: dict) -> None:
    if "review_file" not in job and "attempts" not in job:
        return
    track_id = job["track_id"]
    copy_id = request.stem.removeprefix("replacement-")
    candidate = saved_candidate_path(job, track_id, copy_id)
    if candidate is not None:
        candidate.unlink(missing_ok=True)
    completed = {key: job[key] for key in ("track_id", "status", "approval_id", "applied_at", "replacement_path")
                 if key in job}
    _write_json(request, completed)


def apply_queued_replacement(config: Path = CONFIG_FILE) -> bool:
    from lossless_upgrades import queue_upgrade
    from replacement_apply import (
        ReplacementIndexError, apply_candidate, apply_shared_candidate, other_tracks, shared_copy_path,
    )

    queue = replacement_queue()
    if queue is None:
        return False
    for request, saved in saved_requests():
        if saved.get("status") != "approved":
            continue
        with reconciliation_lock():
            job = read_request(request)
            if job.get("status") != "approved":
                continue
            retry_at = job.get("apply_retry_at")
            if retry_at and now_utc() < datetime.fromisoformat(retry_at):
                continue
            copy_id = request.stem.removeprefix("replacement-")
            track_id = job["track_id"]
            try:
                original = Path(job["original_path"])
                candidate = review_candidate_path(job, track_id, copy_id)
                if (candidate is None or library_copy_id(original) != copy_id
                        or not re.fullmatch(r"[A-Za-z0-9]{22}", track_id)
                        or not re.fullmatch(r"[a-f0-9]{32}", job["approval_id"])):
                    raise ValueError("The reviewed replacement is unavailable.")
                folder = STATE_ROOT / "replacement-originals" / copy_id / job["approval_id"]
                archive = folder / original.name
                if folder.resolve() != folder:
                    raise ValueError("The original backup directory is a symbolic link.")
                separate = shared_copy_path(original, track_id, candidate.suffix).exists()
                shared = not archive.exists() and (separate or bool(other_tracks(original, track_id)))
                # Once the archive or separate file exists, finish any interrupted file and database updates.
                started = archive.exists() or separate
                if not started and copy_id not in replacement_copies(config, track_id, require_sync=True):
                    continue
                if not shared:
                    folder.mkdir(mode=0o700, parents=True, exist_ok=True)
                expected = job.get("original_signature")
                if expected and not started:
                    current = original.stat()
                    if [current.st_ino, current.st_size, current.st_mtime_ns] != expected:
                        raise ValueError("The original changed since the candidate was staged.")
                with active_audio("applying", {"spotify_track_id": track_id, "title": job.get("title") or original.stem,
                                               "artists": job.get("artists")}):
                    if shared:
                        target = apply_shared_candidate(candidate, original, track_id, job["approved_sha256"])
                    else:
                        target = apply_candidate(candidate, original, archive, track_id, job["approved_sha256"])
                applied_at = now_utc().isoformat()
                if shared:
                    archive_id = f"separate_replacement:{job['approval_id']}"
                else:
                    _write_json(folder / "archive.json", {
                        "file": archive.name,
                        "archived_at": applied_at,
                        "original_file": original.relative_to(MEDIA_DIR).as_posix(),
                        "replacement_path": str(target),
                    })
                    archive_id = "superseded_by_replacement:" + archive.relative_to(STATE_ROOT).as_posix()
                track = {"spotify_track_id": track_id, "title": job.get("title") or original.stem, "artists": job.get("artists") or []}
                providers = next((row["providers"] for row in replacement_attempts(job) if row["status"] == "staged"), [])
                playlists = success_playlists(config, {track_id}, library_path=str(target))[track_id]
                record_audio_successes([
                    success_entry("replacement", archive_id, track, applied_at, providers,
                                  playlist_ids=playlists or None, library_path=target)
                ], config)
                job.update(status="applied", applied_at=applied_at, replacement_path=str(target))
                job.pop("apply_retry_at", None)
                job.pop("apply_error", None)
                if job.get("queue_upgrade") and download_sources.load_settings(config).upgrades == "automatic":
                    queue_upgrade(track_id)
                LOG.info("Applied reviewed replacement for %s", track_id)
            except (OSError, ValueError, KeyError, TypeError, MutagenError, sqlite3.Error) as error:
                if isinstance(error, ReplacementIndexError):
                    job["apply_error"] = error.code
                elif isinstance(error, PermissionError):
                    job["apply_error"] = "permission"
                elif isinstance(error, sqlite3.Error):
                    job["apply_error"] = "library_db"
                elif isinstance(error, FileNotFoundError):
                    job["apply_error"] = "missing_file"
                else:
                    job["apply_error"] = "validation" if isinstance(error, ValueError) else "unknown"
                job["apply_retry_at"] = (now_utc() + timedelta(minutes=5)).isoformat()
                LOG.exception("Could not apply the reviewed replacement for %s", track_id)
            with (queue / ".replacement-queue.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                _write_json(request, job)
                if job["status"] == "applied":
                    clean_applied_replacement(request, job)
            return job["status"] == "applied"
    return False


def trim_replacement_history(limit: int) -> None:
    queue = replacement_queue()
    if queue is None:
        return
    requests = [request for request, _ in saved_requests()]
    if not requests:
        return
    with (queue / ".replacement-queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        for request in requests:
            job = read_request(request)
            if job.get("status") == "applied":
                clean_applied_replacement(request, job)
                continue
            attempts = job.get("attempts", [])
            if len(attempts) > limit:
                _write_json(request, {**job, "attempts": attempts[:limit]})


def retry_approved_replacement(queue: Path, request: Path, track_id: str) -> bool:
    with (queue / ".replacement-queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = read_request(request)
        if job.get("track_id") != track_id or job.get("status") != "approved" or not job.get("apply_retry_at"):
            return False
        job.pop("apply_retry_at")
        job.pop("apply_error", None)
        _write_json(request, job)
        return True


def retry_playlist_replacements(config: Path, playlist_id: str) -> int | None:
    queue = replacement_queue()
    if queue is None:
        return None

    state = load_playlist_state(playlist_id) or {}
    retried = set()
    for track in state.get("resolved", []):
        track_id, path = track.get("spotify_track_id"), track.get("path")
        if not isinstance(track_id, str) or not re.fullmatch(r"[A-Za-z0-9]{22}", track_id):
            continue
        if not isinstance(path, str) or not path:
            continue
        copy_id = library_copy_id(Path(path))
        if copy_id in retried:
            continue
        path_to_request = queue / f"replacement-{copy_id}.json"
        request = read_request(path_to_request)
        if request.get("track_id") != track_id:
            continue
        if request.get("status") in ("failed", "stale"):
            if queue_replacement(config, track_id, copy_id, playlist_id) == "queued":
                retried.add(copy_id)
        elif request.get("status") == "approved" and request.get("apply_retry_at"):
            if retry_approved_replacement(queue, path_to_request, track_id):
                retried.add(copy_id)
    return len(retried)


def stage_queued_replacement(config: Path) -> None:
    """Attempt one requested replacement while leaving library files untouched."""
    uses_providers = "lossless" in download_sources.plan(config, "incorrect")
    for request, saved in saved_requests():
        if saved.get("status") != "queued":
            continue
        with reconciliation_lock():
            job = read_request(request)
            if job.get("status") != "queued":
                continue
            # A link is used right away, even while every lossless provider is paused.
            if uses_providers and provider_wait(job):
                continue
            if finish_replacement(config, request, job):
                return


def save_attempt(request: Path, started: dict, job: dict) -> None:
    """Save the result and keep a link that someone changed during the attempt."""
    with (request.parent / ".replacement-queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        latest = read_request(request)
        if (waits_for_provider(latest) and latest.get("track_id") == started["track_id"]
                and latest.get("source_url") != started.get("source_url")):
            job = {**job, "source_url": latest.get("source_url")}
            if job["status"] == "failed":
                job["status"] = "queued"
        _write_json(request, job)


def no_upgrade_source_answered(config: Path, outcomes: list[dict]) -> bool:
    """Return whether the best upgrade source had no chance yet, so that an upgrade goes ahead of the others."""
    first = next(iter(download_sources.plan(config, "upgrade")), None)
    lossless = [row for row in outcomes if not row["provider"].startswith("ytptube")]
    return first == "soulseek" or first == "lossless" and (not lossless or every_provider_paused(lossless))


def finish_replacement(config: Path, request: Path, job: dict) -> bool:
    from lossless_upgrades import UpgradeCandidateError, stage_replacement_candidate

    copy_id = request.stem.removeprefix("replacement-")
    track_id = job.get("track_id")
    if not isinstance(track_id, str) or not re.fullmatch(r"[A-Za-z0-9]{22}", track_id):
        _write_json(request, {**job, "status": "stale"})
        return True
    copy = replacement_copies(config, track_id, require_sync=True).get(copy_id)
    if copy is None:
        if copy_id in replacement_copies(config, track_id, include_disabled=True):
            return False
        _write_json(request, {**job, "status": "stale"})
        return True
    track, original, _ = copy
    if not original.is_file() or original.resolve() != original:
        _write_json(request, {**job, "status": "stale"})
        return True
    fingerprint = original.stat()
    folder = STATE_ROOT / review_folder(job, track_id, copy_id)
    candidates = [folder / "candidate.flac", folder / "candidate.opus"]
    attempt = None
    status = "failed"
    started = dict(job)
    settings = audio_settings_for_history(config)
    search_now = search_due(job, settings.retry_limit)
    choices, sources = download_sources.load_settings(config), download_sources.plan(config, "incorrect")
    # YTPTube keeps its place without the search, because it also downloads links.
    order = tuple(source for source, _ in choices.steps["incorrect"] if source in ("web", *sources))
    try:
        if folder.resolve() != folder or any(path.is_symlink() for path in candidates):
            raise ValueError("Replacement staging path is a symbolic link.")
        folder.mkdir(parents=True, exist_ok=True)
        candidate = next((path for path in candidates if path.is_file()), None)
        if candidate is None:
            with download_attempt("replacement", track, config_file=config) as attempt:
                try:
                    candidate = stage_replacement_candidate(
                        track, folder, attempt["providers"], order=order, source_url=job.get("source_url"), original=original,
                        search_replacement="web" in sources, search_while_paused=search_now,
                    )
                except UpgradeCandidateError as error:
                    attempt["failure_reason"] = error.reason
                    raise
                attempt["status"] = "staged"
                if candidate.suffix != ".flac" and choices.upgrades == "automatic" and no_upgrade_source_answered(
                        config, attempt["providers"]):
                    job["queue_upgrade"] = True
        if candidate.suffix == ".flac" or (candidate.suffix == ".opus" and job.get("source_url")):
            try:
                validate_audio(candidate, track["duration_ms"])
            except DurationMismatch as error:
                job["duration_warning"] = {
                    "expected_seconds": round(error.expected, 1),
                    "received_seconds": round(error.received, 1),
                }
        status = "staged"
        job["review_file"] = candidate.relative_to(STATE_ROOT).as_posix()
        job["title"], job["artists"] = track.get("title"), track.get("artists") or []
        job["original_signature"] = [fingerprint.st_ino, fingerprint.st_size, fingerprint.st_mtime_ns]
        LOG.info("Staged replacement for track %s at %s", track_id, candidate)
    except ProvidersPaused as paused:
        if search_now:
            record_search(job, settings.retry_limit)
        save_attempt(request, started, {**job, "provider_retry_at": paused.until.isoformat()})
        return True
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, MutagenError):
        LOG.exception("Could not stage replacement for track %s", track_id)
    finished_at = now_utc().isoformat()
    attempts = replacement_attempts(job)
    if attempt is not None:
        attempts = [attempt, *attempts][:settings.replacement_history_limit]
    save_attempt(request, started, {**job, "status": status, "finished_at": finished_at, "attempts": attempts})
    return True
