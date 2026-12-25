"""Remember which tracks wait for Soulseek, the current download and the search limits."""

import logging
import re
from datetime import datetime, timedelta
from pathlib import Path

import state_store
from failure_backoff import PROVIDER_RETRY_START, now_utc, record_search, retry_time, saved_time, search_due
from slskd_client import configured
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)
TRACK_ID = re.compile(r"[A-Za-z0-9]{22}")
# The Soulseek server bans accounts that search too quickly.
SEARCH_SPACING = timedelta(seconds=10)
SEARCHES_PER_HOUR = 30


def state_path() -> Path:
    return state_store.STATE_DIR / ".soulseek.json"


def attempt_path(track_id: str) -> Path:
    return state_store.STATE_DIR.parent / "lossless-upgrades" / track_id / "soulseek.json"


def is_missing(entry: dict) -> bool:
    """A missing track has no library copy. Versions that don't know this kind drop it."""
    return entry.get("kind") == "missing"


def _valid_id(track_id: object) -> bool:
    return isinstance(track_id, str) and TRACK_ID.fullmatch(track_id) is not None


def _valid_target(entry: object) -> bool:
    return isinstance(entry, dict) and _valid_id(entry.get("track_id")) and (is_missing(entry) or isinstance(entry.get("copy_id"), str))


def load() -> dict:
    try:
        saved = _read_json(state_path())
    except ValueError:
        LOG.warning("The saved Soulseek queue can't be read, so it starts empty.")
        saved = None
    saved = saved if isinstance(saved, dict) else {}
    rows = {key: saved[key] if isinstance(saved.get(key), list) else [] for key in ("queue", "searches", "cleanup")}
    lossy = saved["lossy"] if isinstance(saved.get("lossy"), dict) else {}
    return {
        "queue": [entry for entry in rows["queue"] if _valid_target(entry)],
        "job": saved["job"] if _valid_target(saved.get("job")) else None,
        "searches": [value for value in rows["searches"] if saved_time(value)],
        "cleanup": [entry for entry in rows["cleanup"] if isinstance(entry, dict)],
        # Missing tracks that Soulseek had its turn for, so the sources after it are next. A time means not before then.
        # Older versions share this file, and there the lossy search was always next.
        "lossy": {track_id: after for track_id, after in lossy.items() if _valid_id(track_id)},
    }


def save(state: dict) -> None:
    _write_json(state_path(), state)


def attempt_due(track_id: str, limit: timedelta, requested_at: datetime | None) -> bool:
    try:
        record = _read_json(attempt_path(track_id)) or {}
        # A request made during the last search can have a name that it didn't use.
        last = saved_time(record.get("search_started_at")) or saved_time(record.get("last_search_at"))
        return bool(requested_at and last and requested_at > last) or search_due(record, limit)
    except (AttributeError, ValueError):
        return True


def add(track_id: str, copy_id: str | None, limit: timedelta, *, requested_at: datetime | None = None) -> bool:
    """Let a library copy, or a missing track without one, wait for Soulseek.

    An operator's request goes first and skips one saved wait. Missing tracks go before upgrades.
    """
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
        entry = {"track_id": track_id, **({"kind": "missing"} if copy_id is None else {"copy_id": copy_id}), "queued_at": now_utc().isoformat()}
        place = len(others)
        if requested_at is not None:
            entry["requested"], place = True, 0
        elif copy_id is None:
            place = sum(1 for other in others if other.get("requested") or is_missing(other))
        if copy_id is None:
            state["lossy"].pop(track_id, None)
        save({**state, "queue": [*others[:place], entry, *others[place:]]})
        return True
    except OSError:
        LOG.warning("Could not queue %s for Soulseek.", track_id, exc_info=True)
        return False


def waiting_tracks() -> set[str]:
    """Return the missing tracks that Soulseek still has its turn for."""
    state = load()
    return {entry["track_id"] for entry in (*state["queue"], *([state["job"]] if state["job"] else [])) if is_missing(entry)}


