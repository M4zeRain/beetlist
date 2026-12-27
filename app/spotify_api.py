import json
import logging
import re
import threading
import time
from typing import Any

import requests

from playlist_config import SPOTIFY_PLAYLIST_PAGE_SIZE, extract_playlist_id
from spotify_settings import load_spotify_settings
from state_store import record_spotify_request

LOG = logging.getLogger(__name__)
SETTINGS = load_spotify_settings()

API_BASE = "https://api.spotify.com/v1"
TOKEN_URL = "https://accounts.spotify.com/api/token"
# Song searches run beside the playlist checks.
TOKEN_LOCK = threading.Lock()


class SignInNeeded(RuntimeError):
    """Spotify can't be used until the operator signs in again."""


def load_token() -> dict[str, Any]:
    return json.loads(SETTINGS.token_file.read_text(encoding="utf-8"))


def save_token(token_data: dict[str, Any]) -> None:
    SETTINGS.token_file.write_text(json.dumps(token_data, indent=2), encoding="utf-8")


def refresh_access_token(refresh_token: str) -> dict[str, Any]:
    response = requests.post(
        TOKEN_URL,
        data={
            "grant_type": "refresh_token",
            "refresh_token": refresh_token,
            "client_id": SETTINGS.client_id,
            "client_secret": SETTINGS.client_secret,
        },
        timeout=30,
    )
    if response.status_code in (400, 401):
        raise SignInNeeded("Spotify refused the saved sign-in.")
    response.raise_for_status()
    new_data = response.json()
    token_data = load_token()
    token_data["access_token"] = new_data["access_token"]
    token_data["expires_in"] = new_data.get("expires_in", token_data.get("expires_in", 3600))
    token_data["obtained_at"] = int(time.time())
    if "refresh_token" in new_data:
        token_data["refresh_token"] = new_data["refresh_token"]
    save_token(token_data)
    return token_data


def get_valid_access_token() -> str:
    with TOKEN_LOCK:
        return current_access_token()


def current_access_token() -> str:
    try:
        token_data = load_token()
    except (FileNotFoundError, ValueError):
        raise SignInNeeded("There is no saved Spotify sign-in.") from None
    obtained_at = token_data.get("obtained_at", 0)
    expires_in = token_data.get("expires_in", 3600)
    if int(time.time()) >= obtained_at + expires_in - 120:
        if not token_data.get("refresh_token"):
            raise SignInNeeded("The saved Spotify sign-in can't be renewed.")
        token_data = refresh_access_token(token_data["refresh_token"])
    return token_data["access_token"]


def spotify_get(url: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
    token = get_valid_access_token()
    path = url.removeprefix(API_BASE + "/")
    match = re.match(r"playlists/([A-Za-z0-9_-]+)(?:[/#?]|$)", path) if path != url else None
    try:
        record_spotify_request(int(time.time()), playlist_id=match[1] if match else None)
    except (OSError, ValueError):
        LOG.warning("Could not record the Spotify request count.")
    response = requests.get(
        url,
        headers={"Authorization": f"Bearer {token}"},
        params=params,
        timeout=30,
    )
    response.raise_for_status()
    return response.json()


def get_playlist(playlist_id: str) -> dict[str, Any]:
    return spotify_get(
        f"{API_BASE}/playlists/{playlist_id}",
        params={"fields": "id,name,snapshot_id,tracks.total,images"},
    )


def get_playlist_snapshot(playlist_id: str) -> str:
    data = spotify_get(
        f"{API_BASE}/playlists/{playlist_id}",
        params={"fields": "snapshot_id"},
    )
    return data["snapshot_id"]


def get_playlist_check(playlist_id: str) -> dict[str, Any]:
    return spotify_get(
        f"{API_BASE}/playlists/{playlist_id}",
        params={"fields": "snapshot_id,images"},
    )


def get_playlist_items_page(playlist_id: str, *, limit: int, offset: int = 0) -> dict[str, Any]:
    return spotify_get(
        f"{API_BASE}/playlists/{playlist_id}/items",
        params={
            "limit": limit,
            "offset": offset,
            "fields": "items(item(id,name,track_number,disc_number,duration_ms,external_ids,"
            "is_local,artists(name),album(name,release_date))),next,total",
        },
    )


def get_all_playlist_items(playlist_id: str) -> list[dict[str, Any]]:
    items: list[dict[str, Any]] = []
    offset = 0
    limit = SPOTIFY_PLAYLIST_PAGE_SIZE

    while True:
        data = get_playlist_items_page(playlist_id, limit=limit, offset=offset)
        items.extend(data.get("items", []))
        if not data.get("next"):
            break
        offset += limit

    return items 