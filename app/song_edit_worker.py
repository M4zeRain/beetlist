"""Change the metadata of library songs, as the dashboard asked for it."""

import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, suppress
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory

from mediafile import MediaFile, UnreadableFileError
from mutagen import MutagenError
from yaml import YAMLError

import better_copies
import library_checks
import state_store
from audio_formats import AUDIO_EXTS, lyrics_sidecar_paths
from library_artwork import read_separate_cover
from local_playlist_tracks import exportable_file, playable_path, publish_library_songs
from lossless_upgrades import files_in_review
from own_music import IMAGES
from own_music_import import run_beets
from own_music_prepare import COVER_NAMES
from rejected_audio import content_digest, packet_digest
from replacement_apply import (
    COPY_PREFIX, EDITS, EDITS_DUE, audio_digest, copy_audio, edits_due, file_users, open_library, playlist_updates, save_playlists, write_file,
)
from runtime_paths import MEDIA_DIR
from snapshot_requests import snapshot_request_file
from song_deletion import files_of_unfinished_changes, library_is_there
from song_details import cover_source, earlier_tags, edit_tags, embed_cover, front_cover, library_values, write_tags
from song_edits import request_file, requested_cover, saved_request, saved_requests
from state_store import _read_json, _write_json, reconciliation_lock
from track_ids import read_ids, write_track_ids
from track_replacements import has_pending_replacement
from trash_retention import files_of_song


LOG = logging.getLogger(__name__)
# Files are copied and read again, so other work gets its turn in between.
PASS_SECONDS = 30
# When a new file that couldn't be changed gets another try.
DUE_AGAIN = 600
# How long a cover waits for the request that names it.
COVER_WAITS = 3600
TRACK_ID = re.compile(r"[A-Za-z0-9]{22}")
FAILED = (OSError, sqlite3.Error, KeyError, TypeError, ValueError, RuntimeError, YAMLError, MutagenError, UnreadableFileError,
          subprocess.SubprocessError)
due_again = 0.0


