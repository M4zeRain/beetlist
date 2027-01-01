"""Join the saved playlists, quality checks, reviews and searches into one list of tracks."""

import math
import os
import re
import sqlite3
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
from copy import copy
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path

from yaml import YAMLError

import better_copies
import conversions
import download_sources
import file_choices
import kept_songs
import library_checks
import own_music_upload
import song_deletion
import song_edits
import soulseek_queue
import track_trash
import trash_requests
from audio_quality import LOSSLESS_FORMATS, LOSSY_FORMATS
from audio_queue import audio_queue_response
from fallback_reviews import TRACK_ID
from notices import unseen_tracks
from orphan_settings import load_trash_retention, protect_kept_songs, trash_is_managed
from own_songs import playlist_version
from playlist_config import configured_playlist_id, is_settings_database, load_playlists
from possible_transcodes import MAX_DECISIONS, decide, listed_findings, track_owners
from quality_goals import Goals, load_goals
from runtime_paths import MEDIA_DIR
from snapshot_requests import request_pending, request_snapshot, snapshot_request_file, upgrade_retry_file
from state_store import library_songs_file, load_library_songs, load_orphan_report, load_playlist_state, load_track_file_report
from status_api import (
    TRACK_PAGE_SIZES, lossy_inventory, missing_tracks_response, positive_int, review_queue_response,
    saved_text, saved_track_rows, search_text, track_identity,
)
from track_filters import GROUPS, TAG_FIELDS, read_choices, read_playlists, sort_out
from track_replacements import has_pending_replacement, library_copy_id, reported_library_copies
from upgrade_review import staged_lossless_reviews


# What the page shows on a row. The filters are in track_filters.py.
FLAGS = ("missing", "incorrect", "lossy", "transcode", "vinyl", "looking", "review", "fine", "convertible", "added", "unused", "leaving", "trash")
SORTS = ("title", "artist", "added", "quality", "largest", "smallest", "longest", "shortest", "playlist", "leaving")
TRASH_FILTERS = {"format", "reason"}
# What the library check can suspect.
SUSPICIONS = ("transcode", "vinyl")
ACTIONS = ("look", "fine", "stop", "usual", "undo", "search", "again", "convert", "names", "own_file", "report", "source", "add", "move", "remove", "keep", "restore", "erase",
           "edit", "delete")
DECISIONS = {"look": "look", "fine": "fine", "stop": "reset", "undo": "reset", "again": "again"}
# The same for a lossy file. Usual ends a choice too, but BeetList goes on looking, because the settings say so.
CHOICES = {"look": "look", "fine": "fine", "stop": None, "usual": None, "undo": None}
SEARCHES = ("look", "search", "again")
SHOWN_DELETIONS = 5
BULK_ACTIONS = ("look", "fine", "stop", "search", "convert", "keep", "restore", "erase", "add", "edit", "delete")
# What can be done with the files in the trash.
TRASH_ACTIONS = ("restore", "erase")
# A file of the user can be better than what the library has for these tracks.
NEEDS_FILE = {"missing", "incorrect", "lossy", "transcode", "vinyl"}
# The monitor calls the last step of a job something else.
APPLYING = {"applying": "replacement", "applying_upgrade": "upgrade", "applying_import": "missing"}
# Manual searches go ahead of the automatic ones, so a long list would hold up the downloads.
MAX_SEARCHES = 10
UNREADABLE = (OSError, KeyError, TypeError, ValueError, AttributeError, sqlite3.Error, YAMLError)
# What to show when a track has several kinds of work, the most telling first.
WORK_ORDER = ("queued", "approved", "apply_wait", "failed", "staged", "next_pass", "retry_wait", "requires_sync", "no_source", "manual_only", "disabled")
WORK_FIELDS = ("kind", "status", "retry_at", "soulseek", "waits_for_providers", "waits_for_sync", "provider_outage", "apply_error")


def media_path(saved: str) -> Path:
    return Path(os.path.normpath(MEDIA_DIR / saved))


def library_path(path: Path) -> str | None:
    return path.relative_to(MEDIA_DIR).as_posix() if path.is_relative_to(MEDIA_DIR) else None


