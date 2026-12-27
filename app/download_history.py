"""Record completed download attempts while holding the reconciliation lock."""

import logging
import re
from contextlib import contextmanager
from pathlib import Path
from datetime import datetime, timezone

from yaml import YAMLError

import state_store
from audio_settings import AudioSettings, load_audio_settings
from library_artwork import artwork_details
from playlist_config import CONFIG_FILE, configured_playlist_id, load_playlists
from provider_cooldowns import ProvidersPaused
from provider_outcomes import PROVIDER_NAMES, validated_outcomes
from runtime_paths import MEDIA_DIR
from song_source import OWN_FILE, read_source, utc_date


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


class SourcesSkipped(RuntimeError):
    """No source failed. The attempt is worth saving only if one of them searched."""


def tried_a_source(attempt: dict) -> bool:
    return any(row["outcome"] not in ("provider_cooldown", "not_configured", "no_approved_source") for row in attempt["providers"])


@contextmanager
def download_attempt(kind: str, track: dict, *, config_file=CONFIG_FILE):
    attempt = {"started_at": datetime.now(timezone.utc).isoformat(), "status": "failed", "providers": []}
    record = True
    try:
        with state_store.active_audio(kind, track):
            yield attempt
    except (ProvidersPaused, SourcesSkipped):
        # Nothing was tried unless a fallback search ran.
        record = tried_a_source(attempt)
        raise
    finally:
        if record:
            _save_attempt(attempt, kind, track, config_file)


def _save_attempt(attempt: dict, kind: str, track: dict, config_file) -> None:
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


def delivered_sources() -> dict[str, dict]:
    """Return what the history still knows about the latest file of each song.

    The name is None if that file says itself where it came from, or if nobody knows. "opus" tells which files a provider delivers.
    """
    latest = {}
    try:
        rows = (state_store._read_json(state_store.STATE_DIR / ".audio-success-history.json") or {}).get("entries", [])
    except (AttributeError, OSError, ValueError):
        LOG.warning("Could not look up earlier downloads in the history.")
        return {}
    for row in rows if isinstance(rows, list) else ():
        if not isinstance(row, dict) or not isinstance(track_id := row.get("track_id"), str) or not (date := utc_date(row.get("completed_at"))):
            continue
        if track_id in latest and datetime.fromisoformat(latest[track_id]["date"]) >= datetime.fromisoformat(date):
            continue
        providers = row.get("providers")
        provider = providers[-1] if isinstance(providers, list) and providers and isinstance(providers[-1], str) else None
        own = row.get("kind") == "own_music"
        name = None if row.get("tagged") else OWN_FILE if own else PROVIDER_NAMES.get(provider, provider)
        latest[track_id] = {"name": name, "date": date, "opus": None if own or provider is None else provider.startswith("ytptube")}
    return latest


def trim_success_history(limit: int) -> None:
    path = state_store.STATE_DIR / ".audio-success-history.json"
    log = state_store._read_json(path)
    if log is not None and len(log.get("entries", [])) > limit:
        state_store._write_json(path, {**log, "entries": log["entries"][:limit]})


def success_entry(kind: str, event_id: str, track: dict, completed_at: str, providers=(),
                  *, playlist_ids: list[str] | None = None, reviewed: bool = False,
                  library_path: str | Path | None = None, without_review: bool = False) -> dict:
    artwork, artwork_source = artwork_details(MEDIA_DIR / library_path) if library_path else (None, None)
    return {
        "id": event_id,
        "kind": kind,
        "title": track.get("title"),
        "artists": track.get("artists") or [],
        "completed_at": completed_at,
        **({"track_id": track["spotify_track_id"]} if track.get("spotify_track_id") else {}),
        **({"playlist_ids": playlist_ids} if playlist_ids is not None else {}),
        **({"reviewed": True} if reviewed else {}),
        **({"without_review": True} if without_review else {}),
        **({"embedded_artwork": artwork} if artwork is not None else {}),
        **({"artwork_source": artwork_source} if artwork_source is not None else {}),
        **({"tagged": True} if library_path and read_source(MEDIA_DIR / library_path) else {}),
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
    mark_applied_attempts(entries)


def mark_applied_attempts(entries: list[dict]) -> None:
    """Note on the download attempt that its file is now in the library."""
    path = state_store.STATE_DIR / ".download-history.json"
    try:
        log = state_store._read_json(path) or {}
        changed = False
        for entry in entries:
            # The latest file is the one in use. Earlier ones were rejected or replaced.
            attempt = next((row for row in log.get("attempts", []) if entry.get("track_id") and row.get("track_id") == entry["track_id"]
                            and row.get("kind") == entry["kind"] and row.get("status") in ("staged", "downloaded")), None)
            if attempt is not None and "applied_at" not in attempt:
                attempt["applied_at"] = entry["completed_at"]
                if entry.get("without_review"):
                    attempt["without_review"] = True
                changed = True
        if changed:
            state_store._write_json(path, log)
    except (OSError, AttributeError, TypeError, ValueError):
        LOG.warning("Could not mark applied downloads in the history.", exc_info=True)
