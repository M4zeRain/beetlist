"""Stage fallback audio from an external YTPTube instance."""

import argparse
import ipaddress
import json
import logging
import os
import re
import time
import unicodedata
from collections.abc import Callable
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from typing import Literal
from urllib.parse import parse_qs, quote, urlsplit

import requests
from mutagen import MutagenError
from mutagen.oggopus import OggOpus

import service_problems
from download_staging import STAGING_MARKER, new_staging_directory
from provider_outcomes import described
from runtime_paths import DOWNLOAD_DIR
from library_artwork import embedded_artwork
from rejected_audio import rejected_sources
from song_source import YTPTUBE, site_name, write_source
from soulseek_match import shared_length
from spotiflac_download import DurationMismatch, duration_matches, validate_audio
from state_store import set_active_stage, update_active_audio
from tag_writer import write_track_metadata


LOG = logging.getLogger(__name__)
SEARCH_MINIMUM_TOLERANCE_SECONDS = 5.0


TransferStatus = Callable[[Literal["waiting", "receiving", "verifying"], dict[str, int | None] | None], None]


def report_stage(on_status: TransferStatus | None, phase: Literal["waiting", "receiving", "verifying"],
                 progress: dict[str, int | None] | None = None, **fields) -> None:
    if progress is None:
        set_active_stage(phase, **fields)
    else:
        update_active_audio(progress=progress)
    if on_status:
        on_status(phase, progress)


class YTPTubeValidationError(ValueError):
    """YTPTube completed the job, but the result did not pass BeetList checks."""


class YTPTubeHTTPError(ValueError):
    def __init__(self, status: int):
        self.status = status
        super().__init__(f"YTPTube returned HTTP {status}. Check the URL, API key, and job.")


def youtube_id(url: str) -> str:
    parsed = urlsplit(url)
    video = ""
    if parsed.scheme == "https":
        if parsed.netloc in ("youtube.com", "www.youtube.com", "music.youtube.com") and parsed.path == "/watch":
            [video] = parse_qs(parsed.query).get("v", [""])
        elif parsed.netloc == "youtu.be":
            video = parsed.path.removeprefix("/")
    if not re.fullmatch(r"[A-Za-z0-9_-]{11}", video):
        raise ValueError("Provide the URL of a single YouTube video.")
    return video


def canonical_youtube_url(value: str) -> str:
    url = value.strip()
    if any(char.isspace() for char in url):
        raise ValueError("Paste the URL of a single YouTube video.")
    return f"https://www.youtube.com/watch?v={youtube_id(url)}"


FALLBACK_URL_ERROR = "Paste a single track link from YouTube, YouTube Music, SoundCloud, or Bandcamp."
SOUNDCLOUD_PROFILE_PAGES = {
    "albums", "comments", "followers", "following", "likes", "popular-tracks", "reposts", "sets", "tracks",
}
SOUNDCLOUD_SITE_PAGES = {"discover", "search", "settings", "stream", "upload", "you"}


def canonical_fallback_url(value: str) -> str:
    url = value.strip()
    if not url.isprintable() or any(char.isspace() for char in url):
        raise ValueError(FALLBACK_URL_ERROR)
    parsed = urlsplit(url)
    host = parsed.netloc.lower()
    if parsed.scheme == "https":
        if host in ("youtube.com", "www.youtube.com", "music.youtube.com", "youtu.be"):
            try:
                return canonical_youtube_url(parsed._replace(netloc=host).geturl())
            except ValueError:
                raise ValueError(FALLBACK_URL_ERROR) from None
        if host in ("soundcloud.com", "www.soundcloud.com"):
            match = re.fullmatch(r"/([A-Za-z0-9_-]+)/([A-Za-z0-9_-]+)/?", parsed.path)
            if match:
                artist, track = match.groups()
                if artist.lower() not in SOUNDCLOUD_SITE_PAGES and track.lower() not in SOUNDCLOUD_PROFILE_PAGES:
                    return f"https://soundcloud.com/{artist}/{track}"
        if re.fullmatch(r"[a-z0-9-]+[.]bandcamp[.]com", host):
            match = re.fullmatch(r"/track/([A-Za-z0-9_-]+)/?", parsed.path)
            if match:
                return f"https://{host}/track/{match[1]}"
    raise ValueError(FALLBACK_URL_ERROR)


