"""Validate and expire external playlist artwork references."""

from datetime import datetime, timedelta
from urllib.parse import urlsplit

from failure_backoff import parse_iso
from music_services import SERVICES


SPOTIFY_IMAGE_MAX_AGE = timedelta(hours=12)


def spotify_artwork_url(value: object) -> str | None:
    if not isinstance(value, str) or not value.isprintable() or "\\" in value:
        return None
    try:
        url = urlsplit(value)
        if (
            url.scheme == "https"
            and (url.hostname or "").endswith(tuple(domain for service in SERVICES.values() for domain in service.cover_domains))
            and url.username is None
            and url.password is None
            and url.port in (None, 443)
        ):
            return value
    except ValueError:
        pass
    return None


def spotify_artwork_reference(images: object, now: datetime) -> dict[str, str] | None:
    if isinstance(images, list):
        # Spotify orders the options largest first.
        for image in images:
            if isinstance(image, dict) and (url := spotify_artwork_url(image.get("url"))):
                return {"url": url, "expires_at": (now + SPOTIFY_IMAGE_MAX_AGE).isoformat()}
    return None


def live_spotify_artwork(reference: object, now: datetime) -> str | None:
    if isinstance(reference, dict) and isinstance(reference.get("expires_at"), str):
        try:
            if parse_iso(reference["expires_at"]) > now:
                return spotify_artwork_url(reference.get("url"))
        except (ValueError, TypeError):
            pass
    return None
