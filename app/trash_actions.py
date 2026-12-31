"""Bring files back from the trash, or delete them for good, when the user asks for it."""

import errno
import logging
import os
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE

from yaml import YAMLError

import library_checks
import orphan_status
import own_music
import own_music_archive
import song_deletion
import state_store
import trash_requests
from audio_formats import lyrics_sidecar_paths
from conversions import REASON as CONVERTED
from kept_songs import KEPT, mark_kept
from local_playlist_tracks import publish_library_songs
from orphan_maintenance import orphan_candidates
from orphan_status import forget_trash
from own_music_import import run_beets
from own_music_intake import building_folder, incoming_folder
from own_music_library import delete_rows, rows_of
from replacement_apply import COPY_PREFIX, apply_candidate, audio_digest, copy_audio, open_library
from runtime_paths import MEDIA_DIR, TRASH_DIR
from state_store import _write_json, reconciliation_lock
from track_ids import read_ids
from track_replacements import has_pending_replacement
from track_trash import iso
from trash_retention import delete_archive, managed_orphan


LOG = logging.getLogger(__name__)
# A long list takes a while, so other work gets its turn in between.
PASS_SECONDS = 30
FULL = (errno.ENOSPC, errno.EDQUOT)
FAILED = (OSError, sqlite3.Error, subprocess.SubprocessError, KeyError, TypeError, ValueError, RuntimeError, YAMLError)


class NotYet(Exception):
    """Something else has to be finished first."""


