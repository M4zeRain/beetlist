"""Save in a file where it came from, and read that back. The name is text, so any later service fits."""

import re
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

from mutagen import File as MutagenFile

from failure_backoff import now_utc
from provider_outcomes import PROVIDER_NAMES, validated_outcomes
from track_ids import tag_values, write_values


NAME, DATE, LINK = "BEETLIST_SOURCE", "BEETLIST_SOURCE_DATE", "BEETLIST_SOURCE_URL"
# Upgrades and covers recognize the files of YTPTube by this one.
DOWNLOADER = "BEETLIST_DOWNLOAD_SOURCE"
YTPTUBE, OWN_FILE = "YTPTube", "Your own file"
SITES = {"soundcloud.com": "SoundCloud", "youtube.com": "YouTube", "music.youtube.com": "YouTube", "youtu.be": "YouTube"}
LONGEST_NAME = 100
ONLY_YTPTUBE = {"name": YTPTUBE}


def site_name(url: str) -> str:
    host = urlsplit(url).netloc.lower().removeprefix("www.")
    return SITES.get(host) or ("Bandcamp" if host.endswith(".bandcamp.com") else host)


def delivered_by(outcomes: object) -> str | None:
    """Return the name of the provider that the file of a download came from."""
    provider = next((row["provider"] for row in reversed(validated_outcomes(outcomes)) if row["outcome"] == "downloaded"), None)
    return provider and PROVIDER_NAMES.get(provider, provider)


def utc_date(value: object) -> str | None:
    """Return a time that has a time zone as UTC."""
    try:
        date = datetime.fromisoformat(value)
        return date.astimezone(timezone.utc).isoformat() if date.utcoffset() is not None else None
    except (OverflowError, TypeError, ValueError):
        return None


def source_in(tags) -> dict | None:
    """Return the name of the source, and the date and address if they are known. The tags can come from anywhere."""
    if tags is None:
        return None
    name, date, link = (next(iter(tag_values(tags, tag)), "") for tag in (NAME, DATE, LINK))
    name = " ".join("".join(sign for sign in name if sign.isprintable() or sign.isspace()).split())[:LONGEST_NAME]
    try:
        # The page makes this a link.
        site = site_name(link) if re.fullmatch(r"https?://[^\s]{1,2000}", link) else ""
    except ValueError:
        site = ""
    date = utc_date(date)
    name = name or site or (YTPTUBE if tag_values(tags, DOWNLOADER) == ["ytptube"] else "")
    return {"name": name, **({"date": date} if date else {}), **({"url": link} if site else {})} if name else None


def read_source(path: Path) -> dict | None:
    try:
        audio = MutagenFile(path)
        return source_in(audio.tags) if audio is not None else None
    except Exception:
        return None


def write_source(path: Path, name: str, link: str = "", date: str | None = None) -> None:
    """Replace what the file says about its source, and leave the audio and all other tags alone. Without a date, it came just now."""
    write_values(path, {NAME: [name], DATE: [date or now_utc().isoformat()], LINK: [link] if link else []})


def source_of(details: object) -> dict | None:
    """Return where a file in the track file report came from. Its own tag counts first, then what the history knew."""
    if not isinstance(details, dict):
        return None
    metadata = details.get("metadata")
    own, earlier = metadata.get("source") if isinstance(metadata, dict) else None, details.get("history_source")
    # The oldest tag only says that YTPTube downloaded the file, and the history can know the site.
    found = (earlier, own) if own == ONLY_YTPTUBE else (own, earlier)
    return next((source for source in found if isinstance(source, dict) and isinstance(source.get("name"), str) and source["name"]), None)
