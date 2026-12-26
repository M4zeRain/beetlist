"""Links to songs that the user wants to add. The dashboard only leaves a request, and the monitor keeps the state of the download beside the imports."""

import logging
import re
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import own_music
from own_music import KEY
from own_music_upload import PLAYLIST_ID
from snapshot_requests import snapshot_request_file
from state_store import _read_json, _timestamp, _write_json
from ytptube_fallback import manual_fallback_url


LOG = logging.getLogger(__name__)
MAX_LINKS = 20
MAX_LENGTH = 2000
PREFIX = "link-"
REQUEST = re.compile(r"own-music-link-([a-f0-9]{32})\.json")
SITES = {"soundcloud.com": "SoundCloud", "www.youtube.com": "YouTube"}


class TooManyLinks(ValueError):
    pass


def request_file(link_id: str) -> Path:
    marker = snapshot_request_file()
    if marker is None or not KEY.fullmatch(link_id):
        raise LookupError("This link is gone.")
    return marker.with_name(f"own-music-link-{link_id}.json")


def link_folder(link_id: str) -> Path:
    """Return where the monitor keeps a download. A finished one looks like an upload that goes into the inbox."""
    if not KEY.fullmatch(link_id):
        raise LookupError("This link is gone.")
    return own_music.root() / "work" / f"{PREFIX}{link_id}"


def report_readiness(ready: bool) -> None:
    """Tell the dashboard whether this monitor can download links. An older monitor never says so."""
    _write_json(own_music.root() / "work/links.json", {"ready": ready})


def is_enabled() -> bool:
    if own_music.root() is None or snapshot_request_file() is None:
        return False
    try:
        report = _read_json(own_music.root() / "work/links.json")
    except (OSError, ValueError):
        return False
    return isinstance(report, dict) and report.get("ready") is True


def site_name(url: str) -> str:
    host = urlsplit(url).netloc.lower()
    return SITES.get(host) or ("Bandcamp" if host.endswith(".bandcamp.com") else host.removeprefix("www."))


def check_goal(goal: object) -> dict | None:
    if goal is None or isinstance(goal, dict) and goal.keys() == {"playlist"} and isinstance(goal["playlist"], str) and PLAYLIST_ID.fullmatch(goal["playlist"]):
        return goal
    raise ValueError("Invalid goal.")


def load_request(path: Path) -> dict:
    request = _read_json(path)
    if not isinstance(request, dict) or not isinstance(request.get("url"), str) or len(request["url"]) > MAX_LENGTH:
        raise ValueError("This request is damaged.")
    return {"id": REQUEST.fullmatch(path.name)[1], "url": request["url"], "goal": check_goal(request.get("goal")), "started_at": str(request.get("started_at") or "")}


def load_requests() -> list[dict]:
    """Return every link that isn't imported yet, oldest first."""
    marker, found = snapshot_request_file(), []
    for path in marker.parent.glob("own-music-link-*.json") if marker else ():
        if not REQUEST.fullmatch(path.name):
            continue
        try:
            found.append(load_request(path))
        except FileNotFoundError:
            continue
        except ValueError:
            LOG.warning("Left out a damaged request for a link")
    return sorted(found, key=lambda request: (request["started_at"], request["id"]))


def load_state(link_id: str) -> dict:
    """Return how far the monitor is. A link that it hasn't looked at yet is new."""
    try:
        state = _read_json(link_folder(link_id) / "state.json")
    except ValueError:
        state = None
    return state if isinstance(state, dict) and isinstance(state.get("step"), str) else {"step": "new"}


def save_state(link_id: str, state: dict) -> dict:
    folder = link_folder(link_id)
    folder.mkdir(exist_ok=True)
    _write_json(folder / "state.json", state)
    return state


# What the dashboard does


def describe(request: dict) -> dict:
    state = load_state(request["id"])
    details = state.get("details") or {}
    return {**request, "site": site_name(request["url"]), "title": details.get("title") or None, "artist": details.get("artist") or None,
            **{name: state.get(name) for name in ("step", "received", "size", "problem", "detail")}, "waits": bool(state.get("trouble_since"))}


def load_links() -> list[dict]:
    return [describe(request) for request in load_requests()]


def start(url: object, goal: object = None) -> dict:
    """Ask for a song. A link that is on its way already isn't added twice, and one that failed starts anew."""
    if not isinstance(url, str) or len(url) > MAX_LENGTH:
        raise ValueError("Invalid link.")
    url, goal, known, started_at = manual_fallback_url(url), check_goal(goal), load_requests(), _timestamp()
    for request in known:
        if request["url"] == url:
            if load_state(request["id"])["step"] != "failed":
                path = request_file(request["id"])
                if goal and goal != request["goal"] and path.exists():
                    request["goal"] = goal
                    _write_json(path, {name: request[name] for name in ("url", "goal", "started_at")})
                return describe(request)
            # It keeps its place in the list.
            goal, started_at = goal or request["goal"], request["started_at"]
            cancel(request["id"])
            known = [other for other in known if other is not request]
    if len(known) >= MAX_LINKS:
        raise TooManyLinks(MAX_LINKS)
    link_id = uuid4().hex
    _write_json(request_file(link_id), {"url": url, "goal": goal, "started_at": started_at})
    return describe(load_request(request_file(link_id)))


def cancel(link_id: str) -> None:
    """Withdraw a request. The monitor deletes what it has for a link without one."""
    request_file(link_id).unlink(missing_ok=True)