class Refused(ValueError):
    """The file can't be restored as it is. The page knows the code."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


def is_same_file(path: Path, digest: str) -> bool:
    return path.is_file() and not path.is_symlink() and audio_digest(path) == digest


def update(key: str, request: dict, **notes) -> dict:
    request = {**request, **notes}
    _write_json(trash_requests.request_file(key), request)
    return request


def discard(archive: Path, reason: str, **details) -> None:
    """Delete a file from the trash. Once the audio is gone, the regular check of the trash finishes the rest."""
    try:
        delete_archive(archive, reason, archive.parent.parent, **details)
    except FAILED:
        if archive.exists():
            raise
        LOG.warning("%s is gone, but its record in the trash couldn't be cleaned up yet", archive.name, exc_info=True)


# Back into the library


def ensure_library_entry(song: Path, entry: dict) -> None:
    """Give a song its entry in beets again, with what BeetList had saved there, and mark it as kept."""
    with closing(open_library()) as db:
        known = rows_of(db, song)
    if not known:
        run_beets({"source": song.name}, "import", "-A", "-C", "-q", "-s", str(song), purpose="restore")
    with closing(open_library()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        rows = rows_of(db, song)
        if not rows:
            raise ValueError("Beets didn't add the restored song.")
        # An interrupted attempt can have added the entry already, so this doesn't depend on who did it.
        for item_id, _ in rows:
            for name, value in (entry.get("attributes") or {}).items():
                if name != KEPT:
                    db.execute("DELETE FROM item_attributes WHERE entity_id = ? AND key = ?", (item_id, name))
                    db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, ?)", (item_id, name, value))
            if entry.get("added"):
                db.execute("UPDATE items SET added = ? WHERE id = ?", (entry["added"], item_id))
            mark_kept(db, item_id)


def put_back(key: str, request: dict, archive: Path, record: dict) -> dict:
    """Copy a song and its lyrics to their old place. If one step fails, the library is as it was before."""
    song, digests = MEDIA_DIR / record["original_file"], record["files"]
    if not song_deletion.library_is_there():
        raise Refused("failed", "The library is empty or isn't there")
    if not is_same_file(archive, digests[archive.name]):
        raise Refused("changed", "The file in the trash changed")
    if (song.exists() or song.is_symlink()) and not is_same_file(song, digests[song.name]):
        raise Refused("taken", "Another file has its name")
    lyrics = {path.name for path in lyrics_sidecar_paths(song)}
    for name in sorted(lyrics & digests.keys()):
        if (song.parent / name).is_file() and not is_same_file(song.parent / name, digests[name]):
            LOG.warning("%s is in the library already, so the lyrics from the trash don't replace it", name)
    # Lyrics that are there now can belong to another song with the same name.
    names = [name for name in sorted(digests, key=lambda name: name == song.name) if (name in lyrics or name == song.name)
             and (archive.parent / name).is_file() and not (song.parent / name).exists() and not (song.parent / name).is_symlink()]
    with closing(open_library()) as db:
        adds_entry = request.get("adds_entry") or not rows_of(db, song)
    request = update(key, request, copied=[*request.get("copied", ()), *names], adds_entry=adds_entry)
    try:
        song.parent.mkdir(parents=True, exist_ok=True)
        for name in names:
            source = archive.parent / name
            copy_audio(source, song.parent / name, mode=S_IMODE(source.stat().st_mode))
            if not is_same_file(song.parent / name, digests[name]):
                raise Refused("changed", "A restored file differs from its saved checksum")
        ensure_library_entry(song, record.get("library_entry") or {})
    except FAILED:
        for name in request["copied"]:
            if name in digests and is_same_file(song.parent / name, digests[name]):
                (song.parent / name).unlink()
        if request["adds_entry"] and not song.exists():
            try:
                with closing(open_library()) as db, db:
                    db.execute("BEGIN IMMEDIATE")
                    delete_rows(db, rows_of(db, song))
            except (OSError, sqlite3.Error):
                LOG.warning("Could not take back the library entry of %s", song.name, exc_info=True)
        raise
    # From here on, only the copy in the trash has to go.
    return update(key, request, restored=True)


def restore_song(key: str, request: dict, row: dict | None, archive: Path) -> bool:
    record = managed_orphan(archive, TRASH_DIR)
    if record is None:
        return bool(request.get("restored"))
    original = str(MEDIA_DIR / record["original_file"])
    if not request.get("restored"):
        if any(job["path"] == original and not job.get("failed") for job in song_deletion.saved_requests().values()):
            raise NotYet("The deletion of this song isn't finished")
        try:
            request = settle_swap(key, request, archive, record)
        except FAILED as error:
            note(key, request, "unfinished", "The interrupted restoration of %s has to wait (%s)", archive.name, type(error).__name__)
            raise NotYet("Nobody can say now how far the restoration got") from error
        request = (swap_back if record.get("reason") == CONVERTED and can_swap(request, record) else put_back)(key, request, archive, record)
    remove_staged(key)
    try:
        discard(archive, "deleted_by_user" if row is None else row["archive_reason"], record=record)
    except FAILED as error:
        if record.get("reason") != CONVERTED:
            raise
        # The library has the same file now, so there is nothing to compare or to try again.
        note(key, request, "leftover", "Restored %s, but its copy in the trash has to wait (%s)", archive.name, type(error).__name__)
        raise NotYet("The copy in the trash couldn't be deleted") from error
    return True


# A converted file changes places with its copy


def staged_copy(key: str) -> Path:
    return state_store.STATE_DIR.parent / "conversions" / f"restore-{key}.opus"


def in_library(path: Path) -> bool:
    with closing(open_library()) as db:
        return bool(rows_of(db, path))


def can_swap(request: dict, record: dict) -> bool:
    copy = MEDIA_DIR / record["replacement_file"]
    return "swap" in request or copy.suffix == ".opus" and copy.is_file() and in_library(copy)


def note(key: str, request: dict, name: str, message: str, *details: str) -> None:
    """Say once that the rest of a request has to wait. The next pass goes on, even if this can't be saved."""
    if not request.get(name):
        LOG.warning(message, *details, exc_info=True)
        try:
            update(key, request, **{name: True})
        except OSError:
            pass


