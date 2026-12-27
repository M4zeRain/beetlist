"""Download the songs behind links through YTPTube. Nothing here waits for a download, because a site can take minutes."""

import logging
import re
import shutil
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path, PurePosixPath
from time import monotonic
from urllib.parse import quote

import requests
from mediafile import UnreadableFileError
from mutagen import MutagenError

import own_music
import own_music_archive
import own_music_details
import ytptube_fallback
from own_music_intake import DISK_PROBLEMS, pending_copy, put_into_inbox, remove
from own_music_link import PREFIX, link_folder, load_request, load_requests, load_state, report_readiness, request_file, save_state
from song_source import site_name
from state_store import _write_json


LOG = logging.getLogger(__name__)
POLL_SECONDS = 3
IDLE_SECONDS = 5
TRY_AGAIN = 20
DELIVER_AGAIN = 60
REST = 60
# How long YTPTube may be away, or have lost a download, before the link fails.
PATIENCE = 600
LOST_AFTER = 60
# YTPTube goes on with a request after BeetList stopped waiting for the answer.
ASK_AGAIN = 120
MOST_REQUESTS = 3
# After this, a download that can't be removed from YTPTube stays there.
KEEP_TRYING = 24 * 3600
FOLDER = "beetlist"
# What a site gives stays as it is. FLAC comes before other lossless formats, and WAV and AIFF would become MP3 otherwise.
FORMAT = "--embed-thumbnail --audio-format wav>flac/aiff>flac/aif>flac/best --format bestaudio[ext=flac]/bestaudio/best"
# For example “[soundcloud] 123456: ” before a message of yt-dlp.
EXTRACTOR = re.compile(r"^\[[\w:+.-]+\]\s+(?:[\w-]+:\s+)?")
QUERY = re.compile(r"(https?://[^\s?#]+)[?#]\S*")
ESCAPES = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
# When a finished download gets its next turn.
later: dict[str, float] = {}


class LinkFailure(Exception):
    """The link can't be downloaded. The dashboard explains the code, and shows what the site said."""

    def __init__(self, code: str, detail: object = None):
        self.code, self.detail = code, readable(detail)
        super().__init__(code)


def readable(detail: object) -> str | None:
    if not isinstance(detail, str):
        return None
    detail = own_music_details.text(ESCAPES.sub("", detail).replace("ERROR: ", "")).removeprefix("Failed to extract video info. ")
    # An address can have a key in it.
    detail = QUERY.sub(r"\1", EXTRACTOR.sub("", detail))
    return detail if len(detail) <= 300 else detail[:299].rstrip() + "…"


def file_template(link_id: str) -> str:
    """Return a name that no other download has, so that BeetList only ever finds and removes its own."""
    return f"{ytptube_fallback.LINK_FILES}{link_id}.%(ext)s"


