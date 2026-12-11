"""Sync the current provider cover beside its playlist export."""

from hashlib import sha256
import logging
import os
from pathlib import Path
import re
from stat import S_ISREG

import requests

import playlist_writer
import state_store
from failure_backoff import now_utc, parse_iso
from playlist_artwork import SPOTIFY_IMAGE_MAX_AGE, spotify_artwork_url
from playlist_config import configured_playlist_id, load_playlists
from snapshot_requests import cover_delete_request_file


LOG = logging.getLogger(__name__)
MAX_COVER_BYTES = 2 * 1024 * 1024


def cover_path(m3u_name: object) -> Path | None:
    if not isinstance(m3u_name, str):
        return None
    filename = Path(m3u_name)
    if filename.name != m3u_name or filename.suffix.lower() != ".m3u8":
        return None
    return (playlist_writer.PLAYLIST_DIR / filename).with_suffix(".jpg")


def cache_record_path(playlist_id: str) -> Path:
    if not re.fullmatch(r"[A-Za-z0-9_-]+", playlist_id):
        raise ValueError("Invalid playlist ID")
    return state_store.STATE_DIR / ".cover-cache" / f"{playlist_id}.json"


def read_jpeg(path: Path) -> bytes | None:
    if path.is_symlink() or not path.is_file():
        return None
    with path.open("rb") as file:
        artwork = file.read(MAX_COVER_BYTES + 1)
    if len(artwork) <= MAX_COVER_BYTES and artwork.startswith(b"\xff\xd8\xff"):
        return artwork
    return None


def read_playlist_cover(m3u_name: object) -> bytes | None:
    path = cover_path(m3u_name)
    return read_jpeg(path) if path is not None else None


def cover_details(playlist_id: str, m3u_name: object) -> tuple[int | None, bool]:
    path = cover_path(m3u_name)
    try:
        if path is not None and not path.is_symlink() and path.is_file():
            record = state_store._read_json(cache_record_path(playlist_id))
            from_spotify = bool(record and record["m3u_name"] == m3u_name)
            return path.stat().st_mtime_ns, from_spotify
    except (OSError, KeyError, ValueError):
        pass
    return None, False


def local_cover_status(playlist_id: str, m3u_name: object, sidecar_exists: bool) -> dict:
    marker = cover_delete_request_file(playlist_id)
    failed = cover_delete_request_file(playlist_id, failed=True)
    supplied = playlist_writer.supplied_playlist_cover(playlist_id)
    try:
        available = cover_path(m3u_name) is not None and (sidecar_exists or supplied.is_file())
    except OSError:
        available = sidecar_exists
    return {
        "available": available,
        "deletion": "pending" if marker and marker.is_file() else "failed" if failed and failed.is_file() else None,
    }


def delete_local_cover(playlist_id: str, m3u_name: object) -> None:
    sidecar = cover_path(m3u_name)
    if sidecar is None:
        raise ValueError("Invalid playlist export name")
    supplied = playlist_writer.supplied_playlist_cover(playlist_id)
    record = cache_record_path(playlist_id)
    originals = []
    for path in (supplied, sidecar, record):
        try:
            if not S_ISREG(path.lstat().st_mode):
                raise ValueError("Cover files must be regular files")
        except FileNotFoundError:
            continue
        if not os.access(path.parent, os.W_OK | os.X_OK):
            raise PermissionError(f"Cannot remove a cover in {path.parent}")
        originals.append(path)
    for path in originals:
        path.unlink(missing_ok=True)


def process_cover_deletions(config_file: Path, request_dir: Path) -> None:
    pending = list(request_dir.glob("delete-cover-*.request"))
    if not pending:
        return
    with state_store.reconciliation_lock():
        playlists = {configured_playlist_id(row): row.get("m3u_name") for row in load_playlists(config_file)}
        for request in pending:
            playlist_id = request.stem.removeprefix("delete-cover-")
            if playlist_id not in playlists:
                request.unlink(missing_ok=True)
                continue
            failed = request.with_name(f"cover-delete-failed-{playlist_id}.request")
            name = playlists[playlist_id]
            try:
                if isinstance(name, str) and sum(
                    isinstance(export, str) and export.casefold() == name.casefold() for export in playlists.values()
                ) > 1:
                    raise ValueError("More than one playlist uses this cover sidecar")
                delete_local_cover(playlist_id, name)
            except (OSError, ValueError):
                LOG.exception("Could not delete the local cover for playlist %s", playlist_id)
                request.replace(failed)
            else:
                request.unlink(missing_ok=True)
                failed.unlink(missing_ok=True)