def settle_swap(key: str, request: dict, archive: Path, record: dict) -> dict:
    """Take back a swap that was interrupted before the library changed, so that it starts again with all checks."""
    if "swap" not in request or in_library(MEDIA_DIR / request["swap"][1]):
        return request
    song = MEDIA_DIR / request["swap"][1]
    # The library doesn't know this file, and the original is still in the trash.
    if is_same_file(song, record["files"][archive.name]) and is_same_file(archive, record["files"][archive.name]):
        song.unlink()
    remove_staged(key)
    request = {name: value for name, value in request.items() if name != "swap"}
    _write_json(trash_requests.request_file(key), request)
    return request


def was_taken_back(key: str, request: dict, archive: Path, record: dict) -> bool:
    try:
        return "swap" not in settle_swap(key, request, archive, record)
    except FAILED:
        # The next pass finds out how far it got.
        return False


def remove_staged(key: str) -> None:
    staged = staged_copy(key)
    staged.unlink(missing_ok=True)
    for unfinished in staged.parent.glob(COPY_PREFIX + "*"):
        unfinished.unlink(missing_ok=True)


def swap_back(key: str, request: dict, archive: Path, record: dict) -> dict:
    """Put the lossless original into the place of its Opus copy, which isn't kept.

    Until the library changes, a failure leaves everything as it was. After that, the next pass does the rest.
    """
    staged, digest = staged_copy(key), record["files"][archive.name]
    if "swap" not in request:
        copy = MEDIA_DIR / record["replacement_file"]
        song = copy.with_suffix(archive.suffix)
        if not is_same_file(archive, digest):
            raise Refused("changed", "The file in the trash changed")
        if song.exists() or song.is_symlink() or in_library(song) or not orphan_status.is_converted_copy(record, copy):
            raise Refused("taken", "Another file has its place")
        if has_pending_replacement(copy) or copy in song_deletion.files_of_unfinished_changes() or copy in own_music.files_of_unfinished_imports():
            raise Refused("busy", "Another file is about to replace its copy")
        staged.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        remove_staged(key)
        # The record gets the new name during the swap, so both are saved here.
        request = update(key, request, swap=[path.relative_to(MEDIA_DIR).as_posix() for path in (copy, song)])
    copy, song = (MEDIA_DIR / name for name in request["swap"])
    try:
        apply_candidate(archive, copy, staged, "", digest, own_copy=True)
        orphan_status.follow_replacement(copy, song)
        return update(key, request, restored=True)
    except FAILED as error:
        if was_taken_back(key, request, archive, record):
            raise
        note(key, request, "unfinished", "Restored %s from the trash, but the rest has to wait (%s)", song.name, type(error).__name__)
        raise NotYet("The library has the song again, but not every playlist and record") from error


# Back to the user, who compares it with the file in its place


def hand_over(key: str, request: dict, row: dict, archive: Path) -> bool:
    """Put a copy into the import folder. The user compares it there with the file that replaced it."""
    name = sha256(f"{key}:{request['requested_at']}".encode()).hexdigest()[:32]
    building, incoming = building_folder(name), incoming_folder(name)
    if not request.get("handed_over"):
        if own_music_archive.free_bytes(own_music.root()) - archive.stat().st_size < own_music_archive.KEEP_FREE:
            raise OSError(errno.ENOSPC, "Not enough free space for the import folder")
        shutil.rmtree(building, ignore_errors=True)
        try:
            (building / "files").mkdir(parents=True)
            copy_audio(archive, building / "files" / archive.name, mode=0o644)
            # A converted original can have a newer file under its own name.
            names = [row["replacement_file"], *([row["original_file"]] if row.get("original_file") else [])]
            current = next((MEDIA_DIR / name for name in names if (MEDIA_DIR / name).is_file()), None)
            track_ids = read_ids(current)[0] if current else []
            _write_json(building / "goal.json", {"goal": {"track": track_ids[0]} if track_ids else None})
        except OSError:
            shutil.rmtree(building, ignore_errors=True)
            raise
        # The import folder can take it as soon as it has its name, so a restart must not bring it twice.
        request = update(key, request, handed_over=True)
    if building.is_dir():
        building.rename(incoming)
    return True


