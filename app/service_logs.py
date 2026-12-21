"""Publish bounded service events for the signed-in dashboard."""

import fcntl
import json
from datetime import datetime, timezone
from pathlib import Path

import state_store


LOG_NAME = ".service-events.json"
LOG_LIMIT = 200
EVENTS = {
    "monitor_started": ("monitor", "info", "Monitor started."),
    "playlists_unavailable": ("monitor", "error", "Could not read the playlist configuration."),
    "metadata_refresh": ("monitor", "info", "Refreshing playlist metadata and tracks."),
    "reconciliation_started": ("monitor", "info", "Started reconciling a playlist."),
    "reconciliation_failed": ("monitor", "error", "Playlist reconciliation failed."),
    "metadata_rate_limited": ("monitor", "warning", "The metadata provider requested a cooldown."),
    "orphan_report_failed": ("monitor", "error", "Could not publish the orphan report."),
    "track_report_failed": ("monitor", "error", "Could not publish the track file report."),
    "audio_jobs_failed": ("monitor", "error", "Could not check for audio work."),
    "downloader_failed": ("downloader", "error", "The download command failed. See download attempt history for provider outcomes."),
    "downloader_output_missing": ("downloader", "warning", "The downloader returned no audio."),
    "downloader_output_ambiguous": ("downloader", "warning", "The downloader returned more than one audio file."),
    "downloader_duration_mismatch": ("downloader", "warning", "Downloaded audio did not match the expected track duration."),
    "downloader_invalid_audio": ("downloader", "warning", "The downloaded audio could not be validated."),
    "dashboard_request_failed": ("dashboard", "error", "An authenticated dashboard API request failed."),
}


def record_service_event(event: str, *, directory: Path | None = None) -> None:
    if event not in EVENTS:
        return
    directory = state_store.STATE_DIR if directory is None else directory
    path = directory / LOG_NAME
    try:
        directory.mkdir(parents=True, exist_ok=True)
        with (directory / (LOG_NAME + ".lock")).open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                payload = state_store._read_json(path)
            except ValueError:
                payload = None
            previous = payload.get("entries") if isinstance(payload, dict) else None
            entries = previous[:LOG_LIMIT - 1] if isinstance(previous, list) else []
            row = {"event": event, "at": datetime.now(timezone.utc).isoformat()}
            state_store._write_json(path, {"entries": [row, *entries]})
    except OSError:
        # Diagnostics must not interrupt service work if storage is unavailable.
        pass


def service_logs_response(dashboard_directory: Path) -> tuple[int, dict]:
    entries = []
    unavailable = False
    for directory in (state_store.STATE_DIR, dashboard_directory):
        try:
            path = directory / LOG_NAME
            with path.open(encoding="utf-8") as file:
                payload = json.loads(file.read(128 * 1024))
        except FileNotFoundError:
            continue
        except (OSError, ValueError):
            unavailable = True
            continue
        rows = payload.get("entries") if isinstance(payload, dict) else None
        if not isinstance(rows, list):
            unavailable = True
            continue
        for row in rows[:LOG_LIMIT]:
            if not isinstance(row, dict):
                continue
            event, at = row.get("event"), row.get("at")
            if not isinstance(event, str) or event not in EVENTS or not isinstance(at, str):
                continue
            try:
                timestamp = datetime.fromisoformat(at)
                if timestamp.utcoffset() is None:
                    continue
            except ValueError:
                continue
            component, level, message = EVENTS[event]
            entries.append((timestamp, {"at": timestamp.isoformat(), "component": component,
                                        "level": level, "message": message}))
    entries.sort(key=lambda entry: entry[0], reverse=True)
    return 200, {"entries": [row for _, row in entries], "unavailable": unavailable}
