"""Put prepared music into the library, and let playlists use it. This runs in the monitor's main loop."""

import errno
import fcntl
import json
import logging
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from tempfile import NamedTemporaryFile

import yaml

import library_checks
import own_music
import own_music_archive
import playlist_config
import state_store
from beets_query import DECLINED
from download_history import record_audio_successes, success_entry, success_playlists
from failure_backoff import now_utc
from local_playlist_tracks import configured_local_entries, exportable_file, publish_library_songs
from own_music import CHANGES, IMAGES, library_folder, load_import, load_imports, save_import, work_folder
from own_music_library import delete_rows, rows_of, undo_library
from own_music_prepare import COVER_NAMES, Outdated, back_to_waiting, make_plans, request_file
from playlist_config import configured_playlist_id, load_enabled_playlists, load_playlists, playlist_library_only
from replacement_apply import EDITS, copy_audio, open_library, playlist_updates, save_playlists
from runtime_paths import BEET_CMD, BEETS_CONFIG, MEDIA_DIR, TRASH_DIR
from song_deletion import files_of_unfinished_changes
from state_store import ReconciliationBusy, reconciliation_lock
from sync_playlist import sync_options, sync_playlist
from track_replacements import library_copy_id, read_request, replacement_queue, saved_candidate_path
from trash_retention import archive_song, prepare_orphan_trash


LOG = logging.getLogger(__name__)
# The files are added where they are, and moved once BeetList knows which entry belongs to which file.
IMPORT_SETTINGS = {"move": False, "copy": False, "link": False, "hardlink": False, "reflink": False, "delete": False, "incremental": False,
                   "duplicate_action": "keep", "singletons": False, "resume": False, "group_albums": False, "flat": False,
                   "log": None}


# What beets prints for a problem that the user can solve.
BEETS_ERRORS = {"permission": ("permission denied", "read-only file system"), "no_space": ("no space left", "quota exceeded")}


class SettingsLoader(yaml.SafeLoader):
    """Read settings like beets does, which allows a value to begin with a percent sign."""

    def check_plain(self) -> bool:
        return super().check_plain() or self.peek() == "%"


def import_settings() -> str:
    """Return the user's beets settings, except for how beets imports. Beets reads no second file beside the one it is given."""
    with BEETS_CONFIG.open(encoding="utf-8") as file:
        settings = yaml.load(file, Loader=SettingsLoader) or {}
    return yaml.safe_dump({**settings, "import": {**(settings.get("import") or {}), **IMPORT_SETTINGS}}, allow_unicode=True, sort_keys=False)


def run_beets(record: dict, *args: str, purpose: str = "import") -> None:
    # The settings can hold passwords, so they stay out of the folder that the dashboard reads.
    with NamedTemporaryFile("w", encoding="utf-8", prefix="beetlist-", suffix=".yaml") as settings:
        settings.write(import_settings())
        settings.flush()
        result = subprocess.run([BEET_CMD[0], "-c", settings.name, *args], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, encoding="utf-8", errors="replace")
    if result.returncode:
        LOG.error("Beets could not %s %s (exit code %s).", purpose, record["source"], result.returncode, extra={"details": result.stdout})
        raise subprocess.CalledProcessError(result.returncode, args[0], result.stdout)
    LOG.debug("Beets handled a file command", extra={"details": result.stdout})


# Library entries


def chosen_songs(record: dict) -> list[dict]:
    return [song for song in record["songs"] if song.get("plan")]