def manual_web_urls_enabled() -> bool:
    return os.environ.get("BEETLIST_YTPTUBE_ALLOW_WEB_URLS") == "1"


def manual_source_help() -> str:
    if manual_web_urls_enabled():
        return "Paste a public HTTP or HTTPS link to one recording."
    return FALLBACK_URL_ERROR


def public_web_url(value: str) -> str:
    url = value.strip()
    if not url.isprintable() or any(char.isspace() for char in url) or chr(92) in url:
        raise ValueError("Invalid web URL.")
    parsed = urlsplit(url)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username is not None
            or parsed.port == 0):
        raise ValueError("Invalid web URL.")
    host = parsed.hostname.rstrip(".").lower()
    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9.-]*[a-z0-9])?\.[a-z][a-z0-9-]*", host.encode("idna").decode()):
            raise ValueError("Expected a public DNS name.") from None
        if host.rsplit(".", 1)[-1] in {"localhost", "local", "lan", "internal", "home", "corp", "onion"}:
            raise ValueError("Expected a public DNS name.")
    else:
        if not address.is_global or address.is_multicast:
            raise ValueError("Expected a public IP address.")
    return url


def known_fallback_url(source: str) -> bool:
    try:
        canonical_fallback_url(source)
    except ValueError:
        return False
    return True


def manual_fallback_url(value: str) -> str:
    try:
        return canonical_fallback_url(value)
    except ValueError:
        if not manual_web_urls_enabled():
            raise
    return public_web_url(value)


def job_source_matches(job: dict, source: str) -> bool:
    for key in ("url", "original_url"):
        url = job.get(key)
        if not isinstance(url, str):
            continue
        try:
            if manual_fallback_url(url) == source:
                return True
        except ValueError:
            continue
    return False


def request(session: requests.Session, method: str, url: str, **kwargs) -> requests.Response:
    response = session.request(method, url, timeout=kwargs.pop("timeout", (5, 30)), allow_redirects=False, **kwargs)
    if not 200 <= response.status_code < 300:
        response.close()
        raise YTPTubeHTTPError(response.status_code)
    return response


def queue_fallback(session: requests.Session, base_url: str, source_url: str, preset: str) -> None:
    canonical = manual_fallback_url(source_url)
    job = {
        "url": canonical,
        "preset": preset,
        "folder": "beetlist",
        "auto_start": True,
    }
    if not known_fallback_url(canonical):
        with request(session, "GET", f"{base_url}/api/yt-dlp/url/info",
                     params={"url": canonical, "preset": preset, "entries": "true", "args": "--no-playlist"},
                     timeout=(5, 90)) as response:
            info = response.json()
        if not isinstance(info, dict) or info.get("_type") in ("playlist", "multi_video") or info.get("entries"):
            raise YTPTubeValidationError("The URL must point to a single recording.")
        job["cli"] = "--no-playlist"
    elif urlsplit(canonical).netloc.endswith(".bandcamp.com"):
        # Bandcamp can serve a client challenge to yt-dlp's default Chrome profile.
        job["cli"] = "--impersonate firefox"
    with request(session, "POST", f"{base_url}/api/history/", params={"sync": "true"}, json=job) as response:
        [result] = response.json()
    if not isinstance(result, dict) or result.get("status") is not True:
        raise ValueError("YTPTube did not accept the queued job. Check its history before retrying.")


def stage_fallback(session: requests.Session, base_url: str, snapshot: Path, track_id: str,
                   job_id: str, source_url: str, output_dir: Path) -> Path:
    state = json.loads(snapshot.read_text(encoding="utf-8"))
    matches = [track for track in state["missing"] if track.get("spotify_track_id") == track_id]
    if len(matches) != 1:
        raise ValueError("Expected one matching missing track in the saved playlist snapshot.")
    return stage_job(session, base_url, matches[0], job_id, source_url, output_dir)


