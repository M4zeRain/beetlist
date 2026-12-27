"""Search MusicBrainz for songs. It is free, allows one request a second, and is often too busy to answer."""

import re
import threading
from time import monotonic, sleep
from urllib.parse import urlsplit

import requests

from search_service import Unavailable, found_song, name, rows


KEY, NAME = "musicbrainz", "MusicBrainz"
HOSTS = ("musicbrainz.org", "beta.musicbrainz.org", "www.musicbrainz.org")
# MusicBrainz asks every program for a name and a contact address.
AGENT = "BeetList/1.0 (https://github.com/M4zeRain/beetlist)"
ADDRESS = "https://musicbrainz.org/ws/2/recording"
RESULTS, TRIES = 10, 3
DISTANCE, LONGEST_ANSWER, LONGEST_SEARCH = 1.1, 15, 30
RECORDING_ID = re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")

one_at_a_time = threading.Lock()
next_request = 0.0


def link_id(text: str) -> str | None:
    """Return the ID in a link to a recording, or a recording ID alone."""
    if RECORDING_ID.fullmatch(text.casefold()):
        return text.casefold()
    try:
        url = urlsplit(text)
        if url.scheme not in ("http", "https") or url.hostname not in HOSTS:
            return None
    except ValueError:
        return None
    match = re.fullmatch(rf"/recording/({RECORDING_ID.pattern})/?", url.path.casefold())
    return match and match[1]


def ask(address: str, params: dict) -> dict:
    global next_request
    end = monotonic() + LONGEST_SEARCH
    if not one_at_a_time.acquire(timeout=LONGEST_SEARCH):
        raise Unavailable("busy")
    try:
        with requests.Session() as session:
            session.trust_env = False
            session.headers["User-Agent"] = AGENT
            for _ in range(TRIES):
                wait = max(0.0, next_request - monotonic())
                if (left := end - monotonic() - wait) < 1:
                    break
                if wait:
                    sleep(wait)
                try:
                    with session.get(address, params={**params, "fmt": "json"}, timeout=(min(5, left), min(LONGEST_ANSWER, left)), allow_redirects=False) as response:
                        if response.status_code in (400, 404):
                            raise Unavailable("gone")
                        body = response.json() if response.status_code == 200 else None
                except (requests.RequestException, ValueError):
                    body = None
                finally:
                    next_request = monotonic() + DISTANCE
                if isinstance(body, dict):
                    return body
        raise Unavailable("busy")
    finally:
        one_at_a_time.release()


def credit(value: object) -> str:
    return name("".join(str(part.get("name") or "") + str(part.get("joinphrase") or "") for part in rows(value)))


def release_order(release: dict) -> tuple:
    """Prefer the album or single where a song first came out to collections and bootlegs."""
    group = release.get("release-group") if isinstance(release.get("release-group"), dict) else {}
    return (release.get("status") not in ("Official", None), bool(group.get("secondary-types")),
            {"Album": 0, "EP": 1, "Single": 2}.get(group.get("primary-type"), 3), str(release.get("date") or "9999"))


def place(release: dict) -> tuple[int | None, int | None]:
    """Return the track and disc number. Records number their tracks like "B5", so the position counts first."""
    for medium in rows(release.get("media")):
        offset = medium.get("track-offset")
        for track in rows(medium.get("track") or medium.get("tracks")):
            written = str(track.get("number") or "")
            number = offset + 1 if type(offset) is int else int(written) if written.isascii() and written.isdecimal() else None
            return number, medium.get("position")
    return None, None


def describe(recording: dict) -> dict | None:
    identifier = str(recording.get("id") or "").casefold()
    if not RECORDING_ID.fullmatch(identifier):
        return None
    release = min(rows(recording.get("releases")), key=release_order, default={})
    track, disc = place(release)
    artists = [found for part in rows(recording.get("artist-credit")) if (found := name(part.get("name")))]
    return found_song(KEY, identifier, recording.get("title"), credit(recording.get("artist-credit")), artists=artists, album=release.get("title"),
                      albumartist=credit(release.get("artist-credit")), date=release.get("date"), track=track, disc=disc,
                      milliseconds=recording.get("length"), note=recording.get("disambiguation"))


def search(text: str) -> list[dict]:
    # "dismax" takes plain words, as people type them.
    found = ask(ADDRESS, {"query": text, "dismax": "true", "limit": RESULTS})
    return [song for recording in rows(found.get("recordings")) if (song := describe(recording))]


def song(identifier: str) -> dict:
    if (found := describe(ask(f"{ADDRESS}/{identifier}", {"inc": "artist-credits+releases+release-groups+media"}))) is None:
        raise Unavailable("gone")
    return found
