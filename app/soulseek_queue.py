"""Remember which upgrades wait for Soulseek, the current download and the search limits."""

import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

import state_store
from failure_backoff import now_utc, record_search, saved_time, search_due
from slskd_client import configured
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)
# The Soulseek server bans accounts that search too quickly.
SEARCH_SPACING = timedelta(seconds=10)
SEARCHES_PER_HOUR = 30


def state_path() -> Path:
    return state_store.STATE_DIR / ".soulseek.json"


def attempt_path(track_id: str) -> Path:
    return state_store.STATE_DIR.parent / "lossless-upgrades" / track_id / "soulseek.json"


def _valid_target(entry: object) -> bool:
    return (isinstance(entry, dict) and isinstance(entry.get("copy_id"), str)
            and isinstance(entry.get("track_id"), str) and re.fullmatch(r"[A-Za-z0-9]{22}", entry["track_id"]) is not None)


def load() -> dict:
    try:
        saved = _read_json(state_path())
    except ValueError:
        LOG.warning("The saved Soulseek queue can't be read, so it starts empty.")
        saved = None
    saved = saved if isinstance(saved, dict) else {}
    rows = {key: saved[key] if isinstance(saved.get(key), list) else [] for key in ("queue", "searches", "cleanup")}
    return {
        "queue": [entry for entry in rows["queue"] if _valid_target(entry)],
        "job": saved["job"] if _valid_target(saved.get("job")) else None,
        "searches": [value for value in rows["searches"] if saved_time(value)],
        "cleanup": [entry for entry in rows["cleanup"] if isinstance(entry, dict)],
    }


def save(state: dict) -> None:
    _write_json(state_path(), state)


def attempt_due(track_id: str, limit: timedelta, requested_at: datetime | None) -> bool:
    try:
        record = _read_json(attempt_path(track_id)) or {}
        last = saved_time(record.get("last_search_at"))
        return bool(requested_at and last and requested_at > last) or search_due(record, limit)
    except (AttributeError, ValueError):
        return True


def add(track_id: str, copy_id: str, limit: timedelta, *, requested_at: datetime | None = None) -> bool:
    """Let a track wait for Soulseek. An operator's request goes first and skips one saved wait."""
    if not configured():
        return False
    try:
        state = load()
        started = saved_time(state["job"].get("started_at")) if state["job"] and state["job"]["track_id"] == track_id else None
        # A request made after the search started can have another name to search for, so it gets a search of its own.
        repeat = bool(started and requested_at and requested_at > started)
        if state["job"] and state["job"]["track_id"] == track_id and not repeat:
            return False
        waiting = next((entry for entry in state["queue"] if entry["track_id"] == track_id), None)
        if waiting and (requested_at is None or waiting.get("requested")):
            return False
        if not waiting and not repeat and not attempt_due(track_id, limit, requested_at):
            return False
        others = [entry for entry in state["queue"] if entry is not waiting]
        entry = {"track_id": track_id, "copy_id": copy_id, "queued_at": now_utc().isoformat()}
        if requested_at is not None:
            save({**state, "queue": [{**entry, "requested": True}, *others]})
        else:
            save({**state, "queue": [*others, entry]})
        return True
    except OSError:
        LOG.warning("Could not queue %s for Soulseek.", track_id, exc_info=True)
        return False


def public_progress(state: dict) -> dict[tuple[str, str], dict]:
    """Describe the waiting and current upgrades, without anything about the peers."""
    rows = {(entry["track_id"], entry["copy_id"]): {"phase": "queued", "percent": None} for entry in state["queue"]}
    job = state["job"]
    phase = {"searching": "searching", "downloading": "downloading", "arrived": "downloading"}.get(job and job.get("phase"))
    if phase:
        done, size = job.get("bytes"), (job.get("pick") or {}).get("size")
        percent = min(100, round(100 * done / size)) if phase == "downloading" and done and size else None
        rows[job["track_id"], job["copy_id"]] = {"phase": phase, "percent": percent}
    return rows


def public_job(state: dict) -> dict | None:
    """Describe the current search or download, without anything about the peers."""
    job = state["job"]
    phase = {"searching": "searching", "downloading": "downloading", "arrived": "downloading"}.get(job and job.get("phase"))
    if phase is None:
        return None
    size = (job.get("pick") or {}).get("size")
    progress = {"bytes_downloaded": job.get("bytes") or 0, "total_bytes": size} if phase == "downloading" and size else None
    return {"phase": phase, "title": job.get("title"), "artists": job.get("artists") or [], "progress": progress}


def finish_attempt(track_id: str, limit: timedelta) -> None:
    path = attempt_path(track_id)
    try:
        record = _read_json(path)
    except ValueError:
        record = None
    record = record if isinstance(record, dict) else {}
    record_search(record, limit)
    _write_json(path, record)


def recent_searches(state: dict, now: datetime) -> list[datetime]:
    times = [saved_time(value) for value in state["searches"]]
    return [time for time in times if time and now - timedelta(hours=1) < time <= now]


def search_allowed(state: dict, now: datetime) -> bool:
    recent = recent_searches(state, now)
    return len(recent) < SEARCHES_PER_HOUR and all(now - time >= SEARCH_SPACING for time in recent)


def record_search_start(state: dict, now: datetime) -> None:
    state["searches"] = [time.isoformat() for time in (*recent_searches(state, now), now)]