def stage_job(session: requests.Session, base_url: str, track: dict, job_id: str,
              source_url: str, output_dir: Path, *, on_status: TransferStatus | None = None,
              allow_duration_mismatch: bool = False, minimum_tolerance_seconds: float = 3.0) -> Path:
    track_id = track["spotify_track_id"]
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9]+", track_id) or not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        raise ValueError("Invalid Spotify track ID or YTPTube job ID.")
    source = manual_fallback_url(source_url)
    duration = track.get("duration_ms")
    if type(duration) is not int or duration <= 0:
        raise ValueError("The missing track has no saved duration to verify against.")

    destination = output_dir / f"{track_id}.opus"
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(f"Staged file already exists: {destination}")
    with request(session, "GET", f"{base_url}/api/history/{quote(job_id)}") as response:
        job = response.json()
    if not isinstance(job, dict) or job.get("status") != "finished" or not job_source_matches(job, source):
        raise YTPTubeValidationError("The YTPTube job must be finished and match the selected track URL.")
    if job.get("folder") != "beetlist":
        raise YTPTubeValidationError("The YTPTube job must use the beetlist output folder.")
    filename = PurePosixPath(job.get("filename") or "")
    if filename.parent not in (PurePosixPath("."), PurePosixPath("beetlist")) or filename.suffix.lower() != ".opus":
        raise YTPTubeValidationError("Expected a single Opus file in the beetlist output folder.")

    output_dir.mkdir(parents=True, exist_ok=True)
    file_url = f"{base_url}/api/download/beetlist/{quote(filename.name, safe='')}"
    with TemporaryDirectory(prefix=".ytptube-", dir=output_dir) as work:
        candidate = Path(work) / destination.name
        report_stage(on_status, "receiving")
        with request(session, "GET", file_url, stream=True) as response, candidate.open("wb") as target:
            length = response.headers.get("Content-Length", "")
            encoding = response.headers.get("Content-Encoding", "identity").lower()
            total = int(length) if encoding == "identity" and re.fullmatch(r"[0-9]{1,15}", length) else 0
            started = time.monotonic()
            last_sample = started
            downloaded = 0
            for chunk in response.iter_content(chunk_size=65536):
                target.write(chunk)
                downloaded += len(chunk)
                if 0 < downloaded <= total:
                    now = time.monotonic()
                    if now - last_sample >= 0.5 or downloaded == total:
                        elapsed = now - started
                        report_stage(on_status, "receiving", {
                            "bytes_downloaded": downloaded,
                            "total_bytes": total,
                            "sampled_at": time.time(),
                            "bytes_per_second": int(downloaded / elapsed) if elapsed >= 0.5 else None,
                        })
                        last_sample = now

        report_stage(on_status, "verifying")
        try:
            validate_audio(candidate, duration, minimum_tolerance_seconds=minimum_tolerance_seconds)
        except DurationMismatch:
            if not allow_duration_mismatch:
                raise
        except RuntimeError as error:
            raise YTPTubeValidationError("YTPTube completed the job, but BeetList could not read the Opus.") from error
        try:
            OggOpus(candidate)
        except MutagenError as error:
            raise YTPTubeValidationError("YTPTube completed the job, but BeetList could not read the Opus.") from error
        write_track_metadata(candidate, track)
        write_source(candidate, site_name(source) or YTPTUBE, source if known_fallback_url(source) else "")
        audio = OggOpus(candidate)
        audio["BEETLIST_DOWNLOAD_SOURCE"] = ["ytptube"]
        audio["BEETLIST_UPGRADE_NEEDED"] = ["1"]
        audio.save()
        destination.hardlink_to(candidate)
    return destination


