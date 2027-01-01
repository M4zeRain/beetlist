"""Describe the songs that will leave the library and the files in the trash, from the monitor's saved report."""

from datetime import datetime, timezone
from pathlib import PurePosixPath

from trash_requests import trash_key


# Every reason of the report belongs to one of the choices on the page.
CHOICES = {
    "orphan": ("orphan_trash",), "deleted": ("deleted_by_user",), "upgraded": ("superseded_by_upgrade",),
    "converted": ("converted_to_lossy",),
    "replaced": ("superseded_by_replacement", "superseded_by_own_music", "replacement_backup"),
}
UNKNOWN = "unknown"
# Where a file goes: back to its place, or into the import folder. Another file can have its place.
RESTORES = ("library", "import", "taken")
REASONS = (*CHOICES, UNKNOWN)
CHOICE_OF = {reason: choice for choice, reasons in CHOICES.items() for reason in reasons}


def date(value: object) -> datetime | None:
    try:
        found = datetime.fromisoformat(value)
        return found.astimezone(timezone.utc) if found.utcoffset() is not None else None
    except (OverflowError, TypeError, ValueError):
        return None


def iso(value: object) -> str | None:
    found = date(value)
    return found and found.isoformat()


def text(value: object) -> str | None:
    return value if isinstance(value, str) and value else None


def texts(values: object) -> list[str]:
    return [value for value in values if isinstance(value, str) and value] if isinstance(values, list) else []


def saved_rows(report: object) -> list[dict]:
    rows = report.get("tracks") if isinstance(report, dict) else None
    return [row for row in rows if isinstance(row, dict) and text(row.get("file"))] if isinstance(rows, list) else []


def is_automatic(report: object) -> bool:
    return isinstance(report, dict) and report.get("maintenance_enabled") is True


def leaving_songs(report: object) -> dict[str, dict]:
    """Return when each file, by its path in the library, can move to the trash."""
    return {row["file"]: {"at": iso(row["eligible_at"]), "automatic": is_automatic(report), "title": text(row.get("title")), "artists": texts(row.get("artists"))}
            for row in saved_rows(report) if row.get("status") in ("waiting", "eligible") and date(row.get("eligible_at"))
            and not (path := PurePosixPath(row["file"])).is_absolute() and ".." not in path.parts}


def trash_rows(report: object, requests: dict[str, dict] | None = None) -> list[dict]:
    """Return one row for each file in the trash, in the form of the other rows. Without requests nothing can be done with them."""
    rows = []
    for row in saved_rows(report):
        if row.get("status") not in ("in_trash", "archived"):
            continue
        file, location, moved = PurePosixPath(row["file"]), text(row.get("storage_location")), date(row.get("archived_at"))
        size, key = row.get("size_bytes"), trash_key(location, str(file))
        request = (requests or {}).get(key, {})
        if request.get("moved_at") != (moved and moved.isoformat()):
            request = {}
        restores = row.get("restore") if row.get("restore") in RESTORES else None
        actions = set() if requests is None or request and not request.get("failed") else {
            name for name, fits in (("restore", restores in ("library", "import")), ("erase", row.get("erasable") is True)) if fits}
        rows.append({
            "id": f"trash:{key}", "track_id": None, "title": text(row.get("title")) or file.stem,
            "artists": texts(row.get("artists")), "album": "", "position": None, "status": "trash", "playlists": [], "missing_in": [], "reported_in": [],
            "paths": [], "flags": {"trash"}, "review_ids": [], "reason": None, "shared_with": [], "new": False, "actions": actions, "song_id": None,
            "cutoff_hz": None, "added": int(moved.timestamp()) if moved else None,
            "facts": [{"reason": {CHOICE_OF.get(text(row.get("archive_reason")), UNKNOWN)}, "format": {file.suffix[1:].upper()} - {""}}],
            "trash": {
                "reason": text(row.get("archive_reason")), "moved_at": moved and moved.isoformat(), "delete_at": iso(row.get("delete_at")),
                "blocked": text(row.get("deletion_blocked")), "automatic": is_automatic(report),
                "size_bytes": size if type(size) is int and size >= 0 else None, "format": file.suffix[1:].upper(), "file": str(file),
                "location": location, "replacement_file": text(row.get("replacement_file")), "playlists": texts(row.get("playlists")),
                "restores": restores, "pending": request["action"] if request and not request.get("failed") else None,
                "failed": {"action": request["action"], "reason": text(request["failed"]) or "failed"} if request.get("failed") else None,
            }})
    return rows