class NotEditable(ValueError):
    """The change can't be made now. The code tells the operator why."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


# What beets knows


def library_path(db: sqlite3.Connection, beets_id: int) -> Path | None:
    row = db.execute("SELECT path FROM items WHERE id = ?", (beets_id,)).fetchone()
    return playable_path(row[0]) if row else None


def load_edits(db: sqlite3.Connection, beets_id: int) -> dict:
    row = db.execute("SELECT value FROM item_attributes WHERE entity_id = ? AND key = ?", (beets_id, EDITS)).fetchone()
    try:
        saved = json.loads(row[0]) if row else {}
    except (TypeError, ValueError):
        saved = {}
    return saved if isinstance(saved, dict) else {}


def save_edits(db: sqlite3.Connection, beets_id: int, saved: dict) -> None:
    db.execute("DELETE FROM item_attributes WHERE entity_id = ? AND key = ?", (beets_id, EDITS))
    if saved:
        db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, ?)", (beets_id, EDITS, json.dumps(saved, ensure_ascii=False)))


def columns_of(db: sqlite3.Connection, table: str) -> list[str]:
    return [row[1] for row in db.execute(f"PRAGMA table_info({table})")]


def update_library(beets_id: int, path: Path, names: list[str], finish) -> None:
    """Give beets the new tags of a file, and save with `finish` what else belongs to this step."""
    with closing(open_library()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        known = columns_of(db, "items")
        values = library_values(path, [name for name in names if name in known])
        # Without an album artist in the file, beets uses the artist.
        if "artist" in values and "albumartist" in known and not library_values(path, ["albumartist"])["albumartist"]:
            values["albumartist"] = values["artist"]
        if "mtime" in known:
            values["mtime"] = path.stat().st_mtime
        if values:
            db.execute(f"UPDATE items SET {', '.join(f'{name} = ?' for name in values)} WHERE id = ?", (*values.values(), beets_id))
        update_album(db, beets_id, values.keys())
        finish(db)


def update_album(db: sqlite3.Connection, beets_id: int, names) -> None:
    """Keep the albums of beets in step: a song belongs to the album that it names."""
    items, albums = columns_of(db, "items"), columns_of(db, "albums")
    shared = [name for name in items if name in albums and name != "id"]
    changed = [name for name in names if name in shared]
    if not changed:
        return
    album_id, album, *values = db.execute(f"SELECT album_id, album, {', '.join(shared)} FROM items WHERE id = ?", (beets_id,)).fetchone()
    values = dict(zip(shared, values))
    if values.get("albumartist") == "":
        values["albumartist"] = db.execute("SELECT artist FROM items WHERE id = ?", (beets_id,)).fetchone()[0]
    alone = album_id is not None and db.execute("SELECT 1 FROM items WHERE album_id = ? AND id != ?", (album_id, beets_id)).fetchone() is None
    if not {"album", "albumartist"} & set(changed):
        for name in changed if album_id is not None else ():
            if db.execute(f"SELECT 1 FROM items WHERE album_id = ? AND {name} IS NOT ?", (album_id, values[name])).fetchone() is None:
                db.execute(f"UPDATE albums SET {name} = ? WHERE id = ?", (values[name], album_id))
        return
    if album_id is None and "album" not in changed:
        return
    target = None
    if album:
        key = [name for name in ("album", "albumartist") if name in shared]
        row = db.execute(f"SELECT id FROM albums WHERE {' AND '.join(f'{name} IS ?' for name in key)} ORDER BY id IS NOT ?, id",
                         (*(values[name] for name in key), album_id)).fetchone()
        target = row[0] if row else album_id if alone else None
        if target == album_id is not None:
            if alone:
                db.execute(f"UPDATE albums SET {', '.join(f'{name} = ?' for name in changed)} WHERE id = ?", (*(values[name] for name in changed), album_id))
            return
        if target is None:
            target = db.execute(f"INSERT INTO albums ({', '.join(shared)}) VALUES ({', '.join('?' * len(shared))})", tuple(values.values())).lastrowid
            if album_id is not None:
                if "artpath" in albums:
                    db.execute("UPDATE albums SET artpath = (SELECT artpath FROM albums WHERE id = ?) WHERE id = ?", (album_id, target))
                db.execute("INSERT INTO album_attributes (entity_id, key, value) SELECT ?, key, value FROM album_attributes WHERE entity_id = ?",
                           (target, album_id))
    db.execute("UPDATE items SET album_id = ? WHERE id = ?", (target, beets_id))
    if alone:
        db.execute("DELETE FROM album_attributes WHERE entity_id = ?", (album_id,))
        db.execute("DELETE FROM albums WHERE id = ?", (album_id,))


# Covers


def covers_folder() -> Path:
    return state_store.STATE_DIR.parent / "edited-covers"


def keep_cover(data: bytes) -> str:
    name = sha256(data).hexdigest()
    folder = covers_folder()
    folder.mkdir(parents=True, exist_ok=True)
    if not (folder / name).is_file():
        write_file(folder / name, lambda output: output.write(data), mode=0o600, overwrite=True)
    return name


def kept_cover(name: str) -> bytes:
    return (covers_folder() / name).read_bytes()


def new_cover(name: str) -> str:
    """Take over the image of a request, and return its name in the state folder."""
    if (covers_folder() / name).is_file():
        return name
    try:
        image = read_separate_cover(requested_cover(name))
    except (OSError, ValueError, SyntaxError):
        image = None
    if image is None:
        raise NotEditable("cover")
    return keep_cover(image.data)


def remove_unused_covers() -> None:
    marker, needed = snapshot_request_file(), {request["cover"] for request in saved_requests().values()}
    for file in marker.parent.glob("song-cover-*") if marker is not None else ():
        with suppress(OSError):
            if file.name.removeprefix("song-cover-") not in needed and time.time() - file.stat().st_mtime > COVER_WAITS:
                file.unlink()
    if not covers_folder().is_dir():
        return
    with closing(open_library()) as db:
        saved = " ".join(value for value, in db.execute("SELECT value FROM item_attributes WHERE key = ?", (EDITS,)))
    for file in covers_folder().iterdir():
        if file.name not in saved:
            file.unlink(missing_ok=True)


# Files


def sound(path: Path) -> str:
    """Identify the audio data itself. A FLAC only names its sound, so that isn't enough here."""
    return packet_digest(path) if shutil.which("ffmpeg") else content_digest(path)