def connection_settings(*, public_web: bool = False) -> tuple[str, str]:
    prefix = "BEETLIST_YTPTUBE_WEB" if public_web else "BEETLIST_YTPTUBE"
    base_url = os.environ.get(f"{prefix}_URL", "").rstrip("/")
    endpoint = urlsplit(base_url)
    if endpoint.scheme not in ("http", "https") or not endpoint.hostname or endpoint.username is not None \
            or endpoint.query or endpoint.fragment:
        raise ValueError(f"Set {prefix}_URL to the YTPTube service base URL.")
    if public_web:
        regular_url = urlsplit(os.environ.get("BEETLIST_YTPTUBE_URL", ""))
        default_ports = {"http": 80, "https": 443}
        endpoint_port = endpoint.port or default_ports[endpoint.scheme]
        regular_port = regular_url.port or default_ports.get(regular_url.scheme)
        if endpoint.hostname.rstrip(".") == (regular_url.hostname or "").rstrip(".") and endpoint_port == regular_port:
            raise ValueError("Public web downloads require a separate YTPTube endpoint.")
    key_file = os.environ.get(f"{prefix}_API_KEY_FILE")
    if not key_file:
        raise ValueError(f"Set {prefix}_API_KEY_FILE to the YTPTube key file.")
    key = Path(key_file).read_text(encoding="utf-8").strip()
    if not key:
        raise ValueError("The YTPTube API key file is empty.")
    return base_url, key


# Links that the user adds have downloads of their own, with names that begin like this.
LINK_FILES = "beetlist-link-"


def preset_name(*, public_web: bool = False) -> str:
    return os.environ.get("BEETLIST_YTPTUBE_WEB_PRESET" if public_web else "BEETLIST_YTPTUBE_PRESET") or "beetlist-opus"


def matching_jobs(session: requests.Session, base_url: str, kind: str, preset: str, source: str) -> list[dict]:
    with request(session, "GET", f"{base_url}/api/history/", params={"type": kind, "per_page": 50}) as response:
        payload = response.json()
    items = payload.get("items") if isinstance(payload, dict) else None
    if not isinstance(items, list):
        raise ValueError("YTPTube did not return paginated job history.")
    return [
        item for item in items if isinstance(item, dict)
        and item.get("folder") == "beetlist"
        and item.get("preset") == preset
        and not str(item.get("template") or "").startswith(LINK_FILES)
        and job_source_matches(item, source)
    ]


def mapped_fallback_source(track_id: str) -> str | None:
    mapping_file = os.environ.get("BEETLIST_YTPTUBE_SOURCES_FILE")
    if not mapping_file:
        return None
    sources = json.loads(Path(mapping_file).read_text(encoding="utf-8"))
    if not isinstance(sources, dict):
        raise ValueError("YTPTube sources must map Spotify track IDs to approved fallback URLs.")
    source = sources.get(track_id)
    if source is not None and not isinstance(source, str):
        raise ValueError("An approved source must be a URL.")
    return source


def download_approved_fallback(
    track: dict, *, on_status: TransferStatus | None = None, source_url: str | None = None,
) -> Path | None:
    source = source_url if source_url is not None else mapped_fallback_source(track["spotify_track_id"])
    if source is None:
        return None
    return download_from_source(track, source, on_status=on_status, allow_duration_mismatch=source_url is not None)


