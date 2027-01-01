"""Read the monitor's audio work from saved matches and request state."""

import re
import sqlite3
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import download_sources
import soulseek_queue
import state_store
from better_copies import mark_times
from download_history import audio_settings_for_history
from failure_backoff import failure_retry_time, now_utc, saved_time
from fallback_reviews import TRACK_ID, decision_for, link_queued, missing_playlists, review_candidate, review_record
from playlist_config import configured_playlist_id, load_playlists, playlist_library_only
from provider_cooldowns import all_paused_until
from quality_goals import load_goals
from snapshot_requests import audio_request_file, missing_search_file, queued_upgrade_retries, request_pending
from track_replacements import library_copy_id, saved_requests
from upgrade_review import upgrade_approval_path


def apply_failure(error: object) -> dict:
    codes = {"permission", "library_db", "index_missing", "index_ambiguous", "indexed_destination",
             "missing_file", "validation", "library_import", "unmatched"}
    return {"apply_error": error if isinstance(error, str) and error in codes else "unknown"}


def pending_retry(value: object, now: datetime) -> str | None:
    if isinstance(value, datetime):
        value = value.isoformat()
    if isinstance(value, str):
        try:
            if datetime.fromisoformat(value) > now:
                return value
        except (ValueError, TypeError):
            pass
    return None


def describe_work(
    track: dict, kind: str, playlists: dict[str, str], status: str, retry_at: str | None = None,
) -> dict:
    return {
        "track_id": track.get("spotify_track_id"),
        "title": track.get("title"),
        "artists": track.get("artists") or [],
        "kind": kind,
        "playlists": list(dict.fromkeys(playlists.values())),
        "playlist_refs": [{"id": identifier, "name": name} for identifier, name in playlists.items()],
        "status": status,
        "retry_at": retry_at,
    }


