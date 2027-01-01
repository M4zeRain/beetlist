"""List the library check's findings for the dashboard and save what to do about them."""

import logging
import sqlite3
from pathlib import Path

from yaml import YAMLError

import better_copies
import download_sources
import file_choices
import library_checks
import state_store
from playlist_config import configured_playlist_id, is_settings_database, load_playlists
from runtime_paths import MEDIA_DIR
from snapshot_requests import forget_refused_file, request_pending, request_snapshot, snapshot_request_file, upgrade_retry_file
from state_store import load_library_songs, load_playlist_state
from track_replacements import has_pending_replacement, library_copy_id
from upgrade_review import staged_lossless_reviews


LOG = logging.getLogger(__name__)
UNREADABLE = (OSError, KeyError, TypeError, ValueError, AttributeError, sqlite3.Error, YAMLError)


MAX_DECISIONS = 5000


def track_owners(config_file: Path) -> tuple[dict[str, dict[str, dict]], set[tuple[str, str]]]:
    """Return every saved track that uses a file, and the ones that an enabled playlist can upgrade."""
    owners, upgradable = {}, set()
    for playlist in load_playlists(config_file):
        saved = load_playlist_state(configured_playlist_id(playlist)) or {}
        name = saved.get("name") or playlist["name"]
        for track in saved.get("resolved", []):
            track_id, path, duration = track.get("spotify_track_id"), track.get("path"), track.get("duration_ms")
            if not isinstance(track_id, str) or not isinstance(path, str) or not path:
                continue
            users = owners.setdefault(path, {}).setdefault(track_id, {**track, "playlists": []})["playlists"]
            if name not in users:
                users.append(name)
            if playlist.get("enabled", True) and type(duration) is int and duration > 0:
                upgradable.add((path, track_id))
    return owners, upgradable


def other_searches(marks: dict[str, tuple[Path, str]], listed: set[str]) -> dict[str, dict]:
    """Return the marked files that the library check doesn't list, so that their search can be stopped."""
    # The dashboard can't read the library, but the monitor only queues a mark that still fits its file.
    queue = state_store._read_json(state_store.STATE_DIR / ".audio-upgrade-queue.json") or {}
    queued = {(row.get("track_id"), row.get("copy_id")): row for row in queue.get("tracks", [])}
    found = {}
    for track_id, (path, digest) in marks.items():
        row = queued.get((track_id, library_copy_id(path)))
        if row is None or not path.is_relative_to(MEDIA_DIR) or (file := path.relative_to(MEDIA_DIR).as_posix()) in listed:
            continue
        found[library_checks.finding_id(file, digest)] = {
            "file": file, "digest": digest, "title": row.get("title") or path.stem,
            "artist": ", ".join(row.get("artists") or []), "warnings": []}
    return found


def listed_findings(config_file: Path) -> dict[str, dict]:
    found = library_checks.findings(library_checks.load_report())
    marks = better_copies.saved_marks(config_file)
    found |= other_searches(marks, {finding["file"] for finding in found.values()})
    if not found:
        return {}
    owners, upgradable = track_owners(config_file)
    accepted = better_copies.accepted_copies(config_file)
    marked = {mark: track_id for track_id, mark in marks.items()}
    rows = {}
    for key, finding in found.items():
        path = MEDIA_DIR / finding["file"]
        users = owners.get(str(path), {})
        track_id = marked.get((path, finding["digest"]))
        reason = (
            "no_playlist" if not any((str(path), user) in upgradable for user in users)
            else "replacement" if has_pending_replacement(path) else None
        )
        status = ("fine" if accepted.get(str(path)) == finding["digest"] else "looking" if track_id
                  else "unavailable" if reason else "open")
        rows[key] = {**finding, "path": path, "status": status, "reason": reason if status in ("unavailable", "looking") else None,
                     "track_id": track_id or (next(iter(users)) if len(users) == 1 else None),
                     "searchable": {user for user in users if (str(path), user) in upgradable}}
    return rows