def download_from_source(track: dict, source: str, *, on_status: TransferStatus | None = None,
                         allow_duration_mismatch: bool = False, minimum_tolerance_seconds: float = 3.0) -> Path:
    source = manual_fallback_url(source)
    report_stage(on_status, "waiting", provider=fallback_provider(source))
    if known_fallback_url(source):
        (base_url, key), preset = connection_settings(), preset_name()
    else:
        (base_url, key), preset = connection_settings(public_web=True), preset_name(public_web=True)

    with requests.Session() as session:
        session.trust_env = False
        session.headers["Authorization"] = f"Bearer {key}"
        done = matching_jobs(session, base_url, "done", preset, source)
        finished = next((job for job in done if job.get("status") == "finished"), None)
        if finished is None:
            previous_ids = {job.get("_id") for job in done}
            if not matching_jobs(session, base_url, "queue", preset, source):
                queue_fallback(session, base_url, source, preset)
            deadline = time.monotonic() + 90
            while time.monotonic() < deadline:
                done = matching_jobs(session, base_url, "done", preset, source)
                finished = next((job for job in done if job.get("status") == "finished"), None)
                if finished:
                    if known_fallback_url(source):
                        service_problems.worked("ytptube")
                    break
                if any(job.get("_id") not in previous_ids for job in done):
                    raise RuntimeError("The YTPTube fallback job failed.")
                time.sleep(3)
            if finished is None:
                raise TimeoutError("The YTPTube fallback job has not finished yet.")

        output = new_staging_directory(DOWNLOAD_DIR, "ytptube-")
        try:
            audio = stage_job(
                session, base_url, track, finished.get("_id"), source, output,
                on_status=on_status, allow_duration_mismatch=allow_duration_mismatch,
                minimum_tolerance_seconds=minimum_tolerance_seconds,
            )
        except Exception:
            (output / STAGING_MARKER).unlink()
            output.rmdir()
            raise
        if known_fallback_url(source):
            remove_finished_job(session, base_url, finished["_id"])
        return audio


def remove_finished_job(session: requests.Session, base_url: str, job_id: str) -> None:
    """Remove a file that BeetList has its own copy of, if this YTPTube is only there for BeetList."""
    if os.environ.get("BEETLIST_YTPTUBE_REMOVE_FINISHED") != "1":
        return
    try:
        with request(session, "DELETE", f"{base_url}/api/history/", json={"type": "done", "ids": [job_id], "remove_file": True}):
            pass
    except (requests.RequestException, YTPTubeHTTPError) as error:
        LOG.warning("YTPTube kept its copy of the finished download (%s)", type(error).__name__)


def normalized_words(value: str) -> str:
    return " ".join(re.findall(r"[^\W_]+", unicodedata.normalize("NFKC", value).casefold()))


def names_song(name: str, title: str) -> bool:
    """Return whether the name of a video has this title, and no word for another version."""
    versions = {"extended", "sorrow", "remix", "cover", "instrumental", "live", "slowed",
                "nightcore", "karaoke", "reprise", "remaster", "remastered", "sped", "edit", "demo", "acoustic"}
    normalized = normalized_words(name)
    match = re.search(rf"\b{re.escape(title)}\b", normalized)
    if match is None or (set(normalized.split()) - set(title.split())) & versions:
        return False
    suffix = normalized[match.end():].split()
    return not (suffix and suffix[0].isdecimal())


def first_search_match(rows: list, title: str, seconds: float, excluded: set[str]) -> str | None:
    for row in rows[:8]:
        if not isinstance(row, dict):
            continue
        name, duration, video = row.get("title"), row.get("duration"), row.get("id")
        if (not isinstance(name, str) or type(duration) not in (int, float)
                or duration <= 0 or not duration_matches(seconds, duration, minimum_seconds=SEARCH_MINIMUM_TOLERANCE_SECONDS)
                or not isinstance(video, str) or not re.fullmatch(r"[A-Za-z0-9_-]{11}", video)
                or video in excluded):
            continue
        if names_song(name, title):
            return video
    return None


def likely_length(track: dict) -> float | None:
    """Return the length that most search results have, for a song whose length nobody knows."""
    title, lengths = normalized_words(track["title"]), []
    query = f"{' '.join(track['artists'])} {track['title']}"[:300]
    if not title:
        return None
    base_url, key = connection_settings()
    with requests.Session() as session:
        session.trust_env = False
        session.headers["Authorization"] = f"Bearer {key}"
        for search in ("ytsearch8", "scsearch8"):
            for row in ytptube_search_entries(session, base_url, f"{search}:{query}")[:8]:
                name, seconds = (row.get("title"), row.get("duration")) if isinstance(row, dict) else (None, None)
                if isinstance(name, str) and type(seconds) in (int, float) and seconds > 0 and names_song(name, title):
                    lengths.append(float(seconds))
    return shared_length(lengths)