def audio_queue_response(config: Path) -> tuple[int, dict]:
    try:
        now = now_utc()
        all_paused = all_paused_until(now)
        missing_sources, goals = download_sources.usable(config, "missing"), load_goals(config)
        upgrade_sources = download_sources.usable(config, "upgrade")
        # Without them, an earlier pause of the lossless providers holds up nothing.
        providers_paused = all_paused.isoformat() if all_paused and any(
            "lossless" in download_sources.usable(config, kind) for kind in download_sources.SOURCES) else None

        def upgrades_paused(track_id: str) -> str | None:
            return providers_paused if "lossless" in download_sources.for_song(upgrade_sources, track_id) else None

        retry_limit = audio_settings_for_history(config).retry_limit
        soulseek = soulseek_queue.public_progress(soulseek_queue.load())
        tracks = []
        copies = defaultdict(list)
        missing_memberships = None
        pending_upgrades = {(track_id, copy_id) for track_id, copy_id, _ in queued_upgrade_retries()}
        playlist_upgrades = set()
        enabled_playlists = set()
        for playlist in load_playlists(config):
            identifier = configured_playlist_id(playlist)
            if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
                continue
            saved = state_store.load_playlist_state(identifier) or {}
            name = saved.get("name") or playlist["name"]
            enabled = playlist.get("enabled", True)
            if enabled:
                enabled_playlists.add(identifier)
            synced = enabled and not playlist_library_only(playlist)
            marker = audio_request_file("download", identifier)
            queued = synced and request_pending(marker)
            if enabled and request_pending(audio_request_file("upgrade", identifier)):
                playlist_upgrades.add(identifier)
            seen = set()
            for track in saved.get("missing", []):
                track_id = track.get("spotify_track_id")
                if not track_id or track_id in seen:
                    continue
                seen.add(track_id)
                failure = saved.get("failures", {}).get(track_id, {})
                retry = pending_retry(failure_retry_time(failure, retry_limit), now)
                approval_state = {}
                candidate = TRACK_ID.fullmatch(track_id) and review_candidate(track_id) is not None
                if candidate:
                    decision = decision_for(track_id)
                    if decision.get("decision") == "approve" and decision.get("sha256") == review_record(track_id).get("sha256"):
                        retry = pending_retry(decision.get("retry_at"), now)
                        status = "apply_wait" if retry else "approved"
                        if not synced:
                            if missing_memberships is None:
                                missing_memberships = missing_playlists(config)
                            if not any(row["can_import"] for row in missing_memberships.get(track_id, [])):
                                approval_state["waits_for_sync"] = True
                        if decision.get("retry_at"):
                            approval_state.update(apply_failure(decision.get("apply_error")))
                    else:
                        status = "staged"
                elif not enabled:
                    status = "disabled"
                elif not synced:
                    status = "requires_sync"
                elif not download_sources.in_order(missing_sources, goals.for_track(track_id), track_id) and not (TRACK_ID.fullmatch(track_id) and link_queued(track_id)):
                    status = "no_source"
                elif queued or track_id in saved.get("new_missing_downloads", []) or (
                    TRACK_ID.fullmatch(track_id) and (link_queued(track_id) or request_pending(missing_search_file(track_id)))
                ):
                    status = "queued"
                else:
                    status = "retry_wait" if retry else "next_pass"
                tracks.append({**describe_work(track, "missing", {identifier: name}, status,
                                               retry if status in ("retry_wait", "apply_wait") else None),
                               **({"provider_outage": True} if status == "retry_wait" and failure.get("provider_failures") else {}),
                               **({"waits_for_providers": True}
                                  if status == "retry_wait" and failure.get("waiting_for_provider") else {}),
                               **({"soulseek": soulseek[track_id, None]}
                                  if (track_id, None) in soulseek and status in ("queued", "next_pass", "retry_wait") else {}),
                               **approval_state})
            for track in saved.get("resolved", []):
                path = track.get("path")
                if isinstance(path, str) and path and track.get("spotify_track_id"):
                    copies[(track["spotify_track_id"], library_copy_id(Path(path)))].append((track, identifier, name, synced))

        for path, job in saved_requests():
            copy_id = path.stem.removeprefix("replacement-")
            matches = copies.get((job.get("track_id"), copy_id))
            if not matches:
                continue
            status = job.get("status")
            if status not in {"queued", "staged", "approved", "failed", "stale"}:
                continue
            retry = pending_retry(job.get("apply_retry_at"), now) if status == "approved" else None
            synced_playlists = [identifier for _, identifier, _, synced in matches if synced]
            approval_state = {}
            if status == "approved":
                if not synced_playlists:
                    approval_state["waits_for_sync"] = True
                if job.get("apply_retry_at"):
                    approval_state.update(apply_failure(job.get("apply_error")))
            if synced_playlists and (status in {"failed", "stale"} or "apply_error" in approval_state):
                approval_state["retry_playlist_id"] = synced_playlists[0]
            if status == "queued" and not synced_playlists:
                status = "requires_sync"
            elif retry:
                status = "apply_wait"
            elif status == "stale":
                status = "failed"
            if status == "queued" and not job.get("source_url") and (
                provider_retry := pending_retry(job.get("provider_retry_at"), now)
            ):
                retry = provider_retry
                approval_state["waits_for_providers"] = True
            if status == "queued" and (job["track_id"], copy_id) in soulseek:
                approval_state["soulseek"] = soulseek[job["track_id"], copy_id]
            playlists = {identifier: name for _, identifier, name, _ in matches}
            tracks.append({**describe_work(matches[0][0], "replacement", playlists, status, retry), **approval_state})

        report = state_store._read_json(state_store.STATE_DIR / ".audio-upgrade-queue.json") or {}
        marks = {(track_id, library_copy_id(path)): marked_at for (track_id, path), marked_at in mark_times(config).items()}
        reported = set()

        def stopped(key: tuple) -> bool:
            """Only a marked FLAC is looked for. A request that already runs stays until its search notices."""
            return key not in marks and any(Path(track["path"]).suffix.casefold() == ".flac" for track, *_ in copies.get(key, ()))

        missing_copy_ids = defaultdict(set)
        for track_id, copy_id in copies:
            missing_copy_ids[track_id].add(copy_id)
        for row in report.get("tracks", []):
            retry = pending_retry(row.get("retry_at"), now)
            status = row["status"]
            track_id = row.get("track_id")
            copy_ids = missing_copy_ids[track_id]
            copy_id = row.get("copy_id") or (next(iter(copy_ids)) if len(copy_ids) == 1 else None)
            key = track_id, copy_id
            reported.add(key)
            if status != "staged" and (stopped(key) or not download_sources.for_song(upgrade_sources, track_id)):
                continue  # The search ended after the monitor's last report.
            if status in {"next_pass", "retry_wait", "manual_only"} and (
                key in pending_upgrades or any(ref["id"] in playlist_upgrades for ref in row["playlist_refs"])
            ):
                status, retry = "queued", None
            pending_upgrades.discard(key)
            approval_state = {}
            if status == "retry_wait" and not retry:
                status = "next_pass"
            elif status == "staged" and isinstance(row.get("track_id"), str):
                request = upgrade_approval_path(row["track_id"])
                if request is not None and not request.is_symlink():
                    approval = state_store._read_json(request) or {}
                    if approval.get("track_id") == row["track_id"]:
                        retry = pending_retry(approval.get("apply_retry_at"), now)
                        status = "apply_wait" if retry else "approved"
                        if approval.get("apply_retry_at"):
                            approval_state.update(apply_failure(approval.get("apply_error")))
            if status in ("queued", "next_pass") and (paused := upgrades_paused(track_id)):
                retry = paused
                approval_state["waits_for_providers"] = True
            if key in soulseek and status in ("next_pass", "retry_wait", "manual_only", "queued"):
                approval_state["soulseek"] = soulseek[key]
            tracks.append({**row, "status": status, "retry_at": retry, **approval_state})
        reported_at = saved_time(report.get("generated_at"))
        for key, marked_at in marks.items() if upgrade_sources else ():
            # The monitor leaves out marks that no longer fit, so only a newer one is missing from its report.
            playlists = {identifier: name for _, identifier, name, _ in copies.get(key, ()) if identifier in enabled_playlists}
            if key in reported or key in pending_upgrades or not playlists or (reported_at and marked_at < reported_at):
                continue
            if not download_sources.for_song(upgrade_sources, key[0]):
                continue
            paused = upgrades_paused(key[0])
            tracks.append({**describe_work(copies[key][0][0], "upgrade", playlists, "next_pass", paused), "copy_id": key[1],
                           **({"waits_for_providers": True} if paused else {}),
                           **({"soulseek": soulseek[key]} if key in soulseek else {})})
        for key in sorted(pending_upgrades) if upgrade_sources else ():
            matches = copies.get(key)
            if matches and not stopped(key):
                playlists, paused = {identifier: name for _, identifier, name, _ in matches}, upgrades_paused(key[0])
                tracks.append({**describe_work(matches[0][0], "upgrade", playlists, "queued", paused),
                               **({"waits_for_providers": True} if paused else {})})
        active = state_store.load_active_audio()
        if active is not None:
            active = {key: active[key] for key in ("kind", "track_id", "title", "artists", "started_at", "batch") if key in active}
        return 200, {"tracks": tracks, "active": active, "providers_paused_until": providers_paused,
                     "upgrades_checked_at": report.get("generated_at")}
    except (OSError, ValueError, TypeError, KeyError, AttributeError, sqlite3.Error):
        return 503, {"error": "Queued audio work is unavailable."}
