"""Serve the local BeetList dashboard and playlist status API."""

import argparse
import json
import math
import os
import re
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs
from wsgiref.simple_server import make_server

from yaml import YAMLError

from audio_check_worker import load_result, review_key, saved_check_file
from audio_quality import LOSSY_FORMATS
from download_history import audio_settings_for_history, download_history_response
from failure_backoff import failure_retry_time, now_utc, parse_iso
from fallback_reviews import list_reviews, requested_source, review_candidate
from own_songs import without_file
from playlist_artwork import live_spotify_artwork
from possible_transcodes import KeepableFiles
from playlist_cover_cache import cover_details, local_cover_status, read_playlist_cover
from library_audio import can_play
from music_services import DEFAULT, SERVICES, TRACK_ID, of_playlist, of_song
from playlist_config import (
    is_settings_database,
    CONFIG_FILE, DEFAULT_POLL_INTERVAL, SPOTIFY_PLAYLIST_PAGE_SIZE, configured_playlist_id, load_enabled_playlists, load_playlists, next_playlist_check,
    playlist_library_only, playlist_poll_interval, playlist_quality,
)
from provider_cooldowns import public_pauses
from quality_goals import Goals, converts, file_path, load_goals
from release_details import isrc_warning, load as load_release_details
from provider_outcomes import PROVIDER_ID, validated_outcomes
from replacement_apply import users_of_files
from runtime_paths import MEDIA_DIR
from song_links import shown as shown_links
from song_source import read_source, source_of
from snapshot_requests import (
    audio_request_file, full_refresh_request_file, request_pending, snapshot_request_file, upgrade_retry_file,
)
import conversions
import download_sources
import file_choices
import playlist_order
import soulseek_queue
from state_store import (
    TRANSFER_FIELDS, _read_json, load_active_audio, load_audio_quality_report, load_orphan_report, load_playlist_checks,
    load_library_songs, load_playlist_poll_default,
    load_playlist_state, load_run_status, load_spotify_backoff, load_spotify_check_outcomes,
    load_spotify_request_usage, load_track_file_report,
)
from track_replacements import (
    has_pending_replacement, is_reported_copy, library_copy_id, replacement_status, reported_library_copies,
    review_candidate_path, saved_requests,
)
from upgrade_review import review_duration_warning, sharing, staged_lossless_reviews, upgrade_approval_path


FAVICON = Path(__file__).with_name("favicon.svg").read_bytes()


ACTIVE_STAGES = ("starting", "checking", "downloading", "searching", "waiting", "receiving", "verifying")


def public_run(status: dict | None) -> dict | None:
    if status is None:
        return None

    run = {key: status.get(key) for key in (
        "status", "started_at", "finished_at", "dry_run", "library_only", "resolved", "missing",
    )}
    operation = status.get("operation")
    if operation in ("missing_downloads", "spotify_reconciliation", "library_reconciliation", "playlist_sync"):
        run["operation"] = operation
    error = status.get("error")
    run["error"] = {key: error[key] for key in ("type", "http_status") if key in error} if error else None

    download = status.get("download")
    run["download"] = None
    if download:
        track = {key: download.get(key) for key in ("spotify_track_id", "title", "artists", "index", "count")}
        phase = download.get("phase")
        if phase in ("waiting", "receiving", "verifying", "importing"):
            track["phase"] = phase
        provider = download.get("provider")
        if isinstance(provider, str) and provider.strip():
            track["provider"] = provider.strip()
        progress = download.get("progress")
        track["progress"] = {key: progress.get(key) for key in TRANSFER_FIELDS} if progress else None
        run["download"] = track
    return run


def optional_playlist_state(playlist_id: str) -> dict:
    try:
        state = load_playlist_state(playlist_id)
    except (OSError, ValueError):
        return {}
    return state if isinstance(state, dict) else {}


def saved_result(state: dict) -> dict[str, int] | None:
    resolved, missing = state.get("resolved"), state.get("missing")
    if not isinstance(resolved, list) or not isinstance(missing, list):
        return None
    return {"resolved": len(resolved), "missing": len(missing)}


def spotify_check_schedule(
    playlist_id: str, interval: int, checked_at: object, pause_until: float, *, group_pending: bool,
    outcome: object = None, full_group_pending: bool = False, enabled: bool = True,
) -> dict:
    marker = snapshot_request_file(playlist_id)
    full_marker = full_refresh_request_file(playlist_id)
    full_queued = enabled and (full_group_pending or request_pending(full_marker))
    queued = enabled and (full_queued or request_pending(marker) or bool(interval and group_pending))
    last_checked = -math.inf
    if type(checked_at) in (float, int) and math.isfinite(checked_at):
        last_checked = min(checked_at, now_utc().timestamp())
    next_check = next_playlist_check(last_checked, interval, manual=queued) if enabled else None
    result = {
        "interval_seconds": interval, "queued": queued,
        "last_attempt_at": epoch_timestamp(last_checked),
        "next_at": epoch_timestamp(max(next_check, pause_until)) if next_check is not None else None,
    }
    if full_queued:
        result["full_refresh_queued"] = True
    if isinstance(outcome, dict):
        attempted_at = outcome.get("at")
        name = outcome.get("outcome")
        if (type(attempted_at) in (float, int) and attempted_at >= last_checked
                and name in ("succeeded", "failed", "rate_limited")):
            timestamp = epoch_timestamp(attempted_at)
            if timestamp:
                result.update(last_attempt_at=timestamp, last_outcome=name)
    return result


def epoch_timestamp(timestamp: float) -> str | None:
    if math.isfinite(timestamp):
        try:
            return datetime.fromtimestamp(timestamp, timezone.utc).isoformat()
        except (OverflowError, OSError, ValueError):
            pass
    return None