def waits(track_id: str) -> bool:
    return track_id in waiting_tracks()


def takes_turn(track: dict, limit: timedelta, *, requested_at: datetime | None = None) -> bool:
    """Return whether a missing track waits for Soulseek now, before the sources after it."""
    track_id, duration = track.get("spotify_track_id"), track.get("duration_ms")
    if not configured() or not _valid_id(track_id):
        return False
    if waits(track_id):
        return True
    # Without a length, a wrong file couldn't be recognized.
    return track_id not in next_turns() and type(duration) is int and duration > 0 and add(
        track_id, None, limit, requested_at=requested_at)


def note_next_turn(state: dict, track_id: str) -> None:
    """Let the sources after Soulseek go next, unless the operator asked for another search here."""
    queued = any(is_missing(entry) and entry["track_id"] == track_id for entry in state["queue"])
    if not queued:
        state["lossy"][track_id] = None


def give_next_turn(track_id: str) -> None:
    state = load()
    note_next_turn(state, track_id)
    save(state)


def next_turns(*, due_only: bool = False) -> set[str]:
    now = now_utc()
    return {track_id for track_id, after in load()["lossy"].items() if not due_only or (saved_time(after) or now) <= now}


def postpone_next_turn(track_id: str) -> None:
    """Keep the turn until its outcome is saved, without repeating a search that stops the monitor every few seconds."""
    state = load()
    if track_id in state["lossy"]:
        state["lossy"][track_id] = (now_utc() + PROVIDER_RETRY_START).isoformat()
        save(state)


def end_next_turns(track_ids: set[str]) -> None:
    state = load()
    remaining = {track_id: after for track_id, after in state["lossy"].items() if track_id not in track_ids}
    if remaining != state["lossy"]:
        save({**state, "lossy": remaining})


def public_progress(state: dict) -> dict[tuple[str, str | None], dict]:
    """Describe the waiting and current tracks, without anything about the peers. A missing track has no copy ID."""
    rows = {(entry["track_id"], entry.get("copy_id")): {"phase": "queued", "percent": None} for entry in state["queue"]}
    job = state["job"]
    phase = {"searching": "searching", "downloading": "downloading", "arrived": "downloading"}.get(job and job.get("phase"))
    if phase:
        done, size = job.get("bytes"), (job.get("pick") or {}).get("size")
        percent = min(100, round(100 * done / size)) if phase == "downloading" and done and size else None
        rows[job["track_id"], job.get("copy_id")] = {"phase": phase, "percent": percent}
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


def finish_attempt(track_id: str, limit: timedelta, started_at: str | None) -> None:
    path = attempt_path(track_id)
    try:
        record = _read_json(path)
    except ValueError:
        record = None
    record = record if isinstance(record, dict) else {}
    record_search(record, limit)
    _write_json(path, {**record, "search_started_at": started_at})


def next_search(track_id: str, limit: timedelta) -> datetime | None:
    """Return when another automatic search for this track may start."""
    try:
        record = _read_json(attempt_path(track_id)) or {}
        return retry_time(record.get("last_search_at"), record.get("next_search_after"), limit)
    except (AttributeError, OSError, ValueError):
        return None


def last_search(track_id: str) -> str:
    """Return when Soulseek last had its turn, as sortable text. It is empty before the first one."""
    try:
        return (_read_json(attempt_path(track_id)) or {}).get("last_search_at") or ""
    except (AttributeError, OSError, ValueError):
        return ""


def recent_searches(state: dict, now: datetime) -> list[datetime]:
    times = [saved_time(value) for value in state["searches"]]
    return [time for time in times if time and now - timedelta(hours=1) < time <= now]


def search_allowed(state: dict, now: datetime) -> bool:
    recent = recent_searches(state, now)
    return len(recent) < SEARCHES_PER_HOUR and all(now - time >= SEARCH_SPACING for time in recent)


def record_search_start(state: dict, now: datetime) -> None:
    state["searches"] = [time.isoformat() for time in (*recent_searches(state, now), now)]
