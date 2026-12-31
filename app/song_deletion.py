"""Delete library songs that no playlist uses. The dashboard leaves requests, and the monitor carries them out."""

import logging
import os
import re
import sqlite3
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

from yaml import YAMLError

import conversions
import library_checks
import trash_requests
from failure_backoff import now_utc
from local_playlist_tracks import exportable_file, library_database, local_library_paths, open_library, playable_path, publish_library_songs
from lossless_upgrades import files_in_review
from orphan_maintenance import playlist_states, saved_playlist_paths
from orphan_status import follow_leaving_song
from replacement_apply import shared_copy_path
from runtime_paths import MEDIA_DIR, TRASH_DIR
from snapshot_requests import snapshot_request_file
from state_store import _read_json, _write_json, reconciliation_lock
from track_replacements import has_pending_replacement, saved_requests as saved_replacements
from trash_retention import archive_song, files_of_song, prepare_orphan_trash


LOG = logging.getLogger(__name__)
# Moving a long list to the trash takes a while, so other work gets its turn in between.
PASS_SECONDS = 30
REQUEST_NAME = re.compile(r"delete-song-([0-9]{1,18})\.json")
# What the dashboard shows after a deletion that the monitor couldn't finish.
FAILED = (OSError, sqlite3.Error, KeyError, TypeError, ValueError, RuntimeError, YAMLError)


class NotDeletable(ValueError):
    """The deletion can't be carried out safely at the moment."""


def request_file(beets_id: int) -> Path | None:
    marker = snapshot_request_file()
    return None if marker is None else marker.with_name(f"delete-song-{beets_id}.json")


def saved_request(file: Path) -> dict | None:
    try:
        request = _read_json(file)
        return request if (
            isinstance(request, dict) and type(request.get("permanent")) is bool and isinstance(request.get("path"), str)
            and datetime.fromisoformat(request["requested_at"]).utcoffset() is not None) else None
    except (OSError, KeyError, TypeError, ValueError):
        return None


def saved_requests() -> dict[int, dict]:
    marker = snapshot_request_file()
    found = {}
    for path in sorted(marker.parent.glob("delete-song-*.json")) if marker is not None else ():
        match = REQUEST_NAME.fullmatch(path.name)
        if match and (request := saved_request(path)) is not None:
            found[int(match[1])] = request
    return found


def request_deletion(beets_id: int, song: dict, *, permanent: bool) -> None:
    """Ask the monitor to delete a song. A second try goes on with what the first one already moved."""
    file = request_file(beets_id)
    if file is None:
        raise OSError("The monitor can't be asked to delete songs.")
    earlier = saved_request(file) or {}
    if earlier.get("path") != song["path"]:
        earlier = {}
    _write_json(file, {
        **{name: song[name] for name in ("path", "title", "artist", "album")}, "permanent": permanent,
        "requested_at": earlier.get("requested_at") or now_utc().isoformat(),
        **({"started_at": earlier["started_at"]} if "started_at" in earlier else {}),
    })


def files_of_unfinished_changes() -> set[Path]:
    """Return where approved upgrades and replacements put their files. Until the playlists name such a file, it looks unused."""
    marker = snapshot_request_file()
    jobs = [_read_json(request) or {} for request in marker.parent.glob("approve-upgrade-*.json")] if marker is not None else []
    jobs += [job for _, job in saved_replacements() if job.get("status") == "approved"]
    files = set()
    for job in jobs:
        if job:
            original = Path(job["original_path"])
            for suffix in (".flac", ".opus"):
                files |= {original.with_suffix(suffix), shared_copy_path(original, job["track_id"], suffix)}
    # A file that changes before a restoration is finished would no longer be the original.
    restoring = {MEDIA_DIR / name for request in trash_requests.saved_requests().values() if not request.get("restored") for name in request.get("swap", ())}
    return files | restoring | conversions.unfinished_files()


def reason_to_keep(config_file: Path, beets_id: int, path: Path) -> str | None:
    """Say what still needs this file. A playlist that can't be read may."""
    states = playlist_states(config_file)
    if states is None:
        raise NotDeletable("A playlist hasn't been checked yet, so its songs aren't known")
    entries = [entry for _, state in states for entry in state["configured_local_entries"]]
    used = saved_playlist_paths(states) | set(map(str, local_library_paths(entries).values()))
    if any(entry["beets_id"] == beets_id for entry in entries) or path in {Path(os.path.normpath(MEDIA_DIR / name)) for name in used}:
        return "it is in a playlist"
    if has_pending_replacement(path):
        return "it is reported as an incorrect track"
    if path in files_in_review(config_file):
        return "a new file for it waits for review"
    if path in files_of_unfinished_changes():
        return "it belongs to a change that isn't finished"
    return None


def library_is_there() -> bool:
    """Tell a deleted file from a disk that isn't mounted."""
    return next(MEDIA_DIR.iterdir(), None) is not None