def playlist_status(config_file: Path, pauses: dict[str, dict] | None = None) -> dict:
    library_only = os.environ.get("BEETLIST_LIBRARY_ONLY") == "1"
    quality, _ = lossy_inventory()
    if quality:
        kept = files_to_keep(config_file)
        quality = {path: track for path, track in quality.items() if path not in kept}
    try:
        checked = load_playlist_checks()
    except (OSError, ValueError):
        checked = {}
    try:
        default_interval = load_playlist_poll_default() or DEFAULT_POLL_INTERVAL
    except (OSError, ValueError):
        default_interval = DEFAULT_POLL_INTERVAL
    try:
        outcomes = load_spotify_check_outcomes()
    except (OSError, ValueError):
        outcomes = {}
    pauses = pauses or {}
    group = snapshot_request_file()
    group_pending = group is not None and group.is_file()
    full_group = full_refresh_request_file()
    full_group_pending = full_group is not None and full_group.is_file()
    reports = reported_library_copies()
    entries = []
    for playlist in load_playlists(config_file):
        playlist_id = configured_playlist_id(playlist)
        if not isinstance(playlist_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", playlist_id):
            raise ValueError("Invalid configured playlist ID")
        service = of_playlist(playlist)
        pause = pauses.get(service.key)
        counted = service.key == DEFAULT
        enabled = playlist.get("enabled", True)
        playlist_is_library_only = library_only or playlist_library_only(playlist)
        download_request = audio_request_file("download", playlist_id) if enabled and not playlist_is_library_only else None
        state = optional_playlist_state(playlist_id)
        artwork = live_spotify_artwork(state.get("spotify_artwork"), now_utc())
        local_cover, cover_from_spotify = cover_details(playlist_id, playlist.get("m3u_name"))
        total = state.get("spotify_track_total")
        if type(total) is not int or total < 0:
            cached = state.get("tracks")
            total = len(cached) if isinstance(cached, list) else None
        estimate = 1 + max(1, math.ceil(total / SPOTIFY_PLAYLIST_PAGE_SIZE)) if total is not None and counted else None
        alias = playlist["name"]
        title = state.get("name") or playlist.get("display_name")
        latest_run = public_run(load_run_status(playlist_id))
        has_run_counts = (
            latest_run is not None and latest_run["resolved"] is not None and latest_run["missing"] is not None
        )
        lossy = playlist_lossy_tracks(state, quality)
        resolved = state.get("resolved")
        incorrect = None
        if isinstance(resolved, list):
            incorrect = sum(isinstance(track, dict) and is_reported_copy(track, reports) for track in resolved)
        saved_counts = saved_result(state)
        own = playlist.get("local_entries", [])
        track_counts = None
        if incorrect and saved_counts is not None:
            track_counts = {**saved_counts, "resolved": saved_counts["resolved"] - incorrect, "incorrect": incorrect}
        entries.append({
            "playlist_id": playlist_id,
            "source_name": service.name,
            "source_url": service.playlist_link(playlist_id),
            "name": alias,
            "local_cover": local_cover_status(playlist_id, playlist.get("m3u_name"), local_cover is not None),
            "display_name": title if isinstance(title, str) and title.strip() else alias,
            "library_only": playlist_is_library_only,
            "quality": playlist_quality(playlist),
            "lossless_downloads": playlist.get("lossless_downloads", "convert"),
            "missing_download_queued": request_pending(download_request),
            "enabled": enabled,
            "poll_interval_seconds": playlist_poll_interval(playlist),
            "spotify_check": spotify_check_schedule(
                playlist_id, playlist_poll_interval(playlist, default_interval),
                checked.get(playlist_id), parse_iso(pause["retry_until"]).timestamp() if pause else -math.inf, group_pending=group_pending,
                outcome=outcomes.get(playlist_id), full_group_pending=full_group_pending, enabled=enabled,
            ),
            "full_refresh_request_estimate": estimate if enabled else None,
            # Without this, the page would call the number unknown.
            **({} if counted else {"requests_counted": False}),
            "lossy_tracks": len(lossy) if lossy is not None else None,
            "incorrect_tracks": incorrect,
            "track_counts": track_counts,
            "added_tracks": {"count": len(own), "without_file": len(without_file(own, state))} if own else None,
            "latest_run": latest_run,
            "saved_result": None if has_run_counts else saved_counts,
            **({"cover_url": artwork} if artwork else {}),
            **({"cover_sidecar_url": f"/api/playlists/{playlist_id}/cover?v={local_cover}",
                "cover_sidecar_from_spotify": cover_from_spotify}
               if local_cover is not None else {}),
        })
    sort, custom = playlist_order.load_order(config_file)
    return {
        "playlists": playlist_order.arranged(entries, sort, custom),
        "playlist_order": {"sort": sort, "custom": custom is not None},
        "lossy_tracks": len(quality) if quality is not None else None,
        "spotify_default_interval_seconds": default_interval,
        "spotify_schedule_editable": is_settings_database(config_file),
    }


def lossy_inventory() -> tuple[dict[str, dict] | None, str | None]:
    try:
        report = load_audio_quality_report()
    except (OSError, ValueError):
        return None, None
    tracks = report.get("tracks") if isinstance(report, dict) else None
    if not isinstance(tracks, list):
        return None, None

    inventory = {}
    for track in tracks:
        path = track.get("path") if isinstance(track, dict) else None
        if not isinstance(path, str) or not path:
            continue
        key = os.path.normpath(MEDIA_DIR / path)
        inventory[key] = {
            "title": saved_text(track.get("title")) or Path(path).stem,
            "artist": saved_text(track.get("artist")),
            "format": saved_text(track.get("format")),
            "bit_depth": positive_int(track.get("bit_depth")),
            "sample_rate_hz": positive_int(track.get("sample_rate_hz")),
        }
    return inventory, public_timestamp(report.get("generated_at"))


def saved_text(value: object) -> str:
    return value if isinstance(value, str) else ""


def positive_int(value: object) -> int | None:
    return value if type(value) is int and value > 0 else None


def files_to_keep(config_file: Path) -> set[str]:
    """Return the lossy files that the user wants to keep, for themselves or with their playlists, so that they no longer count as lossy."""
    try:
        songs = load_library_songs()
        waiting = file_choices.requested()
    except (OSError, ValueError):
        return set()
    chosen = {os.path.normpath(song["path"]): song.get("choice") for song in songs.values()}
    chosen.update({str(path): choice for path, choice in waiting.values()})
    goals = {str(path) for path in load_goals(config_file).lossy_files}
    return {path for path, choice in chosen.items() if choice == "fine"} | {path for path in goals if chosen.get(path) != "look"}


def playlist_totals_response(config_file: Path, playlist_id: str) -> tuple[int, dict]:
    """Say how many songs and files a playlist has, and how much space they take. A file that several songs share counts once."""
    try:
        playlist = next((playlist for playlist in load_playlists(config_file) if configured_playlist_id(playlist) == playlist_id), None)
        if playlist is None:
            return 404, {"error": "Playlist not found"}
        state = load_playlist_state(playlist_id) or {}
        report = load_track_file_report()
        source, own = state.get("tracks"), state.get("local_tracks") or []
        paths = [track["path"] for track in (*(state.get("resolved") or ()), *own) if track.get("path")]
        sizes = {path: positive_int((report.get(path) or {}).get("size_bytes")) for path in paths}
        lossless = {path for path in sizes if is_lossless(path, report.get(path))}
        # What another playlist wants as lossless stays that way, whatever this one is set to. A disabled one has no say.
        lossy = [file_path(path) for path in sizes if path not in lossless] if playlist.get("enabled", True) else []
        stays_lossy = load_goals(config_file, as_lossy=playlist_id).lossy_files if lossy else {}
        waiting = {request["path"] for request in conversions.saved_requests().values() if not request.get("failed")}
        # Only what is saved counts here, and not what the open form would change.
        goals = load_goals(config_file).lossy_files if lossless and playlist.get("quality") == "lossy" else {}
        convertible = {path for path in lossless if path.endswith(".flac") and file_path(path) in goals and str(file_path(path)) not in waiting}
        return 200, {"songs": len(source) + max(len(own), len(playlist.get("local_entries", []))) if isinstance(source, list) else None, "with_file": len(paths), "files": len(sizes),
                     "size_bytes": sum(filter(None, sizes.values())), "unmeasured": sum(size is None for size in sizes.values()),
                     "lossless": {"files": len(lossless), "size_bytes": sum(sizes[path] or 0 for path in lossless)},
                     "convertible": {"files": len(convertible), "size_bytes": sum(sizes[path] or 0 for path in convertible)},
                     "converting": sum(str(file_path(path)) in waiting for path in sizes),
                     "shared_with_lossless": sum(path not in stays_lossy for path in lossy)}
    except (OSError, ValueError, KeyError, TypeError, AttributeError, YAMLError):
        return 503, {"error": "The playlist's totals are unavailable"}


def is_lossless(path: str, details: object) -> bool:
    kind = saved_text(details.get("format")) if isinstance(details, dict) else ""
    return (kind or Path(path).suffix.removeprefix(".")).strip().casefold() not in LOSSY_FORMATS


def playlist_lossy_tracks(state: dict, inventory: dict[str, dict] | None) -> list[dict] | None:
    resolved = state.get("resolved")
    if inventory is None or not isinstance(resolved, list):
        return None

    matches = {}
    for track in resolved:
        path = track.get("path") if isinstance(track, dict) else None
        if isinstance(path, str) and path:
            key = os.path.normpath(MEDIA_DIR / path)
            if key in inventory:
                matches[key] = inventory[key]
    return list(matches.values())


SHOWN_MEASUREMENTS = ("codec", "bit_depth", "sample_rate_hz", "bitrate_bps", "size_bytes", "seconds",
                      "content_up_to_hz", "rumble_db")
CHECK_PATIENCE_SECONDS = 600


def saved_tracks(config_file: Path) -> dict[str, dict]:
    found = {}
    for playlist in load_playlists(config_file):
        saved = optional_playlist_state(configured_playlist_id(playlist))
        for track in [*saved.get("resolved", []), *saved.get("missing", [])]:
            if track.get("spotify_track_id"):
                found[track["spotify_track_id"]] = track
    return found


def delivering_provider(outcomes: object) -> str | None:
    return next((row["provider"] for row in validated_outcomes(outcomes) if row["outcome"] == "downloaded"), None)


def audio_comparison(review_id: str, candidate: Path | None, audio_url: str, expected_seconds: float | None, *,
                     since: datetime | None = None) -> dict:
    """Describe the saved audio checks for one review. The user's own files can be older than the wait for their checks."""
    try:
        result = load_result(review_id, candidate) if candidate is not None else None
        age = now_utc().timestamp() - (since.timestamp() if since else candidate.stat().st_mtime) if candidate is not None else None
    except OSError:
        result = age = None
    comparison = {"state": "checking" if result is None and age is not None and age < CHECK_PATIENCE_SECONDS else "unavailable",
                  "candidate": {"audio_url": audio_url}, "current": None, "expected_seconds": expected_seconds,
                  "similarity": None, "warnings": []}
    if result is None or result.get("error"):
        return comparison

    key = review_key(review_id)

    def describe(copy: str, copy_audio_url: str | None) -> dict:
        return {
            **{name: result[copy].get(name) for name in SHOWN_MEASUREMENTS},
            "spectrum_url": f"/api/reviews/{key}/{copy}/spectrum" if saved_check_file(key, copy, "spectrum") else None,
            "audio_url": copy_audio_url,
        }

    playable = saved_check_file(key, "current", "audio")
    return {
        **comparison, "state": "ready", "candidate": describe("candidate", audio_url),
        "current": describe("current", f"/api/reviews/{key}/current/audio" if playable else None) if result["current"] else None,
        "similarity": result["similarity"], "warnings": result["warnings"],
    }


def add_release_details(row: dict, release: dict) -> None:
    """Tell the operator when a file's own tags name another recording or album than the song's service."""
    if warning := isrc_warning(release, of_song(row.get("track_id")).name):
        row["comparison"]["warnings"] = [*row["comparison"]["warnings"], {"code": "isrc", "text": warning}]
    if release.get("album"):
        row["other_album"] = {**release["album"], "service": of_song(row.get("track_id")).name}


def file_sources() -> dict[str, dict]:
    """Return where the library's files came from, as far as it is known."""
    try:
        report = load_track_file_report()
    except (OSError, ValueError):
        return {}
    return {row["library_path"]: source for row in report.values()
            if (source := source_of(row)) and isinstance(row.get("library_path"), str)}


def becomes_opus(candidate: Path | None, handling: str | None) -> dict:
    """Say that the file is converted once it's approved, because its playlists are lossy."""
    return {"converts": True} if candidate is not None and candidate.suffix == ".flac" and converts(handling) else {}


def review_queue_response(config_file: Path) -> tuple[int, dict]:
    try:
        tracks = []
        can_reject = snapshot_request_file() is not None
        known = saved_tracks(config_file)
        durations = {track_id: round(track["duration_ms"] / 1000, 1) for track_id, track in known.items()
                     if positive_int(track.get("duration_ms"))}

        sources, goals = file_sources(), load_goals(config_file)

        def add(candidate: Path | None, row: dict, release: dict | None = None) -> None:
            tracks.append({**row, "current_source": sources.get(row.get("file")),
                           "new_source": read_source(candidate) if candidate else None, "comparison": audio_comparison(
                row["id"], candidate, row["download_url"] + "?preview=1", durations.get(row["track_id"]))})
            if row["kind"] == "replacement":
                # The copy was reported as incorrect, so other audio is what the operator expects.
                comparison = tracks[-1]["comparison"]
                comparison["warnings"] = [warning for warning in comparison["warnings"] if warning["code"] != "different"]
            add_release_details(tracks[-1], (load_release_details(candidate) if candidate else {}) if release is None else release)

        for review in list_reviews(config_file):
            if review["decision"] is not None:
                continue
            track_id = review["track_id"]
            url = f"/api/tracks/{track_id}/fallback-review"
            add(review_candidate(track_id), {
                "id": f"fallback:{track_id}", "track_id": track_id, "kind": "fallback",
                "title": review["title"], "artists": review["artists"], "playlists": review["playlists"],
                "download_url": url, "approve_url": url if review["can_approve"] else None,
                "approval": {"decision": "approve"}, "duration_warning": review.get("duration_warning"),
                "source": review["source"], **{key: review[key] for key in ("provider", "original_file", "found_as", "waits_because") if key in review},
                "reject_url": url if can_reject else None,
                "rejection": {"decision": "reject"},
                **becomes_opus(review_candidate(track_id), goals.for_track(track_id)),
            }, review.get("release", {}))

        staged = {}
        for path, job in saved_requests():
            if path.is_symlink():
                continue
            copy_id = path.stem.removeprefix("replacement-")
            track_id = job.get("track_id")
            if job.get("status") == "staged" and isinstance(track_id, str) and TRACK_ID.fullmatch(track_id):
                staged.setdefault(track_id, {})[copy_id] = job
        for track_id, jobs in staged.items():
            for copy in replacement_status(config_file, track_id, None) or []:
                copy_id = copy["copy_id"]
                job = jobs.get(copy_id)
                if job is None or not copy["review_available"]:
                    continue
                url = f"/api/tracks/{track_id}/replacement"
                candidate = review_candidate_path(job, track_id, copy_id)
                goal = goals.for_replacement(file_path(copy["file"]), track_id, shared=bool(copy["other_tracks"]))
                add(candidate, {
                    "id": f"replacement:{track_id}:{copy_id}", "track_id": track_id, "kind": "replacement",
                    "title": job.get("title") or Path(copy["file"]).stem, "artists": job.get("artists") or [],
                    "playlists": copy["playlists"], "file": copy["file"], "other_tracks": copy["other_tracks"],
                    "duration_warning": copy["duration_warning"],
                    "download_url": f"{url}/{copy_id}/review", "approve_url": url,
                    "approval": {"action": "approve", "copy_id": copy_id},
                    "provider": next((delivering_provider(attempt["providers"]) for attempt in copy["attempts"]
                                      if attempt["status"] == "staged"), None),
                    **{key: value for key, value in (job.get("soulseek_file") or {}).items() if key in ("original_file", "found_as")},
                    "reject_url": url, "rejection": {"action": "reject", "copy_id": copy_id}, **becomes_opus(candidate, goal),
                })

        inventory, _ = lossy_inventory()
        users = keepable = None
        eligible_upgrades = {track_id for track_id, _, _ in staged_lossless_reviews(config_file, enabled_only=True)}
        for track_id, original, candidate in staged_lossless_reviews(config_file):
            approval = upgrade_approval_path(track_id)
            if approval is not None and approval.is_file():
                continue
            playable = (inventory or {}).get(str(original), {})
            saved = _read_json(candidate.with_name("retry.json")) or {}
            track = known.get(track_id, {})
            url = f"/api/tracks/{track_id}"
            add(candidate, {
                "id": f"upgrade:{track_id}", "track_id": track_id, "kind": "upgrade",
                "title": playable.get("title") or track.get("title") or original.stem,
                "artists": [playable["artist"]] if playable.get("artist") else track.get("artists") or [],
                "better_copy": original.suffix.casefold() == ".flac",
                "file": original.relative_to(MEDIA_DIR).as_posix() if original.is_relative_to(MEDIA_DIR) else None,
                "download_url": f"{url}/upgrade-review",
                "duration_warning": review_duration_warning(candidate),
                "provider": delivering_provider(saved.get("providers")),
                **{key: saved[key] for key in ("original_file", "found_as", "offered_because", "waits_because") if isinstance(saved.get(key), str)},
                "approve_url": f"{url}/upgrade-approval" if approval is not None and track_id in eligible_upgrades else None,
                "reject_url": f"{url}/upgrade-rejection" if can_reject else None, "rejection": {},
            })
            users = users_of_files() if users is None else users
            keepable = keepable or KeepableFiles(config_file)
            tracks[-1]["can_keep_copy"] = can_reject and keepable.can_keep(original)
            tracks[-1].update(sharing(original, track_id, users) or {})
            tracks[-1]["can_keep_looking"] = tracks[-1]["approve_url"] is not None and is_settings_database(config_file) and any(
                warning["code"] in ("transcode", "vinyl") for warning in tracks[-1]["comparison"]["warnings"])
        return 200, {"tracks": tracks, "count": len({track["track_id"] for track in tracks})}
    except (OSError, KeyError, TypeError, ValueError, YAMLError):
        return 503, {"error": "Pending reviews are unavailable."}


def add_upgrade_retries(config_file: Path, inventory: dict[str, dict], staged_ids: set[str]) -> None:
    sources = download_sources.usable(config_file, "upgrade")
    if snapshot_request_file() is None or not sources:
        return
    fine = files_to_keep(config_file)
    for playlist in load_enabled_playlists(config_file):
        for track in optional_playlist_state(configured_playlist_id(playlist)).get("resolved", []):
            track_id, path = track.get("spotify_track_id"), track.get("path")
            if not isinstance(track_id, str) or not TRACK_ID.fullmatch(track_id) or track_id in staged_ids or not download_sources.for_song(sources, track_id):
                continue
            if not positive_int(track.get("duration_ms")) or not isinstance(path, str) or not path:
                continue
            file = os.path.normpath(MEDIA_DIR / path)
            row = inventory.get(file)
            if row is None or file in fine or "upgrade_review_url" in row or "upgrade_retry_url" in row or has_pending_replacement(Path(path)):
                continue
            copy_id = library_copy_id(Path(path))
            marker = upgrade_retry_file(track_id, copy_id)
            row["upgrade_retry_url"] = f"/api/tracks/{track_id}/upgrade-retry/{copy_id}"
            row["upgrade_retry_queued"] = request_pending(marker)
            # The dashboard doesn't know the slskd settings, but the monitor saves this file once it uses them.
            if "soulseek" in sources and is_settings_database(config_file) and soulseek_queue.state_path().is_file():
                row["names_url"] = f"/api/tracks/{track_id}/names/{copy_id}"


def lossy_tracks_response(config_file: Path, playlist_id: str | None = None, *, include_reviews: bool = False) -> tuple[int, dict]:
    inventory, generated_at = lossy_inventory()
    try:
        if include_reviews and inventory:
            staged_ids = set()
            for track_id, original, candidate in staged_lossless_reviews(config_file):
                staged_ids.add(track_id)
                key = str(original)
                if key in inventory:
                    row = inventory[key]
                    row["upgrade_review_url"] = f"/api/tracks/{track_id}/upgrade-review"
                    row["duration_warning"] = review_duration_warning(candidate)
                    approval_path = upgrade_approval_path(track_id)
                    if approval_path is not None:
                        approval = _read_json(approval_path) or {}
                        if approval.get("apply_retry_at"):
                            row["upgrade_status"] = "apply_wait"
                        elif approval:
                            row["upgrade_status"] = "approved"
                        else:
                            row["upgrade_approve_url"] = f"/api/tracks/{track_id}/upgrade-approval"
            add_upgrade_retries(config_file, inventory, staged_ids)
        if playlist_id is None:
            return 200, {"generated_at": generated_at, "tracks": list((inventory or {}).values())}
        playlists = load_playlists(config_file)
        if not any(configured_playlist_id(playlist) == playlist_id for playlist in playlists):
            return 404, {"error": "Playlist not found"}
        tracks = playlist_lossy_tracks(optional_playlist_state(playlist_id), inventory)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, YAMLError):
        return 503, {"error": "Playlist status is unavailable"}

    if tracks is None:
        return 404, {"error": "No saved lossy-track list"}
    return 200, {"generated_at": generated_at, "tracks": tracks}