def ytptube_search_entries(session: requests.Session, base_url: str, query: str) -> list:
    with request(session, "GET", f"{base_url}/api/yt-dlp/url/info",
                 params={"url": query, "entries": "true", "args": "--flat-playlist"},
                 timeout=(5, 90)) as response:
        payload = response.json()
    rows = payload.get("entries") if isinstance(payload, dict) else None
    if not isinstance(rows, list):
        raise ValueError("YTPTube did not return search entries.")
    return rows


def discover_source(track: dict, excluded: set[str]) -> str | None:
    title = track.get("title") or ""
    artists = " ".join(track.get("artists") or [])
    album = track.get("album") or artists
    duration = track.get("duration_ms")
    normalized = normalized_words(title)
    if not normalized or not artists or type(duration) is not int or duration < 1:
        return None

    base_url, key = connection_settings()
    matches = []
    with requests.Session() as session:
        session.trust_env = False
        session.headers["Authorization"] = f"Bearer {key}"
        for query in (f"{artists} {title}", f"{title} {album}"):
            rows = ytptube_search_entries(session, base_url, f"ytsearch8:{query[:300]}")
            matches.append(first_search_match(rows, normalized, duration / 1000, excluded))
    first, second = matches
    if first is not None and first == second:
        return f"https://www.youtube.com/watch?v={first}"
    return None


def discover_bandcamp_source(track: dict, excluded: set[str]) -> str | None:
    title = track.get("title") or ""
    artists = track.get("artists") or []
    duration_ms = track.get("duration_ms")
    normalized_title = normalized_words(title)
    if not normalized_title or not artists or type(duration_ms) is not int or duration_ms < 1:
        return None

    # Bandcamp's public search box returns track URLs. Keep this optional lookup
    # separate from the authenticated YTPTube session.
    with requests.Session() as session:
        with request(session, "POST", "https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic",
                     json={"search_text": f"{artists[0]} {title}"[:200], "search_filter": "t",
                           "full_page": False, "fan_id": None}, timeout=(3, 5)) as response:
            payload = response.json()
    search = payload.get("auto") if isinstance(payload, dict) else None
    rows = search.get("results") if isinstance(search, dict) else None
    if not isinstance(rows, list):
        raise ValueError("Bandcamp did not return track search results.")

    artist = normalized_words(" ".join(artists))
    album = normalized_words(track.get("album") or "")
    candidates = set()
    matching_album = set()
    for row in rows[:50]:
        if not isinstance(row, dict) or row.get("type") != "t":
            continue
        name, credit, url = (row.get(key) for key in ("name", "band_name", "item_url_path"))
        if not all(isinstance(value, str) for value in (name, credit, url)):
            continue
        if normalized_words(name) != normalized_title or normalized_words(credit) != artist:
            continue
        try:
            source = canonical_fallback_url(url)
        except ValueError:
            continue
        if not urlsplit(source).netloc.endswith(".bandcamp.com") or source in excluded:
            continue
        candidates.add(source)
        release = row.get("album_name")
        if album and isinstance(release, str) and normalized_words(release) == album:
            matching_album.add(source)
    matches = matching_album or candidates
    return next(iter(matches)) if len(matches) == 1 else None


def discover_soundcloud_source(track: dict, excluded: set[str]) -> str | None:
    title = track.get("title") or ""
    artists = " ".join(track.get("artists") or [])
    duration = track.get("duration_ms")
    normalized_title = normalized_words(title)
    normalized_artist = normalized_words(artists)
    if not normalized_title or not normalized_artist or type(duration) is not int or duration < 1:
        return None

    base_url, key = connection_settings()
    with requests.Session() as session:
        session.trust_env = False
        session.headers["Authorization"] = f"Bearer {key}"
        query = f"{artists} {title}"[:300]
        rows = ytptube_search_entries(session, base_url, f"scsearch8:{query}")

    matches = set()
    for row in rows[:8]:
        if not isinstance(row, dict):
            continue
        name, seconds = row.get("title"), row.get("duration")
        if (not isinstance(name, str) or type(seconds) not in (int, float) or seconds <= 0
                or not duration_matches(duration / 1000, seconds, minimum_seconds=SEARCH_MINIMUM_TOLERANCE_SECONDS)):
            continue
        credits = row.get("artists")
        credit = " ".join(item for item in credits if isinstance(item, str)) if isinstance(credits, list) else ""
        if not credit:
            credit = row.get("artist") or row.get("uploader")
        if not isinstance(credit, str) or normalized_words(credit) != normalized_artist:
            continue
        if normalized_words(name) not in (normalized_title, f"{normalized_artist} {normalized_title}"):
            continue
        # Flat SoundCloud search uses an API URI in url and a public permalink in webpage_url.
        url = row.get("webpage_url") or row.get("url")
        if not isinstance(url, str):
            continue
        try:
            source = canonical_fallback_url(url)
        except ValueError:
            continue
        if urlsplit(source).netloc == "soundcloud.com" and source not in excluded:
            matches.add(source)
    return next(iter(matches)) if len(matches) == 1 else None