def forget_library_entry(path: Path) -> None:
    """Remove a deleted file from beets, and its album with the last song."""
    names = (os.fsencode(path), os.fsencode(path.relative_to(MEDIA_DIR)))
    with closing(sqlite3.connect(library_database().resolve().as_uri() + "?mode=rw", uri=True, timeout=5)) as db, db:
        db.execute("BEGIN IMMEDIATE")
        if path.exists() or path.is_symlink():
            raise NotDeletable("The file is back in the library")
        for item_id, album_id in db.execute("SELECT id, album_id FROM items WHERE CAST(path AS BLOB) IN (?, ?)", names).fetchall():
            db.execute("DELETE FROM item_attributes WHERE entity_id = ?", (item_id,))
            db.execute("DELETE FROM items WHERE id = ?", (item_id,))
            if album_id is not None and db.execute("SELECT 1 FROM items WHERE album_id = ?", (album_id,)).fetchone() is None:
                db.execute("DELETE FROM album_attributes WHERE entity_id = ?", (album_id,))
                db.execute("DELETE FROM albums WHERE id = ?", (album_id,))


def library_entry(path: Path) -> dict:
    """Return what beets knows about a song beyond the metadata in its file, for the case that it returns from the trash."""
    names = (os.fsencode(path), os.fsencode(path.relative_to(MEDIA_DIR)))
    with open_library() as db:
        row = db.execute("SELECT id, added FROM items WHERE CAST(path AS BLOB) IN (?, ?) ORDER BY id", names).fetchone()
        return {} if row is None else {"added": row[1], "attributes": {
            name: value for name, value in db.execute("SELECT key, value FROM item_attributes WHERE entity_id = ?", (row[0],)) if isinstance(value, str)}}


def is_library_song(beets_id: int, path: Path) -> bool:
    with open_library() as db:
        row = db.execute("SELECT path FROM items WHERE id = ?", (beets_id,)).fetchone()
    return row is not None and playable_path(row[0]) == path


def delete_song(config_file: Path, beets_id: int, request: dict, file: Path) -> bool:
    """Carry out one request. It stays until everything is done, so a restart goes on with it."""
    path = Path(request["path"])
    if not path.is_relative_to(MEDIA_DIR) or ".." in path.parts or path == MEDIA_DIR:
        raise NotDeletable("The file isn't in the library")
    if not library_is_there():
        raise NotDeletable("The library is empty or isn't there")
    title = request.get("title") or path.stem
    if not request.get("started_at") and not (is_library_song(beets_id, path) and exportable_file(path, {})):
        LOG.info("Did not delete %s, because the library entry has another file now or the file is gone", title)
        file.unlink(missing_ok=True)
        return False
    if not request.get("started_at") and path.stat().st_ctime > datetime.fromisoformat(request["requested_at"]).timestamp():
        LOG.info("Did not delete %s, because the file changed since", title)
        file.unlink(missing_ok=True)
        return False
    if path.exists() and (reason := reason_to_keep(config_file, beets_id, path)):
        LOG.info("Did not delete %s, because %s", title, reason)
        file.unlink(missing_ok=True)
        return False
    if not request["permanent"] and os.environ.get("BEETLIST_MANAGE_TRASH") != "1":
        raise NotDeletable("The trash isn't set up")
    if not request.get("started_at"):
        # From here on, a missing file means that this deletion removed it.
        request = {**request, "started_at": now_utc().isoformat()}
        _write_json(file, request)
    if request["permanent"]:
        for member in files_of_song(path) if path.exists() else ():
            member.unlink(missing_ok=True)
    else:
        prepare_orphan_trash(TRASH_DIR)
        # Earlier versions of BeetList expect the time that every orphan has.
        archive_song(path, request["requested_at"], {"reason": "deleted_by_user", "orphaned_at": request["requested_at"], "library_entry": library_entry(path), **{
            name: request.get(name) for name in ("title", "artist", "album")}}, trash_dir=TRASH_DIR)
    forget_library_entry(path)
    LOG.info("Deleted %s %s", title, "permanently" if request["permanent"] else "to the trash")
    return True


def process_deletions(config_file: Path) -> int:
    """Delete the requested songs. The names of the library's songs are updated before the requests disappear."""
    waiting = {beets_id: request for beets_id, request in saved_requests().items() if not request.get("failed")}
    if not waiting:
        return 0
    finished, ends = [], time.monotonic() + PASS_SECONDS
    with reconciliation_lock():
        for beets_id, request in waiting.items():
            if time.monotonic() >= ends:
                break
            file = request_file(beets_id)
            try:
                if delete_song(config_file, beets_id, request, file):
                    finished.append(file)
                    follow_leaving_song(Path(os.path.normpath(MEDIA_DIR / request["path"])))
            except FAILED as error:
                # Keep what the deletion already noted.
                request = saved_request(file) or request
                if request.get("started_at") and not Path(request["path"]).exists():
                    # The page no longer lists this song, so nobody could try again there. The next pass does.
                    if not request.get("unfinished"):
                        LOG.warning("The file of %s is deleted. The rest follows when the library database can be changed", request.get("title") or "a song",
                                    exc_info=True)
                        _write_json(file, {**request, "unfinished": True})
                    continue
                LOG.warning("Could not delete %s: %s", request.get("title") or "a song", error if isinstance(error, NotDeletable) else type(error).__name__,
                            exc_info=not isinstance(error, NotDeletable))
                _write_json(file, {**request, "failed": True})
        if finished:
            library_checks.rescan.set()
            publish_library_songs()
            for file in finished:
                file.unlink(missing_ok=True)
    return len(finished)