def possible_transcodes_response(config_file: Path) -> tuple[int, dict]:
    try:
        report = library_checks.load_report()
        waiting = {track_id for track_id, _, _ in staged_lossless_reviews(config_file)}
        sources = download_sources.usable(config_file, "upgrade") if snapshot_request_file() is not None else ()
        tracks = []
        for key, row in listed_findings(config_file).items():
            retry_url, retry_queued = None, False
            if row["status"] in ("looking", "open") and row["track_id"] in waiting:
                row["status"] = "review"
            elif row["status"] == "looking" and download_sources.for_song(sources, row["track_id"]) and row["reason"] is None:
                copy_id = library_copy_id(row["path"])
                retry_url = f"/api/tracks/{row['track_id']}/upgrade-retry/{copy_id}"
                retry_queued = request_pending(upgrade_retry_file(row["track_id"], copy_id))
            tracks.append({
                "id": key, **{name: row[name] for name in ("title", "artist", "file", "status", "reason")},
                "warnings": [warning["text"] for warning in row["warnings"]],
                "spectrum_url": f"/api/possible-transcodes/{key}/spectrum" if library_checks.spectrum_file(key) else None,
                "retry_url": retry_url, "retry_queued": retry_queued,
            })
        return 200, {
            "enabled": library_checks.is_enabled(config_file), "editable": is_settings_database(config_file),
            "readable": library_checks.results_readable(),
            "review_refused": better_copies.review_refused(config_file),
            **{name: report.get(name, default) for name, default in
               (("generated_at", None), ("checked", 0), ("total", 0), ("complete", False))},
            "unreadable": sum(bool(row.get("error")) for row in report.get("files", {}).values()),
            "tracks": sorted(tracks, key=lambda track: (track["artist"].casefold(), track["title"].casefold())),
        }
    except (OSError, KeyError, TypeError, ValueError, sqlite3.Error, YAMLError):
        return 503, {"error": "The library check is unavailable."}


def decide(config_file: Path, action: str, keys: list[str], tracks: dict[str, str] | None = None) -> dict[str, str]:
    """Look for a better copy, accept a file as it is, allow refused files again, or undo. Files that changed since are left out.

    For a file of several songs, the tracks say for which one of them BeetList looks.
    """
    better_copies.require_settings_database(config_file)
    rows = listed_findings(config_file)
    statuses = {}
    for key in keys:
        row = rows.get(key)
        if row is None:
            continue
        if action in ("fine", "reset") and row["track_id"]:
            request = upgrade_retry_file(row["track_id"], library_copy_id(row["path"]))
            if request is not None:
                request.unlink(missing_ok=True)
        if action == "fine":
            better_copies.accept(config_file, row["path"], row["digest"], track_id=row["track_id"])
        elif action == "reset":
            better_copies.reset(config_file, row["path"], track_id=row["track_id"])
        elif action == "again":
            request = upgrade_retry_file(row["track_id"], library_copy_id(row["path"])) if row["track_id"] else None
            if row["status"] == "looking" and request is not None:
                # The monitor forgets first and then searches.
                request_snapshot(forget_refused_file(row["track_id"]))
                request_snapshot(request)
        elif row["reason"] is None and (track_id := row["track_id"] or (tracks or {}).get(key)) in row["searchable"]:
            better_copies.mark(config_file, track_id, row["path"], row["digest"])
            # One search can start now. Many at once would hold up the downloads, so they wait for the automatic checks.
            request = upgrade_retry_file(track_id, library_copy_id(row["path"]))
            if len(keys) == 1 and request is not None:
                request_snapshot(request)
    current = listed_findings(config_file)
    # A search without a finding leaves the list once it is stopped.
    stopped = {key: "stopped" for key in keys if key in rows and not rows[key]["warnings"]}
    return stopped | {key: current[key]["status"] for key in keys if key in current}


class KeepableFiles:
    """The current files of reviews, which the user can mark as fine while turning a new file down."""

    def __init__(self, config_file: Path):
        self.config_file = config_file
        self.findings, self.songs = {}, {}
        # Without a readable report, only this choice is missing. The reviews themselves don't need it.
        try:
            if is_settings_database(config_file):
                self.findings = {row["path"]: key for key, row in listed_findings(config_file).items()}
        except UNREADABLE:
            LOG.debug("Could not read which files the library check found.")
        try:
            if snapshot_request_file() is not None:
                self.songs = {song["path"]: beets_id for beets_id, song in load_library_songs().items()}
        except UNREADABLE:
            LOG.debug("Could not read the songs of the library.")

    def can_keep(self, path: Path) -> bool:
        return path in self.findings if path.suffix.casefold() == ".flac" else str(path) in self.songs

    def keep(self, path: Path) -> None:
        if not self.can_keep(path):
            raise ValueError("This file can't be marked as fine.")
        if path.suffix.casefold() == ".flac":
            decide(self.config_file, "fine", [self.findings[path]])
        else:
            file_choices.request_choice(self.songs[str(path)], str(path), "fine")
