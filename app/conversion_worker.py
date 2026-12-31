"""Turn FLACs that only lossy playlists use into Opus files, when the user asks for it. The originals go to the trash."""

import logging
import os
import sqlite3
import time
from contextlib import closing
from hashlib import sha256
from pathlib import Path

from yaml import YAMLError

import better_copies
import conversions
import library_checks
import song_edits
import state_store
from failure_backoff import now_utc
from local_playlist_tracks import exportable_file, publish_library_songs
from lossless_upgrades import files_in_review, keep_applied_record, upgrade_folder
from lossy_copy import PROBLEMS, make_copy
from orphan_status import follow_replacement
from own_music import files_of_unfinished_imports
from own_music_archive import free_bytes
from own_music_library import rows_of
from quality_goals import load_goals
from rejected_audio import content_digest
from replacement_apply import apply_candidate, audio_digest, file_users, open_library
from runtime_paths import MEDIA_DIR, TRASH_DIR
from song_deletion import files_of_unfinished_changes, is_library_song, library_entry, library_is_there
from state_store import ReconciliationBusy, _read_json, _write_json, reconciliation_lock
from track_replacements import has_pending_replacement
from trash_retention import orphan_archive_root, prepare_orphan_trash


LOG = logging.getLogger(__name__)
# A long list takes a while, so other work gets its turn in between.
PASS_SECONDS = 30
# For the playlists, the database and the beginning of the next file.
SPARE_BYTES = 100 * 1024 ** 2
FAILED = (*PROBLEMS, sqlite3.Error, KeyError, TypeError, RuntimeError, YAMLError)


class NotConvertible(ValueError):
    """The file stays as it is. The page knows the code."""

    def __init__(self, code: str, message: str):
        self.code = code
        super().__init__(message)


class NotYet(Exception):
    """Nobody can say now whether the file may be converted."""


def copy_file(beets_id: int) -> Path:
    return state_store.STATE_DIR.parent / "conversions" / f"{beets_id}.opus"


def signature(path: Path) -> list[int]:
    info = path.stat()
    return [info.st_ino, info.st_size, info.st_mtime_ns]


def check(config_file: Path, beets_id: int, path: Path) -> None:
    """Make sure that nothing else needs this file as it is."""
    if os.environ.get("BEETLIST_MANAGE_TRASH") != "1":
        raise NotConvertible("no_trash", "the trash isn't set up, so there is no place for the original")
    goals = load_goals(config_file)
    if not goals.known:
        raise NotYet("a playlist can't be read at the moment")
    if goals.for_file(path) is None:
        raise NotConvertible("playlist", "no lossy playlist has it anymore, or a lossless one needs it")
    edit = song_edits.saved_requests().get(beets_id)
    if (has_pending_replacement(path) or path in files_in_review(config_file) or path in files_of_unfinished_changes() or path in files_of_unfinished_imports()
            or edit is not None and not edit.get("failed") or any(path == marked for marked, _ in better_copies.saved_marks(config_file).values())):
        raise NotConvertible("busy", "BeetList still works on this file")
    if path.with_suffix(".opus").exists() or path.with_suffix(".opus").is_symlink():
        raise NotConvertible("name", "another file has the name of the copy")
    # The original is in two places until the swap is done.
    needed = path.stat().st_size + SPARE_BYTES
    if any(free_bytes(folder) < needed for folder in (MEDIA_DIR, TRASH_DIR)):
        raise NotConvertible("no_space", "there is too little free space")


def update(beets_id: int, request: dict, **notes) -> dict:
    request = {**request, **notes}
    _write_json(conversions.request_file(beets_id), request)
    return request


def prepare(beets_id: int, request: dict, path: Path) -> dict:
    """Write the Opus file outside the library. If another program holds the library back, the next pass uses it."""
    copy = copy_file(beets_id)
    known = request.get("copy")
    if known and known["original"] == signature(path) and copy.is_file() and audio_digest(copy) == known["sha256"]:
        return request
    copy.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    original = signature(path)
    make_copy(path, copy)
    return update(beets_id, request, copy={"sha256": audio_digest(copy), "audio": content_digest(copy), "original": original})