def fallback_provider(source: str) -> str:
    host = urlsplit(source).netloc
    if host.endswith(".bandcamp.com"):
        return "ytptube:bandcamp"
    if host == "soundcloud.com":
        return "ytptube:soundcloud"
    return "ytptube"


def configured() -> bool:
    return bool(os.environ.get("BEETLIST_YTPTUBE_URL") and os.environ.get("BEETLIST_YTPTUBE_API_KEY_FILE"))


def download_discovered_fallback(track: dict, provider_outcomes: list[dict], *, excluded: set[str],
                                on_status: TransferStatus | None = None) -> tuple[Path, str] | None:
    if not configured():
        provider_outcomes.append({"provider": "ytptube", "outcome": "not_configured"})
        return None
    earlier = len(provider_outcomes)
    try:
        return try_fallback_services(track, provider_outcomes, excluded, on_status)
    finally:
        # The search on Bandcamp doesn't use YTPTube, and no match is an answer too.
        outcomes = provider_outcomes[earlier:]
        log_outcomes(track, outcomes)
        if any(row["outcome"] == "downloaded" for row in outcomes):
            # An earlier try may have stopped waiting for this file.
            service_problems.worked("ytptube", about=track["spotify_track_id"])
        elif (any(row["provider"] != "ytptube:bandcamp" and row["outcome"] in ("http_error", "timed_out", "failed") for row in outcomes)
                and not any(row["outcome"] in ("duration_mismatch", "rejected_result") for row in outcomes)):
            service_problems.failed("ytptube", about=track["spotify_track_id"])


def try_fallback_services(track: dict, provider_outcomes: list[dict], excluded: set[str],
                          on_status: TransferStatus | None) -> tuple[Path, str] | None:
    for provider, discover in (
        ("ytptube:bandcamp", discover_bandcamp_source),
        ("ytptube:soundcloud", discover_soundcloud_source),
        ("ytptube", discover_source),
    ):
        set_active_stage("searching", provider=provider, results=provider_outcomes)
        try:
            result = record_fallback_outcome(
                provider_outcomes,
                lambda outcome: find_and_download(track, outcome, excluded, on_status, discover),
                provider=provider,
            )
        except (OSError, ValueError, RuntimeError, requests.RequestException, MutagenError):
            if provider == "ytptube":
                raise
            continue
        if result is not None:
            return result
    return None


def find_and_download(track: dict, result: dict, excluded: set[str], on_status: TransferStatus | None,
                      discover: Callable[[dict, set[str]], str | None]):
    if on_status:
        on_status("waiting", None)
    source = discover(track, excluded)
    if source is None:
        result["outcome"] = "no_search_match"
        return None
    audio = download_from_source(
        track, source, on_status=on_status, minimum_tolerance_seconds=SEARCH_MINIMUM_TOLERANCE_SECONDS,
    )
    return audio, source


def original_fallback_sources(original: Path | None) -> set[str]:
    if original is None or original.suffix.lower() != ".opus":
        return set()
    try:
        urls = OggOpus(original).get("BEETLIST_SOURCE_URL", [])
    except (OSError, MutagenError):
        return set()
    excluded = set()
    for url in urls:
        try:
            source = canonical_fallback_url(url)
        except ValueError:
            continue
        excluded.add(excluded_as(source))
    return excluded


