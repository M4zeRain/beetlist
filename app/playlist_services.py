"""Read playlists from the streaming services. Only the monitor and the commands use this, as the dashboard never asks a service.

Each service has a module with these functions, which raise `AskLater` when the service wants to be left alone and `SignInNeeded` when it refuses the
saved sign-in:

- `load_settings()` raises a ValueError if the service isn't set up.
- `check(playlist_id)` returns the version of a playlist as `snapshot_id`, and its `images` if they are known.
- `details(playlist_id)` returns its `id`, `name`, `snapshot_id` and, if they are known, `images` and the number of its songs as `total`.
- `songs(playlist_id)` returns its songs in order. What a service doesn't know about a song is empty, and its ID has the form of `Service.saved_id`.
- `probe(playlist_id)` tries what a check needs, and names each step before it starts.
"""

import importlib
import re
from types import ModuleType

from requests import HTTPError, Response

from music_services import Service


READERS = {"spotify": "spotify_playlists"}


class AskLater(RuntimeError):
    """A service wants to be left alone for a while."""

    def __init__(self, seconds: int | None, reason: str = "unspecified"):
        super().__init__("The service asked for a pause.")
        self.seconds, self.reason = seconds, reason


class SignInNeeded(RuntimeError):
    """A service can't be used until the operator signs in again."""


def reader(service: Service) -> ModuleType:
    if service.key not in READERS:
        raise ValueError("This version of BeetList doesn't know the service of this playlist.")
    return importlib.import_module(READERS[service.key])


def asked_to_wait(error: Exception) -> AskLater | None:
    """Return the pause that a service asked for, if this is why something failed."""
    if isinstance(error, AskLater):
        return error
    if not isinstance(error, HTTPError) or error.response is None or error.response.status_code != 429:
        return None
    try:
        seconds = int(error.response.headers.get("Retry-After", ""))
    except ValueError:
        seconds = None
    return AskLater(seconds, rate_limit_reason(error.response))


def rate_limit_reason(response: Response) -> str:
    try:
        body = response.json()
    except ValueError:
        return "unspecified"
    error = body.get("error") if isinstance(body, dict) else None
    reason = error.get("reason") if isinstance(error, dict) else None
    return reason if isinstance(reason, str) and re.fullmatch(r"[A-Z][A-Z0-9_]{0,63}", reason) else "unspecified"
