"""Record completed download attempts while holding the reconciliation lock."""

import logging
import re
from contextlib import contextmanager
from datetime import datetime, timezone

from yaml import YAMLError

import state_store
from audio_settings import AudioSettings, load_audio_settings
from playlist_config import CONFIG_FILE, configured_playlist_id, load_playlists
from provider_outcomes import validated_outcomes


LOG = logging.getLogger(__name__)


def download_history_response(config_file=CONFIG_FILE) -> tuple[int, dict]:
    try:
        log = state_store._read_json(state_store.STATE_DIR / ".download-history.json")
        limit = audio_settings_for_history(config_file).download_history_limit
        return 200, {"attempts": log["attempts"][:limit] if log is not None else []}
    except (OSError, ValueError, KeyError, TypeError):
        return 503, {"error": "Download history is unavailable."}


def audio_settings_for_history(config_file) -> AudioSettings:
    try:
        return load_audio_settings(config_file)
    except OSError:
        return AudioSettings()


def trim_download_history(limit: int) -> None:
    path = state_store.STATE_DIR / ".download-history.json"
    log = state_store._read_json(path)
    if log is not None and len(log["attempts"]) > limit:
        state_store._write_json(path, {"attempts": log["attempts"][:limit]})


def clear_completed_history(kind: str, track_ids: set[str]) -> None:
    if not track_ids:
        return
    path = state_store.STATE_DIR / ".download-history.json"
    try:
        log = state_store._read_json(path)
        if log is None:
            return
        attempts = log["attempts"]
        retained = [
            entry for entry in attempts
            if entry.get("kind") != kind or entry.get("track_id") not in track_ids
        ]
        if len(retained) != len(attempts):
            state_store._write_json(path, {"attempts": retained})
    except (OSError, KeyError, TypeError, ValueError):
        LOG.warning("Could not clear completed %s download history.", kind, exc_info=True)


@contextmanager
def download_attempt(kind: str, track: dict, *, config_file=CONFIG_FILE):
    attempt = {"started_at": datetime.now(timezone.utc).isoformat(), "status": "failed", "providers": []}
    try:
        with state_store.active_audio(kind, track):
            yield attempt
    finally:
        attempt["finished_at"] = datetime.now(timezone.utc).isoformat()
        attempt["providers"] = validated_outcomes(attempt["providers"])
        entry = {
            **attempt,
            "kind": kind,
            "title": track.get("title"),
            "artists": track.get("artists") or [],
            "track_id": track.get("spotify_track_id"),
        }
        try:
            path = state_store.STATE_DIR / ".download-history.json"
            log = state_store._read_json(path) or {}
            limit = audio_settings_for_history(config_file).download_history_limit
            entries = [entry, *log.get("attempts", [])][:limit]
            state_store._write_json(path, {"attempts": entries})
        except (OSError, ValueError, TypeError):
            LOG.warning("Could not save download history.", exc_info=True)


def successful_audio_response(config_file=CONFIG_FILE) -> tuple[int, dict]:
    try:
        log = state_store._read_json(state_store.STATE_DIR / ".audio-success-history.json") or {}
        limit = audio_settings_for_history(config_file).success_history_limit
        return 200, {"entries": log.get("entries", [])[:limit]}
    except (OSError, ValueError, TypeError):
        return 503, {"error": "Successful audio history is unavailable."}


def trim_success_history(limit: int) -> None:
    path = state_store.STATE_DIR / ".audio-success-history.json"
    log = state_store._read_json(path)
    if log is not None and len(log.get("entries", [])) > limit:
        state_store._write_json(path, {**log, "entries": log["entries"][:limit]})


def success_entry(kind: str, event_id: str, track: dict, completed_at: str, providers=(),
                  *, playlist_ids: list[str] | None = None, reviewed: bool = False) -> dict:
    return {
        "id": event_id,
        "kind": kind,
        "title": track.get("title"),
        "artists": track.get("artists") or [],
        "completed_at": completed_at,
        **({"playlist_ids": playlist_ids} if playlist_ids is not None else {}),
        **({"reviewed": True} if reviewed else {}),
        "providers": [row["provider"] for row in validated_outcomes(list(providers)) if row["outcome"] == "downloaded"],
    }


def success_playlists(config_file, track_ids: set[str], *, library_path: str | None = None) -> dict[str, list[str]]:
    matches = {track_id: [] for track_id in track_ids}
    if not matches:
        return matches
    try:
        for playlist in load_playlists(config_file):
            identifier = configured_playlist_id(playlist)
            if not isinstance(identifier, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", identifier):
                continue
            saved = state_store.load_playlist_state(identifier) or {}
            for track in saved.get("resolved", []):
                track_id = track.get("spotify_track_id")
                if track_id in matches and (library_path is None or track.get("path") == library_path):
                    if identifier not in matches[track_id]:
                        matches[track_id].append(identifier)
    except (OSError, KeyError, TypeError, ValueError, YAMLError):
        LOG.warning("Could not read all playlist matches for successful audio history.")
    return matches


def archive_success_entries(tracks: list[dict]) -> list[dict]:
    kinds = {"superseded_by_upgrade": "upgrade", "superseded_by_replacement": "replacement"}
    return [
        success_entry(kinds[row["archive_reason"]], row["archive_reason"] + ":" + row["file"], row, row["archived_at"])
        for row in tracks if row.get("archive_reason") in kinds
    ]


def record_audio_successes(entries: list[dict], config_file=CONFIG_FILE, *, seed_archives: bool = False) -> None:
    """Save confirmed work under the reconciliation lock."""
    if not entries and not seed_archives:
        return
    path = state_store.STATE_DIR / ".audio-success-history.json"
    try:
        log = state_store._read_json(path) or {}
        if seed_archives and log.get("archives_seeded"):
            return
        known = {row["id"]: row for row in log.get("entries", [])}
        for row in entries:
            if row["id"] not in known or not seed_archives:
                known[row["id"]] = row
        limit = audio_settings_for_history(config_file).success_history_limit
        latest = sorted(known.values(), key=lambda row: datetime.fromisoformat(row["completed_at"]), reverse=True)[:limit]
        state_store._write_json(path, {**log, "archives_seeded": seed_archives or log.get("archives_seeded", False),
                                      "entries": latest})
    except (OSError, KeyError, TypeError, ValueError):
        LOG.warning("Could not save successful audio history.", exc_info=True)
