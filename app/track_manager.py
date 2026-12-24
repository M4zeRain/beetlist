"""Join the saved playlists, quality checks, reviews and searches into one list of tracks."""

import math
import os
import re
import sqlite3
from collections import defaultdict
from collections.abc import Mapping
from hashlib import sha256
from pathlib import Path

from yaml import YAMLError

import better_copies
import library_checks
import soulseek_queue
from audio_quality import LOSSY_FORMATS
from audio_queue import audio_queue_response
from fallback_reviews import TRACK_ID
from playlist_config import configured_playlist_id, is_settings_database, load_playlists
from possible_transcodes import MAX_DECISIONS, decide, listed_findings, track_owners
from runtime_paths import MEDIA_DIR
from snapshot_requests import request_pending, request_snapshot, snapshot_request_file, upgrade_retry_file
from state_store import load_track_file_report
from status_api import (
    TRACK_PAGE_SIZES, lossy_inventory, missing_tracks_response, optional_playlist_state, positive_int, review_queue_response,
    saved_track_rows, search_text, track_identity,
)
from track_replacements import has_pending_replacement, library_copy_id, reported_library_copies
from upgrade_review import staged_lossless_reviews


FILTERS = ("missing", "incorrect", "lossy", "transcode", "vinyl", "looking", "review", "fine")
SORTS = ("title", "artist", "quality", "playlist")
ACTIONS = ("look", "fine", "stop", "undo", "search", "again", "names", "report", "source")
DECISIONS = {"look": "look", "fine": "fine", "stop": "reset", "undo": "reset", "again": "again"}
BULK_ACTIONS = ("look", "fine", "stop", "search")
# The monitor calls the last step of a job something else.
APPLYING = {"applying": "replacement", "applying_upgrade": "upgrade", "applying_import": "missing"}
# Manual searches go ahead of the automatic ones, so a long list would hold up the downloads.
MAX_SEARCHES = 10
UNREADABLE = (OSError, KeyError, TypeError, ValueError, AttributeError, sqlite3.Error, YAMLError)
# What to show when a track has several kinds of work, the most telling first.
WORK_ORDER = ("queued", "approved", "apply_wait", "failed", "staged", "next_pass", "retry_wait", "requires_sync", "manual_only", "disabled")
WORK_FIELDS = ("kind", "status", "retry_at", "soulseek", "waits_for_providers", "waits_for_sync", "provider_outage", "apply_error")


def media_path(saved: str) -> Path:
    return Path(os.path.normpath(MEDIA_DIR / saved))


def library_path(path: Path) -> str | None:
    return path.relative_to(MEDIA_DIR).as_posix() if path.is_relative_to(MEDIA_DIR) else None


def playlist_rows(config_file: Path, playlist: str, file_report: dict) -> tuple[list[dict], bool]:
    """Return one row for each saved track in scope, and whether any playlist was saved."""
    rows, available = {}, False
    reports = reported_library_copies()
    for entry in load_playlists(config_file):
        identifier = configured_playlist_id(entry)
        if playlist and identifier != playlist:
            continue
        state = optional_playlist_state(identifier)
        saved = saved_track_rows(state, reports, file_report)
        if saved is None:
            continue
        available = True
        title = state.get("name")
        name = title if isinstance(title, str) and title.strip() else entry["name"]
        paths = defaultdict(list)
        for track in state.get("resolved") or []:
            if isinstance(track, dict) and isinstance(track.get("title"), str) and isinstance(track.get("path"), str) and track["path"]:
                paths[track_identity(track)].append(media_path(track["path"]))
        for position, track in enumerate(saved, 1):
            track_id = track["track_id"]
            key = f"track:{track_id}" if track_id else f"entry:{identifier}:{position}"
            row = rows.setdefault(key, {
                "id": key, "track_id": track_id, "title": track["title"], "artists": track["artists"], "album": track["album"],
                "position": position if playlist else None, "status": track["status"], "playlists": [], "missing_in": [],
                "reported_in": [], "paths": [], "flags": set()})
            if row["status"] != track["status"]:
                row["status"] = "incorrect" if "incorrect" in (row["status"], track["status"]) else "mixed"
            if any(known["id"] == identifier for known in row["playlists"]):
                continue
            row["playlists"].append({"id": identifier, "name": name})
            if track["status"] == "missing":
                row["missing_in"].append(identifier)
            elif track["status"] == "incorrect":
                row["reported_in"].append(identifier)
            identity = track_id or (track["title"], tuple(track["artists"]), track["album"])
            row["paths"].extend(path for path in paths.get(identity, ()) if path not in row["paths"])
    for row in rows.values():
        row["flags"].update(name for name, found in (("missing", row["missing_in"]), ("incorrect", row["reported_in"])) if found)
    return list(rows.values()), available


