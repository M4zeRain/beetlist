"""Remember which tracks wait for Soulseek, the current download and the search limits."""

import logging
import re
from collections.abc import Collection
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
# How long to leave out an artist that the Soulseek server blocks. After that, the usual search is tried again.
BLOCKED_LIMIT = timedelta(days=30)


def state_path() -> Path:
    return state_store.STATE_DIR / ".soulseek.json"


def attempt_path(track_id: str) -> Path:
    return state_store.STATE_DIR.parent / "lossless-upgrades" / track_id / "soulseek.json"


def is_missing(entry: dict) -> bool:
    """A missing track has no library copy. Versions that don't know this kind drop it."""
    return entry.get("kind") == "missing"


def is_incorrect(entry: dict) -> bool:
    """A reported library copy. It has no copy_id, so versions that don't know this kind drop it."""
    return entry.get("kind") == "incorrect"


def is_wanted(entry: dict) -> bool:
    """A song outside the playlists that someone chose from a search. It has no copy_id either, so older versions drop it."""
    return entry.get("kind") == "wanted"


def is_upgrade(entry: dict) -> bool:
    return not is_missing(entry) and not is_incorrect(entry) and not is_wanted(entry)


def _valid_id(track_id: object) -> bool:
    return isinstance(track_id, str) and TRACK_ID.fullmatch(track_id) is not None


def _valid_target(entry: object) -> bool:
    return isinstance(entry, dict) and _valid_id(entry.get("track_id")) and (
        is_missing(entry) or is_wanted(entry) or isinstance(entry.get("replace_id" if is_incorrect(entry) else "copy_id"), str))


def _work(entry: dict) -> tuple[str, str | None, str | None]:
    """Identify what an entry looks for. Only one copy of a track is upgraded at a time, but each report has its own search."""
    return entry["track_id"], entry.get("kind"), entry.get("replace_id")