class YTPTube:
    """One of the two YTPTube services, for one link."""

    def __init__(self, link_id: str, url: str, job_id: str | None = None):
        self.url, self.template, self.job_id = url, file_template(link_id), job_id
        self.known = ytptube_fallback.known_fallback_url(url)
        try:
            self.base_url, key = ytptube_fallback.connection_settings(public_web=not self.known)
        except (OSError, ValueError) as error:
            raise LinkFailure("setup", str(error)) from None
        self.preset = ytptube_fallback.preset_name(public_web=not self.known)
        self.session = requests.Session()
        self.session.trust_env = False
        self.session.headers["Authorization"] = f"Bearer {key}"
        # Bandcamp can serve a client challenge to yt-dlp's default Chrome profile.
        self.options = "--no-playlist" + (" --impersonate firefox" if site_name(url) == "Bandcamp" else "")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.session.close()

    def request(self, method: str, path: str, *, problem: str = "refused", missing_ok: bool = False, timeout=(5, 30), **options) -> requests.Response:
        response = self.session.request(method, self.base_url + path, timeout=timeout, allow_redirects=False, **options)
        if 200 <= response.status_code < 300 or missing_ok and response.status_code == 404:
            return response
        with response:
            if response.status_code in (401, 403):
                raise LinkFailure("key")
            if response.status_code in (502, 503, 504):
                raise requests.ConnectionError("YTPTube isn't ready.")
            try:
                answer = response.json()
            except ValueError:
                answer = None
            answer = answer if isinstance(answer, dict) else {}
            raise LinkFailure(problem, answer.get("error") or answer.get("message") or f"HTTP {response.status_code}")

    def ask(self, method: str, path: str, **options):
        with self.request(method, path, **options) as response:
            return response.json()

    def page(self) -> dict:
        page = self.ask("GET", "/api/yt-dlp/url/info", problem="page", timeout=(5, 90),
                        params={"url": self.url, "preset": self.preset, "entries": "true", "args": self.options})
        if not isinstance(page, dict):
            raise LinkFailure("page")
        if page.get("_type") in ("playlist", "multi_video") or page.get("entries"):
            raise LinkFailure("several")
        if page.get("is_live") or page.get("live_status") in ("is_live", "is_upcoming"):
            raise LinkFailure("live")
        return page

    def find(self) -> tuple[dict | None, dict | None]:
        """Return this link's download, either from the queue or from the finished ones."""
        def own(items):
            return next((item for item in items if isinstance(item, dict) and item.get("template") == self.template), None)

        # Only this list shows the progress, and it has the whole queue.
        if waiting := own(self.ask("GET", "/api/history/live", params={"limit": 0})["queue"].values()):
            self.job_id = waiting["_id"]
            return waiting, None
        if self.job_id:
            done = own([self.ask("GET", f"/api/history/{quote(self.job_id, safe='')}", missing_ok=True)])
        elif done := own(self.ask("GET", "/api/history/", params={"type": "done", "per_page": 200})["items"]):
            self.job_id = done["_id"]
        return None, done

    def add(self) -> None:
        # An archive would remember the link, and refuse it when the user wants it again.
        [answer] = self.ask("POST", "/api/history/", params={"sync": "true"}, timeout=(5, 90), json={
            "url": self.url, "preset": self.preset, "folder": FOLDER, "auto_start": True, "template": self.template,
            "cli": f"{self.options} --no-download-archive {FORMAT}"})
        if answer.get("status") is not True:
            message = answer.get("msg")
            raise LinkFailure("busy" if "already in download queue" in str(message) else "refused", message)

    def remove(self) -> bool:
        """Remove this link's download, and return whether nothing is left of it."""
        waiting, done = self.find()
        if waiting:
            # YTPTube moves it to the finished ones once it has stopped.
            self.ask("DELETE", "/api/history/", json={"type": "queue", "ids": [waiting["_id"]]})
        elif done:
            self.ask("DELETE", "/api/history/", json={"type": "done", "ids": [done["_id"]], "remove_file": True})
        return not waiting


# The steps of a download. Each returns the next state.


def look_at_page(request: dict, state: dict, service: YTPTube) -> dict:
    details = own_music_details.from_page(service.page())
    LOG.info("Downloading %s from %s", details["title"] or "a song", site_name(request["url"]))
    # From now on there can be something in YTPTube.
    return {**state, "step": "add", "details": details, "job": True}


def add_job(request: dict, state: dict, service: YTPTube) -> dict:
    if not any(service.find()):
        asked = state.get("asked", 0)
        if asked and time.time() - state["asked_at"] < ASK_AGAIN:
            return state
        if asked >= MOST_REQUESTS:
            raise LinkFailure("unreachable")
        save_state(request["id"], {**state, "asked": asked + 1, "asked_at": time.time()})
        try:
            service.add()
        except LinkFailure as failure:
            # An earlier request can have arrived just now.
            if failure.code != "busy" or not any(service.find()):
                raise
    return {**state, "step": "download"}


def number(value: object) -> int | None:
    return int(value) if type(value) in (int, float) and 0 < value < 1e15 else None


def follow_job(request: dict, state: dict, service: YTPTube) -> dict:
    waiting, job = service.find()
    if waiting:
        size = number(waiting.get("total_bytes")) or number(waiting.get("total_bytes_estimate"))
        if (size or 0) > own_music_archive.MAX_FILE_BYTES:
            raise LinkFailure("too_large")
        received = number(waiting.get("downloaded_bytes"))
        return {**state, "size": size, "received": min(received, size) if received and size else None, "lost_since": None}
    if not job:
        since = state.get("lost_since") or time.time()
        if time.time() - since > LOST_AFTER:
            raise LinkFailure("lost")
        return {**state, "lost_since": since}
    if job.get("status") == "cancelled":
        raise LinkFailure("cancelled")
    if job.get("status") != "finished" or not isinstance(job.get("filename"), str):
        raise LinkFailure("download", job.get("error") or job.get("msg"))
    return {**state, "step": "receive", "name": PurePosixPath(job["filename"]).name, "received": None, "size": None, "lost_since": None}