def change_file(path: Path, change) -> None:
    """Change a copy, and put it in the place of the file once it is known to sound the same."""
    with TemporaryDirectory(dir=path.parent, prefix=COPY_PREFIX) as folder:
        copy = Path(folder) / path.name
        shutil.copyfile(path, copy)
        try:
            change(copy)
        except (MutagenError, UnreadableFileError) as error:
            LOG.info("Could not write the tags of %s: %s", path.name, error)
            raise NotEditable("format") from None
        if sound(copy) != sound(path):
            raise NotEditable("sound")
        copy.chmod(S_IMODE(path.stat().st_mode))
        with copy.open("rb") as file:
            os.fsync(file.fileno())
        copy.replace(path)


def needed_ids(path: Path) -> list[str]:
    """Return every Spotify track that uses this file. After a change, its names may no longer lead to it."""
    known = read_ids(path)[0]
    return known + sorted(track_id for track_id in file_users(path)[0] if track_id not in known and TRACK_ID.fullmatch(track_id))


# One song


def plan(path: Path, saved: dict, request: dict) -> dict:
    """Return what beets has to remember for this change, before anything changes."""
    saved = {name: value for name, value in saved.items() if name != "previous"}
    if request["restore"]:
        earlier = saved.get("earlier")
        if not earlier:
            raise NotEditable("nothing")
        return {**earlier["edits"], "request": request["id"], "previous": saved, "restoring": {name: value for name, value in earlier.items() if name != "edits"}}
    earlier = {"tags": earlier_tags(path, request["tags"]), "edits": {name: saved[name] for name in ("tags", "cover") if name in saved}}
    changed = {"request": request["id"], "previous": saved, "tags": {**saved.get("tags", {}), **request["tags"]}}
    if "cover" in saved:
        changed["cover"] = saved["cover"]
    if request["cover"]:
        data = front_cover(path)
        earlier["cover"] = {"file": data and keep_cover(data), "source": cover_source(path)}
        changed["cover"] = new_cover(request["cover"])
    return {**changed, "earlier": earlier}


def change_details(beets_id: int, path: Path, request: dict) -> None:
    with closing(open_library()) as db:
        saved = load_edits(db, beets_id)
    if saved.get("request") != request["id"]:
        try:
            saved = plan(path, saved, request)
        except (MutagenError, UnreadableFileError):
            raise NotEditable("format") from None
        with closing(open_library()) as db, db:
            save_edits(db, beets_id, saved)
    elif "previous" not in saved:
        # Everything was done before a restart, except that the request disappears.
        return
    # An interrupted change starts here again. What was before is known from the first time.
    before = saved.get("restoring") or saved["earlier"]
    track_ids = needed_ids(path)

    def change(copy: Path) -> None:
        if "restoring" in saved:
            write_tags(copy, before["tags"])
            if "cover" in before:
                embed_cover(copy, before["cover"]["file"] and kept_cover(before["cover"]["file"]), before["cover"]["source"])
        else:
            edit_tags(copy, request["tags"])
            if request["cover"]:
                embed_cover(copy, kept_cover(saved["cover"]))
        if track_ids != read_ids(copy)[0]:
            write_track_ids(copy, track_ids)

    try:
        change_file(path, change)
    except Exception:
        with closing(open_library()) as db, db:
            save_edits(db, beets_id, saved["previous"])
        raise
    kept = {name: value for name, value in saved.items() if value and name not in ("restoring", "previous")}
    # A tag that the file had already may be new to beets, if it missed an earlier change.
    names = dict.fromkeys([*before["tags"], *("genres" if name == "genre" else name for name in request["tags"])])
    update_library(beets_id, path, list(names), lambda db: save_edits(db, beets_id, kept))


def reason_to_wait(path: Path, reviewed) -> str | None:
    if has_pending_replacement(path):
        return "reported"
    if path in reviewed:
        return "review"
    if path in files_of_unfinished_changes():
        return "unfinished"
    return None