def file_rows(owned: set[Path], inventory: dict, found: dict) -> list[dict]:
    """Return the files that need attention although no playlist uses them."""
    loose = {Path(path): {"title": row["title"], "artist": row["artist"]} for path, row in inventory.items()}
    loose |= {row["path"]: {"title": row["title"], "artist": row["artist"]} for _, row in found.values()}
    rows = []
    for path, names in loose.items():
        file = library_path(path)
        if path in owned or file is None:
            continue
        rows.append({
            "id": "file:" + sha256(file.encode()).hexdigest()[:24], "track_id": None, "title": names["title"] or path.stem,
            "artists": [names["artist"]] if names["artist"] else [], "album": "", "position": None, "status": "library", "playlists": [],
            "missing_in": [], "reported_in": [], "paths": [path], "flags": set()})
    return rows


def active_tracks(active: object) -> dict[str, str]:
    """Return what the monitor does now for each track. It can download several at once."""
    if not isinstance(active, dict) or not isinstance(active.get("kind"), str):
        return {}
    batch = active.get("batch")
    return {track["track_id"]: active["kind"] for track in (batch if isinstance(batch, list) else [active])
            if isinstance(track, dict) and isinstance(track.get("track_id"), str)}


class Library:
    """Everything that is saved about the files, read once for each request."""

    def __init__(self, config_file: Path):
        self.config_file = config_file
        self.unavailable = set()
        try:
            self.file_report = load_track_file_report()
        except (OSError, ValueError):
            self.file_report = {}
        self.details = {media_path(path): row for path, row in self.file_report.items() if isinstance(row, dict)}
        self.inventory, _ = lossy_inventory()
        if self.inventory is None and not self.file_report:
            self.unavailable.add("lossy")
        self.report = library_checks.load_report()
        try:
            self.found = {row["path"]: (key, row) for key, row in listed_findings(config_file).items()}
        except UNREADABLE:
            self.found = {}
            self.unavailable.add("looking")
        if not self.report or "looking" in self.unavailable:
            self.unavailable.update(("transcode", "vinyl", "fine"))
        code, reviews = review_queue_response(config_file)
        self.reviews = defaultdict(list)
        for review in reviews["tracks"] if code == 200 else ():
            self.reviews[review["track_id"]].append(review["id"])
        if code != 200:
            self.unavailable.add("review")
        code, queue = audio_queue_response(config_file)
        self.work, self.active = defaultdict(list), active_tracks(queue.get("active"))
        for row in queue["tracks"] if code == 200 else ():
            self.work[row["track_id"]].append(row)
        _, upgradable = track_owners(config_file)
        self.upgradable = {(media_path(path), track_id) for path, track_id in upgradable}
        self.staged = {track_id for track_id, _, _ in staged_lossless_reviews(config_file)}
        self.can_request = snapshot_request_file() is not None
        self.editable = is_settings_database(config_file)
        self.review_refused = better_copies.review_refused(config_file)
        # The dashboard doesn't know the slskd settings, but the monitor saves this file once it uses them.
        self.has_soulseek = soulseek_queue.state_path().is_file()

    def is_lossy(self, path: Path) -> bool:
        if self.inventory is not None:
            return str(path) in self.inventory
        details = self.details.get(path, {})
        metadata = details.get("metadata")
        codec = metadata.get("codec") if isinstance(metadata, dict) else None
        kind = codec or details.get("format")
        return isinstance(kind, str) and kind.strip().casefold() in LOSSY_FORMATS

    def describe_file(self, path: Path) -> dict:
        details, known = self.details.get(path, {}), (self.inventory or {}).get(str(path), {})
        metadata = details.get("metadata") if isinstance(details.get("metadata"), dict) else {}
        lyrics = details.get("lyrics") if isinstance(details.get("lyrics"), list) else None
        key, finding = self.found.get(path, (None, None))
        return {
            "library_path": library_path(path), "format": details.get("format") or known.get("format") or path.suffix[1:].upper(),
            "lyrics": None if lyrics is None else [kind for kind in ("lrc", "txt") if kind in lyrics],
            "bitrate_bps": positive_int(metadata.get("bitrate_bps")), "lossy": self.is_lossy(path), "has_details": bool(details),
            "warnings": [warning["text"] for warning in finding["warnings"]] if finding else [],
            "spectrum_url": f"/api/possible-transcodes/{key}/spectrum" if key and library_checks.spectrum_file(key) else None,
        }

    def judge(self, row: dict) -> None:
        """Add what is known about the row's files, and what can be done about them now."""
        track_id, actions, reason = row["track_id"], set(), None
        waiting = track_id in self.staged
        row["findings"], row["searches"], row["cutoff_hz"], row["queued"] = [], [], None, False
        for path in row["paths"]:
            _, finding = self.found.get(path, (None, None))
            looking = finding is not None and finding["status"] == "looking" and finding["track_id"] == track_id
            lossy = self.is_lossy(path)
            if lossy:
                row["flags"].add("lossy")
            if finding is not None:
                status = finding["status"]
                if status == "fine":
                    row["flags"].add("fine")
                else:
                    row["flags"].update(warning["code"] for warning in finding["warnings"] if warning["code"] in ("transcode", "vinyl"))
                    row["cutoff_hz"] = min(filter(None, (row["cutoff_hz"], finding.get("cutoff_hz"))), default=None)
                if looking:
                    row["flags"].add("looking")
                reason = finding["reason"] or ("shared_file" if status == "looking" and not looking else None) or reason
                if self.editable and not waiting:
                    offered = {"open": {"look", "fine"}, "unavailable": {"fine"}, "fine": {"undo"}}.get(status, set())
                    if looking:
                        offered = {"stop"}
                    elif track_id is None:
                        offered = offered - {"look"}
                    if offered:
                        row["findings"].append(self.found[path][0])
                        actions |= offered
            if track_id is None or not (lossy or looking) or waiting:
                reason = "no_playlist" if lossy and not row["playlists"] else reason
                continue
            if (path, track_id) not in self.upgradable:
                reason = "no_playlist"
            elif has_pending_replacement(path):
                reason = "replacement"
            elif self.can_request and not (looking and finding["reason"]):
                request = upgrade_retry_file(track_id, library_copy_id(path))
                if request_pending(request):
                    row["queued"] = True
                else:
                    actions.add("search")
                    row["searches"].append(request)
                    if looking and self.review_refused:
                        actions.add("again")
                if lossy and self.editable and self.has_soulseek:
                    actions.add("names")
                    row["names_url"] = f"/api/tracks/{track_id}/names/{library_copy_id(path)}"
        row["review_ids"] = self.reviews.get(track_id, []) if track_id else []
        if row["review_ids"]:
            row["flags"].add("review")
        if TRACK_ID.fullmatch(track_id or "") and row["status"] in ("resolved", "incorrect", "mixed"):
            actions.add("report")
        row["reason"], row["actions"] = reason, actions

    def current_work(self, row: dict) -> dict | None:
        """Return the one thing that BeetList does or plans for this track, within the playlists in view."""
        scope = {playlist["id"] for playlist in row["playlists"]}
        jobs = [job for job in self.work.get(row["track_id"], ()) if row["track_id"]
                and (job["kind"] == "upgrade" or scope & {ref["id"] for ref in job["playlist_refs"]})]
        activity = self.active.get(row["track_id"])
        if activity:
            return {"kind": APPLYING.get(activity, activity), "status": "active", "activity": activity}
        if not jobs:
            return None
        order = {status: number for number, status in enumerate(WORK_ORDER)}
        job = min(jobs, key=lambda job: ("soulseek" not in job, order.get(job["status"], len(order))))
        return {name: job[name] for name in WORK_FIELDS if name in job}


