"""Read the monitor's audio work from saved matches and request state."""

import re
from collections import defaultdict
from datetime import datetime
from pathlib import Path

import state_store
from failure_backoff import now_utc
from fallback_reviews import TRACK_ID, decision_for, review_candidate
from playlist_config import configured_playlist_id, load_playlists, playlist_library_only
from snapshot_requests import audio_request_file
from track_replacements import library_copy_id, replacement_queue


def pending_retry(value: object, now: datetime) -> str | None:
    if isinstance(value, str):
        try:
            if datetime.fromisoformat(value) > now:
                return value
        except (ValueError, TypeError):
            pass
    return None


def describe_work(track: dict, kind: str, playlists: list[str], status: str, retry_at: str | None = None) -> dict:
    return {
        "track_id": track.get("spotify_track_id"),
        "title": track.get("title"),
        "artists": track.get("artists") or [],
        "kind": kind,
        "playlists": playlists,
        "status": status,
        "retry_at": retry_at,
    }


def audio_queue_response(config: Path) -> tuple[int, dict]:
    try:
        now = now_utc()
        tracks = []
        copies = defaultdict(list)
        for playlist in load_playlists(config):
            identifier = configured_playlist_id(playlist)
            if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
                continue
            saved = state_store.load_playlist_state(identifier) or {}
            name = saved.get("name") or playlist["name"]
            enabled = playlist.get("enabled", True)
            synced = enabled and not playlist_library_only(playlist)
            marker = audio_request_file("download", identifier)
            queued = synced and marker is not None and marker.is_file()
            seen = set()
            for track in saved.get("missing", []):
                track_id = track.get("spotify_track_id")
                if not track_id or track_id in seen:
                    continue
                seen.add(track_id)
                retry = pending_retry(saved.get("failures", {}).get(track_id, {}).get("next_retry_after"), now)
                candidate = TRACK_ID.fullmatch(track_id) and review_candidate(track_id) is not None
                if candidate:
                    decision = decision_for(track_id)
                    if decision.get("decision") == "approve":
                        retry = pending_retry(decision.get("retry_at"), now)
                        status = "requires_sync" if not synced else "apply_wait" if retry else "approved"
                    else:
                        status = "staged"
                elif not enabled:
                    status = "disabled"
                elif not synced:
                    status = "requires_sync"
                elif queued or track_id in saved.get("new_missing_downloads", []):
                    status = "queued"
                else:
                    status = "retry_wait" if retry else "next_pass"
                tracks.append(describe_work(track, "missing", [name], status, retry if status in ("retry_wait", "apply_wait") else None))
            for track in saved.get("resolved", []):
                path = track.get("path")
                if isinstance(path, str) and path and track.get("spotify_track_id"):
                    copies[(track["spotify_track_id"], library_copy_id(Path(path)))].append((track, name, synced))

        queue = replacement_queue()
        if queue is not None:
            for path in queue.glob("replacement-*.json"):
                try:
                    job = state_store._read_json(path) or {}
                except (OSError, ValueError):
                    continue
                copy_id = path.stem.removeprefix("replacement-")
                matches = copies.get((job.get("track_id"), copy_id))
                if not matches:
                    continue
                status = job.get("status")
                if status not in {"queued", "staged", "approved", "failed", "stale"}:
                    continue
                retry = pending_retry(job.get("apply_retry_at"), now) if status == "approved" else None
                if (status == "queued" or (status == "approved" and not job.get("apply_retry_at"))) and not any(
                    synced for _, _, synced in matches
                ):
                    status = "requires_sync"
                elif retry:
                    status = "apply_wait"
                elif status == "stale":
                    status = "failed"
                names = list(dict.fromkeys(name for _, name, _ in matches))
                tracks.append(describe_work(matches[0][0], "replacement", names, status, retry))

        report = state_store._read_json(state_store.STATE_DIR / ".audio-upgrade-queue.json") or {}
        for row in report.get("tracks", []):
            retry = pending_retry(row.get("retry_at"), now)
            tracks.append({**row, "status": "next_pass" if row["status"] == "retry_wait" and not retry else row["status"],
                           "retry_at": retry})
        active = state_store.load_active_audio()
        return 200, {"tracks": tracks, "active": active, "upgrades_checked_at": report.get("generated_at")}
    except (OSError, ValueError, TypeError, KeyError, AttributeError):
        return 503, {"error": "Queued audio work is unavailable."}
