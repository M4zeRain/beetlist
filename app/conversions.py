"""Ask the monitor to turn FLACs of lossy playlists into Opus files. The dashboard can't write to the library."""

import os
import re
from datetime import datetime
from pathlib import Path

from failure_backoff import now_utc
from runtime_paths import MEDIA_DIR
from snapshot_requests import snapshot_request_file
from state_store import _read_json, _write_json


REQUEST_NAME = re.compile(r"convert-song-([0-9]{1,18})\.json")
# Why an original is in the trash.
REASON = "converted_to_lossy"
BITS_PER_SECOND = 160_000


def request_file(beets_id: int) -> Path | None:
    marker = snapshot_request_file()
    return marker and marker.with_name(f"convert-song-{beets_id}.json")


def saved_request(file: Path) -> dict | None:
    try:
        request = _read_json(file)
        return request if isinstance(request, dict) and isinstance(request.get("path"), str) and datetime.fromisoformat(request["requested_at"]).utcoffset() is not None else None
    except (OSError, KeyError, TypeError, ValueError):
        return None


def saved_requests() -> dict[int, dict]:
    marker, found = snapshot_request_file(), {}
    for file in sorted(marker.parent.glob("convert-song-*.json")) if marker is not None else ():
        match = REQUEST_NAME.fullmatch(file.name)
        if match and (request := saved_request(file)) is not None:
            found[int(match[1])] = request
    return found


def request_conversion(beets_id: int, path: str) -> None:
    file = request_file(beets_id)
    if file is None:
        raise OSError("The monitor can't be asked to convert songs.")
    earlier = saved_request(file)
    if earlier is not None and not earlier.get("failed"):
        return
    _write_json(file, {"path": os.path.normpath(MEDIA_DIR / path), "requested_at": now_utc().isoformat()})


def follow_file(old: Path, new: Path) -> None:
    """Let a request that still waits follow its renamed file."""
    for beets_id, request in saved_requests().items():
        if request["path"] == str(old) and not request.get("started"):
            _write_json(request_file(beets_id), {**request, "path": str(new)})


def unfinished_files() -> set[Path]:
    """Return the files of a swap that was interrupted. Until it goes on, one of them can look unused."""
    return {file for request in saved_requests().values() if request.get("started")
            for file in (Path(request["path"]), Path(request["path"]).with_suffix(".opus"))}