def track_rows(config_file: Path, playlist: str = "") -> tuple[list[dict], Library, bool]:
    library = Library(config_file)
    rows, available = playlist_rows(config_file, playlist, library.file_report)
    if not playlist:
        rows.extend(file_rows({path for row in rows for path in row["paths"]}, library.inventory or {}, library.found))
    for row in rows:
        library.judge(row)
    return rows, library, available


def matches(row: dict, terms: list[str], artist: list[str], album: list[str], file_format: str, library: Library) -> bool:
    if artist and not any(all(term in name for term in artist) for name in map(search_text, row["artists"])):
        return False
    if album and not all(term in search_text(row["album"]) for term in album):
        return False
    if file_format and not any(library.describe_file(path)["format"].casefold() == file_format for path in row["paths"]):
        return False
    text = search_text(" ".join((row["title"], *row["artists"], row["album"]))) if terms else ""
    return all(term in text for term in terms)


def sort_key(sort: str, library: Library):
    def title(row: dict) -> tuple:
        return search_text(row["title"]), search_text(" ".join(row["artists"])), row["id"]

    def quality(row: dict) -> tuple:
        if "lossy" in row["flags"]:
            rates = [library.describe_file(path)["bitrate_bps"] for path in row["paths"] if library.is_lossy(path)]
            return 0, min(filter(None, rates), default=math.inf), title(row)
        if "transcode" in row["flags"]:
            return 1, row["cutoff_hz"] or math.inf, title(row)
        return 2 if "vinyl" in row["flags"] else 3, 0, title(row)

    return {
        "title": title, "quality": quality, "playlist": lambda row: row["position"],
        "artist": lambda row: (search_text(" ".join(row["artists"])), search_text(row["album"]), title(row)),
    }[sort]