def save_items(record: dict) -> dict:
    """Mark the new library entries, and note which song has which."""
    folder, songs = library_folder(record["key"]), []
    with closing(open_library()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        for song in record["songs"]:
            if song.get("plan"):
                rows = rows_of(db, folder / song["ready"])
                if len(rows) != 1:
                    raise subprocess.CalledProcessError(0, "beet", f"{song['name']} has {len(rows)} library entries")
                marks = {"own_music": record["key"], DECLINED: " ".join(song["plan"]["declined"]),
                         "own_music_upgrade": "1" if record["decision"]["upgrade"] and not song["lossless"] else "",
                         # A better copy gets the links too.
                         EDITS: json.dumps({"links": song["links"]}) if song.get("links") else ""}
                db.executemany("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, ?, ?)",
                               [(rows[0][0], name, value) for name, value in marks.items() if value])
                song = {**song, "item_id": rows[0][0]}
            songs.append(song)
    return save_import({**record, "songs": songs})


def copy_to_library(record: dict) -> None:
    """Copy the prepared files into the library's storage, where nothing uses them yet. An interrupted copy never gets a final name."""
    ready, folder = work_folder(record["key"]) / "ready", library_folder(record["key"])
    folder.mkdir()
    for song in chosen_songs(record):
        target = folder / song["ready"]
        target.parent.mkdir(exist_ok=True)
        shutil.copyfile(ready / song["ready"], target)
        # The originals can go later, so the copy must have reached the disk.
        with target.open("rb+") as file:
            os.fsync(file.fileno())


def add_to_library(record: dict) -> dict:
    """Let beets add the files where they are."""
    folder = library_folder(record["key"])
    for name in sorted({Path(song["ready"]).parts[0] for song in chosen_songs(record)}):
        run_beets(record, "import", "-A", "-C", "-q", *(["-s"] if name == "songs" else []), str(folder / name))
    return save_items(record)


def current_path(db: sqlite3.Connection, item_id: int) -> Path:
    row = db.execute("SELECT path FROM items WHERE id = ?", (item_id,)).fetchone()
    if row is None:
        raise ValueError("A library entry of this import is gone.")
    return MEDIA_DIR / os.fsdecode(row[0])


def move_into_place(record: dict) -> dict:
    """Give the files the names that come from the user's beets settings."""
    items = [song["item_id"] for song in chosen_songs(record)]
    run_beets(record, "move", *[part for item_id in items for part in (",", f"id:{item_id}")][1:])
    with closing(open_library()) as db:
        found, folders = {item_id: current_path(db, item_id) for item_id in items}, {}
    unnamed = library_folder(record["key"])
    for path in found.values():
        if ".." in path.parts or not path.is_relative_to(MEDIA_DIR) or path.is_relative_to(unnamed) or not exportable_file(path, folders):
            raise ValueError("Beets did not put a file into the library.")
    shutil.rmtree(unnamed, ignore_errors=True)
    return save_import({**record, "songs": [
        {**song, "library_path": str(found[song["item_id"]])} if song.get("plan") else song for song in record["songs"]]})


def copy_covers(record: dict) -> None:
    """Put the image of an album beside its songs, unless there is one."""
    ready = work_folder(record["key"]) / "ready"
    albums = {}
    for song in chosen_songs(record):
        albums.setdefault(Path(song["ready"]).parent, []).append(Path(song["library_path"]).parent)
    for album, folders in albums.items():
        cover, target = next((ready / album).glob("cover.*"), None), Path(os.path.commonpath(folders))
        if cover is None or target == MEDIA_DIR or not target.is_relative_to(MEDIA_DIR):
            continue
        if not any(path.stem.casefold() in COVER_NAMES and path.suffix.lower() in IMAGES for path in target.iterdir()):
            copy_audio(cover, target / cover.name, mode=0o644, overwrite=True)


# Files that the new ones replace


def note_old_entries(record: dict, config_file: Path) -> dict:
    """Save the numbers of the replaced library entries, because they disappear on the way."""
    placed, songs = {entry["beets_id"] for entries in configured_local_entries(config_file).values() for entry in entries}, []
    with closing(open_library()) as db:
        for song in record["songs"]:
            if song.get("plan") and "old_ids" not in song:
                old = {path: rows[0][0] for path in song["plan"]["replaces"] if (rows := rows_of(db, Path(path)))}
                # The new file takes over one number, so a song that the user added to a playlist stays there.
                heir = max(old.values(), key=lambda number: (number in placed, number), default=None)
                song = {**song, "old_ids": old, "heir": heir, "placed": sorted(placed & set(old.values()) - {heir})}
            songs.append(song)
    return save_import({**record, "songs": songs})


def take_over_entry(song: dict, old: Path) -> None:
    """Remove the entry of a replaced file. The new file gets its number if that is the one to keep."""
    if old.exists():
        raise ValueError("A replaced file is still in the library.")
    number = song["old_ids"].get(str(old))
    with closing(open_library()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        delete_rows(db, rows_of(db, old))
        [(item_id, _)] = rows_of(db, Path(song["library_path"]))
        if number is not None and number == song["heir"] != item_id:
            if db.execute("SELECT 1 FROM items WHERE id = ?", (number,)).fetchone():
                raise ValueError("The library entry of a replaced file belongs to another song now.")
            db.execute("DELETE FROM item_attributes WHERE entity_id = ?", (number,))
            db.execute("UPDATE items SET id = ? WHERE id = ?", (number, item_id))
            db.execute("UPDATE item_attributes SET entity_id = ? WHERE entity_id = ?", (number, item_id))


def close_report(path: Path) -> None:
    """End the search for a correct file, because the user supplied one."""
    queue = replacement_queue()
    request = queue and queue / f"replacement-{library_copy_id(path)}.json"
    if not request or not request.exists():
        return
    with (queue / ".replacement-queue.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        job = read_request(request)
        try:
            candidate = saved_candidate_path(job, job["track_id"], library_copy_id(path))
        except (KeyError, TypeError, ValueError):
            candidate = None
        if candidate is not None:
            candidate.unlink(missing_ok=True)
        request.unlink(missing_ok=True)


def replace_file(record: dict, song: dict, old: Path) -> None:
    """Switch the playlists first, then move the old file to the trash. Each step can run again."""
    save_playlists(*playlist_updates(old, Path(song["library_path"]), "", shared=True, required=False))
    with closing(open_library()) as db:
        rows = rows_of(db, old)
        names = db.execute("SELECT title, artist, album FROM items WHERE id = ?", (rows[0][0],)).fetchone() if rows else (None, None, None)
    prepare_orphan_trash(TRASH_DIR)
    # Earlier versions of BeetList expect the time that every orphan has.
    archive_song(old, record["started_at"], {
        "reason": "superseded_by_own_music", "orphaned_at": record["started_at"], **dict(zip(("title", "artist", "album"), names)),
        "replacement_file": Path(song["library_path"]).relative_to(MEDIA_DIR).as_posix()}, trash_dir=TRASH_DIR)
    take_over_entry(song, old)
    close_report(old)


def save_imported_ids(record: dict, config_file: Path) -> None:
    """Tell the playlists which library entry a place belongs to that was chosen before the import."""
    wanted = {entry["beets_id"] for playlist in load_playlists(config_file) for entry in playlist.get("local_entries", [])}
    new = {number: song["item_id"] for song in chosen_songs(record)
           for number in (own_music.waiting_id(record["key"], song["id"]), *song["placed"]) if number in wanted}
    if new:
        playlist_config.save_imported_ids(new)


def affected_playlists(record: dict, config_file: Path) -> list[str]:
    track_ids = {track_id for song in chosen_songs(record) for track_id in song["plan"]["track_ids"]}
    items = {song["item_id"] for song in chosen_songs(record)}
    found = []
    for playlist in load_enabled_playlists(config_file):
        playlist_id = configured_playlist_id(playlist)
        try:
            state = state_store.load_playlist_state(playlist_id) or {}
            missing = {track.get("spotify_track_id") for track in state.get("missing") or ()}
        except (OSError, ValueError, AttributeError, TypeError):
            LOG.warning("Could not read the saved songs of %s", playlist["name"])
            continue
        if state and (missing & track_ids or any(entry["beets_id"] in items for entry in playlist.get("local_entries", []))):
            found.append(playlist_id)
    return found


# One import


def may_start(record: dict) -> bool:
    """Whether nothing else is busy with the same files and the library is there."""
    replaced = {Path(path) for song in chosen_songs(record) for path in song["plan"]["replaces"]}
    if replaced & files_of_unfinished_changes():
        return False
    if not MEDIA_DIR.is_dir():
        return False
    if next(MEDIA_DIR.iterdir(), None) is None:
        with closing(open_library()) as db:
            # An empty folder with a full database is a storage that isn't mounted.
            return db.execute("SELECT 1 FROM items").fetchone() is None
    return True


def check(record: dict, config_file: Path) -> None:
    """Make sure that everything is still as the user approved it."""
    if make_plans(record, config_file) != [song.get("plan") for song in record["songs"]]:
        raise Outdated("library_changed")
    if own_music_archive.free_bytes(MEDIA_DIR) - sum(song["size"] for song in chosen_songs(record)) < own_music_archive.KEEP_FREE:
        raise Outdated("no_space")
    for path in {Path(path) for song in chosen_songs(record) for path in song["plan"]["replaces"]}:
        if path.resolve() != path or not path.is_file():
            raise Outdated("library_changed")
        try:
            playlist_updates(path, path.with_name(".new" + path.suffix), "", shared=True, required=False)
        except (OSError, KeyError, ValueError):
            raise Outdated("playlist_file") from None


def take_over(key: str, config_file: Path) -> dict | None:
    """Claim a prepared import. From here on it can't be taken back."""
    with CHANGES:
        record = load_import(key)
        if record is None or record["status"] != "ready" or request_file(key).exists() or not may_start(record):
            return None
        try:
            check(record, config_file)
        except Outdated as problem:
            LOG.info("The import of %s waits for you again: %s", record["source"], problem.code)
            back_to_waiting(record, problem.code)
            return None
        return save_import({**record, "status": "importing", "error": None, "started_at": record.get("started_at") or now_utc().isoformat()})


def add_songs(record: dict, config_file: Path) -> dict:
    """Add the songs beside the files they replace. If one step fails, the library is as it was before."""
    # An interrupted import starts over.
    record = undo_library(record)
    try:
        copy_to_library(record)
        record = move_into_place(add_to_library(record))
        # From here on files are replaced, so it can only go forward.
        return save_import({**note_old_entries(record, config_file), "begun": True})
    except Exception:
        record = load_import(record["key"])
        try:
            undo_library(record)
        except Exception:
            LOG.exception("Could not take back what the import of %s added", record["source"])
            save_import({**record, "leftovers": True})
        raise


def into_library(record: dict, config_file: Path) -> dict:
    if not record.get("begun"):
        record = add_songs(record, config_file)
    copy_covers(record)
    for song in chosen_songs(record):
        for path in song["plan"]["replaces"]:
            replace_file(record, song, Path(path))
    songs = []
    with closing(open_library()) as db:
        for song in record["songs"]:
            songs.append({**song, "item_id": rows_of(db, Path(song["library_path"]))[0][0]} if song.get("plan") else song)
    record = {**record, "songs": songs}
    save_imported_ids(record, config_file)
    library_checks.rescan.set()
    publish_library_songs()
    return save_import({**record, "in_library": True, "playlists_left": affected_playlists(record, config_file)})


def update_playlists(record: dict, config_file: Path) -> dict:
    """Fill the gaps in the playlists without asking the streaming service."""
    enabled = {configured_playlist_id(playlist): playlist for playlist in load_enabled_playlists(config_file)}
    while record["playlists_left"]:
        playlist_id = record["playlists_left"][0]
        if playlist := enabled.get(playlist_id):
            try:
                sync_playlist(playlist_id, playlist["m3u_name"], cached_only=True, library_only=True, config_file=config_file,
                              configured_library_only=playlist_library_only(playlist), **sync_options(playlist))
            except ReconciliationBusy:
                raise
            except Exception:
                # The next check of the playlist finds the song.
                LOG.exception("Could not update the playlist %s after an import", playlist["name"])
        record = save_import({**record, "playlists_left": record["playlists_left"][1:]})
    return record


def finish(record: dict, config_file: Path) -> None:
    finished, songs = now_utc().isoformat(), chosen_songs(record)
    playlists = success_playlists(config_file, {track_id for song in songs for track_id in song["plan"]["track_ids"]})
    entries = []
    for song in songs:
        ids = song["plan"]["track_ids"]
        track = {"title": song["title"], "artists": [song["artist"]], **({"spotify_track_id": ids[0]} if ids else {})}
        used = list(dict.fromkeys(playlist_id for track_id in ids for playlist_id in playlists[track_id]))
        entries.append(success_entry("own_music", f"own_music:{record['key']}:{song['id']}", track, finished,
                                     playlist_ids=used or None, library_path=song["library_path"]))
    with reconciliation_lock():
        record_audio_successes(entries, config_file)
        save_import({**record, "status": "imported"})
    LOG.info("Added %s %s from %s to the library", len(songs), "song" if len(songs) == 1 else "songs", record["source"])


def error_code(error: Exception) -> str:
    if isinstance(error, subprocess.CalledProcessError):
        said = str(error.output).casefold()
        found = (code for code, texts in BEETS_ERRORS.items() if any(text in said for text in texts))
        return next(found, "beets")
    if isinstance(error, sqlite3.Error):
        return "library_db"
    if isinstance(error, PermissionError) or isinstance(error, OSError) and error.errno == errno.EROFS:
        return "permission"
    if isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT):
        return "no_space"
    return "unknown"


def import_next(config_file: Path) -> bool:
    """Carry out one prepared import, or go on with one that was interrupted. Return whether the library changed."""
    if own_music.root() is None:
        return False
    for record in sorted(load_imports(), key=lambda record: record["status"] != "importing"):
        if record["status"] not in ("ready", "importing"):
            continue
        try:
            if not record.get("in_library"):
                with reconciliation_lock():
                    if record["status"] == "ready" and (record := take_over(record["key"], config_file)) is None:
                        continue
                    record = into_library(record, config_file)
            elif record["status"] == "ready":
                record = save_import({**record, "status": "importing"})
            finish(update_playlists(record, config_file), config_file)
        except ReconciliationBusy:
            return False
        except Exception as error:
            LOG.exception("Could not import %s", record["source"])
            record = load_import(record["key"])
            save_import({**record, "status": "failed", "error": error_code(error)})
        return True
    return False
