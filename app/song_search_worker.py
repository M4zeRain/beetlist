"""Answer the dashboard's searches for songs beside the monitor's normal work. Someone is waiting for them."""

import logging
import threading
import time
from datetime import timedelta
from time import monotonic

from failure_backoff import now_utc
from search_service import Unavailable
from snapshot_requests import snapshot_request_file
from song_search import LYRICS, SERVICES, answer_file, answers, judge, linked_song, request_file, saved_request, waiting_requests
from state_store import _write_json


LOG = logging.getLogger(__name__)
MAX_RUNNING = 4
# Nobody waits longer than this for an answer.
REQUEST_AGE, ANSWER_AGE = timedelta(minutes=2), timedelta(hours=1)
LOOK_INTERVAL, TIDY_INTERVAL, REST = 1, 60, 60
running: dict[str, threading.Thread] = {}
# Requests that are done, but couldn't be removed.
answered: set[str] = set()
tidy_due = 0.0


def ask(key: str, request: dict, identifier: str | None) -> dict:
    """Return what one service says about a request."""
    service, songs, problem = {**SERVICES, **LYRICS}[key], [], None
    try:
        # Someone chose the song of a link, so there is nothing to sort out.
        songs = [{**service.song(identifier), "fits": True, "same_length": False}] if identifier else judge(service.search(request["text"]), request["text"], request["length"])
    except Unavailable as error:
        problem = {"code": error.code, "until": error.until}
    except Exception:
        LOG.exception("A song search on %s failed", service.NAME)
        problem = {"code": "error", "until": None}
    return {"service": key, "name": service.NAME, "songs": songs, "problem": problem}


def search(name: str, request: dict) -> None:
    link = None if request["lyrics"] else linked_song(request["text"])
    wanted = [link[0]] if link else [request["service"]] if request["service"] else list(LYRICS if request["lyrics"] else SERVICES)
    parts = []
    while wanted:
        parts.append(ask(wanted.pop(0), request, link and link[1]))
        # The rest is still searched if this service couldn't answer. Otherwise the page offers it.
        done = not wanted or parts[-1]["problem"] is None
        _write_json(answer_file(name), {"done": done, "parts": parts, "more": [{"service": key, "name": SERVICES[key].NAME} for key in wanted]})
        if done:
            break


def answer(name: str, request: dict) -> None:
    try:
        search(name, request)
    except Exception:
        LOG.exception("Could not answer a song search")
    finally:
        try:
            # A search that failed isn't repeated. The page says so.
            request_file(name).unlink(missing_ok=True)
        except (AttributeError, OSError):
            LOG.warning("Could not remove a song search")
            answered.add(name)
        running.pop(name, None)


def look_for_requests() -> None:
    """Start the searches that wait. One that a restart interrupted still has its request."""
    marker = snapshot_request_file()
    for name, file in waiting_requests(marker.parent) if marker else ():
        if name in running or name in answered:
            continue
        request = saved_request(file)
        if request is None or now_utc() - request["requested_at"] > REQUEST_AGE:
            try:
                file.unlink(missing_ok=True)
            except OSError:
                LOG.warning("Could not remove a song search")
                answered.add(name)
            continue
        if len(running) >= MAX_RUNNING:
            break
        thread = threading.Thread(target=answer, args=(name, request), name="song-search", daemon=True)
        running[name] = thread
        thread.start()


def tidy() -> None:
    oldest = (now_utc() - ANSWER_AGE).timestamp()
    for file in answers().glob("*"):
        try:
            if file.stat().st_mtime < oldest:
                file.unlink(missing_ok=True)
        except FileNotFoundError:
            continue


def run() -> None:
    global tidy_due
    while True:
        try:
            look_for_requests()
            if monotonic() >= tidy_due:
                tidy_due = monotonic() + TIDY_INTERVAL
                tidy()
            time.sleep(LOOK_INTERVAL)
        except Exception:
            LOG.exception("Could not look for song searches")
            time.sleep(REST)


def start() -> threading.Thread | None:
    if snapshot_request_file() is None:
        return None
    thread = threading.Thread(target=run, name="song-searches", daemon=True)
    thread.start()
    return thread