def add_missing_details(config_file: Path, rows: list[dict]) -> None:
    """Add failed attempts, the next retry and the fallback link to the missing tracks on a page."""
    reports = {}
    for row in rows:
        for playlist in row["missing_in"]:
            if playlist not in reports:
                code, report = missing_tracks_response(config_file, playlist)
                paused = "disabled" if report.get("disabled") else "library_only" if report.get("library_only") else None
                reports[playlist] = {track["track_id"]: (track, paused) for track in report.get("tracks", []) if "track_id" in track} \
                    if code == 200 else {}
            track, paused = reports[playlist].get(row["track_id"], (None, None))
            if track is None:
                continue
            retry, known = track["retry"], row.get("missing")
            # The playlist that tries next decides what the row says.
            if known is None or (known["paused"] and not paused) or (not paused and retry and known["retry"] and (
                    (retry.get("next_retry_after") or "") < (known["retry"].get("next_retry_after") or ""))):
                row["missing"] = {"retry": retry, "paused": paused, "download_attempt": track.get("download_attempt")}
            if "fallback_source" in track and "fallback_source" not in row:
                row.update(fallback_source=track["fallback_source"], fallback_playlist_id=playlist)
                row["actions"].add("source")


def public_rows(rows: list[dict], library: Library) -> list[dict]:
    add_missing_details(library.config_file, rows)
    return [{
        **{name: row[name] for name in ("id", "track_id", "title", "artists", "album", "position", "status", "playlists", "reported_in",
                                        "review_ids", "reason")},
        "flags": [name for name in FILTERS if name in row["flags"]],
        "files": [library.describe_file(path) for path in row["paths"]],
        "work": library.current_work(row),
        "actions": [name for name in ACTIONS if name in row["actions"]],
        **{name: row[name] for name in ("missing", "fallback_source", "fallback_playlist_id", "names_url") if name in row},
    } for row in rows]


