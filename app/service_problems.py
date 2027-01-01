"""Remember which services don't work, so that the dashboard can say so once it lasts."""

import fcntl
import os
from datetime import datetime, timedelta
from pathlib import Path

import state_store
from failure_backoff import iso, now_utc, saved_time
from music_services import SERVICES, Service


FILE_NAME = ".service-problems.json"
# A restart or a short outage needs nobody's attention.
OUTAGE = timedelta(minutes=30)
DOWNLOADERS = ("downloader", "ytptube")
DOWNLOADER_FAILURES = 3
# Without another failure for this long, there is probably nothing left to download.
DOWNLOADER_MEMORY = timedelta(days=8)


def sign_in(service: Service) -> str:
    """Return the name of the problem that a service refuses the saved sign-in."""
    return f"{service.key}_sign_in"


def problems_path() -> Path:
    return state_store.STATE_DIR / FILE_NAME


def load() -> dict:
    saved = state_store._read_json(problems_path())
    if saved is not None and not isinstance(saved, dict):
        raise ValueError("Invalid service problems.")
    return saved or {}


def change(name: str, *, broken: bool, about: str | None = None) -> None:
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
                earlier = previous.get("about")
                earlier = earlier if isinstance(earlier, list) else []
                known = about is not None and about in earlier
                saved[name] = {"since": previous["since"], "last_at": now, "count": previous["count"] + (not known)}
                if about is not None:
                    saved[name]["about"] = earlier if known else [*earlier, about][-DOWNLOADER_FAILURES:]
            state_store._write_json(path, saved)
    except OSError:
        # A notice is optional for the work itself.
        pass


def forget(name: str, about: str) -> None:
    """Take back a counted failure of something that worked out later."""
    try:
        with problems_path().with_name(FILE_NAME + ".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            saved = load()
            problem = saved.get(name)
            earlier = problem.get("about") if valid(problem) else None
            if not isinstance(earlier, list) or about not in earlier:
                return
            problem["about"] = [other for other in earlier if other != about]
            problem["count"] -= 1
            if problem["count"] < 1:
                del saved[name]
            state_store._write_json(problems_path(), saved)
    except (OSError, ValueError):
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
    if name in DOWNLOADERS:
        return quiet > DOWNLOADER_MEMORY
    return name in ("slskd", "library") and quiet > OUTAGE and not lasting_outage(problem)


def failed(name: str, *, about: str | None = None) -> None:
    """Count a failure. With `about`, failures of the same thing count once."""
    change(name, broken=True, about=about)


def worked(name: str, *, about: str | None = None) -> None:
    """End a problem. With `about`, take back only the failure of that one thing."""
    # This runs after every step that works, so don't create anything for it.
    if not os.path.isfile(problems_path()):
        return
    if about is None:
        change(name, broken=False)
    else:
        forget(name, about)


def current(now: datetime) -> dict[str, dict]:
    """Return the problems that lasted long enough to tell the operator."""
    def fails_every_time(name: str):
        return lambda problem: problem["count"] >= DOWNLOADER_FAILURES and not is_over(name, problem, now)

    lasting = {
        **{sign_in(service): lambda problem: True for service in SERVICES.values()},
        "mornye_version": lambda problem: True,
        "slskd": lasting_outage,
        "library": lasting_outage,
        "downloader": fails_every_time("downloader"),
        # While it restarts, one round of downloads can fail for many tracks within seconds.
        "ytptube": lambda problem: fails_every_time("ytptube")(problem) and lasting_outage(problem),
    }
    saved = load()
    return {name: saved[name] for name, lasts in lasting.items() if valid(saved.get(name)) and lasts(saved[name])}