def load() -> dict:
    try:
        saved = _read_json(state_path())
    except ValueError:
        LOG.warning("The saved Soulseek queue can't be read, so it starts empty.")
        saved = None
    saved = saved if isinstance(saved, dict) else {}
    rows = {key: saved[key] if isinstance(saved.get(key), list) else [] for key in ("queue", "searches", "cleanup")}
    lossy = saved["lossy"] if isinstance(saved.get("lossy"), dict) else {}
    asked = saved["asked"] if isinstance(saved.get("asked"), dict) else {}
    blocked = saved["blocked"] if isinstance(saved.get("blocked"), dict) else {}
    now = now_utc()
    return {
        "queue": [entry for entry in rows["queue"] if _valid_target(entry)],
        "job": saved["job"] if _valid_target(saved.get("job")) else None,
        "searches": [value for value in rows["searches"] if saved_time(value)],
        "cleanup": [entry for entry in rows["cleanup"] if isinstance(entry, dict)],
        # Missing tracks that Soulseek had its turn for, so the sources after it are next. A time means not before then.
        # Older versions share this file, and there the lossy search was always next.
        "lossy": {track_id: after for track_id, after in lossy.items() if _valid_id(track_id)},
        # The sources that had their turn before Soulseek in the same round. The goal of the track can change the order meanwhile.
        "asked": {track_id: sources for track_id, sources in asked.items() if track_id in lossy and _valid_id(track_id) and isinstance(sources, list)},
        # Artists whose names get no answers, and since when.
        "blocked": {artist: since for artist, since in blocked.items() if (time := saved_time(since)) and now - time < BLOCKED_LIMIT},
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


def add(track_id: str, copy_id: str | None, limit: timedelta, *, requested_at: datetime | None = None,
        replace_id: str | None = None, reported_at: datetime | None = None, chosen: bool = False,
        asked: Collection[str] | None = None) -> bool:
    """Let a library copy, a reported one, or a missing track without any wait for Soulseek.

    An operator's request goes first and skips one saved wait. A new report only skips the wait.
    Missing tracks go before reported ones, and upgrades come last.
    """
    if not configured():
        return False
    try:
        state = load()
        entry = {"track_id": track_id, **({"kind": "incorrect", "replace_id": replace_id} if replace_id is not None else
                                          {"kind": "missing"} if copy_id is None else {"copy_id": copy_id}), "queued_at": now_utc().isoformat()}
        running = state["job"] is not None and _work(state["job"]) == _work(entry)
        started = saved_time(state["job"].get("started_at")) if running else None
        # A request made after the search started can have another name to search for, so it gets a search of its own.
        repeat = bool(started and requested_at and requested_at > started)
        if running and not repeat:
            return False
        waiting = next((other for other in state["queue"] if _work(other) == _work(entry)), None)
        if waiting and (requested_at is None or waiting.get("requested")):
            return False
        if not waiting and not repeat and not attempt_due(track_id, limit, requested_at or reported_at):
            return False
        if asked is None:
            asked = (waiting or (state["job"] if running else None) or {}).get("asked")
        if asked is not None:
            entry["asked"] = list(asked)
        others = [other for other in state["queue"] if other is not waiting]
        place = len(others)
        if chosen:
            # The search belongs to the user's choice for this file and ends with it.
            entry["chosen"] = True
        if requested_at is not None:
            entry["requested"], place = True, 0
        elif not is_upgrade(entry):
            place = sum(1 for other in others if other.get("requested") or is_wanted(other) or is_missing(other) or is_incorrect(entry) and is_incorrect(other))
        if is_missing(entry):
            state["lossy"].pop(track_id, None)
        save({**state, "queue": [*others[:place], entry, *others[place:]]})
        return True
    except OSError:
        LOG.warning("Could not queue %s for Soulseek.", track_id, exc_info=True)
        return False


def add_wanted(track_id: str) -> None:
    """Let a wanted song wait for Soulseek. Someone is waiting for it, so it goes before the missing tracks."""
    state = load()
    if not wanted_waits(track_id):
        place = sum(1 for other in state["queue"] if other.get("requested") or is_wanted(other))
        state["queue"].insert(place, {"track_id": track_id, "kind": "wanted", "queued_at": now_utc().isoformat()})
        save(state)


def wanted_waits(track_id: str) -> bool:
    """Return whether Soulseek still has its turn for a wanted song."""
    state = load()
    return any(is_wanted(entry) and entry["track_id"] == track_id for entry in (*state["queue"], *([state["job"]] if state["job"] else [])))


def waiting_tracks() -> set[str]:
    """Return the missing tracks that Soulseek still has its turn for."""
    state = load()
    return {entry["track_id"] for entry in (*state["queue"], *([state["job"]] if state["job"] else [])) if is_missing(entry)}


def waiting_upgrades() -> set[tuple[str, str]]:
    """Return the tracks and copies that Soulseek still looks for a better file for."""
    state = load()
    return {(entry["track_id"], entry["copy_id"]) for entry in (*state["queue"], *([state["job"]] if state["job"] else [])) if is_upgrade(entry)}


def waits(track_id: str) -> bool:
    return track_id in waiting_tracks()


def asked_before(track_id: str) -> set[str] | None:
    """Return the sources that had their turn before Soulseek in a missing track's round, or None if that wasn't saved."""
    state = load()
    entry = next((entry for entry in (*state["queue"], *([state["job"]] if state["job"] else []))
                  if is_missing(entry) and entry["track_id"] == track_id), {})
    sources = entry.get("asked", state["asked"].get(track_id))
    return set(sources) if isinstance(sources, list) else None


def note_asked(track_id: str, sources: Collection[str]) -> None:
    """Add the sources that a round asked while the track already waits for Soulseek."""
    state, changed = load(), False
    for entry in (*state["queue"], *([state["job"]] if state["job"] else [])):
        if is_missing(entry) and entry["track_id"] == track_id and (more := [*dict.fromkeys([*entry.get("asked", ()), *sources])]) != entry.get("asked"):
            entry["asked"], changed = more, True
    if changed:
        save(state)


def replacement_waits(track_id: str, replace_id: str) -> bool:
    """Return whether Soulseek still has its turn for a reported copy."""
    state = load()
    return any(is_incorrect(entry) and (entry["track_id"], entry["replace_id"]) == (track_id, replace_id)
               for entry in (*state["queue"], *([state["job"]] if state["job"] else [])))


def takes_turn(track: dict, limit: timedelta, *, requested_at: datetime | None = None,
               replace_id: str | None = None, reported_at: datetime | None = None, asked: Collection[str] | None = None) -> bool:
    """Return whether a missing track or a reported copy waits for Soulseek now, before the sources after it.

    A missing track's queue entry remembers the sources that were asked before.
    """
    track_id, duration = track.get("spotify_track_id"), track.get("duration_ms")
    if not configured() or not _valid_id(track_id):
        return False
    if waits(track_id) if replace_id is None else replacement_waits(track_id, replace_id):
        if replace_id is None and asked is not None:
            note_asked(track_id, asked)
        return True
    if replace_id is None and track_id in next_turns():
        return False
    # Without a length, a wrong file couldn't be recognized.
    return type(duration) is int and duration > 0 and add(
        track_id, None, limit, requested_at=requested_at, replace_id=replace_id, reported_at=reported_at, asked=asked)


def note_next_turn(state: dict, track_id: str, asked: list[str] | None = None) -> None:
    """Let the sources after Soulseek go next, unless the operator asked for another search here."""
    queued = any(is_missing(entry) and entry["track_id"] == track_id for entry in state["queue"])
    if not queued:
        state["lossy"][track_id] = None
        if asked is not None:
            state["asked"][track_id] = asked


def end_turn(state: dict, entry: dict) -> None:
    """Note a missing track's turn. A report goes on by itself once nothing waits for it here."""
    if is_missing(entry):
        note_next_turn(state, entry["track_id"], entry.get("asked"))


def give_next_turn(track_id: str, asked: list[str] | None = None) -> None:
    state = load()
    note_next_turn(state, track_id, asked)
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
    rows = {(entry["track_id"], entry.get("copy_id") or entry.get("replace_id")): {"phase": "queued", "percent": None} for entry in state["queue"]}
    job = state["job"]
    phase = {"searching": "searching", "downloading": "downloading", "arrived": "downloading"}.get(job and job.get("phase"))
    if phase:
        done, size = job.get("bytes"), (job.get("pick") or {}).get("size")
        percent = min(100, round(100 * done / size)) if phase == "downloading" and done and size else None
        rows[job["track_id"], job.get("copy_id") or job.get("replace_id")] = {"phase": phase, "percent": percent}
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