def playlist_cover_response(config_file: Path, playlist_id: str) -> tuple[int, bytes | dict]:
    try:
        for playlist in load_playlists(config_file):
            if configured_playlist_id(playlist) == playlist_id:
                artwork = read_playlist_cover(playlist.get("m3u_name"))
                if artwork is not None:
                    return 200, artwork
                break
    except (OSError, KeyError, TypeError, ValueError, YAMLError):
        return 503, {"error": "Playlist cover is unavailable"}
    return 404, {"error": "No saved playlist cover"}


def public_active_audio(active: dict) -> dict:
    shown = {key: active.get(key) for key in ("kind", "title", "artists")}
    track_id, stage, provider = (active.get(key) for key in ("track_id", "stage", "provider"))
    if isinstance(track_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", track_id):
        shown["track_id"] = track_id
    if stage not in ACTIVE_STAGES:
        return shown
    shown["stage"] = stage
    if isinstance(provider, str) and PROVIDER_ID.fullmatch(provider):
        shown["provider"] = provider
    for key in ("position", "count"):
        if type(active.get(key)) is int and 0 < active[key] <= 64:
            shown[key] = active[key]
    for key in ("stage_started_at", "limit_ends_at"):
        if type(active.get(key)) in (int, float) and 0 < active[key] < 1e11:
            shown[key] = active[key]
    shown["results"] = validated_outcomes(active.get("results"))
    progress = active.get("progress")
    if isinstance(progress, dict):
        shown["progress"] = {key: value if type(value := progress.get(key)) in (int, float) else None
                             for key in TRANSFER_FIELDS}
    return shown


def status_response(config_file: Path) -> tuple[int, dict]:
    try:
        pauses = service_pauses()
        payload = playlist_status(config_file, pauses)
        active = load_active_audio()
        if isinstance(active, dict):
            payload["active_audio"] = public_active_audio(active)
        if soulseek := soulseek_queue.public_job(soulseek_queue.load()):
            payload["soulseek"] = soulseek
        if backoff := pauses.pop(DEFAULT, None):
            payload["spotify_backoff"] = backoff
        if pauses:
            payload["service_pauses"] = [{"name": SERVICES[key].name, **pause} for key, pause in pauses.items()]
        lossless = {kind for kind in download_sources.SOURCES if "lossless" in download_sources.usable(config_file, kind)}
        if lossless and (cooldowns := public_pauses()):
            payload["provider_cooldowns"] = {**cooldowns, "upgrades_wait": "upgrade" in lossless}
        usage = optional_spotify_request_usage()
        if usage is not None:
            started_at = epoch_timestamp(usage["started_at"])
            if started_at:
                payload["spotify_request_usage"] = {"count": usage["count"], "started_at": started_at}
            counts = usage.get("by_playlist")
            if counts is not None:
                tracking_since = epoch_timestamp(usage["playlist_tracking_started_at"])
                if tracking_since:
                    for playlist in payload["playlists"]:
                        if playlist.get("requests_counted") is False:
                            continue
                        playlist["spotify_request_usage"] = {
                            "count": counts.get(playlist["playlist_id"], 0),
                            "started_at": tracking_since,
                        }
        return 200, payload
    except (OSError, ValueError, KeyError, TypeError, AttributeError, YAMLError):
        return 503, {"error": "Playlist status is unavailable"}


def public_timestamp(value: object) -> str | None:
    if isinstance(value, str):
        try:
            timestamp = parse_iso(value)
            if timestamp.utcoffset() is not None:
                return timestamp.isoformat()
        except ValueError:
            pass
    return None


def optional_spotify_request_usage() -> dict | None:
    try:
        return load_spotify_request_usage(int(now_utc().timestamp()))
    except (OSError, ValueError):
        return None


def public_spotify_request_usage() -> dict | None:
    usage = optional_spotify_request_usage()
    if usage is None:
        return None
    started_at = epoch_timestamp(usage["started_at"])
    return {"count": usage["count"], "started_at": started_at} if started_at else None


def service_pauses() -> dict[str, dict]:
    """Return the services that want to be left alone now."""
    return {key: pause for key in SERVICES if (pause := public_pause(key))}


def public_pause(service: str) -> dict | None:
    try:
        record = load_spotify_backoff(service)
    except (OSError, ValueError):
        return None
    if not isinstance(record, dict):
        return None
    deadline = public_timestamp(record.get("retry_until"))
    if not deadline or parse_iso(deadline) <= now_utc():
        return None
    reason = record.get("reason")
    if not isinstance(reason, str) or not re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", reason):
        reason = "unspecified"
    return {"retry_until": deadline, "reason": reason}


def public_retry(failure: object, limit: timedelta) -> dict | None:
    if not isinstance(failure, dict):
        return None
    attempts = failure.get("count")
    provider_outage = bool(failure.get("provider_failures"))
    if type(attempts) is not int or (attempts < 1 and not provider_outage):
        return None
    eligible = failure_retry_time(failure, limit)
    return {
        "failed_attempts": attempts,
        **({"provider_outage": True} if provider_outage else {}),
        "last_attempt": public_timestamp(failure.get("last_attempt")),
        "next_retry_after": eligible.isoformat() if eligible else None,
    }


def latest_missing_attempts(config_file: Path, track_ids: set[str]) -> dict[str, dict]:
    if not track_ids:
        return {}
    code, history = download_history_response(config_file)
    if code != 200 or not isinstance(history.get("attempts"), list):
        return {}

    latest = {}
    for entry in history["attempts"]:
        if not isinstance(entry, dict) or entry.get("kind") != "missing":
            continue
        track_id = entry.get("track_id")
        if not isinstance(track_id, str) or track_id not in track_ids or track_id in latest:
            continue
        started = public_timestamp(entry.get("started_at"))
        finished = public_timestamp(entry.get("finished_at"))
        status = entry.get("status")
        if (started or finished) and status in ("downloaded", "staged", "failed"):
            latest[track_id] = {"started_at": started, "finished_at": finished, "status": status,
                                "providers": validated_outcomes(entry.get("providers"))}
    return latest


def missing_fallback_status(track_id: str) -> dict:
    if review_candidate(track_id) is not None:
        return {"status": "staged"}
    source = requested_source(track_id)
    return {"status": source.get("status"), "url": source.get("source")}


def missing_tracks_response(config_file: Path, playlist_id: str, *, goals: Goals | None = None) -> tuple[int, dict]:
    try:
        playlists = load_playlists(config_file)
        playlist = next((entry for entry in playlists if configured_playlist_id(entry) == playlist_id), None)
        if playlist is None:
            return 404, {"error": "Playlist not found"}
        library_only = os.environ.get("BEETLIST_LIBRARY_ONLY") == "1" or playlist_library_only(playlist)
    except (OSError, ValueError, KeyError, TypeError, AttributeError, YAMLError):
        return 503, {"error": "Playlist status is unavailable"}

    state = optional_playlist_state(playlist_id)
    missing = state.get("missing")
    failures = state.get("failures")
    if not isinstance(failures, dict):
        failures = {}
    if not isinstance(missing, list):
        return 404, {"error": "No saved missing-track list"}

    latest = latest_missing_attempts(config_file, {
        track["spotify_track_id"] for track in missing
        if isinstance(track, dict) and isinstance(track.get("spotify_track_id"), str)
    })
    tracks = []
    manual_fallback = snapshot_request_file() is not None and not library_only and playlist.get("enabled", True)
    retry_limit = audio_settings_for_history(config_file).retry_limit
    usable, without_source = download_sources.usable(config_file, "missing"), []
    goals = load_goals(config_file) if goals is None else goals
    for track in missing:
        if not isinstance(track, dict) or not isinstance(track.get("title"), str):
            continue
        artists = track.get("artists")
        album = track.get("album")
        track_id = track.get("spotify_track_id")
        failure = failures.get(track_id) if isinstance(track_id, str) else None
        sources = download_sources.in_order(usable, goals.for_track(track_id) if isinstance(track_id, str) else None, track_id)
        row = {
            "title": track["title"],
            "artists": [artist for artist in artists if isinstance(artist, str)] if isinstance(artists, list) else [],
            "album": album if isinstance(album, str) else None,
            "retry": public_retry(failure, retry_limit),
            **({} if sources else {"no_source": True}),
        }
        without_source.append(not sources)
        if isinstance(track_id, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,64}", track_id):
            row["track_id"] = track_id
            if track_id in latest:
                row["download_attempt"] = latest[track_id]
            if manual_fallback and TRACK_ID.fullmatch(track_id):
                try:
                    row["fallback_source"] = missing_fallback_status(track_id)
                except (OSError, ValueError):
                    pass
                else:
                    # The dashboard doesn't know the slskd settings, but the monitor saves this file once it uses them.
                    if (row["fallback_source"]["status"] != "staged" and positive_int(track.get("duration_ms"))
                            and "soulseek" in sources and is_settings_database(config_file) and soulseek_queue.state_path().is_file()):
                        row["names_url"] = f"/api/tracks/{track_id}/names"
        tracks.append(row)
    result = {"library_only": library_only, "tracks": tracks}
    if not playlist.get("enabled", True):
        result["disabled"] = True
    if all(without_source) if without_source else not usable:
        result["no_source"] = True
    return 200, result


TRACK_PAGE_SIZES = {"10", "20", "50", "100"}


def track_text(track: dict) -> tuple[str, tuple[str, ...], str]:
    artists = track.get("artists")
    return (
        track["title"],
        tuple(artist for artist in artists if isinstance(artist, str)) if isinstance(artists, list) else (),
        track["album"] if isinstance(track.get("album"), str) else "",
    )


def track_identity(track: dict) -> str | tuple[str, tuple[str, ...], str]:
    identifier = track.get("spotify_track_id")
    return identifier if isinstance(identifier, str) and identifier else track_text(track)


def saved_track_rows(state: dict, reports: dict[str, set[str]], file_report: dict) -> list[dict] | None:
    def valid_tracks(values):
        return [track for track in values if isinstance(track, dict) and isinstance(track.get("title"), str)]

    saved = state.get("tracks")
    resolved = state.get("resolved")
    missing = state.get("missing")
    outcomes = {}
    files = {}
    fallback = []
    for label, entries in (("resolved", resolved), ("missing", missing)):
        if not isinstance(entries, list):
            continue
        tracks = valid_tracks(entries)
        fallback.extend(tracks)
        outcomes.update(
            (track_identity(track), "incorrect" if label == "resolved" and is_reported_copy(track, reports) else label)
            for track in tracks
        )
        if label == "resolved":
            for track in tracks:
                path = track.get("path")
                details = file_report.get(path) if isinstance(path, str) else None
                if isinstance(details, dict) and isinstance(details.get("format"), str):
                    lyrics = details.get("lyrics")
                    if isinstance(lyrics, list):
                        file = {"format": details["format"], "lyrics": [ext for ext in ("lrc", "txt") if ext in lyrics]}
                        metadata = details.get("metadata")
                        codec = metadata.get("codec") if isinstance(metadata, dict) else None
                        audio_format = codec if isinstance(codec, str) and codec else details["format"]
                        if audio_format.strip().casefold() in LOSSY_FORMATS:
                            file["lossy"] = True
                        library_path = details.get("library_path")
                        if isinstance(library_path, str) and library_path and "\0" not in library_path:
                            relative = Path(library_path)
                            if relative.parts and not relative.is_absolute() and ".." not in relative.parts:
                                file["library_path"] = relative.as_posix()
                        copies = files.setdefault(track_identity(track), [])
                        if file not in copies:
                            copies.append(file)

    if not any(isinstance(entries, list) for entries in (saved, resolved, missing)):
        return None

    tracks = valid_tracks(saved) if isinstance(saved, list) else fallback
    rows = []
    for track in tracks:
        title, artists, album = track_text(track)
        key = track_identity(track)
        rows.append({
            "track_id": key if isinstance(key, str) else None,
            "title": title,
            "artists": list(artists),
            "album": album,
            "status": outcomes.get(key, "unknown"),
            "files": files.get(key, []),
        })
    return rows


def search_text(text: str) -> str:
    if text.isascii():
        return text.casefold()
    return "".join(char for char in unicodedata.normalize("NFKD", text.casefold())
                   if not unicodedata.combining(char))


def tracks_response(
    config_file: Path, playlist_id: str | None = None, query: str = "", offset: str = "0", limit: str = "50",
    status: str = "", *, artist: str = "", album: str = "", playlist: str = "", file_format: str = "",
) -> tuple[int, dict]:
    file_format = file_format.strip().removeprefix(".").casefold()
    if (any(len(value) > 160 for value in (query, artist, album)) or not re.fullmatch(r"[0-9]{1,9}", offset)
            or limit not in TRACK_PAGE_SIZES or status not in ("", "incorrect", "missing")
            or (playlist and not re.fullmatch(r"[A-Za-z0-9_-]+", playlist))
            or len(file_format) > 16 or (file_format and not file_format.isprintable())):
        return 400, {"error": "Invalid track search"}
    start, page_size = int(offset), int(limit)
    terms = search_text(query).split()
    artist_terms = search_text(artist).split()
    album_terms = search_text(album).split()
    try:
        configured = load_playlists(config_file)
        playlists = [(configured_playlist_id(playlist), playlist["name"]) for playlist in configured]
    except (OSError, ValueError, KeyError, TypeError, AttributeError, YAMLError):
        return 503, {"error": "Playlist status is unavailable"}
    if playlist_id is not None:
        playlists = [(identifier, name) for identifier, name in playlists if identifier == playlist_id]
        if not playlists:
            return 404, {"error": "Playlist not found"}
    if playlist:
        playlists = [(identifier, name) for identifier, name in playlists if identifier == playlist]

    results = []
    by_id = {}
    matching_ids = set()
    fallback_playlists = {
        configured_playlist_id(playlist)
        for playlist in configured
        if playlist.get("enabled", True) and not playlist_library_only(playlist)
    } if status == "missing" and snapshot_request_file() is not None else set()
    reports = reported_library_copies()
    try:
        file_report = load_track_file_report()
    except (OSError, ValueError):
        file_report = {}
    available = False
    for identifier, name in playlists:
        if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
            return 503, {"error": "Playlist status is unavailable"}
        state = optional_playlist_state(identifier)
        tracks = saved_track_rows(state, reports, file_report)
        if tracks is None:
            continue
        available = True
        title = state.get("name")
        playlist_name = title if isinstance(title, str) and title.strip() else name
        for position, row in enumerate(tracks, 1):
            if status == "missing" and row["status"] != "missing":
                continue
            if artist_terms and not any(
                all(term in label for term in artist_terms) for label in map(search_text, row["artists"])
            ):
                continue
            if album_terms:
                album_label = search_text(row["album"])
                if not all(term in album_label for term in album_terms):
                    continue
            if file_format:
                matching_files = [file for file in row["files"] if file["format"].casefold() == file_format]
                if not matching_files:
                    continue
                row = {**row, "files": matching_files}
            matched = True
            if terms:
                searchable = search_text(" ".join((row["title"], *row["artists"], row["album"])))
                matched = all(term in searchable for term in terms)
            if playlist_id is not None:
                if matched and (not status or row["status"] == status):
                    results.append({**row, "position": position})
                continue

            key = row["track_id"] or (identifier, position)
            if matched:
                matching_ids.add(key)
            match = by_id.get(key)
            if match is None:
                match = {**row, "files": [], "playlists": []}
                by_id[key] = match
            elif row["status"] == "incorrect":
                match["status"] = "incorrect"
            elif match["status"] not in (row["status"], "incorrect"):
                match["status"] = "mixed"
            match["files"].extend(file for file in row["files"] if file not in match["files"])
            if row["status"] == "incorrect":
                reported_in = match.setdefault("reported_in", [])
                if identifier not in reported_in:
                    reported_in.append(identifier)
            if not any(entry["id"] == identifier for entry in match["playlists"]):
                match["playlists"].append({"id": identifier, "name": playlist_name})

    if playlist_id is None:
        results = [row for key, row in by_id.items() if key in matching_ids and (not status or row["status"] == status)]
        results.sort(key=lambda row: (search_text(row["title"]), search_text(" ".join(row["artists"]))))
    page = results[start:start + page_size]
    if playlist_id is None and fallback_playlists:
        for row in page:
            track_id = row["track_id"]
            if not TRACK_ID.fullmatch(track_id or ""):
                continue
            eligible = next((entry["id"] for entry in row["playlists"] if entry["id"] in fallback_playlists), None)
            if eligible is not None:
                try:
                    row["fallback_source"] = missing_fallback_status(track_id)
                    row["fallback_playlist_id"] = eligible
                except (OSError, ValueError):
                    pass
    return 200, {
        "available": available,
        "tracks": page,
        "total": len(results),
        "page_size": page_size,
    }


def is_library_path(value: str) -> bool:
    """Return whether this could be the path of a song inside the library."""
    path = Path(value)
    return bool(path.parts) and not path.is_absolute() and ".." not in path.parts and "\0" not in value and len(value) <= 4096


def track_file_details_response(library_path: str) -> tuple[int, dict]:
    if not is_library_path(library_path):
        return 400, {"error": "Choose a saved library copy."}
    try:
        report = load_track_file_report()
    except (OSError, ValueError):
        return 503, {"error": "Track file details are unavailable."}
    for saved_path, details in report.items():
        if isinstance(details, dict) and details.get("library_path") == library_path:
            metadata = details.get("metadata")
            try:
                tracks = users_of_files().get(os.path.normpath(MEDIA_DIR / saved_path), ({}, False))[0]
            except (OSError, AttributeError, KeyError, TypeError, ValueError):
                # The file itself may still know its entries.
                tracks = {}
            size = details.get("size_bytes")
            return 200, {
                "library_path": library_path,
                "format": details.get("format"),
                "size_bytes": size if type(size) is int and size >= 0 else None,
                "lyrics": [kind for kind in ("lrc", "txt") if kind in (details.get("lyrics") or ())],
                "metadata": {**metadata, "source": source_of(details)} if isinstance(metadata, dict) else None,
                "audio": can_play(library_path),
                "links": shown_links(metadata if isinstance(metadata, dict) else {}, tracks),
            }
    return 404, {"error": "This library copy is no longer in the saved file report."}


def orphan_response() -> tuple[int, dict]:
    try:
        report = load_orphan_report()
    except (OSError, ValueError):
        return 503, {"error": "Orphan report is unavailable"}
    if report is None:
        return 200, {"generated_at": None, "tracks": []}
    return 200, report


def create_app(config_file: Path):
    dashboard = Path(__file__).with_name("status.html").read_bytes()
    routes = {"/", "/favicon.svg", "/api/status", "/api/orphans", "/api/lossy", "/api/tracks", "/api/manager/tracks"}
    # The track manager builds on this module.
    from track_manager import manager_response

    def application(environ, start_response):
        method = environ["REQUEST_METHOD"]
        route = environ["PATH_INFO"]
        playlist_route = re.fullmatch(r"/api/playlists/([A-Za-z0-9_-]+)/(missing|lossy|tracks|cover)", route)
        headers = [("Cache-Control", "no-store")]
        content_type = "application/json"

        if route not in routes and not playlist_route:
            status, data = "404 Not Found", {"error": "Not found"}
        elif method not in {"GET", "HEAD"}:
            status, data = "405 Method Not Allowed", {"error": "Method not allowed"}
            headers.append(("Allow", "GET, HEAD"))
        elif route == "/":
            status, data = "200 OK", dashboard
            content_type = "text/html; charset=utf-8"
        elif route == "/favicon.svg":
            status, data = "200 OK", FAVICON
            content_type = "image/svg+xml"
        elif route == "/api/orphans":
            code, data = orphan_response()
            status = "200 OK" if code == 200 else "503 Service Unavailable"
        elif route == "/api/lossy":
            _, data = lossy_tracks_response(config_file)
            status = "200 OK"
        elif route == "/api/manager/tracks":
            args = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
            code, data = manager_response(config_file, {name: values[-1] for name, values in args.items()})
            status = {200: "200 OK", 400: "400 Bad Request", 404: "404 Not Found", 503: "503 Service Unavailable"}[code]
        elif route == "/api/tracks" or (playlist_route and playlist_route[2] == "tracks"):
            args = parse_qs(environ.get("QUERY_STRING", ""), keep_blank_values=True)
            playlist_id = playlist_route[1] if playlist_route else None
            code, data = tracks_response(
                config_file, playlist_id, args.get("q", [""])[0], args.get("offset", ["0"])[0], args.get("limit", ["50"])[0],
                args.get("status", [""])[0],
                artist=args.get("artist", [""])[0], album=args.get("album", [""])[0],
                playlist=args.get("playlist", [""])[0], file_format=args.get("format", [""])[0],
            )
            status = {200: "200 OK", 400: "400 Bad Request", 404: "404 Not Found", 503: "503 Service Unavailable"}[code]
        elif playlist_route and playlist_route[2] == "cover":
            code, data = playlist_cover_response(config_file, playlist_route[1])
            status = {200: "200 OK", 404: "404 Not Found", 503: "503 Service Unavailable"}[code]
            if code == 200:
                content_type = "image/jpeg"
        elif playlist_route:
            playlist_id, kind = playlist_route.groups()
            reader = missing_tracks_response if kind == "missing" else lossy_tracks_response
            code, data = reader(config_file, playlist_id)
            status = {200: "200 OK", 404: "404 Not Found", 503: "503 Service Unavailable"}[code]
        else:
            code, data = status_response(config_file)
            status = "200 OK" if code == 200 else "503 Service Unavailable"

        body = data if isinstance(data, bytes) else json.dumps(data).encode("utf-8")
        headers.extend([("Content-Type", content_type), ("Content-Length", str(len(body)))])
        start_response(status, headers)
        return [] if method == "HEAD" else [body]

    return application


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, default=CONFIG_FILE)
    parser.add_argument("--port", type=int, default=8766)
    args = parser.parse_args()
    with make_server("127.0.0.1", args.port, create_app(args.config)) as server:
        server.serve_forever()


if __name__ == "__main__":
    main()
