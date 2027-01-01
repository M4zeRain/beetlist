"""Search Spotify for songs. A wait that Spotify asks for also holds the playlist checks, and the other way around."""

import importlib
import logging
import re
from datetime import datetime, timedelta
from urllib.parse import urlsplit

import requests

from failure_backoff import now_utc
from music_services import TRACK_ID, TRACK_ID_FORM
from playlist_artwork import spotify_artwork_url
from search_service import Unavailable, found_song, name, rows
from state_store import extend_spotify_backoff, load_spotify_backoff


LOG = logging.getLogger(__name__)
KEY, NAME = "spotify", "Spotify"
HOSTS = ("open.spotify.com",)
RESULTS = 10
SHORTEST_WAIT, LONGEST_WAIT = timedelta(minutes=1), timedelta(days=7)


def link_id(text: str) -> str | None:
    """Return the ID in a link to a song."""
    if match := re.fullmatch(rf"spotify:track:({TRACK_ID_FORM})", text):
        return match[1]
    try:
        url = urlsplit(text)
        if url.scheme not in ("http", "https") or url.hostname not in HOSTS:
            return None
    except ValueError:
        return None
    match = re.fullmatch(rf"/(?:intl-[A-Za-z-]+/)?track/({TRACK_ID_FORM})/?", url.path)
    return match and match[1]


def saved_wait() -> datetime | None:
    """Return until when Spotify doesn't want to be asked."""
    try:
        until = datetime.fromisoformat((load_spotify_backoff() or {})["retry_until"])
        return until if until > now_utc() else None
    except (OSError, KeyError, TypeError, ValueError):
        return None


def remember_wait(response: requests.Response) -> datetime:
    try:
        wait = timedelta(seconds=int(response.headers.get("Retry-After", "")))
    except (OverflowError, ValueError):
        wait = SHORTEST_WAIT
    until = now_utc() + min(max(wait, SHORTEST_WAIT), LONGEST_WAIT)
    try:
        until = extend_spotify_backoff(until, "unspecified")
    except OSError:
        LOG.exception("Could not save the Spotify retry window.")
    LOG.warning("Spotify limited a song search. Spotify isn't asked again until %s.", until.isoformat())
    return until


def ask(path: str, params: dict | None = None) -> dict:
    if until := saved_wait():
        raise Unavailable("waiting", until.isoformat())
    try:
        # Without an app of the user, this module can't be loaded.
        api = importlib.import_module("spotify_api")
    except ValueError:
        raise Unavailable("off") from None
    try:
        body = api.spotify_get(f"{api.API_BASE}/{path}", params)
    except api.SignInNeeded:
        raise Unavailable("sign_in") from None
    except requests.HTTPError as error:
        status = error.response.status_code if error.response is not None else None
        if status == 429:
            raise Unavailable("waiting", remember_wait(error.response).isoformat()) from None
        raise Unavailable({400: "gone", 401: "sign_in", 403: "refused", 404: "gone"}.get(status, "unreachable")) from None
    except (requests.RequestException, OSError, ValueError):
        # The text of these errors can hold the address with the search words.
        raise Unavailable("unreachable") from None
    if not isinstance(body, dict):
        raise Unavailable("unreachable")
    return body


def artists(value: object) -> list[str]:
    return [found for artist in rows(value) if (found := name(artist.get("name")))]


def describe(track: dict) -> dict | None:
    identifier, album = track.get("id"), track.get("album") if isinstance(track.get("album"), dict) else {}
    if not isinstance(identifier, str) or not TRACK_ID.fullmatch(identifier):
        return None
    credits, cover = artists(track.get("artists")), next(filter(None, (spotify_artwork_url(image.get("url")) for image in rows(album.get("images")))), None)
    return found_song(KEY, identifier, track.get("name"), ", ".join(credits), artists=credits, album=album.get("name"),
                      albumartist=", ".join(artists(album.get("artists"))), date=album.get("release_date"), track=track.get("track_number"),
                      disc=track.get("disc_number"), milliseconds=track.get("duration_ms"), cover=cover)


def search(text: str) -> list[dict]:
    found = ask("search", {"q": text, "type": "track", "limit": RESULTS}).get("tracks")
    if not isinstance(found, dict) or not isinstance(found.get("items"), list):
        raise Unavailable("unreachable")
    return [song for track in rows(found["items"]) if (song := describe(track))]


def song(identifier: str) -> dict:
    if (found := describe(ask(f"tracks/{identifier}"))) is None:
        raise Unavailable("gone")
    return found