def receive_file(request: dict, state: dict, service: YTPTube) -> dict:
    suffix = PurePosixPath(state["name"]).suffix.lower()
    if suffix not in own_music.AUDIO:
        raise LinkFailure("format", f"The file is {suffix or 'unknown'}.")
    folder = link_folder(request["id"])
    shutil.rmtree(folder / "files", ignore_errors=True)
    (folder / "files").mkdir()
    # The name has to end like this for the tags.
    download = folder / f"download{suffix}"
    with service.request("GET", f"/api/download/{FOLDER}/{quote(state['name'], safe='')}", problem="lost", stream=True) as response, download.open("wb") as target:
        size = int(length) if (length := response.headers.get("Content-Length", "")).isascii() and length.isdecimal() else 0
        if size > own_music_archive.MAX_FILE_BYTES:
            raise LinkFailure("too_large")
        if own_music_archive.free_bytes(folder) - size < own_music_archive.KEEP_FREE:
            raise LinkFailure("no_space")
        received, told = 0, monotonic()
        for piece in response.iter_content(256 * 1024):
            received += len(piece)
            if received > own_music_archive.MAX_FILE_BYTES:
                raise LinkFailure("too_large")
            target.write(piece)
            if size and monotonic() - told > 1:
                save_state(request["id"], {**state, "received": received, "size": size})
                told = monotonic()
    try:
        own_music_details.write_tags(download, state["details"], request["url"])
    except (UnreadableFileError, MutagenError):
        raise LinkFailure("format") from None
    download.rename(folder / "files" / own_music_details.file_name(state["details"], suffix))
    return {**state, "step": "tidy", "received": None, "size": None}


def tidy_up(request: dict, state: dict, service: YTPTube) -> dict:
    try:
        if not service.remove():
            return state
    except (LinkFailure, requests.RequestException) as error:
        # The song is here, so a copy that stays in YTPTube doesn't stop it.
        if isinstance(error, requests.RequestException) and time.time() - (state.get("trouble_since") or time.time()) <= PATIENCE:
            raise
        LOG.warning("A download stays in YTPTube, because it can't be removed (%s)", type(error).__name__)
    return {**state, "step": "arrived", "job": False}


STEPS = {"new": look_at_page, "add": add_job, "download": follow_job, "receive": receive_file, "tidy": tidy_up}