def excluded_as(source: str) -> str:
    """Return what the searches compare with the sources that they leave out."""
    return youtube_id(source) if urlsplit(source).netloc == "www.youtube.com" else source


def download_fallback(
    track: dict, provider_outcomes: list[dict], *, on_status: TransferStatus | None = None,
    source_url: str | None = None, search_replacement: bool = False, original: Path | None = None,
) -> Path | None:
    if search_replacement and source_url is None and mapped_fallback_source(track["spotify_track_id"]) is None:
        excluded = original_fallback_sources(original) | rejected_sources(track["spotify_track_id"])
        found = download_discovered_fallback(track, provider_outcomes, excluded=excluded, on_status=on_status)
        return found[0] if found is not None else None

    def download(result):
        audio = download_approved_fallback(track, on_status=on_status, source_url=source_url)
        if audio is None:
            result["outcome"] = "no_approved_source" if os.environ.get("BEETLIST_YTPTUBE_SOURCES_FILE") else "not_configured"
        return audio

    earlier = len(provider_outcomes)
    try:
        return record_fallback_outcome(provider_outcomes, download)
    finally:
        log_outcomes(track, provider_outcomes[earlier:])


def log_outcomes(track: dict, outcomes: list[dict]) -> None:
    if any(row["outcome"] not in ("not_configured", "no_approved_source") for row in outcomes):
        LOG.info("%s · %s", track["spotify_track_id"], described(outcomes))


def record_fallback_outcome(provider_outcomes: list[dict], download, *, provider: str = "ytptube"):
    result = {"provider": provider, "outcome": "failed"}
    try:
        audio = download(result)
    except YTPTubeHTTPError as error:
        result.update(outcome="http_error", http_status=error.status)
        raise
    except DurationMismatch as error:
        result.update(outcome="duration_mismatch", expected_seconds=round(error.expected, 1),
                      received_seconds=round(error.received, 1))
        raise
    except YTPTubeValidationError:
        result["outcome"] = "rejected_result"
        raise
    except (requests.Timeout, TimeoutError):
        result["outcome"] = "timed_out"
        raise
    else:
        if audio is not None:
            result["outcome"] = "downloaded"
            path = audio[0] if isinstance(audio, tuple) else audio
            artwork = embedded_artwork(path)
            if artwork is not None:
                result["embedded_artwork"] = artwork
        return audio
    finally:
        provider_outcomes.append(result)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    queue = commands.add_parser("queue", help="Queue a reviewed track URL")
    queue.add_argument("source_url")
    queue.add_argument("--preset", required=True)
    stage = commands.add_parser("stage", help="Validate and tag a completed job for listening review")
    stage.add_argument("snapshot", type=Path)
    stage.add_argument("track_id")
    stage.add_argument("job_id")
    stage.add_argument("source_url")
    stage.add_argument("output_dir", type=Path)
    args = parser.parse_args()

    try:
        source = manual_fallback_url(args.source_url)
        base_url, key = connection_settings(public_web=True) if not known_fallback_url(source) else connection_settings()
        with requests.Session() as session:
            session.trust_env = False
            session.headers["Authorization"] = f"Bearer {key}"
            if args.command == "queue":
                queue_fallback(session, base_url, args.source_url, args.preset)
                print("YTPTube accepted the job. Find its ID in the completed history before staging.")
            else:
                staged = stage_fallback(session, base_url, args.snapshot, args.track_id, args.job_id,
                                        args.source_url, args.output_dir)
                print(f"Staged for listening review and later lossless upgrade: {staged}")
    except requests.RequestException as error:
        parser.exit(1, f"YTPTube request failed ({type(error).__name__}). Check service connectivity.\n")
    except (OSError, RuntimeError, TypeError, ValueError, KeyError) as error:
        parser.exit(1, f"YTPTube fallback failed: {error}\n")


if __name__ == "__main__":
    main()