def archive_folder(request: dict, path: Path) -> Path:
    """Only this conversion uses the folder."""
    return orphan_archive_root(TRASH_DIR) / sha256(f"{path}\0{request['requested_at']}".encode()).hexdigest()


def clear(folder: Path, *keep: str) -> None:
    """Remove what an interrupted write left. It would keep the folder from being deleted later."""
    for item in folder.iterdir():
        if item.name not in keep:
            item.unlink()


def saved_record(folder: Path) -> dict | None:
    try:
        record = _read_json(folder / "archive.json")
        return record if isinstance(record, dict) and record.get("files") else None
    except (OSError, ValueError):
        return None


def save_record(folder: Path, record: dict) -> None:
    """The original must never be in the trash without its record, not even after a power cut."""
    receipt = folder / "archive.json"
    _write_json(receipt, record)
    with receipt.open("rb") as written:
        os.fsync(written.fileno())


def describe_original(request: dict, path: Path, archive: Path) -> dict:
    target = path.with_suffix(".opus")
    with closing(open_library()) as db:
        current = path if rows_of(db, path) else target
        [(item_id, _)] = rows_of(db, current)
        names = db.execute("SELECT title, artist, album FROM items WHERE id = ?", (item_id,)).fetchone()
    # Earlier versions of BeetList expect the time that every orphan has.
    return {"original_file": path.relative_to(MEDIA_DIR).as_posix(), "reason": conversions.REASON, "orphaned_at": request["requested_at"],
            **dict(zip(("title", "artist", "album"), names)), "replacement_file": target.relative_to(MEDIA_DIR).as_posix(),
            "library_entry": library_entry(current), "files": {path.name: audio_digest(archive if archive.exists() else path)}}


def swap(beets_id: int, request: dict, path: Path) -> None:
    """Put the copy into the place of the original, which goes to the trash. Safe to repeat after an interruption."""
    copy, target, folder = copy_file(beets_id), path.with_suffix(".opus"), archive_folder(request, path)
    archive = folder / path.name
    if not request.get("started"):
        prepare_orphan_trash(TRASH_DIR)
        request = update(beets_id, request, started=True)
        folder.mkdir(mode=0o700, exist_ok=True)
        clear(folder)
    if (record := saved_record(folder)) is None:
        record = describe_original(request, path, archive)
        save_record(folder, record)
    apply_candidate(copy, path, archive, "", request["copy"]["sha256"], own_copy=True)
    clear(folder, archive.name, "archive.json")
    follow_replacement(path, target)
    for track_id in file_users(target)[0]:
        # If the goal changes back, an upgrade from the past doesn't count for this file.
        keep_applied_record(upgrade_folder(track_id))
    info = target.stat()
    # The original only goes straight back while this copy is still in its place.
    save_record(folder, {**record, "replacement_audio": request["copy"]["audio"], "replacement_signature": [info.st_size, info.st_mtime_ns],
                         "archived_at": record.get("archived_at") or now_utc().isoformat()})


def take_back(beets_id: int, request: dict, path: Path) -> bool:
    """Remove what a failed swap left, and return whether the original is still in its place for everyone."""
    with closing(open_library()) as db:
        if not path.is_file() or not rows_of(db, path):
            return False
    target, digest, folder = path.with_suffix(".opus"), (request.get("copy") or {}).get("sha256"), archive_folder(request, path)
    if request.get("started") and target.is_file() and audio_digest(target) == digest:
        target.unlink()
    if folder.is_dir():
        # The record goes last, so an interruption never leaves audio without it.
        (folder / path.name).unlink(missing_ok=True)
        clear(folder, "archive.json")
        clear(folder)
        folder.rmdir()
    return True


