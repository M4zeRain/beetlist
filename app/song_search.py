"""Look for a song by its names or a link. The dashboard leaves a request, and the monitor answers it."""

import json
import re
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from urllib.parse import urlsplit
from uuid import uuid4

import lrclib
import musicbrainz_search
import spotify_search
from failure_backoff import now_utc
from replacement_apply import write_file
from snapshot_requests import snapshot_request_file
from soulseek_match import NOTES, words
import state_store


# The first one is searched by itself. The page offers the others, and they step in if the one before can't answer.
SERVICES = {service.KEY: service for service in (spotify_search, musicbrainz_search)}
# Lyrics have their own service, and results of the others would have none.
LYRICS = {lrclib.KEY: lrclib}
REQUEST_NAME = re.compile(r"search-songs-([0-9a-f]{32})\.json")
MAX_TEXT, MAX_WAITING = 300, 10
# Of ten real searches, this kept every right answer and left out the unrelated ones.
FITTING_WORDS = 0.6
# A result with fewer of the words than this share of the best one is another song.
NEAR_THE_BEST = 0.8
SAME_LENGTH = 2
LONGEST = 7 * 24 * 60 * 60


class OtherSite(ValueError):
    """A link that none of the services knows. It may still be one to download from."""


def answers() -> Path:
    return state_store.STATE_DIR / ".song-searches"


def answer_file(identifier: str) -> Path:
    return answers() / f"{identifier}.json"


def request_file(identifier: str) -> Path | None:
    marker = snapshot_request_file()
    return marker and marker.with_name(f"search-songs-{identifier}.json")


def waiting_requests(folder: Path) -> Iterator[tuple[str, Path]]:
    for file in sorted(folder.glob("search-songs-*.json")):
        if (match := REQUEST_NAME.fullmatch(file.name)) and file.is_file():
            yield match[1], file


def linked_song(text: str) -> tuple[str, str] | None:
    """Return the service and ID that a link names, and None for words."""
    for key, service in SERVICES.items():
        if identifier := service.link_id(text):
            return key, identifier
    if re.match(r"https?://\S+$|spotify:\S+:", text, re.IGNORECASE):
        try:
            host = urlsplit(text).hostname
        except ValueError:
            host = None
        other = host and not any(host in service.HOSTS for service in SERVICES.values())
        raise (OtherSite if other else ValueError)(f"Use the link of one song on {' or '.join(service.NAME for service in SERVICES.values())}, or its title and artist.")
    return None


def valid_request(body: object) -> dict:
    if not isinstance(body, dict):
        raise ValueError("Invalid request.")
    text, length, service, lyrics = body.get("text"), body.get("length"), body.get("service"), body.get("lyrics", False)
    if type(lyrics) is not bool:
        raise ValueError("Invalid request.")
    services = LYRICS if lyrics else SERVICES
    # The tags of a file can have other kinds of spaces and invisible signs, which nobody sees in the field.
    text = " ".join("".join(sign for sign in text if sign.isprintable() or sign.isspace()).split()) if isinstance(text, str) else ""
    if not text:
        raise ValueError("Enter a title and an artist, or a link.")
    if lyrics and re.match(r"https?://", text, re.IGNORECASE):
        raise ValueError("Enter the title and artist of the song.")
    # Links can carry long notes about where they were copied.
    if (lyrics or linked_song(text) is None) and len(text) > MAX_TEXT:
        raise ValueError(f"Enter up to {MAX_TEXT} letters.")
    if (service is not None and (not isinstance(service, str) or service not in services)
            or length is not None and (type(length) not in (int, float) or not 0 < length < LONGEST)):
        raise ValueError("Invalid request.")
    return {"text": text, "length": length, "service": service, "lyrics": lyrics}


def saved_request(file: Path) -> dict | None:
    try:
        saved = json.loads(file.read_text(encoding="utf-8"))
        request = valid_request(saved)
        requested_at = datetime.fromisoformat(saved["requested_at"])
        return {**request, "requested_at": requested_at} if requested_at.utcoffset() is not None else None
    except (OSError, KeyError, RecursionError, TypeError, ValueError):
        return None


def start_search(body: object) -> tuple[int, dict]:
    try:
        request = valid_request(body)
    except ValueError as error:
        return 400, {"error": str(error), **({"code": "other_site"} if isinstance(error, OtherSite) else {})}
    marker = snapshot_request_file()
    if marker is None:
        return 503, {"error": "The monitor can't be asked to search."}
    try:
        if sum(1 for _ in waiting_requests(marker.parent)) >= MAX_WAITING:
            return 429, {"error": "Other searches are still running. Try again in a moment."}
        identifier = uuid4().hex
        data = json.dumps({**request, "requested_at": now_utc().isoformat()}).encode()
        write_file(request_file(identifier), lambda output: output.write(data), mode=0o600, overwrite=False)
    except OSError:
        return 503, {"error": "Could not start the search. Try again."}
    return 202, {"id": identifier}


def search_result(identifier: str) -> tuple[int, dict]:
    if not re.fullmatch(r"[0-9a-f]{32}", identifier):
        return 404, {"error": "Search again."}
    try:
        # The monitor saves the answer before it removes the request, so look in the same order.
        waiting = (file := request_file(identifier)) is not None and file.is_file()
        answer = state_store._read_json(answer_file(identifier))
    except (OSError, ValueError):
        return 503, {"error": "Could not read the results. Try again."}
    if isinstance(answer, dict):
        # Without a request, nobody adds the missing part.
        return (200, answer) if answer.get("done") or waiting else (503, {"error": "The search failed. Try again."})
    return (200, {"done": False, "parts": [], "more": []}) if waiting else (404, {"error": "Search again."})


def judge(songs: list[dict], text: str, length: float | None) -> list[dict]:
    """Mark the results that fit the words and the length of the file, and put them first."""
    # The title of a file can have notes such as "(Official Video)", which no service knows.
    searches = [wanted for part in (text, NOTES.sub(" ", text)) if (wanted := set(words(part).split()))]
    found = [set(words(" ".join((song["title"], song["artist"], song["album"]))).split()) for song in songs]
    shares = [max((len(wanted & known) / len(wanted) for wanted in searches), default=0) for known in found]
    enough = max(FITTING_WORDS, NEAR_THE_BEST * max(shares, default=0))
    judged = [{**song, "fits": share >= enough,
               "same_length": length is not None and song["length"] is not None and abs(song["length"] - length) <= SAME_LENGTH}
              for song, share in zip(songs, shares)]
    return sorted(judged, key=lambda song: (not song["fits"], not song["same_length"]))