def can_move(path: Path) -> bool:
    try:
        playlist_updates(path, path.with_name(".new" + path.suffix), "", shared=True, required=False)
        return True
    except (OSError, KeyError, ValueError):
        return False


def change_song(config_file: Path, beets_id: int, request: dict, file: Path) -> bool:
    """Carry out one request. It stays until everything is done, so a restart goes on with it."""
    if not library_is_there():
        raise NotEditable("library")
    with closing(open_library()) as db:
        path = library_path(db, beets_id)
    if "from" not in request:
        if path != Path(request["path"]) or not exportable_file(path, {}):
            LOG.info("Did not change %s, because the library entry has another file now or the file is gone", request["title"])
            file.unlink(missing_ok=True)
            return False
        if reason := reason_to_wait(path, files_in_review(config_file)):
            raise NotEditable(reason)
        if request["rename"] and not can_move(path):
            raise NotEditable("playlist_file")
        if request["tags"] or request["cover"] or request["restore"]:
            change_details(beets_id, path, request)
        if request["rename"]:
            request = {**request, "from": str(path)}
            _write_json(file, request)
    if "from" in request:
        rename_file(config_file, beets_id, Path(request["from"]), request["title"])
    LOG.info("Changed the metadata of %s", request["title"])
    return True


# File names


def rename_file(config_file: Path, beets_id: int, old: Path, title: str) -> None:
    """Give a file the name from the beets settings. Until everything else knows it, both files are there."""
    def saved_path() -> str | bytes | None:
        with closing(open_library()) as db:
            row = db.execute("SELECT path FROM items WHERE id = ?", (beets_id,)).fetchone()
        return row and row[0]

    before = saved_path()
    if before is None:
        LOG.info("Did not rename %s, because it left the library", title)
        return
    if playable_path(before) == old:
        try:
            run_beets({"source": title}, "move", "-c", f"id:{beets_id}", purpose="rename")
        except subprocess.SubprocessError:
            raise NotEditable("name") from None
    after = saved_path()
    new = playable_path(after)
    if new == old:
        return
    if new is None or not exportable_file(new, {}) or old.exists() and audio_digest(new) != audio_digest(old):
        copy = Path(os.path.normpath(MEDIA_DIR / os.fsdecode(after)))
        with closing(open_library()) as db, db:
            db.execute("UPDATE items SET path = ? WHERE id = ?", (before if playable_path(before) == old else os.fsencode(old.relative_to(MEDIA_DIR)), beets_id))
        if copy.is_relative_to(MEDIA_DIR) and copy != old and old.exists():
            copy.unlink(missing_ok=True)
        raise NotEditable("name")
    if old.exists():
        new.chmod(S_IMODE(old.stat().st_mode))
        for source, target in zip(lyrics_sidecar_paths(old), lyrics_sidecar_paths(new)):
            if source.is_file() and not source.is_symlink() and not target.exists():
                copy_audio(source, target, mode=S_IMODE(source.stat().st_mode))
        better_copies.follow_file(config_file, old, new)
    save_playlists(*playlist_updates(old, new, "", shared=True, required=False))
    rename_in_histories(old, new)
    for member in files_of_song(old) if old.exists() else ():
        member.unlink(missing_ok=True)
    tidy_folder(old.parent, new.parent)
    LOG.info("Renamed %s to %s", old.name, new.name)


def rename_in_histories(old: Path, new: Path) -> None:
    """A song that left its playlist is remembered by its file, until it returns or the grace period ends."""
    for file in state_store.STATE_DIR.glob("*.json"):
        if file.name.startswith(".") or file.is_symlink():
            continue
        saved, changed = _read_json(file) or {}, False
        for name in ("resolved_history", "local_release_history"):
            history = saved.get(name) or {}
            if str(old) in history:
                history.setdefault(str(new), history.pop(str(old)))
                changed = True
        seen = saved.get("local_last_seen") or {}
        for entry_id in [entry_id for entry_id, path in seen.items() if path == str(old)]:
            seen[entry_id], changed = str(new), True
        if changed:
            _write_json(file, saved)


