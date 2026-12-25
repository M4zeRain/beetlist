"""Remember which services don't work, so that the dashboard can say so once it lasts."""

import fcntl
import os
from datetime import datetime, timedelta
from pathlib import Path

import state_store
from failure_backoff import iso, now_utc, saved_time


FILE_NAME = ".service-problems.json"
# A restart or a short outage needs nobody's attention.
OUTAGE = timedelta(minutes=30)
DOWNLOADER_FAILURES = 3
# Without another failure for this long, there is probably nothing left to download.
DOWNLOADER_MEMORY = timedelta(days=8)


def problems_path() -> Path:
    return state_store.STATE_DIR / FILE_NAME


def load() -> dict:
    saved = state_store._read_json(problems_path())
    if saved is not None and not isinstance(saved, dict):
        raise ValueError("Invalid service problems.")
    return saved or {}


def change(name: str, *, broken: bool) -> None:
    path = problems_path()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.with_name(FILE_NAME + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            try:
                saved = load()
            except ValueError:
                saved = {}
            if not broken:
                if saved.pop(name, None) is None:
                    return
            else:
                now, previous = iso(now_utc()), saved.get(name)
                if not valid(previous) or is_over(name, previous, now_utc()):
                    previous = {"since": now, "count": 0}
                saved[name] = {"since": previous["since"], "last_at": now, "count": previous["count"] + 1}
            state_store._write_json(path, saved)
    except OSError:
        # A notice is optional for the work itself.
        pass


def valid(problem: object) -> bool:
    return (isinstance(problem, dict) and type(problem.get("count")) is int
            and saved_time(problem.get("since")) is not None and saved_time(problem.get("last_at")) is not None)


def lasting_outage(problem: dict) -> bool:
    # Only failures show that it lasted. Other work or a restart can keep BeetList from trying for a long time.
    return saved_time(problem["last_at"]) - saved_time(problem["since"]) >= OUTAGE


def is_over(name: str, problem: dict, now: datetime) -> bool:
    """Return whether the last failure is too old to belong to a new one."""
    quiet = now - saved_time(problem["last_at"])
    if name == "downloader":
        return quiet > DOWNLOADER_MEMORY
    return name in ("slskd", "library") and quiet > OUTAGE and not lasting_outage(problem)


def failed(name: str) -> None:
    change(name, broken=True)


def worked(name: str) -> None:
    # This runs after every step that works, so don't create anything for it.
    if os.path.isfile(problems_path()):
        change(name, broken=False)


def current(now: datetime) -> dict[str, dict]:
    """Return the problems that lasted long enough to tell the operator."""
    lasting = {
        "spotify_sign_in": lambda problem: True,
        "slskd": lasting_outage,
        "library": lasting_outage,
        "downloader": lambda problem: problem["count"] >= DOWNLOADER_FAILURES and not is_over("downloader", problem, now),
    }
    saved = load()
    return {name: saved[name] for name, lasts in lasting.items() if valid(saved.get(name)) and lasts(saved[name])}
