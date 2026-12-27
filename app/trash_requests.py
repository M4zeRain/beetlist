"""What the user wants to happen to files in the trash. The dashboard leaves requests, and the monitor carries them out."""

import re
from hashlib import sha256
from pathlib import Path

from failure_backoff import now_utc
from snapshot_requests import snapshot_request_file
from state_store import _read_json, _write_json


ACTIONS = ("restore", "erase")
# The file left the trash another way before it could be restored.
LOST = "lost"
REQUEST_NAME = re.compile(r"trash-([a-f0-9]{24})\.json")


def trash_key(location: str | None, file: str) -> str:
    return sha256(f"{location}:{file}".encode()).hexdigest()[:24]


def request_file(key: str) -> Path | None:
    marker = snapshot_request_file()
    return marker and marker.with_name(f"trash-{key}.json")


def saved_requests() -> dict[str, dict]:
    marker, found = snapshot_request_file(), {}
    for path in sorted(marker.parent.glob("trash-*.json")) if marker is not None else ():
        match = REQUEST_NAME.fullmatch(path.name)
        try:
            request = _read_json(path) if match else None
        except (OSError, ValueError):
            continue
        if (isinstance(request, dict) and request.get("action") in ACTIONS and all(isinstance(request.get(name), str) for name in ("file", "location", "requested_at"))
                and match[1] == trash_key(request["location"], request["file"])):
            found[match[1]] = request
    return found


def request(key: str, action: str, trash: dict) -> None:
    """Ask the monitor to restore or erase a file, which the time of its move tells from a later one."""
    file = request_file(key)
    if file is None:
        raise OSError("The monitor can't be asked to change the trash.")
    _write_json(file, {"action": action, **{name: trash[name] for name in ("file", "location", "moved_at")}, "requested_at": now_utc().isoformat()})