# Requests


def erase(row: dict, archive: Path, config_file: Path) -> bool:
    reason = row["archive_reason"]
    record = managed_orphan(archive, TRASH_DIR) if archive.is_relative_to(TRASH_DIR) else None
    discard(archive, reason, record=record, confirmed=orphan_candidates(config_file) if reason == "orphan_trash" else None)
    return True


def carry_out(key: str, request: dict, row: dict | None, config_file: Path) -> bool:
    """Do what one request asks for, and return whether anything was done. The report says what each file allows."""
    root = TRASH_DIR if request["location"] == "library_trash" else orphan_status.PLAYLIST_STATE_DIR.parent
    archive = root / request["file"]
    if row is None:
        # An interrupted request can have moved the file already.
        return request["action"] == "restore" and bool(request.get("restored")) and restore_song(key, request, None, archive)
    if iso(row.get("archived_at")) != request.get("moved_at"):
        return False
    if request["action"] == "erase":
        return bool(row.get("erasable")) and erase(row, archive, config_file)
    if request["action"] == "restore" and row["archive_reason"] == CONVERTED and any(name in request for name in ("swap", "copied", "restored")):
        # The restoration was interrupted, so the report shows only half of it.
        return restore_song(key, request, row, archive)
    if row.get("restore") == "import" or request.get("handed_over"):
        return hand_over(key, request, row, archive)
    return row.get("restore") in ("library", "taken") and restore_song(key, request, row, archive)


def process_requests(config_file: Path) -> int:
    saved = trash_requests.saved_requests()
    waiting = {key: request for key, request in saved.items() if not request.get("failed")}
    if not waiting:
        return 0
    finished, gone, done, back, ends = [], [], 0, False, time.monotonic() + PASS_SECONDS
    with reconciliation_lock():
        rows = {trash_requests.trash_key(row.get("storage_location"), row["file"]): row for row in orphan_status.build_report(config_file=config_file)["tracks"]}
        # Nobody can try again with a file that left the trash another way.
        finished += [key for key in saved.keys() - waiting.keys() if key not in rows]
        for key, request in waiting.items():
            if time.monotonic() >= ends:
                break
            name, row = Path(request["file"]).name, rows.get(key)
            try:
                did = carry_out(key, request, row, config_file)
            except NotYet as error:
                LOG.debug("%s waits in the trash: %s", name, error)
                continue
            except FAILED as error:
                code = error.code if isinstance(error, Refused) else "no_space" if isinstance(error, OSError) and error.errno in FULL else "failed"
                LOG.warning("Could not %s %s from the trash: %s", request["action"], name, error if isinstance(error, Refused) else type(error).__name__,
                            exc_info=not isinstance(error, Refused))
                try:
                    # Keep what the work already noted.
                    update(key, trash_requests.saved_requests().get(key, request), failed=code)
                except OSError:
                    LOG.exception("Could not save why a request for the trash failed")
                continue
            if row is None and request["action"] == "restore" and not did:
                LOG.warning("%s was gone from the trash before it could be restored", name)
                update(key, request, failed=trash_requests.LOST)
                gone.append(request)
                continue
            finished.append(key)
            copied = request["action"] == "restore" and row is not None and row.get("restore") == "import"
            if row is None or did and not copied:
                gone.append(request)
            if did:
                done += 1
                back |= request["action"] == "restore" and not copied
                LOG.info("Deleted %s from the trash" if request["action"] == "erase" else "Put a copy of %s from the trash into the import folder" if copied
                         else "Restored %s from the trash", name)
        if back:
            library_checks.rescan.set()
            publish_library_songs()
        if gone:
            forget_trash({(request["location"], request["file"]) for request in gone})
        for key in finished:
            trash_requests.request_file(key).unlink(missing_ok=True)
    return done
