"""Queue a Spotify snapshot check for the monitor."""

import argparse
import os
import re
from pathlib import Path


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


def claimed_request_file(marker: Path) -> Path:
    return marker.with_name(marker.name + ".running")


def request_pending(marker: Path | None) -> bool:
    return marker is not None and (marker.is_file() or claimed_request_file(marker).is_file())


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