def convert_song(config_file: Path, beets_id: int, request: dict) -> bool:
    path = Path(request["path"])
    if request.get("started"):
        with reconciliation_lock():
            if take_back(beets_id, request, path):
                # The library hadn't changed yet, and what the user wants can have changed since. So it starts again with all checks.
                request = {name: value for name, value in request.items() if name != "started"}
                _write_json(conversions.request_file(beets_id), request)
    if not request.get("started"):
        if not path.is_relative_to(MEDIA_DIR) or ".." in path.parts or path.suffix != ".flac" or not library_is_there():
            raise NotConvertible("failed", "the file isn't a FLAC in the library")
        if not is_library_song(beets_id, path) or not exportable_file(path, {}):
            LOG.info("Did not convert %s, because it left the library or has another entry now", path.name)
            finish(beets_id)
            return False
        check(config_file, beets_id, path)
        request = prepare(beets_id, request, path)
    with reconciliation_lock():
        if not request.get("started"):
            # Converting takes a while, and anything can have changed since.
            check(config_file, beets_id, path)
            if not is_library_song(beets_id, path) or signature(path) != request["copy"]["original"]:
                raise NotConvertible("busy", "the file changed in the meantime")
        swap(beets_id, request, path)
    LOG.info("Converted %s to Opus. The original is in the trash", path.name)
    finish(beets_id)
    return True


def finish(beets_id: int) -> None:
    conversions.request_file(beets_id).unlink(missing_ok=True)
    copy_file(beets_id).unlink(missing_ok=True)


def process_requests(config_file: Path) -> int:
    """Convert the requested songs. Return how many changed."""
    waiting = {beets_id: request for beets_id, request in conversions.saved_requests().items() if not request.get("failed")}
    if not waiting:
        return 0
    done, ends, busy = 0, time.monotonic() + PASS_SECONDS, None
    # An interrupted swap goes first, because other work would find only half of it.
    for beets_id, request in sorted(waiting.items(), key=lambda row: not row[1].get("started")):
        if time.monotonic() >= ends:
            break
        try:
            done += convert_song(config_file, beets_id, request)
        except NotYet as error:
            # It is the same for every other song. Started swaps come first, so they had their turn.
            LOG.debug("%s waits to be converted: %s", Path(request["path"]).name, error)
            break
        except NotConvertible as error:
            LOG.info("Did not convert %s, because %s", Path(request["path"]).name, error)
            give_up(beets_id, request, error.code)
        except ReconciliationBusy as error:
            busy = error
            break
        except FAILED as error:
            try:
                fail(beets_id, conversions.saved_request(conversions.request_file(beets_id)) or request, error)
            except ReconciliationBusy as blocked:
                busy = blocked
                break
            except FAILED:
                # The request stays, so the next pass finishes or takes back this song. The others go on.
                LOG.warning("Could not take back the conversion of %s yet", Path(request["path"]).name, exc_info=True)
    if done:
        library_checks.rescan.set()
        publish_library_songs()
    if busy is not None and not done:
        raise busy
    return done


def give_up(beets_id: int, request: dict, code: str) -> None:
    folder = archive_folder(request, Path(request["path"]))
    if folder.is_dir() and saved_record(folder) is None and not (folder / Path(request["path"]).name).exists():
        clear(folder)
        folder.rmdir()
    if code == "playlist":
        # The user changed the goal, so there is nothing to try again.
        finish(beets_id)
        return
    copy_file(beets_id).unlink(missing_ok=True)
    _write_json(conversions.request_file(beets_id), {"path": request["path"], "requested_at": request["requested_at"], "failed": code})


def fail(beets_id: int, request: dict, error: Exception) -> None:
    path = Path(request["path"])
    with reconciliation_lock():
        if take_back(beets_id, request, path):
            LOG.warning("Could not convert %s to Opus, so it stays lossless (%s)", path.name, type(error).__name__, exc_info=error)
            give_up(beets_id, request, "failed")
        elif not request.get("unfinished"):
            # The library has the new file already. The next pass does the rest.
            LOG.warning("Converted %s to Opus, but the rest has to wait (%s)", path.name, type(error).__name__, exc_info=error)
            update(beets_id, request, unfinished=True)