def manager_response(config_file: Path, params: Mapping[str, str]) -> tuple[int, dict]:
    show, sort, playlist = params.get("show", ""), params.get("sort", "title"), params.get("playlist", "")
    offset, limit, wanted = params.get("offset", "0"), params.get("limit", "50"), params.get("ids")
    texts = [params.get(name, "") for name in ("q", "artist", "album")]
    file_format = params.get("format", "").strip().removeprefix(".").casefold()
    ids = wanted.split(",") if wanted else []
    if (show and show not in FILTERS or sort not in SORTS or limit not in TRACK_PAGE_SIZES or not re.fullmatch(r"[0-9]{1,9}", offset)
            or any(len(text) > 160 for text in texts) or len(file_format) > 16 or not file_format.isprintable()
            or playlist and not re.fullmatch(r"[A-Za-z0-9_-]+", playlist) or len(ids) > 100):
        return 400, {"error": "Invalid track search"}
    try:
        if playlist and all(configured_playlist_id(entry) != playlist for entry in load_playlists(config_file)):
            return 404, {"error": "Playlist not found"}
        rows, library, available = track_rows(config_file, playlist)
        known = {row["id"]: row for row in rows}
        terms, artist, album = (search_text(text).split() for text in texts)
        rows = [row for row in rows if matches(row, terms, artist, album, file_format, library)]
        counts = {"all": len(rows), **{name: None if name in library.unavailable else sum(name in row["flags"] for row in rows)
                                       for name in FILTERS}}
        rows = sorted((row for row in rows if not show or show in row["flags"]),
                      key=sort_key("title" if sort == "playlist" and not playlist else sort, library))
        if params.get("ids_only") == "1":
            offered = {row["id"]: [name for name in BULK_ACTIONS if name in row["actions"]] for row in rows}
            return 200, {"actions": {key: names for key, names in offered.items() if names}, "total": len(rows)}
        start = int(offset)
        # The page asks for the rows that it shows, even if they no longer fit the filter.
        listed = [known[key] for key in ids if key in known] if ids else rows[start:start + int(limit)]
        return 200, {
            "available": available, "total": len(rows), "page_size": int(limit), "counts": counts,
            "tracks": public_rows(listed, library),
            "library_check": {"enabled": library_checks.is_enabled(config_file), **{
                name: library.report.get(name) for name in ("checked", "total", "complete")}},
        }
    except UNREADABLE:
        return 503, {"error": "The track list is unavailable"}


def manager_action(config_file: Path, action: object, ids: object) -> tuple[int, dict]:
    """Do one thing for several rows. Every row is judged again, because it can have changed since the page showed it."""
    if (not isinstance(action, str) or action != "search" and action not in DECISIONS or not isinstance(ids, list) or not 0 < len(ids) <= MAX_DECISIONS
            or any(not isinstance(key, str) for key in ids) or action == "search" and len(ids) > MAX_SEARCHES):
        return 400, {"error": "Invalid request."}
    if action == "search" and snapshot_request_file() is None:
        return 503, {"error": "The monitor can't be asked to search."}
    try:
        ids = list(dict.fromkeys(ids))
        known = {row["id"]: row for row in track_rows(config_file)[0]}
        fitting, skipped = [], {}
        for key in ids:
            row = known.get(key)
            if row is not None and action in row["actions"]:
                fitting.append(row)
                continue
            skipped[key] = "changed" if row is None else row["reason"] or (
                "review" if row["review_ids"] else "queued" if row["queued"] else "changed")
        if action == "search":
            for row in fitting:
                for request in row["searches"]:
                    request_snapshot(request)
        elif fitting:
            decide(config_file, DECISIONS[action], [finding for row in fitting for finding in row["findings"]])
        rows, library, _ = track_rows(config_file)
        known = {row["id"]: row for row in rows}
        return 200, {"done": len(fitting), "skipped": skipped,
                     "tracks": public_rows([known[key] for key in ids if key in known], library)}
    except UNREADABLE:
        return 503, {"error": "Could not save the change."}