def playlist_rows(config_file: Path, playlists: Sequence[str], file_report: dict, songs: dict) -> tuple[list[dict], list[dict], bool, list[str]]:
    """Return one row for each saved track in scope, the operator's own songs, whether any playlist was saved, and what can't be read."""
    rows, own, available, unreadable = {}, [], False, []
    reports = reported_library_copies()
    for entry in load_playlists(config_file):
        identifier = configured_playlist_id(entry)
        if playlists and identifier not in playlists:
            continue
        try:
            state = load_playlist_state(identifier) or {}
        except (OSError, ValueError):
            state = None
        if not isinstance(state, dict):
            unreadable.append(entry["name"])
            continue
        saved = saved_track_rows(state, reports, file_report)
        if saved is None:
            continue
        available = True
        title = state.get("name")
        name = title if isinstance(title, str) and title.strip() else entry["name"]
        version = playlist_version(entry.get("local_entries", []), state, songs) if isinstance(state.get("tracks"), list) else []
        numbers = {song["position"]: song["number"] for song in version if "position" in song}
        own.extend(own_row(song, {"id": identifier, "name": name}) for song in version if "entry_id" in song)
        paths = defaultdict(list)
        resolved = state.get("resolved")
        for track in resolved if isinstance(resolved, list) else ():
            if isinstance(track, dict) and isinstance(track.get("title"), str) and isinstance(track.get("path"), str) and track["path"]:
                paths[track_identity(track)].append(media_path(track["path"]))
        for position, track in enumerate(saved, 1):
            track_id = track["track_id"]
            key = f"track:{track_id}" if track_id else f"entry:{identifier}:{position}"
            row = rows.setdefault(key, {
                "id": key, "track_id": track_id, "title": track["title"], "artists": track["artists"], "album": track["album"],
                "position": numbers.get(position, position) if len(playlists) == 1 else None, "status": track["status"], "playlists": [], "missing_in": [],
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
    return list(rows.values()), own, available, unreadable


def own_row(song: dict, playlist: dict) -> dict:
    """Return the row of a song that the operator added to this playlist."""
    return {
        "id": f"own:{song['entry_id']}", "track_id": None, "title": song["title"], "artists": song["artists"], "album": song["album"],
        "position": song["number"], "status": "added", "playlists": [{**playlist, "added": True}], "missing_in": [], "reported_in": [],
        "paths": [media_path(song["path"])] if song["path"] and not song["file_missing"] else [], "flags": {"added"},
        "entry_id": song["entry_id"], "file_missing": song["file_missing"], **({"waiting": True} if song.get("waiting") else {})}


def add_own_songs(rows: list[dict], own: list[dict]) -> None:
    """Name the playlists that the operator added a file to, on every row that shows this file."""
    users = defaultdict(list)
    for song in own:
        for path in song["paths"]:
            users[path].extend(song["playlists"])
    for row in rows:
        for playlist in (playlist for path in row["paths"] for playlist in users.get(path, ())):
            row["flags"].add("added")
            if all(known["id"] != playlist["id"] for known in row["playlists"]):
                row["playlists"].append(playlist)


def unlisted_own_songs(rows: list[dict], own: list[dict]) -> list[dict]:
    """Return one row for each own song that no row shows, because its file is gone or not in the library yet."""
    shown, songs = {path for row in rows for path in row["paths"]}, {}
    for song in own:
        if shown.issuperset(song["paths"]) and song["paths"]:
            continue
        key = tuple(song["paths"]) or (song["title"], tuple(song["artists"]), song["album"])
        if key in songs:
            songs[key]["playlists"].extend(song["playlists"])
        else:
            # The place belongs to one playlist, and here are several.
            songs[key] = {**{name: value for name, value in song.items() if name != "entry_id"}, "position": None, "playlists": [*song["playlists"]]}
    return list(songs.values())


def file_rows(owned: set[Path], inventory: dict, found: dict, songs: dict, leaving: dict) -> list[dict]:
    """Return the library's files that no source playlist uses."""
    loose = {media_path(song["path"]): song for song in songs.values()}
    loose |= {Path(path): {"title": row["title"], "artist": row["artist"]} for path, row in inventory.items() if Path(path) not in loose}
    loose |= {row["path"]: {name: saved_text(row.get(name)) for name in ("title", "artist")} for _, row in found.values() if row["path"] not in loose}
    loose |= {path: {"title": row["title"], "artist": ", ".join(row["artists"])} for path, row in leaving.items() if path not in loose}
    rows = []
    for path, names in loose.items():
        file = library_path(path)
        if path in owned or file is None:
            continue
        rows.append({
            "id": "file:" + sha256(file.encode()).hexdigest()[:24], "track_id": None, "title": names["title"] or path.stem,
            "artists": [names["artist"]] if names["artist"] else [], "album": names.get("album", ""), "position": None, "status": "library", "playlists": [],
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

    def __init__(self, config_file: Path, accounts: Path | None = None):
        self.config_file = config_file
        self.unavailable = set()
        self.file_report = self.read(load_track_file_report, {})
        self.songs = self.read(load_library_songs, {}, "unused")
        if not library_songs_file().is_file():
            self.unavailable.add("unused")
        self.song_ids = {media_path(song["path"]): beets_id for beets_id, song in self.songs.items()}
        self.added = {path: self.songs[beets_id].get("added") for path, beets_id in self.song_ids.items()}
        self.details = {media_path(path): row for path, row in self.file_report.items() if isinstance(row, dict)}
        self.inventory, _ = lossy_inventory()
        if self.inventory is None and not self.file_report:
            self.unavailable.add("lossy")
        self.report = self.read(library_checks.load_report, {})
        findings = self.read(lambda: listed_findings(config_file), {}, "looking")
        self.found = {row["path"]: (key, row) for key, row in findings.items()}
        if not self.report or "looking" in self.unavailable:
            self.unavailable.update(("transcode", "vinyl"))
        # Without any library check, only lossy files can be marked as fine. A damaged report hides the others.
        if "looking" in self.unavailable or not self.report and library_checks.report_path().exists():
            self.unavailable.add("fine")
        code, reviews = self.read(lambda: review_queue_response(config_file), (503, {}))
        self.reviews = defaultdict(list)
        for review in reviews["tracks"] if code == 200 else ():
            self.reviews[review["track_id"]].append(review["id"])
        if code != 200:
            self.unavailable.add("review")
        code, queue = self.read(lambda: audio_queue_response(config_file), (503, {}))
        self.work, self.active = defaultdict(list), active_tracks(queue.get("active"))
        for row in queue["tracks"] if code == 200 else ():
            if isinstance(row.get("track_id"), str) and {"kind", "status", "playlist_refs"} <= row.keys():
                self.work[row["track_id"]].append(row)
        owners, upgradable = self.read(lambda: track_owners(config_file), (None, None))
        staged = self.read(lambda: {track_id: path for track_id, path, _ in staged_lossless_reviews(config_file)}, None)
        # Another track can use the same file, so nothing may change a file while its tracks aren't known.
        self.known = owners is not None and staged is not None
        self.owners = {media_path(path): users for path, users in (owners or {}).items()}
        self.upgradable = {(media_path(path), track_id) for path, track_id in upgradable or ()}
        # A track has one search at a time, whichever of its files it is for. One that can't run gives way to another.
        self.searched = {row["track_id"]: row["path"] for row in findings.values()
                         if row["status"] == "looking" and (row["path"], row["track_id"]) in self.upgradable}
        self.staged = staged or {}
        self.reviewed = {path: track_id for track_id, path in self.staged.items()}
        upgrades = self.read(lambda: download_sources.usable(config_file, "upgrade"), ())
        self.upgrade_sources, self.can_look = upgrades, bool(upgrades)
        # Without a choice, BeetList then looks for a better copy of every lossy file.
        self.automatic = self.can_look and self.read(lambda: download_sources.reported_settings(config_file).upgrades, "ask") == "automatic"
        self.can_request = self.known and self.can_look and snapshot_request_file() is not None
        self.editable = self.known and is_settings_database(config_file)
        self.can_add = is_settings_database(config_file) and snapshot_request_file() is not None
        self.can_upload = own_music_upload.is_enabled()
        self.can_delete = self.known and snapshot_request_file() is not None
        self.deletions = self.read(song_deletion.saved_requests, {})
        self.edits = self.read(song_edits.saved_requests, {}) if snapshot_request_file() is not None else None
        self.choices = {beets_id: song["choice"] for beets_id, song in self.songs.items() if song.get("choice") in file_choices.CHOICES}
        # The monitor saves a choice a little later.
        self.choices.update({beets_id: choice for beets_id, (path, choice) in self.read(file_choices.requested, {}).items() if self.song_ids.get(path) == beets_id})
        self.goals = self.read(lambda: load_goals(config_file), Goals())
        self.conversions = self.read(conversions.saved_requests, {})
        self.unfinished = self.read(song_deletion.files_of_unfinished_changes, None)
        self.can_delete = self.can_delete and self.unfinished is not None
        # The folder of the accounts holds the dismissed notices.
        self.unseen = self.read(lambda: unseen_tracks(config_file, accounts), set()) if accounts else set()
        self.trash_report = self.read(load_orphan_report, None, "leaving", "trash")
        self.trash_requests = self.read(trash_requests.saved_requests, {}) if snapshot_request_file() is not None else None
        # The monitor marks a song that the user keeps a little later.
        keeping = self.read(lambda: {media_path(path) for path in kept_songs.requested().values()}, set())
        self.leaving = {path: row for file, row in track_trash.leaving_songs(self.trash_report).items() if (path := media_path(file)) not in keeping}
        self.review_refused = better_copies.review_refused(config_file)
        # The dashboard doesn't know the slskd settings, but the monitor saves this file once it uses them.
        self.has_soulseek = "soulseek" in upgrades and soulseek_queue.state_path().is_file()

    def read(self, source: Callable, fallback: object, *filters: str):
        """Read one source. A damaged one only takes its own filters away."""
        try:
            return source()
        except UNREADABLE:
            self.unavailable.update(filters)
            return fallback

    def is_lossy(self, path: Path) -> bool:
        if self.inventory is not None:
            return str(path) in self.inventory
        details = self.details.get(path, {})
        metadata = details.get("metadata")
        codec = metadata.get("codec") if isinstance(metadata, dict) else None
        kind = codec or details.get("format")
        return isinstance(kind, str) and kind.strip().casefold() in LOSSY_FORMATS

    def is_lossless(self, path: Path) -> bool:
        """Return whether the format is known to be lossless. Without any report about the files, that isn't known."""
        kind = saved_text(self.metadata(path).get("codec")) or self.file_format(path)
        return (self.inventory is not None or path in self.details) and not self.is_lossy(path) and kind.strip().casefold() in LOSSLESS_FORMATS

    def metadata(self, path: Path) -> dict:
        saved = self.details.get(path, {}).get("metadata")
        return saved if isinstance(saved, dict) else {}

    def size(self, path: Path) -> int | None:
        return positive_int(self.details.get(path, {}).get("size_bytes"))

    def seconds(self, path: Path) -> float | None:
        length = self.metadata(path).get("duration_seconds")
        return length if type(length) in (int, float) and length > 0 else None

    def file_format(self, path: Path) -> str:
        known = (self.inventory or {}).get(str(path), {})
        return saved_text(self.details.get(path, {}).get("format")) or known.get("format") or path.suffix[1:].upper()

    def add_facts(self, row: dict) -> None:
        """Save what the filters need to know about each file of the row. A track without a file has facts too."""
        whole = {"library": row["flags"] & set(GROUPS["library"])}
        status = row["flags"] & {"missing", "incorrect", "review"}
        row["facts"] = []
        for path in row["paths"]:
            details, metadata, judged = self.details.get(path, {}), self.metadata(path), row["judged"][path]
            quality = judged["quality"] | ({"convertible"} if path in row["converts"].values() else set())
            lyrics = bool(details.get("lyrics") or metadata.get("lyrics")) if details.get("lyrics") or "lyrics" in metadata else None
            cover, tags = metadata.get("artwork"), metadata.get("tags")
            row["facts"].append({
                **whole, "status": status | judged["status"], "quality": quality, "format": {self.file_format(path).upper()},
                "lyrics": None if lyrics is None else {"yes" if lyrics else "no"},
                "cover": None if "artwork" not in metadata else {"none": {"missing"}, "thumbnail": {"thumbnail"}}.get(cover, set()),
                "lacks": {name for name in TAG_FIELDS if name not in tags} if isinstance(tags, dict) else None,
            })
        if not row["paths"]:
            row["facts"].append({**whole, "status": status})

    def describe_file(self, path: Path) -> dict:
        details, metadata = self.details.get(path, {}), self.metadata(path)
        lyrics = details.get("lyrics") if isinstance(details.get("lyrics"), list) else None
        key, finding = self.found.get(path, (None, None))
        return {
            "library_path": library_path(path), "format": self.file_format(path),
            "lyrics": None if lyrics is None else [kind for kind in ("lrc", "txt") if kind in lyrics],
            # Without an answer, BeetList hasn't looked into the file yet.
            "lyrics_inside": bool(metadata["lyrics"]) if "lyrics" in metadata else None,
            "bitrate_bps": positive_int(metadata.get("bitrate_bps")), "lossy": self.is_lossy(path), "has_details": bool(details),
            "size_bytes": self.size(path), "seconds": self.seconds(path),
            "warnings": [warning["text"] for warning in finding["warnings"]] if finding else [],
            "spectrum_url": f"/api/possible-transcodes/{key}/spectrum" if key and library_checks.spectrum_file(key) else None,
        }

    def stays_lossy(self, path: Path, choice: str | None) -> bool:
        """Return whether a lossy file stays because of its playlists. What the user chose for the file itself goes first."""
        return choice is None and path in self.goals.lossy_files

    def judge_choice(self, row: dict, path: Path, choice: str | None) -> set[str]:
        """Return what the user can choose for a lossy file. A FLAC gets the same choices from the library check's finding."""
        track_id, beets_id = row["track_id"], self.song_ids.get(path)
        if (beets_id is None or not self.known or snapshot_request_file() is None or track_id in self.staged
                or self.reviewed.get(path, track_id) != track_id):
            return set()
        # The file can get another name while its metadata changes.
        edit = (self.edits or {}).get(beets_id)
        if edit is not None and not edit.get("failed"):
            return set()
        if choice == "fine":
            return {"undo"}
        if choice == "look":
            own = self.songs[beets_id].get("own")
            goes_on = self.automatic and path not in self.goals.lossy_files and (path, track_id) in self.upgradable and (own is None or own["upgrades"])
            return {"fine", "usual" if goes_on else "stop"}
        possible = self.can_look_for(track_id) and (path, track_id) in self.upgradable and TRACK_ID.fullmatch(track_id or "") and not has_pending_replacement(path)
        offered = {"look", "fine"} if possible else {"fine"}
        return offered - {"fine"} if self.stays_lossy(path, choice) else offered

    def can_look_for(self, track_id: str | None) -> bool:
        """Whether a source for upgrades can find this song."""
        return bool(download_sources.for_song(self.upgrade_sources, track_id))

    def judge(self, row: dict) -> None:
        """Add what is known about the row's files, and what can be done about them now."""
        track_id, actions, reason = row["track_id"], set(), None
        waiting = track_id in self.staged
        # Each action has its own files, because the files of one track can differ.
        row["findings"], row["searches"], row["cutoff_hz"], row["queued"] = defaultdict(list), [], None, False
        row["judged"], row["choices"] = {}, defaultdict(dict)
        for path in row["paths"]:
            key, finding = self.found.get(path, (None, None))
            searched = finding is not None and finding["status"] == "looking"
            looking = searched and finding["track_id"] == track_id
            # The track of this search left the playlists, so whoever has the file now can stop it.
            left_over = searched and self.known and finding["track_id"] not in self.owners.get(path, ())
            lossy = self.is_lossy(path)
            # What the filters know about this file, whatever the other files of the row are.
            judged = row["judged"][path] = {"status": set(), "quality": {"lossy"} if lossy else {"lossless"} if self.is_lossless(path) else set()}
            if lossy:
                choice = self.choices.get(self.song_ids.get(path))
                if self.stays_lossy(path, choice):
                    judged["status"].add("by_playlist")
                    row["flags"].add("fine")
                    row["stays_lossy"] = sorted({*row.get("stays_lossy", ()), *self.goals.names[path]})
                else:
                    judged["status"].add({"fine": "fine", "look": "looking"}.get(choice, "undecided"))
                    row["flags"].update({"fine": ("fine",), "look": ("lossy", "looking")}.get(choice, ("lossy",)))
                offered = self.judge_choice(row, path, choice)
                for name in offered:
                    row["choices"][name][self.song_ids[path]] = path
                actions |= offered
                lossy = choice != "fine"
            if finding is not None:
                status = finding["status"]
                suspected = {warning["code"] for warning in finding["warnings"] if warning["code"] in SUSPICIONS}
                judged["quality"] |= suspected
                if searched:
                    judged["status"] = judged["status"] - {"undecided"} | {"looking"}
                elif status == "fine" or suspected and not lossy:
                    judged["status"].add("fine" if status == "fine" else "undecided")
                if status == "fine":
                    row["flags"].add("fine")
                else:
                    row["flags"].update(suspected)
                if suspected:
                    row["cutoff_hz"] = min(filter(None, (row["cutoff_hz"], finding.get("cutoff_hz"))), default=None)
                if looking or left_over:
                    row["flags"].add("looking")
                elsewhere = status == "open" and self.searched.get(track_id, path) != path
                reason = ("old_search" if left_over else finding["reason"] or (
                    "shared_search" if searched and not looking else "other_copy" if elsewhere else None)) or reason
                if self.editable and not waiting:
                    offered = {"open": {"look", "fine"}, "unavailable": {"fine"}, "fine": {"undo"}}.get(status, set())
                    if looking or left_over:
                        offered = {"stop", "fine"} if looking and finding["warnings"] else {"stop"}
                    elif (not self.can_look_for(track_id) or (path, track_id) not in self.upgradable or not TRACK_ID.fullmatch(track_id or "")
                          or elsewhere or row["findings"]["look"] or self.reviewed.get(path, track_id) != track_id):
                        offered = offered - {"look"}
                    for name in offered:
                        row["findings"][name].append(key)
                    actions |= offered
            if self.reviewed.get(path, track_id) != track_id:
                reason = "shared_review"
                continue
            if track_id is None or not (lossy or looking) or waiting:
                if lossy and not row["playlists"]:
                    reason = "no_playlist" if self.known else "unreadable"
                continue
            if not self.known:
                reason = "unreadable"
            elif (path, track_id) not in self.upgradable:
                reason = "no_playlist"
            elif has_pending_replacement(path):
                reason = "replacement"
            elif self.can_request and self.can_look_for(track_id) and not (looking and finding["reason"]):
                request = upgrade_retry_file(track_id, library_copy_id(path))
                if request is None:
                    continue
                if request_pending(request):
                    row["queued"] = True
                else:
                    actions.add("search")
                    row["searches"].append(request)
                    if looking and self.review_refused:
                        actions.add("again")
                        row["findings"]["again"].append(key)
                if lossy and self.editable and self.has_soulseek:
                    actions.add("names")
                    row["names_url"] = f"/api/tracks/{track_id}/names/{library_copy_id(path)}"
        if "looking" in row["flags"] and not self.can_look_for(track_id):
            reason = reason or "no_source"
        row["added"] = max((added for path in row["paths"] if type(added := self.added.get(path)) is int), default=None)
        row["new"] = "missing" in row["flags"] and f"track:{track_id}" in self.unseen or any(
            f"file:{self.found[path][0]}" in self.unseen for path in row["paths"] if path in self.found)
        others = {other: song for path in row["paths"] for other, song in self.owners.get(path, {}).items() if other != track_id}
        row["shared_with"] = [{"title": saved_text(song.get("title")), "artists": song.get("artists") or [], "album": saved_text(song.get("album")),
                               "playlists": song["playlists"]} for song in others.values()]
        row["review_ids"] = self.reviews.get(track_id, []) if track_id else []
        if row["review_ids"]:
            row["flags"].add("review")
        if TRACK_ID.fullmatch(track_id or "") and row["status"] in ("resolved", "incorrect", "mixed"):
            actions.add("report")
        if self.can_upload and TRACK_ID.fullmatch(track_id or "") and row["flags"] & NEEDS_FILE:
            actions.add("own_file")
        row["song_id"] = next((self.song_ids[path] for path in row["paths"] if path in self.song_ids), None)
        if self.can_add:
            if row["song_id"] is not None:
                actions.add("add")
            if "entry_id" in row:
                actions |= {"move", "remove"}
        for path in row["paths"]:
            beets_id = self.song_ids.get(path)
            own = self.songs[beets_id].get("own") if beets_id is not None else None
            if own is not None and self.is_lossy(path) and self.choices.get(beets_id) is None and "stays_lossy" not in row:
                # Upgrades are found by the playlist track, so BeetList can't look for other songs.
                row["own"] = {"upgrades": own["upgrades"] if TRACK_ID.fullmatch(track_id or "") else None}
        self.judge_edit(row, actions)
        self.judge_conversion(row, actions)
        if "leaving" in row["flags"] and row["song_id"] is not None and snapshot_request_file() is not None and row.get("edit") != "editing":
            actions.add("keep")
        self.judge_deletion(row, actions)
        self.add_facts(row)
        row["reason"], row["actions"] = reason, actions
        deletion = self.deletions.get(row.get("deletes"))
        # beets can give the number of a deleted song to a new one.
        if deletion is not None and not row["playlists"] and media_path(deletion["path"]) in row["paths"]:
            row["reason"] = "delete_failed" if deletion.get("failed") else "deleting"
            if not deletion.get("failed"):
                row["actions"] = set()

    def judge_edit(self, row: dict, actions: set[str]) -> None:
        """Say how the last change of the metadata went. With several files, each one is edited in its details."""
        if self.edits is None or row["song_id"] is None:
            return
        for path in row["paths"]:
            request = self.edits.get(self.song_ids.get(path))
            if request is not None and ("from" in request or media_path(request["path"]) == path):
                row["edit"] = request.get("failed") or "editing"
        if len(row["paths"]) == 1 and row.get("edit") != "editing":
            actions.add("edit")

    def judge_conversion(self, row: dict, actions: set[str]) -> None:
        """Offer Opus for the FLACs that only lossy playlists use, unless something else needs such a file as it is."""
        row["converts"] = {}
        for path in row["paths"]:
            beets_id = self.song_ids.get(path)
            request = self.conversions.get(beets_id)
            if request is not None and media_path(request["path"]) == path:
                row["conversion"] = request.get("failed") or "waiting"
                if not request.get("failed"):
                    actions.discard("edit")
                    continue
            finding = self.found.get(path, (None, None))[1]
            if (beets_id is None or path.suffix != ".flac" or self.is_lossy(path) or path not in self.goals.lossy_files or not self.known
                    or self.unfinished is None or snapshot_request_file() is None or path in self.unfinished or path in self.reviewed
                    or finding is not None and finding["status"] == "looking" or row.get("edit") == "editing" or has_pending_replacement(path)):
                continue
            row["converts"][beets_id] = path
        if row["converts"]:
            row["flags"].add("convertible")
            actions.add("convert")
        elif row.get("conversion") != "waiting":
            # A failure only matters where the user can try again.
            row.pop("conversion", None)

    def judge_deletion(self, row: dict, actions: set[str]) -> None:
        """Only a song that no playlist uses can leave the library, and nothing may wait for its file."""
        if row["playlists"] or len(row["paths"]) != 1:
            return
        [path] = row["paths"]
        if path not in self.song_ids or path in self.owners:
            return
        row["deletes"] = self.song_ids[path]
        if self.can_delete and row.get("edit") != "editing" and path not in self.reviewed and path not in self.unfinished and not has_pending_replacement(path):
            actions.add("delete")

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


def track_rows(library: "Library", playlists: Sequence[str] = ()) -> tuple[list[dict], bool]:
    """Return the tracks of these playlists with only the files that they use, or every track and file without any."""
    rows, own, available, library.unreadable = playlist_rows(library.config_file, playlists, library.file_report, library.songs)
    if library.unreadable:
        library.unavailable.update(("missing", "incorrect", "added", "unused", "leaving"))
    if len(playlists) == 1:
        rows.extend(own)
    else:
        rows.extend(file_rows({path for row in rows for path in row["paths"]}, library.inventory or {}, library.found, library.songs, library.leaving))
        add_own_songs(rows, own)
        if playlists:
            rows = [row for row in rows if row["playlists"]] + unlisted_own_songs(rows, own)
        for row in rows:
            if not row["playlists"]:
                row["flags"].add("unused")
                # The saved report can be older than the playlists, and a playlist that can't be read could have the song.
                if not library.unreadable and (leaves := next((library.leaving[path] for path in row["paths"] if path in library.leaving), None)):
                    row["flags"].add("leaving")
                    row["leaves"] = {name: leaves[name] for name in ("at", "automatic")}
    for row in rows:
        library.judge(row)
    return rows, available


def matches(row: dict, terms: list[str], artist: list[str], album: list[str]) -> bool:
    if artist and not any(all(term in name for term in artist) for name in map(search_text, row["artists"])):
        return False
    if album and not all(term in search_text(row["album"]) for term in album):
        return False
    text = search_text(" ".join((row["title"], *row["artists"], row["album"]))) if terms else ""
    return all(term in text for term in terms)


def sort_key(sort: str, library: Library):
    """Return how to order the rows. A row that lacks the value comes last."""
    def title(row: dict) -> tuple:
        return search_text(row["title"]), search_text(" ".join(row["artists"])), row["id"]

    def number(row: dict, value: Callable, sign: int) -> tuple:
        known = [found for path in row.get("paths", ()) if (found := value(path)) is not None]
        if value == library.size and "trash" in row and row["trash"]["size_bytes"] is not None:
            known = [row["trash"]["size_bytes"]]
        return not known, sign * max(known, default=0), title(row)

    def quality(row: dict) -> tuple:
        # A file that is marked as fine is still not better than it is.
        kinds = set().union(*(judged["quality"] for judged in row.get("judged", {}).values()))
        if "lossy" in kinds:
            rates = [library.describe_file(path)["bitrate_bps"] for path in row["paths"] if library.is_lossy(path)]
            return 0, min(filter(None, rates), default=math.inf), title(row)
        if "transcode" in kinds:
            return 1, row["cutoff_hz"] or math.inf, title(row)
        return 2 if "vinyl" in kinds else 3, 0, title(row)

    def leaving(row: dict) -> tuple:
        ends = None if row.get("trash", {}).get("blocked") else row["trash"]["delete_at"] if "trash" in row else row.get("leaves", {}).get("at")
        return ends is None, ends or "", title(row)

    return {
        "title": title, "quality": quality, "leaving": leaving, "added": lambda row: (-(row["added"] or 0), title(row)), "playlist": lambda row: row["position"],
        "largest": lambda row: number(row, library.size, -1), "smallest": lambda row: number(row, library.size, 1),
        "longest": lambda row: number(row, library.seconds, -1), "shortest": lambda row: number(row, library.seconds, 1),
        "artist": lambda row: (search_text(" ".join(row["artists"])), search_text(row["album"]), title(row)),
    }[sort]


def next_try(missing: dict) -> tuple:
    """Order what each playlist says about a missing track by when it tries again. Without a wait that is the next check."""
    retry = missing["retry"]
    return bool(missing["paused"]), (retry or {}).get("next_retry_after") or "", retry is None


def add_missing_details(config_file: Path, rows: list[dict], goals: Goals) -> None:
    """Add failed attempts, the next retry and the fallback link to the missing tracks on a page."""
    reports = {}
    for row in rows:
        for playlist in row["missing_in"]:
            if playlist not in reports:
                code, report = missing_tracks_response(config_file, playlist, goals=goals)
                paused = next((name for name in ("disabled", "library_only", "no_source") if report.get(name)), None)
                reports[playlist] = {track["track_id"]: (track, paused) for track in report.get("tracks", []) if "track_id" in track} \
                    if code == 200 else {}
            track, paused = reports[playlist].get(row["track_id"], (None, None))
            if track is None:
                continue
            missing = {"retry": track["retry"], "paused": paused or ("no_source" if track.get("no_source") else None), "download_attempt": track.get("download_attempt")}
            if "missing" not in row or next_try(missing) < next_try(row["missing"]):
                row["missing"] = missing
            if "fallback_source" in track and "fallback_source" not in row:
                row.update(fallback_source=track["fallback_source"], fallback_playlist_id=playlist)
                row["actions"].add("source")
            if "names_url" in track and "names_url" not in row:
                row["names_url"] = track["names_url"]
                row["actions"].add("names")


def public_rows(rows: list[dict], library: Library) -> list[dict]:
    add_missing_details(library.config_file, rows, library.goals)
    return [{
        **{name: row[name] for name in ("id", "track_id", "title", "artists", "album", "position", "status", "playlists", "reported_in",
                                        "review_ids", "reason", "shared_with", "new")},
        "added": datetime.fromtimestamp(row["added"], timezone.utc).isoformat() if row["added"] else None,
        "flags": [name for name in FLAGS if name in row["flags"]],
        "files": [library.describe_file(path) for path in row["paths"]],
        "work": library.current_work(row),
        "actions": [name for name in ACTIONS if name in row["actions"]],
        **({"song_id": row["song_id"]} if {"add", "edit"} & row["actions"] else {}),
        **{name: row[name] for name in ("missing", "fallback_source", "fallback_playlist_id", "names_url", "entry_id", "file_missing", "waiting", "own", "stays_lossy", "edit", "conversion", "leaves", "trash") if name in row},
    } for row in rows]


def playlist_numbers(library: Library, playlists: Sequence[str], is_wanted: Callable[[dict], bool], chosen: dict[str, set[str]]) -> dict[str, int | None]:
    """Return how many tracks the list would have with each playlist alone. The files that count differ between playlists."""
    numbers = {}
    for playlist in playlists:
        # What can't be read about one playlist says nothing about the others.
        scoped = copy(library)
        scoped.unavailable = set()
        rows, _ = track_rows(scoped, (playlist,))
        numbers[playlist] = None if scoped.unreadable else len(sort_out(filter(is_wanted, rows), chosen)[0])
    return numbers


def public_numbers(numbers: dict[str, Counter], library: Library) -> dict[str, dict[str, int | None]]:
    """Return the number of each choice, None if its report can't be read, and nothing about what this installation can't have."""
    counts = {group: {value: None if value in library.unavailable else numbers[group][value] for value in values} for group, values in GROUPS.items()}
    if "lossy" in library.unavailable:
        counts["quality"]["lossless"] = counts["status"]["by_playlist"] = None
    if {"lossy", "looking", "fine"} & library.unavailable:
        counts["status"]["undecided"] = None
    if not library.goals.lossy_files and not library.goals.tracks:
        del counts["quality"]["convertible"], counts["status"]["by_playlist"]
    if library.trash_report is None and "trash" not in library.unavailable:
        del counts["library"]["leaving"]
    return counts


def format_numbers(rows: list[dict], numbers: Counter, chosen: dict[str, set[str]]) -> dict[str, int]:
    """Return the number of each format that these rows have. A chosen format stays in the list."""
    formats = {name for row in rows for facts in row["facts"] for name in facts.get("format") or ()} | chosen.get("format", set())
    return {name: numbers[name] for name in sorted(formats)}


def manager_response(config_file: Path, params: Mapping[str, str], accounts: Path | None = None) -> tuple[int, dict]:
    show, sort, playlists = params.get("show", ""), params.get("sort", "title"), read_playlists(params.get("playlist", ""))
    offset, limit, wanted = params.get("offset", "0"), params.get("limit", "50"), params.get("ids")
    texts = [params.get(name, "") for name in ("q", "artist", "album")]
    chosen = read_choices(params, track_trash.REASONS)
    ids = wanted.split(",") if wanted else []
    if (show not in ("", "trash") or chosen is None or playlists is None or sort not in SORTS or limit not in TRACK_PAGE_SIZES or not re.fullmatch(r"[0-9]{1,9}", offset)
            or any(len(text) > 160 for text in texts) or len(ids) > 100
            # The files in the trash are in no playlist, and little is known about them.
            or (playlists or not chosen.keys() <= TRASH_FILTERS if show == "trash" else "reason" in chosen)):
        return 400, {"error": "Invalid track search"}
    try:
        configured = [configured_playlist_id(entry) for entry in load_playlists(config_file)]
        if gone := [playlist for playlist in playlists if playlist not in configured]:
            return 404, {"error": "Playlist not found", "gone": gone}
        terms, artist, album = (search_text(text).split() for text in texts)

        def is_wanted(row: dict) -> bool:
            return (row["new"] or params.get("new") != "1") and matches(row, terms, artist, album)

        library = Library(config_file, accounts)
        rows, available = track_rows(library, playlists)
        trash = track_trash.trash_rows(library.trash_report, library.trash_requests)
        known = {row["id"]: row for row in (*rows, *trash)}
        in_library = {name: values for name, values in chosen.items() if name != "reason"}
        fitting, numbers, unread = sort_out(filter(is_wanted, rows), in_library)
        counts = {**public_numbers(numbers, library), "format": format_numbers(rows, numbers["format"], chosen)}
        details = {"unread": unread} if {"lyrics", "cover", "lacks"} & chosen.keys() else {}
        if params.get("ids_only") != "1" and not ids:
            counts["playlist"] = playlist_numbers(library, configured, is_wanted, in_library)
        # These files aren't part of the library, so they are only counted on their own, without what nobody knows about them.
        thrown, numbers, _ = sort_out([row for row in trash if matches(row, terms, artist, album)], {name: values for name, values in chosen.items() if name in TRASH_FILTERS})
        if library.trash_report is not None or "trash" in library.unavailable:
            counts["trash"] = None if "trash" in library.unavailable else sum(numbers["reason"].values())
        if show == "trash":
            sizes = [row["trash"]["size_bytes"] for row in thrown]
            counts |= {"format": format_numbers(trash, numbers["format"], chosen), "reason": {name: numbers["reason"][name] for name in track_trash.REASONS}}
            details = {"size_bytes": None if None in sizes else sum(sizes)}
        rows = thrown if show == "trash" else fitting
        rows.sort(key=sort_key("title" if sort == "playlist" and len(playlists) != 1 else sort, library))
        if params.get("ids_only") == "1":
            offered = {row["id"]: [name for name in BULK_ACTIONS if name in row["actions"]] for row in rows}
            return 200, {"actions": {key: names for key, names in offered.items() if names}, "total": len(rows),
                         "songs": {row["id"]: row["song_id"] for row in rows if {"add", "edit"} & row["actions"]},
                         **({"own": [row["id"] for row in rows if has_own_file(row, library)], "own_files": own_file_count(rows, library)} if "convertible" in chosen.get("quality", ()) else {})}
        start = int(offset)
        # The page asks for the rows that it shows, even if they no longer fit the filter.
        listed = [known[key] for key in ids if key in known] if ids else rows[start:start + int(limit)]
        # Files that were gone before the monitor could restore them, which the page would take for restored.
        lost = {f"trash:{key}" for key, request in trash_requests.saved_requests().items() if request.get("failed") == trash_requests.LOST} if ids else set()
        return 200, {
            "available": available, "lost": sorted(lost.intersection(ids)), "unreadable": library.unreadable, "total": len(rows), "page_size": int(limit), "counts": counts,
            "tracks": public_rows(listed, library), **details,
            "library_check": {"enabled": library_checks.is_enabled(config_file), "readable": library_checks.results_readable(), **{
                name: library.report.get(name) for name in ("checked", "total", "complete")}},
        }
    except UNREADABLE:
        return 503, {"error": "The track list is unavailable"}


def choose_files(action: str, rows: list[dict], library: Library) -> None:
    """Ask the monitor to save what the user chose for lossy files."""
    for row in rows:
        for beets_id, path in row["choices"].get(action, {}).items():
            file_choices.request_choice(beets_id, library.songs[beets_id]["path"], CHOICES[action])
            if action in ("fine", "stop"):
                for track_id in library.owners.get(path, {}):
                    if request := upgrade_retry_file(track_id, library_copy_id(path)):
                        request.unlink(missing_ok=True)
            # One search can start now. Many at once would hold up the downloads, so they wait for the automatic checks.
            elif action == "look" and len(rows) == 1 and (request := upgrade_retry_file(row["track_id"], library_copy_id(path))):
                request_snapshot(request)


def about_deletion(config_file: Path, rows: list[dict], library: Library) -> dict:
    """Return what the page tells the operator before songs are deleted."""
    sizes = [library.details.get(row["paths"][0], {}).get("size_bytes") for row in rows]
    return {
        "count": len(rows), "songs": [{name: row[name] for name in ("title", "artists", "album")} for row in rows[:SHOWN_DELETIONS]],
        "size_bytes": sum(sizes) if all(positive_int(size) is not None for size in sizes) else None,
        "trash": trash_is_managed(), "trash_days": load_trash_retention(config_file)["orphan_trash_days"],
    }


def has_own_file(row: dict, library: Library) -> bool:
    return any("own" in library.songs[beets_id] for beets_id in row["converts"])


def own_file_count(rows: list[dict], library: Library) -> int:
    return sum("own" in library.songs[beets_id] for beets_id in {beets_id for row in rows for beets_id in row["converts"]})


def about_conversion(config_file: Path, rows: list[dict], library: Library) -> dict:
    """Return what the page tells the operator before FLACs become Opus files. A file that several songs share counts once."""
    files = {path for row in rows for path in row["converts"].values()}
    shown = {path: row for row in reversed(rows) for path in row["converts"].values()}
    sizes, lengths = [library.size(path) for path in files], [library.seconds(path) for path in files]
    return {
        "count": len(files), "songs": [{name: row[name] for name in ("title", "artists", "album")} for row in list(shown.values())[::-1][:SHOWN_DELETIONS]],
        "size_bytes": None if None in sizes else sum(sizes), "copy_bytes": None if None in lengths else round(sum(lengths) * conversions.BITS_PER_SECOND / 8),
        "own": own_file_count(rows, library),
        "trash_days": load_trash_retention(config_file)["superseded_copy_days"],
    }


def question(action: str, rows: list[dict], *, shared: object, delete: object) -> dict | None:
    """Return what the page tells the operator before files leave the trash, or None once they said yes."""
    if action == "erase" and delete != "permanent":
        sizes = [row["trash"]["size_bytes"] for row in rows]
        return {"error": "Confirm that these files are deleted for good.", "erasing": {
            "count": len(rows), "songs": [{name: row[name] for name in ("title", "artists")} for row in rows[:SHOWN_DELETIONS]],
            "size_bytes": None if None in sizes else sum(sizes)}}
    imports = [row for row in rows if row["trash"]["restores"] == "import"] if action == "restore" else []
    if imports and shared is not True:
        return {"error": "Another file replaced these copies.", "restoring": {
            "count": len(rows), "imports": [{"title": row["title"], "artists": row["artists"], "replacement_file": row["trash"]["replacement_file"]} for row in imports]}}
    return None


def trash_action(config_file: Path, action: str, ids: list[str], accounts: Path | None, **choice) -> tuple[int, dict]:
    """Ask the monitor to restore files from the trash, or to delete them for good."""
    if snapshot_request_file() is None:
        return 503, {"error": f"The monitor can't be asked to {action} files."}

    def rows() -> tuple[dict[str, dict], Library]:
        library = Library(config_file, accounts)
        return {row["id"]: row for row in track_trash.trash_rows(library.trash_report, library.trash_requests)}, library

    known, _ = rows()
    fitting = [known[key] for key in ids if key in known and action in known[key]["actions"]]
    if fitting and (asks := question(action, fitting, **choice)):
        return 409, asks
    if action == "restore" and any(row["trash"]["restores"] == "library" for row in fitting):
        protect_kept_songs(config_file)
    for row in fitting:
        trash_requests.request(row["id"].removeprefix("trash:"), action, row["trash"])
    asked, (known, library) = {row["id"] for row in fitting}, rows()
    return 200, {"done": len(fitting), "skipped": {key: "changed" for key in ids if key not in asked},
                 "tracks": public_rows([known[key] for key in ids if key in known], library)}


def manager_action(config_file: Path, action: object, ids: object, playlist: object = "", *, shared: object = False,
                   delete: object = None, accounts: Path | None = None) -> tuple[int, dict]:
    """Do one thing for several rows, with only the files that the chosen playlists use.

    Every row is judged again, because it can have changed since the page showed it. A search for a file of several songs
    starts only once the operator knows about them, which the page says with shared. In the same way, songs are deleted only
    once the page says how with delete.
    """
    if (not isinstance(action, str) or action not in ("search", "delete", "keep", "usual", "convert", *TRASH_ACTIONS) and action not in DECISIONS or not isinstance(ids, list) or not 0 < len(ids) <= MAX_DECISIONS
            or any(not isinstance(key, str) for key in ids) or action == "search" and len(ids) > MAX_SEARCHES
            or (playlists := read_playlists(playlist)) is None
            or delete not in (None, "trash", "permanent")):
        return 400, {"error": "Invalid request."}
    if action in ("search", "delete") and snapshot_request_file() is None:
        return 503, {"error": f"The monitor can't be asked to {action}."}
    try:
        if action in SEARCHES and (reason := download_sources.refusal(config_file, "upgrade")):
            return 409, {"error": reason}
        ids = list(dict.fromkeys(ids))
        if action in TRASH_ACTIONS:
            return trash_action(config_file, action, ids, accounts, shared=shared, delete=delete)
        library = Library(config_file)
        rows, _ = track_rows(library, playlists)
        known = {row["id"]: row for row in rows}
        fitting, skipped = [], {}
        for key in ids:
            row = known.get(key)
            if row is not None and action in row["actions"]:
                fitting.append(row)
                continue
            skipped[key] = "changed" if row is None else "in_playlist" if action == "delete" and row["playlists"] else row["reason"] or (
                "review" if row["review_ids"] else "queued" if row["queued"] else "changed")
        # Songs that share a file also share its search, so the first one of them stands for all.
        chosen = {}
        for row in list(fitting) if action == "look" else ():
            if row["findings"]["look"] and not row["choices"]["look"] and chosen.keys() >= set(row["findings"]["look"]):
                fitting.remove(row)
                skipped[row["id"]] = "shared_search"
            for finding in row["findings"]["look"]:
                chosen.setdefault(finding, row["track_id"])
        asks = [row for row in fitting if row["shared_with"] and ("looking" not in row["flags"] or action == "fine")] if action in ("look", "fine", "search") else []
        if asks and shared is not True:
            return 409, {"error": "Other songs use this file too.", "shared": [
                {name: row[name] for name in ("title", "artists", "album", "shared_with")} for row in asks]}
        if action == "delete" and fitting:
            if delete is None:
                return 409, {"error": "Choose how to delete these songs.", "deletion": about_deletion(config_file, fitting, library)}
            if delete == "trash" and not trash_is_managed():
                return 409, {"error": "The trash isn't set up, so songs can only be deleted permanently."}
            # The monitor may only read the settings.
            better_copies.forget_files(config_file, {path for row in fitting for path in row["paths"]})
            for row in fitting:
                song_deletion.request_deletion(row["deletes"], library.songs[row["deletes"]], permanent=delete == "permanent")
        elif action == "convert" and fitting:
            if not trash_is_managed():
                return 409, {"error": "The trash isn't set up, so BeetList has no place to keep the originals."}
            if shared is not True:
                return 409, {"error": "The originals go to the trash.", "conversion": about_conversion(config_file, fitting, library)}
            for beets_id, path in {beets_id: path for row in fitting for beets_id, path in row["converts"].items()}.items():
                conversions.request_conversion(beets_id, str(path))
        elif action == "search":
            for row in fitting:
                for request in row["searches"]:
                    request_snapshot(request)
        elif action == "keep":
            protect_kept_songs(config_file)
            for row in fitting:
                kept_songs.request_keep(row["song_id"], library.songs[row["song_id"]]["path"])
        elif fitting:
            if findings := [finding for row in fitting for finding in row["findings"].get(action, ())]:
                decide(config_file, DECISIONS[action], findings, chosen)
            choose_files(action, fitting, library)
        library = Library(config_file, accounts)
        rows, _ = track_rows(library, playlists)
        known = {row["id"]: row for row in rows}
        return 200, {"done": len(fitting), "skipped": skipped,
                     "tracks": public_rows([known[key] for key in ids if key in known], library)}
    except UNREADABLE:
        return 503, {"error": "Could not save the change."}
