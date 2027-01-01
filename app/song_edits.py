"""Ask the monitor to change the metadata of library songs. The dashboard can't write to the library."""

import json
import re
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from failure_backoff import now_utc
from lyrics import clean
from own_music import files_of_unfinished_imports
from replacement_apply import write_file
from snapshot_requests import snapshot_request_file
from song_deletion import files_of_unfinished_changes
from song_details import valid_tags
from song_links import valid_links
from state_store import _read_json
from track_replacements import has_pending_replacement


REQUEST_NAME = re.compile(r"edit-song-([0-9]{1,18})\.json")
COVER = re.compile(r"[a-f0-9]{64}")


def request_file(beets_id: int) -> Path | None:
    marker = snapshot_request_file()
    return marker and marker.with_name(f"edit-song-{beets_id}.json")


def requested_cover(name: str) -> Path | None:
    marker = snapshot_request_file()
    return marker and marker.with_name(f"song-cover-{name}")


def saved_request(file: Path) -> dict | None:
    try:
        request = _read_json(file)
        if (not isinstance(request, dict) or not all(isinstance(request.get(name), str) for name in ("id", "path", "title"))
                or datetime.fromisoformat(request["requested_at"]).utcoffset() is None
                or any(type(request.get(name)) is not bool for name in ("restore", "rename"))
                or request.get("cover") is not None and not COVER.fullmatch(request["cover"])
                or "lyrics" in request and (not isinstance(request["lyrics"], str) or clean(request["lyrics"]) != request["lyrics"])):
            return None
        return {**request, "tags": valid_tags(request["tags"]), "links": valid_links(request.get("links", {}))}
    except (OSError, KeyError, TypeError, ValueError):
        return None


def saved_requests() -> dict[int, dict]:
    marker, found = snapshot_request_file(), {}
    for path in sorted(marker.parent.glob("edit-song-*.json")) if marker is not None else ():
        match = REQUEST_NAME.fullmatch(path.name)
        if match and (request := saved_request(path)) is not None:
            found[int(match[1])] = request
    return found


def reason_to_wait(path: Path, reviewed) -> str | None:
    """Say what has to be finished before this file can change."""
    if has_pending_replacement(path):
        return "reported"
    if path in reviewed:
        return "review"
    if path in files_of_unfinished_changes() or path in files_of_unfinished_imports():
        return "unfinished"
    return None


def request_edit(beets_id: int, song: dict, *, tags: dict, cover: str | None = None, lyrics: str | None = None, links: dict[str, str] | None = None,
                 rename: bool = False, restore: bool = False) -> bool:
    """Ask the monitor to change a song. Empty lyrics remove the present ones. Return False while it still works on the last change."""
    file = request_file(beets_id)
    if file is None:
        raise OSError("The monitor can't be asked to change songs.")
    if (saved_request(file) or {}).get("failed"):
        file.unlink(missing_ok=True)
    request = {"id": uuid4().hex, "path": song["path"], "title": song["title"], "tags": tags, "cover": cover, "rename": rename,
               "restore": restore, "requested_at": now_utc().isoformat(), **({} if lyrics is None else {"lyrics": lyrics}), **({"links": links} if links else {})}
    try:
        write_file(file, lambda output: output.write(json.dumps(request).encode()), mode=0o600, overwrite=False)
    except FileExistsError:
        return False
    return True