class Fetcher:
    """Bring every link one step further, again and again."""

    def __init__(self):
        self.resting: dict[str, float] = {}
        # What stopped a link the last time, so that a lasting problem is logged once.
        self.problems: dict[str, str] = {}

    def work(self) -> float:
        """Return how long to wait until the next time."""
        wanted, wait = {request["id"]: request for request in load_requests()}, IDLE_SECONDS
        for folder in sorted((own_music.root() / "work").glob(PREFIX + "*")):
            link_id = folder.name.removeprefix(PREFIX)
            if own_music.KEY.fullmatch(link_id) and link_id not in wanted:
                self.attempt(link_id, self.forget, link_id)
        for link_id, request in wanted.items():
            before = load_state(link_id)["step"]
            self.attempt(link_id, self.advance, request)
            if (step := load_state(link_id)["step"]) in STEPS:
                wait = min(wait, POLL_SECONDS if step == before else 0)
        for notes in (self.resting, self.problems):
            for link_id in [link_id for link_id in notes if link_id not in wanted and not link_folder(link_id).exists()]:
                del notes[link_id]
        return wait

    def attempt(self, link_id: str, act: Callable, *args) -> None:
        """Do something for one link. A problem there, such as a full disk, must not stop the others."""
        if monotonic() < self.resting.get(link_id, 0):
            return
        try:
            act(*args)
            self.problems.pop(link_id, None)
        except Exception as error:
            if self.problems.get(link_id) != (problem := f"{type(error).__name__} {getattr(error, 'errno', '')}"):
                LOG.exception("A link can't go on. BeetList tries again every minute")
            self.problems[link_id], self.resting[link_id] = problem, monotonic() + REST

    def advance(self, request: dict) -> None:
        link_id, state = request["id"], load_state(request["id"])
        if state["step"] == "failed" and state.get("job"):
            self.remove_job(link_id, state)
        # A download that was handed over just now has no state any more, and its request went first.
        if state["step"] not in STEPS or not request_file(link_id).exists():
            return
        state = {"url": request["url"], "begun": time.time(), **state}
        try:
            if ytptube_fallback.manual_fallback_url(request["url"]) != request["url"]:
                raise ValueError
        except ValueError:
            return self.fail(link_id, state, LinkFailure("not_allowed"))
        try:
            with YTPTube(link_id, request["url"], state.get("job_id")) as service:
                new = {**STEPS[state["step"]](request, state, service), "job_id": service.job_id, "trouble_since": None}
        except LinkFailure as failure:
            return self.fail(link_id, state, failure)
        except requests.RequestException as error:
            since = state.get("trouble_since") or time.time()
            if time.time() - since > PATIENCE:
                return self.fail(link_id, state, LinkFailure("unreachable"))
            if not state.get("trouble_since"):
                LOG.info("YTPTube doesn't answer (%s)", type(error).__name__)
            self.resting[link_id] = monotonic() + TRY_AGAIN
            new = {**state, **load_state(link_id), "trouble_since": since}
        except OSError as error:
            return self.fail(link_id, state, LinkFailure(DISK_PROBLEMS.get(error.errno, "failed")), error)
        except Exception as error:
            return self.fail(link_id, state, LinkFailure("failed"), error)
        if new != load_state(link_id):
            save_state(link_id, new)

    def fail(self, link_id: str, state: dict, failure: LinkFailure, error: Exception | None = None) -> None:
        folder = link_folder(link_id)
        state = save_state(link_id, {**state, **load_state(link_id), "step": "failed", "problem": failure.code, "detail": failure.detail, "received": None, "size": None, "trouble_since": None})
        LOG.warning("A link can't be downloaded (%s)%s", failure.code, f": {failure.detail}" if failure.detail else "", exc_info=error)
        for path in folder.iterdir():
            if path.name != "state.json":
                shutil.rmtree(path) if path.is_dir() else path.unlink()
        if state.get("job"):
            self.remove_job(link_id, state)

    def remove_job(self, link_id: str, state: dict) -> bool:
        """Take a download out of YTPTube that nobody wants any more. Return whether that is settled."""
        since = None
        try:
            with YTPTube(link_id, state["url"], state.get("job_id")) as service:
                gone, state = service.remove(), {**state, "job_id": service.job_id}
            if gone and not state["job_id"] and time.time() - state.get("asked_at", 0) < ASK_AGAIN:
                # YTPTube can still be busy with the request.
                gone = False
                self.resting[link_id] = monotonic() + TRY_AGAIN
        except Exception as error:
            since = state.get("stuck_since") or time.time()
            gone = time.time() - since > KEEP_TRYING
            if gone:
                LOG.warning("A download stays in YTPTube, because it can't be removed (%s)", type(error).__name__)
            self.resting[link_id] = monotonic() + TRY_AGAIN
        state = {**state, "job": not gone, "stuck_since": since}
        if state != load_state(link_id):
            save_state(link_id, state)
        return gone

    def forget(self, link_id: str) -> None:
        """Delete what is left of a link that the user cancelled."""
        state = load_state(link_id)
        # The import folder looks after a download that arrived.
        if state["step"] != "arrived" and (not state.get("job") or self.remove_job(link_id, state)):
            shutil.rmtree(link_folder(link_id), ignore_errors=True)


def deliver_next(scanner: own_music.Scanner) -> bool:
    """Move one finished download to the other imports, and return whether there was one."""
    for folder in sorted((own_music.root() / "work").glob(PREFIX + "*")):
        link_id = folder.name.removeprefix(PREFIX)
        if not own_music.KEY.fullmatch(link_id) or monotonic() < later.get(link_id, 0):
            continue
        state = load_state(link_id)
        if state["step"] != "arrived":
            continue
        try:
            request = load_request(request_file(link_id))
        except (FileNotFoundError, ValueError):
            request = None
        if request:
            try:
                if not (folder / "goal.json").exists():
                    link = {"url": request["url"], "site": site_name(request["url"]), "artist_from": state["details"]["artist_from"]}
                    _write_json(folder / "goal.json", {"goal": {**(request["goal"] or {}), "link": link}})
                put_into_inbox(folder, scanner)
            except OSError as error:
                later[link_id] = monotonic() + DELIVER_AGAIN
                if state.get("problem") != (problem := DISK_PROBLEMS.get(error.errno, "failed")):
                    LOG.warning("A download can't be moved into the import folder: %s", error)
                    with suppress(OSError):
                        save_state(link_id, {**state, "problem": problem})
                continue
            request_file(link_id).unlink(missing_ok=True)
        else:
            remove(pending_copy(folder.name))
        shutil.rmtree(folder)
        later.pop(link_id, None)
        return True
    return False


def run() -> None:
    fetcher = Fetcher()
    while True:
        try:
            wait = fetcher.work()
        except Exception:
            LOG.exception("The downloads from links have a problem")
            wait = IDLE_SECONDS
        time.sleep(wait)


def start() -> threading.Thread | None:
    ready = ytptube_fallback.configured()
    report_readiness(ready)
    if not ready:
        return None
    thread = threading.Thread(target=run, name="own-music-links", daemon=True)
    thread.start()
    return thread
