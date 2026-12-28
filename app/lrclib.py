"""Ask LRCLIB for lyrics. It is free, wants to know which program asks, and allows about 90 requests a minute."""

import re
import threading
from datetime import datetime, timedelta
from time import monotonic, sleep

import requests

from failure_backoff import now_utc
from lyrics import clean, is_synced
from musicbrainz_search import AGENT
from search_service import Unavailable, found_song, name, rows


KEY, NAME = "lrclib", "LRCLIB"
ADDRESS = "https://lrclib.net/api"
DISTANCE, LONGEST_ANSWER = 0.5, 20
SHORTEST_WAIT, LONGEST_WAIT = timedelta(minutes=1), timedelta(days=1)

one_at_a_time = threading.Lock()
next_request = 0.0
waits_until: datetime | None = None


def requested_wait(response: requests.Response) -> datetime:
    header = response.headers.get("Retry-After", "")
    seconds = int(header) if re.fullmatch(r"[0-9]{1,9}", header) else 0
    return now_utc() + min(max(timedelta(seconds=seconds), SHORTEST_WAIT), LONGEST_WAIT)


def ask(path: str, params: dict) -> object:
    """Return the answer, or None if LRCLIB doesn't have the song."""
    global next_request, waits_until
    with one_at_a_time:
        if waits_until is not None and now_utc() < waits_until:
            raise Unavailable("waiting", waits_until.isoformat())
        if (wait := next_request - monotonic()) > 0:
            sleep(wait)
        try:
            with requests.Session() as session:
                session.trust_env = False
                session.headers["User-Agent"] = AGENT
                with session.get(f"{ADDRESS}/{path}", params=params, timeout=(5, LONGEST_ANSWER), allow_redirects=False) as response:
                    if response.status_code == 429:
                        waits_until = requested_wait(response)
                        raise Unavailable("waiting", waits_until.isoformat())
                    if response.status_code in (400, 404):
                        return None
                    if response.status_code == 200:
                        return response.json()
        except (requests.RequestException, RecursionError, ValueError):
            # The text of these errors can hold the address with the names.
            pass
        finally:
            next_request = monotonic() + DISTANCE
        raise Unavailable("unreachable")


def texts(record: object) -> dict | None:
    if not isinstance(record, dict):
        return None
    synced, plain = clean(record.get("syncedLyrics")), clean(record.get("plainLyrics"))
    found = {"synced": synced if is_synced(synced) else "", "plain": plain or synced}
    return found if found["plain"] else None


def find(title: str, artist: str, album: str, length: float) -> dict | None:
    """Return the lyrics of the song with these names. LRCLIB accepts lengths that differ by up to two seconds."""
    record = ask("get", {"track_name": title, "artist_name": artist, **({"album_name": album} if album else {}), "duration": round(length)})
    if found := texts(record):
        return {**found, "instrumental": False}
    return {"synced": "", "plain": "", "instrumental": True} if isinstance(record, dict) and record.get("instrumental") is True else None


def describe(record: dict) -> dict | None:
    found, identifier, artist = texts(record), record.get("id"), name(record.get("artistName"))
    if found is None or type(identifier) is not int:
        return None
    length = record.get("duration")
    song = found_song(KEY, str(identifier), record.get("trackName"), artist, artists=[artist] if artist else [], album=record.get("albumName"),
                      milliseconds=length * 1000 if type(length) in (int, float) else None)
    return song and {**song, "lyrics": found["synced"] or found["plain"], "synced": bool(found["synced"])}


def search(text: str) -> list[dict]:
    found = ask("search", {"q": text})
    if found is not None and not isinstance(found, list):
        raise Unavailable("unreachable")
    return [song for record in rows(found) if (song := describe(record))]