def download_cover(url: str) -> bytes:
    if spotify_artwork_url(url) is None:
        raise ValueError("Invalid Spotify cover URL")
    with requests.get(url, stream=True, allow_redirects=False, timeout=(3, 5)) as response:
        if response.status_code != 200 or response.headers.get("Content-Type", "").split(";")[0].strip().lower() != "image/jpeg":
            raise ValueError("Spotify did not return a JPEG cover")
        artwork = bytearray()
        for chunk in response.iter_content(chunk_size=16384):
            artwork.extend(chunk)
            if len(artwork) > MAX_COVER_BYTES:
                raise ValueError("Spotify cover exceeds the size limit")
    if not artwork.startswith(b"\xff\xd8\xff"):
        raise ValueError("Spotify cover is not a JPEG")
    return bytes(artwork)


def remove_cached_cover(record_path: Path, record: dict, playlist_id: str) -> None:
    path = cover_path(record["m3u_name"])
    artwork = read_jpeg(path) if path is not None else None
    if artwork is not None and sha256(artwork).hexdigest() in record["digests"]:
        supplied = playlist_writer.supplied_playlist_cover(playlist_id)
        if artwork != read_jpeg(supplied):
            path.unlink(missing_ok=True)
    record_path.unlink(missing_ok=True)


def refresh_spotify_cover(playlist_id: str, m3u_name: str, reference: dict | None, *, force: bool = False) -> None:
    try:
        path = cover_path(m3u_name)
        if path is None:
            return
        record_path = cache_record_path(playlist_id)
        record = state_store._read_json(record_path)
        supplied = playlist_writer.supplied_playlist_cover(playlist_id)
        if supplied.exists() or supplied.is_symlink():
            if record and record["m3u_name"] != m3u_name:
                remove_cached_cover(record_path, record, playlist_id)
            playlist_writer.write_cover_sidecar(path.with_suffix(".m3u8"), playlist_id)
            record_path.unlink(missing_ok=True)
            return
        if reference is None:
            if record:
                remove_cached_cover(record_path, record, playlist_id)
            return

        artwork = read_jpeg(path)
        existing_digest = sha256(artwork).hexdigest() if artwork is not None else None
        owns_sidecar = record and record["m3u_name"] == m3u_name and existing_digest in record["digests"]
        if not owns_sidecar and (path.exists() or path.is_symlink()):
            if record:
                remove_cached_cover(record_path, record, playlist_id)
            return
        now = now_utc()
        url = reference["url"]
        if owns_sidecar and existing_digest == record["digests"][0] and not force and record["url"] == url:
            if now - parse_iso(record["validated_at"]) < SPOTIFY_IMAGE_MAX_AGE:
                return

        artwork = download_cover(url)
        digest = sha256(artwork).hexdigest()
        if record and record["m3u_name"] != m3u_name:
            remove_cached_cover(record_path, record, playlist_id)
        record = {
            "m3u_name": m3u_name, "url": url, "validated_at": now.isoformat(), "digests": [digest],
        }
        # Keep ownership of the old sidecar if replacement is interrupted.
        if existing_digest is not None and existing_digest != digest:
            state_store._write_json(record_path, {**record, "digests": [digest, existing_digest]})
        else:
            state_store._write_json(record_path, record)
        playlist_writer.write_cover_jpeg(path, artwork)
        if existing_digest is not None and existing_digest != digest:
            state_store._write_json(record_path, record)
    except (OSError, KeyError, ValueError, requests.RequestException) as error:
        # Request exceptions can include the source URL. Log only the failure type.
        LOG.warning("Could not cache playlist cover for %s (%s)", playlist_id, type(error).__name__)
