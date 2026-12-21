"""Summarize recent playlist changes from saved library activity."""

import re
from datetime import datetime, timedelta
from pathlib import Path

from yaml import YAMLError

from download_history import successful_audio_response
from failure_backoff import now_utc
from playlist_config import configured_playlist_id, load_playlists
from runtime_paths import MEDIA_DIR
from state_store import load_orphan_report, load_playlist_state, playlist_track_ids


def recent_playlist_changes(config_file: Path, playlist_id: str) -> tuple[int, dict]:
    try:
        if not re.fullmatch(r"[A-Za-z0-9_-]+", playlist_id) or not any(
            configured_playlist_id(playlist) == playlist_id for playlist in load_playlists(config_file)
        ):
            return 404, {"error": "Playlist not found."}

        code, history = successful_audio_response(config_file)
        if code != 200:
            return 503, {"error": "Recent playlist changes are unavailable."}
        state = load_playlist_state(playlist_id) or {}
        resolved = state.get("resolved", [])
        removed = state.get("resolved_history", {})
        known_paths = {*removed, *(track.get("path") for track in resolved)}
        known_ids = playlist_track_ids(resolved)
        for track in removed.values():
            known_ids.update(track.get("memberships", {}))

        report = load_orphan_report() or {}
        archive_ids = set()
        events = []
        for track in report.get("tracks", []):
            reason, file = track.get("archive_reason"), track.get("file")
            if reason and reason != "orphan_trash":
                replacement = track.get("replacement_file")
                if isinstance(replacement, str) and str(MEDIA_DIR / replacement) in known_paths:
                    archive_ids.add(f"{reason}:{file}")
            elif isinstance(file, str) and track.get("orphaned_at"):
                previous = removed.get(str(MEDIA_DIR / track.get("original_file", file)), {})
                if any(previous.get("memberships", {}).values()):
                    events.append({**track, "kind": "orphaned", "completed_at": track["orphaned_at"]})

        for event in history["entries"]:
            identifier = event["id"]
            if "playlist_ids" in event:
                belongs = playlist_id in event["playlist_ids"]
            elif event["kind"] == "missing":
                belongs = identifier.startswith("missing:") and identifier.split(":", 2)[1] in known_ids
            else:
                belongs = identifier in archive_ids
            if belongs:
                events.append(event)

        dated = []
        for event in events:
            try:
                timestamp = datetime.fromisoformat(event["completed_at"])
            except (TypeError, ValueError):
                continue
            if timestamp.utcoffset() is not None:
                dated.append((timestamp, {key: event.get(key) for key in ("kind", "title", "artists", "completed_at")}))
        dated.sort(key=lambda item: item[0], reverse=True)
        cutoff = now_utc() - timedelta(days=30)
        return 200, {
            "changes": [event for _, event in dated[:10]],
            "earlier_changes": [event for timestamp, event in dated[10:50] if timestamp >= cutoff],
        }
    except (OSError, KeyError, TypeError, ValueError, YAMLError):
        return 503, {"error": "Recent playlist changes are unavailable."}
