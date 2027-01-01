"""Queue a Spotify snapshot check for the monitor."""

import argparse
import os
import re
from datetime import datetime, timezone
from pathlib import Path

from music_services import TRACK_ID_FORM


UPGRADE_RETRY_NAME = re.compile(rf"retry-lossless-({TRACK_ID_FORM})-([a-f0-9]{{64}})")

MISSING_SEARCH_NAME = re.compile(rf"search-missing-({TRACK_ID_FORM})")

FORGET_REFUSED_NAME = re.compile(rf"forget-refused-({TRACK_ID_FORM})")


def _request_file(name: str, playlist_id: str | None) -> Path | None:
    if playlist_id is not None and not re.fullmatch(r"[A-Za-z0-9_-]+", playlist_id):
        raise ValueError("Invalid playlist ID")
    directory = os.environ.get("BEETLIST_SNAPSHOT_REQUEST_DIR")
    if directory and Path(directory).is_dir():
        suffix = "" if playlist_id is None else f"-{playlist_id}"
        return Path(directory) / (name + suffix)
    return None


def snapshot_request_file(playlist_id: str | None = None) -> Path | None:
    return _request_file("check-spotify", playlist_id)


def full_refresh_request_file(playlist_id: str | None = None) -> Path | None:
    return _request_file("refresh-spotify", playlist_id)


def cover_delete_request_file(playlist_id: str, *, failed: bool = False) -> Path | None:
    marker = _request_file("cover-delete-failed" if failed else "delete-cover", playlist_id)
    return marker.with_suffix(".request") if marker is not None else None


def audio_request_file(action: str, playlist_id: str) -> Path | None:
    if action not in ("download", "upgrade"):
        raise ValueError("Invalid playlist audio action")
    return _request_file(action, playlist_id)


def upgrade_retry_file(track_id: str, copy_id: str) -> Path | None:
    name = f"retry-lossless-{track_id}-{copy_id}"
    return _request_file(name, None) if UPGRADE_RETRY_NAME.fullmatch(name) else None


def missing_search_file(track_id: str) -> Path | None:
    name = f"search-missing-{track_id}"
    return _request_file(name, None) if MISSING_SEARCH_NAME.fullmatch(name) else None


def queued_missing_searches() -> list[tuple[str, Path]]:
    request = snapshot_request_file()
    paths = sorted(request.parent.glob("search-missing-*")) if request is not None else []
    return [(match[1], path) for path in paths if path.is_file() and (match := MISSING_SEARCH_NAME.fullmatch(path.name))]


def forget_refused_file(track_id: str) -> Path | None:
    name = f"forget-refused-{track_id}"
    return _request_file(name, None) if FORGET_REFUSED_NAME.fullmatch(name) else None


def queued_forget_requests() -> list[tuple[str, Path]]:
    request = snapshot_request_file()
    paths = sorted(request.parent.glob("forget-refused-*")) if request is not None else []
    return [(match[1], path) for path in paths if path.is_file() and (match := FORGET_REFUSED_NAME.fullmatch(path.name))]


def export_request_file(playlist_id: str) -> Path | None:
    return _request_file("export-playlist", playlist_id)


def queued_export_requests() -> list[tuple[str, Path]]:
    request = snapshot_request_file()
    paths = sorted(request.parent.glob("export-playlist-*")) if request is not None else []
    return [(path.name.removeprefix("export-playlist-"), path) for path in paths if path.is_file()]


def queued_upgrade_retries() -> list[tuple[str, str, Path]]:
    request = snapshot_request_file()
    if request is None:
        return []
    pending = {path.name.removesuffix(".running") for path in request.parent.glob("retry-lossless-*") if path.is_file()}
    return [(match[1], match[2], request.parent / name)
            for name in sorted(pending) if (match := UPGRADE_RETRY_NAME.fullmatch(name))]


def claimed_request_file(marker: Path) -> Path:
    return marker.with_name(marker.name + ".running")


def request_pending(marker: Path | None) -> bool:
    return marker is not None and (marker.is_file() or claimed_request_file(marker).is_file())


def requested_at(marker: Path) -> datetime | None:
    for path in (marker, claimed_request_file(marker)):
        try:
            return datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
        except FileNotFoundError:
            continue
    return None


def claim_request_file(marker: Path) -> Path | None:
    claimed = claimed_request_file(marker)
    try:
        marker.replace(claimed)
    except FileNotFoundError:
        pass
    return claimed if claimed.is_file() else None


def request_snapshot(path: Path) -> None:
    try:
        with path.open("x"):
            pass
    except FileExistsError:
        pass


def main() -> None:
    from yaml import YAMLError

    from playlist_config import CONFIG_FILE, configured_playlist_id, load_enabled_playlists

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("playlist", help="Enabled playlist alias")
    parser.add_argument("--config", type=Path, default=CONFIG_FILE)
    args = parser.parse_args()
    try:
        playlist = next((row for row in load_enabled_playlists(args.config)
                         if row["name"] == args.playlist), None)
        if playlist is None:
            parser.error("No enabled playlist with that alias")
        marker = snapshot_request_file(configured_playlist_id(playlist))
        if marker is None:
            parser.error("Manual Spotify checks are disabled")
        request_snapshot(marker)
    except (OSError, ValueError, YAMLError) as error:
        parser.error(str(error))
    print(f"Spotify check queued for {args.playlist}.")


if __name__ == "__main__":
    main()