def tidy_folder(old: Path, new: Path) -> None:
    """Take the cover along when the last song leaves a folder, and remove folders that are empty."""
    if old == new or old == MEDIA_DIR or not old.is_dir():
        return
    if not any(path.is_dir() or path.suffix.casefold() in AUDIO_EXTS for path in old.iterdir()):
        for image in [path for path in old.iterdir() if path.stem.casefold() in COVER_NAMES and path.suffix.lower() in IMAGES and not path.is_symlink()]:
            target = new / image.name
            if not target.exists():
                copy_audio(image, target, mode=S_IMODE(image.stat().st_mode))
            if audio_digest(image) == audio_digest(target):
                image.unlink()
    for folder in (old, *old.parents):
        if folder == MEDIA_DIR or not folder.is_relative_to(MEDIA_DIR) or next(folder.iterdir(), None) is not None:
            break
        folder.rmdir()


# New files of changed songs


def write_again(beets_id: int) -> bool:
    """Write what the operator changed into a new file, for example after an upgrade. Return False if it has to wait."""
    with closing(open_library()) as db:
        path, saved = library_path(db, beets_id), load_edits(db, beets_id)
    if path is not None and path in files_of_unfinished_changes():
        return False
    names = []
    if path is not None and exportable_file(path, {}) and (saved.get("tags") or saved.get("cover")):
        tags = saved.get("tags") or {}
        names = list(earlier_tags(path, tags))

        def change(copy: Path) -> None:
            edit_tags(copy, tags)
            if saved.get("cover"):
                embed_cover(copy, kept_cover(saved["cover"]))
        change_file(path, change)
        LOG.info("Kept your metadata in the new file of %s", MediaFile(path).title or path.stem)
    if path is None:
        return True
    update_library(beets_id, path, names, lambda db: db.execute("DELETE FROM item_attributes WHERE entity_id = ? AND key = ?", (beets_id, EDITS_DUE)))
    return True


def write_due() -> int:
    global due_again
    if not edits_due.is_set() or time.monotonic() < due_again:
        return 0
    edits_due.clear()
    done, left = 0, False
    with closing(open_library()) as db:
        if "key" not in columns_of(db, "item_attributes"):
            return 0
        waiting = [row[0] for row in db.execute("SELECT entity_id FROM item_attributes WHERE key = ? ORDER BY entity_id", (EDITS_DUE,))]
    for beets_id in waiting:
        try:
            finished = write_again(beets_id)
        except FAILED:
            LOG.exception("Could not write your metadata into the new file of a song. BeetList tries again")
            due_again, finished = time.monotonic() + DUE_AGAIN, False
        done, left = done + finished, left or not finished
    if left:
        edits_due.set()
    return done


def process_edits(config_file: Path) -> int:
    """Change the requested songs. The names of the library's songs are updated before the requests disappear."""
    waiting = {beets_id: request for beets_id, request in saved_requests().items() if not request.get("failed")}
    if not waiting and not (edits_due.is_set() and time.monotonic() >= due_again):
        return 0
    finished, ends = [], time.monotonic() + PASS_SECONDS
    with reconciliation_lock():
        for beets_id, request in waiting.items():
            if time.monotonic() >= ends:
                break
            file = request_file(beets_id)
            try:
                if change_song(config_file, beets_id, request, file):
                    finished.append(file)
            except NotEditable as error:
                LOG.warning("Could not change the metadata of %s (%s)", request["title"], error.code)
                _write_json(file, {**request, "failed": error.code})
            except FAILED as error:
                # Once the library uses a new name, only the rest can be done.
                current = saved_request(file) or request
                with closing(open_library()) as db:
                    moved = "from" in current and library_path(db, beets_id) != Path(current["from"])
                if not moved:
                    LOG.exception("Could not change the metadata of %s", request["title"])
                    _write_json(file, {**current, "failed": "permission" if isinstance(error, PermissionError) else "error"})
                elif not current.get("unfinished"):
                    LOG.warning("%s has its new name. The rest follows when it can be changed", request["title"], exc_info=True)
                    _write_json(file, {**current, "unfinished": True})
        done = len(finished) + write_due()
        if done:
            library_checks.rescan.set()
            publish_library_songs()
            for file in finished:
                file.unlink(missing_ok=True)
            remove_unused_covers()
    return done
