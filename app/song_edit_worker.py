"""Change the metadata of library songs, as the dashboard asked for it."""

import errno
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import time
from contextlib import closing, suppress
from functools import cache
from hashlib import sha256
from pathlib import Path
from stat import S_IMODE
from tempfile import TemporaryDirectory

from mediafile import MediaFile, UnreadableFileError
from mutagen import MutagenError
from PIL import Image
from yaml import YAMLError

import better_copies
import library_checks
import lyrics
import song_links
import state_store
from lyrics_settings import load_settings as load_lyrics_settings
from audio_formats import AUDIO_EXTS, lyrics_sidecar_paths
import conversions
import file_choices
from kept_songs import follow_kept_song
from library_artwork import read_separate_cover
from local_playlist_tracks import exportable_file, library_database, playable_path, publish_library_songs
from lossless_upgrades import files_in_review
from orphan_status import follow_leaving_song, follow_replacement
from own_music import IMAGES, files_of_unfinished_imports
from own_music_archive import free_bytes
from own_music_import import run_beets
from own_music_library import rows_of
from own_music_prepare import COVER_NAMES
from rejected_audio import content_digest, packet_digest
from replacement_apply import (
    COPY_PREFIX, EDITS, EDITS_DUE, audio_digest, copy_audio, edits_due, file_users, open_library, playlist_updates, save_playlists, write_file,
)
from runtime_paths import MEDIA_DIR
from snapshot_requests import snapshot_request_file
from song_deletion import files_of_unfinished_changes, library_is_there
from song_details import cover_source, earlier_tags, edit_tags, embed_cover, front_cover, library_values, write_tags
from song_edits import reason_to_wait, request_file, requested_cover, saved_request, saved_requests
from state_store import _read_json, _write_json, reconciliation_lock
from track_ids import read_ids, write_track_ids
from track_files import publish_track_files, rename_in_report
from trash_retention import files_of_song


LOG = logging.getLogger(__name__)
# Files are copied and read again, so other work gets its turn in between.
PASS_SECONDS = 30
# When a new file that couldn't be changed gets another try.
DUE_AGAIN = 600
# What stays free on the disk while a file and its renamed copy are both there.
SPARE = 50 * 1024 ** 2
# How long a cover waits for the request that names it.
COVER_WAITS = 3600
TRACK_ID = re.compile(r"[A-Za-z0-9]{22}")
FAILED = (OSError, sqlite3.Error, KeyError, TypeError, ValueError, RuntimeError, YAMLError, MutagenError, UnreadableFileError,
          subprocess.SubprocessError)
# What the user chose for a song, and what a new file of it gets too. Lyrics are kept apart.
CHOSEN = ("tags", "cover", "links")
due_again = 0.0


class NotEditable(ValueError):
    """The change can't be made now. The code tells the operator why."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class Unfinished(RuntimeError):
    """The file has changed, but beets doesn't know it yet. The request stays until it does."""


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


def stand_in(db: sqlite3.Connection, beets_id: int, values: dict, path: Path, earlier: str | None) -> dict:
    """Return the album artist for a song whose file has none. beets can know one anyway, such as for a compilation."""
    if library_values(path, ["albumartist"])["albumartist"] or not {"artist", "albumartist"} & values.keys():
        return {}
    if earlier is not None:
        return {"albumartist": earlier}
    artist, album_artist, album_id = db.execute("SELECT artist, albumartist, album_id FROM items WHERE id = ?", (beets_id,)).fetchone()
    new = values.get("artist", artist)
    if "albumartist" in values:
        return {"albumartist": new}
    if new == artist or album_artist not in ("", None, artist):
        return {}
    others = db.execute("SELECT id, artist, albumartist FROM items WHERE album_id = ? AND id != ?", (album_id, beets_id)).fetchall()
    if any(row[1:] != (new, album_artist) for row in others):
        return {}
    # The whole album has the new artist now.
    for other, _, _ in others:
        db.execute("UPDATE items SET albumartist = ? WHERE id = ?", (new, other))
    if others:
        db.execute("UPDATE albums SET albumartist = ? WHERE id = ?", (new, album_id))
    return {"albumartist": new}


def update_library(beets_id: int, path: Path, names: list[str], finish, album_artist: str | None = None) -> None:
    """Give beets the new tags of a file, and save with `finish` what else belongs to this step."""
    with closing(open_library()) as db, db:
        db.execute("BEGIN IMMEDIATE")
        known = columns_of(db, "items")
        values = library_values(path, [name for name in names if name in known])
        if "albumartist" in known:
            values |= stand_in(db, beets_id, values, path, album_artist)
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
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError):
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


@cache
def files_with_ids() -> dict[str, set[Path]]:
    """Return which library files carry a Spotify track ID. This reads every file, so one pass does it once at most."""
    found = {}
    with closing(open_library()) as db:
        paths = [playable_path(path) for path, in db.execute("SELECT path FROM items")]
    for path in filter(None, paths):
        for track_id in read_ids(path)[0]:
            found.setdefault(track_id, set()).add(path)
    return found


def needed_ids(path: Path) -> list[str]:
    """Return every Spotify track that uses this file. After a change, its names may no longer lead to it."""
    known = read_ids(path)[0]
    missing = sorted(track_id for track_id in file_users(path)[0] if track_id not in known and TRACK_ID.fullmatch(track_id))
    # A track with its ID in two files has no file that is clearly its own.
    return known + [track_id for track_id in missing if not files_with_ids().get(track_id, set()) - {path}]


# One song


def kept_lyrics(saved: dict) -> dict:
    """Return the user's choice of lyrics, which changes of the other metadata don't touch."""
    return {"lyrics": saved["lyrics"]} if isinstance(saved.get("lyrics"), dict) else {}


def put_lyrics_in(path: Path, text: str) -> None:
    if (lyrics.read_inside(path) or "") != text or not text and lyrics.has_any_inside(path):
        change_file(path, lambda copy: lyrics.write_inside(copy, text))


def change_lyrics(config_file: Path, beets_id: int, path: Path, text: str) -> None:
    """Save the lyrics that the user chose, or remove the present ones. Old lyrics don't stay in another place."""
    settings, inside = load_lyrics_settings(config_file), lyrics.has_any_inside(path)
    try:
        present = lyrics.own_files(path)
    except ValueError:
        raise NotEditable("lyrics_link") from None
    if present and lyrics.shares_name(path):
        raise NotEditable("shared_lyrics")
    if inside or text and settings.inside:
        put_lyrics_in(path, text)
    if not text:
        lyrics.remove_beside(path)
    elif not settings.inside or settings.beside or present:
        lyrics.write_beside(path, text)

    def remember(db: sqlite3.Connection) -> None:
        save_edits(db, beets_id, {**load_edits(db, beets_id), "lyrics": {"text": text}})
    try:
        update_library(beets_id, path, ["lyrics"] if inside or settings.inside or not text else [], remember)
    except (OSError, sqlite3.Error) as error:
        raise Unfinished("The library is busy.") from error


def with_choices(earlier: dict | None, request: dict) -> dict | None:
    """Return an earlier change that also keeps these choices when it is taken back, except for what it set itself."""
    if not earlier:
        return None
    edits, taken_back = earlier["edits"], earlier.get("links", {})
    links = {service: entry for service, entry in request["links"].items() if ("recording" if service == "musicbrainz" else "tag") not in taken_back}
    tags = {name: value for name, value in request["tags"].items() if not {name, "genres" if name == "genre" else name} & earlier["tags"].keys()}
    added = {name: {**edits.get(name, {}), **values} for name, values in (("links", links), ("tags", tags)) if values}
    return {**earlier, "edits": {**edits, **added}}


def plan(path: Path, saved: dict, request: dict, album_artist: str | None) -> dict:
    """Return what beets has to remember for this change, before anything changes."""
    # A change that failed can have left its plan behind.
    saved = saved.get("previous", saved)
    if request["restore"]:
        earlier = saved.get("earlier")
        if not earlier:
            raise NotEditable("nothing")
        return {**earlier["edits"], **kept_lyrics(saved), "request": request["id"], "previous": saved, "restoring": {name: value for name, value in earlier.items() if name != "edits"}}
    earlier = {"tags": earlier_tags(path, request["tags"]), "edits": {name: saved[name] for name in CHOSEN if name in saved}}
    changed = {**kept_lyrics(saved), "request": request["id"], "previous": saved, "tags": {**saved.get("tags", {}), **request["tags"]}}
    changed.update({name: saved[name] for name in ("cover", "links") if name in saved})
    if request["links"]:
        earlier["links"] = song_links.earlier(path, request["links"])
        changed["links"] = {**saved.get("links", {}), **request["links"]}
        if not earlier["tags"] and not request["cover"] and request["links"].items() <= song_links.read(path).items():
            # The file has all of this already, so the last real change stays the one to take back.
            changed["same"] = with_choices(saved.get("earlier"), request)
    if {"artist", "albumartist"} & request["tags"].keys() and not MediaFile(path).albumartist:
        earlier["library"] = album_artist
    if request["cover"]:
        data = front_cover(path)
        earlier["cover"] = {"file": data and keep_cover(data), "source": cover_source(path)}
        changed["cover"] = new_cover(request["cover"])
    return {**changed, "earlier": earlier}


def change_details(beets_id: int, path: Path, request: dict) -> None:
    with closing(open_library()) as db:
        saved = load_edits(db, beets_id)
        [album_artist] = db.execute("SELECT albumartist FROM items WHERE id = ?", (beets_id,)).fetchone()
    if saved.get("request") != request["id"]:
        try:
            saved = plan(path, saved, request, album_artist)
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
            if "links" in before:
                song_links.restore(copy, before["links"])
        else:
            edit_tags(copy, request["tags"])
            if request["cover"]:
                embed_cover(copy, kept_cover(saved["cover"]))
            if request["links"]:
                song_links.write(copy, request["links"])
        if track_ids != read_ids(copy)[0]:
            write_track_ids(copy, track_ids)
            for track_id in track_ids:
                files_with_ids().setdefault(track_id, set()).add(path)

    try:
        change_file(path, change)
    except Exception:
        with closing(open_library()) as db, db:
            save_edits(db, beets_id, saved["previous"])
        raise
    kept = {name: value for name, value in saved.items() if value and name not in ("restoring", "previous", "same")}
    if "same" in saved:
        kept.pop("earlier", None)
        kept.update({"earlier": saved["same"]} if saved["same"] else {})
    # A tag that the file had already may be new to beets, if it missed an earlier change.
    names = dict.fromkeys([*before["tags"], *("genres" if name == "genre" else name for name in request["tags"]), *(song_links.RECORDING_TAGS if "recording" in before.get("links", {}) else ())])
    try:
        update_library(beets_id, path, list(names), lambda db: save_edits(db, beets_id, kept), before.get("library") if "restoring" in saved else None)
    except (OSError, sqlite3.Error) as error:
        raise Unfinished("The library is busy.") from error


KEEPS_NAME = {"twice": "beets lists the file twice", "playlist_file": "a playlist file differs from what BeetList saved"}


def check_rename(beets_id: int, path: Path) -> None:
    """Find out what would stop a new file name, before anything changes."""
    with closing(open_library()) as db:
        if [row[0] for row in rows_of(db, path)] != [beets_id]:
            raise NotEditable("twice")
    if free_bytes(MEDIA_DIR) < path.stat().st_size * 2 + SPARE:
        raise NotEditable("space")
    try:
        playlist_updates(path, path.with_name(".new" + path.suffix), "", shared=True, required=False)
    except (OSError, KeyError, ValueError):
        raise NotEditable("playlist_file") from None


def change_song(config_file: Path, beets_id: int, request: dict, file: Path) -> bool:
    """Carry out one request. It stays until everything is done, so a restart goes on with it."""
    if not library_is_there():
        raise NotEditable("library")
    with closing(open_library()) as db:
        path = library_path(db, beets_id)
    again = "from" in request
    if not again:
        if path != Path(request["path"]) or not exportable_file(path, {}):
            LOG.info("Did not change %s, because the library entry has another file now or the file is gone", request["title"])
            file.unlink(missing_ok=True)
            return False
        if not request.get("unfinished") and (reason := reason_to_wait(path, files_in_review(config_file))):
            raise NotEditable(reason)
        if request["restore"] and "to" not in request and (earlier := earlier_name(beets_id, path)):
            request = {**request, "to": earlier}
            _write_json(file, request)
        keeps_name = False
        if request["rename"] or "to" in request:
            try:
                check_rename(beets_id, path)
            except NotEditable as error:
                # Nobody chose a name here, so it doesn't stop the metadata.
                if "to" not in request or error.code not in KEEPS_NAME:
                    raise
                LOG.warning("%s can't get its earlier file name back, because %s", request["title"], KEEPS_NAME[error.code])
                keeps_name = True
        if request["tags"] or request["cover"] or request["links"] or request["restore"]:
            change_details(beets_id, path, request)
        if "lyrics" in request:
            change_lyrics(config_file, beets_id, path, request["lyrics"])
        if keeps_name:
            raise NotEditable("name")
        if request["rename"] or "to" in request:
            # The clock of a disk can be a little behind.
            request = {**request, "from": str(path), "renamed_at": time.time() - 2}
            _write_json(file, request)
    if "from" in request:
        rename_file(config_file, beets_id, request, again=again)
    LOG.info("Changed the metadata of %s", request["title"])
    return True


# File names


def earlier_name(beets_id: int, path: Path) -> str | None:
    """Return the name that the last change took from a file, if it isn't its present one. A later copy can have another format."""
    with closing(open_library()) as db:
        saved = load_edits(db, beets_id)
    name = (saved.get("previous", saved).get("earlier") or {}).get("path")
    if not name:
        return None
    earlier = (MEDIA_DIR / name).with_suffix(path.suffix)
    return None if earlier == path else earlier.relative_to(MEDIA_DIR).as_posix()


def remember_name(beets_id: int, old: Path) -> None:
    """Let the earlier metadata bring the file name back too. Of several names, the first one belongs to it."""
    with closing(open_library()) as db, db:
        saved = load_edits(db, beets_id)
        earlier = saved.get("earlier") or {"tags": {}, "edits": {name: saved[name] for name in CHOSEN if name in saved}}
        save_edits(db, beets_id, {**saved, "earlier": {"path": old.relative_to(MEDIA_DIR).as_posix(), **earlier}})


def copy_back(beets_id: int, old: Path, name: str) -> None:
    """Give a file the name that it had, as `beet move -c` does with a new one."""
    target = MEDIA_DIR / name
    with closing(open_library()) as db:
        taken = ".." in target.parts or bool(rows_of(db, target))
    if taken or target.exists() and audio_digest(target) != audio_digest(old):
        LOG.warning("Did not rename %s, because another file is called %s now", old.name, target.name)
        raise NotEditable("name")
    if not target.exists():
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            copy_audio(old, target, mode=S_IMODE(old.stat().st_mode))
        except OSError:
            LOG.warning("Could not copy %s to its earlier name", old.name, exc_info=True)
            raise NotEditable("name") from None
    with closing(open_library()) as db, db:
        db.execute("UPDATE items SET path = ? WHERE id = ?", (os.fsencode(name), beets_id))


def remove_unfinished_copies(old: Path, since: float) -> None:
    """Remove what a stopped or failed attempt left: new files that beets doesn't know and that hold nothing but the start of the old one."""
    with closing(open_library()) as db:
        known = {MEDIA_DIR / os.fsdecode(path) for path, in db.execute("SELECT path FROM items")}
    size = old.stat().st_size
    for copy in MEDIA_DIR.rglob("*"):
        if copy.suffix != old.suffix or copy in known or copy.is_symlink() or not copy.is_file():
            continue
        stat = copy.stat()
        if stat.st_mtime < since or stat.st_size > size or copy.samefile(old):
            continue
        with copy.open("rb") as left, old.open("rb") as whole:
            same = all(chunk == whole.read(len(chunk)) for chunk in iter(lambda: left.read(1024 * 1024), b""))
        if same:
            LOG.info("Removed the unfinished copy %s", copy.name)
            copy.unlink()


def remove_pending_files(since: float) -> None:
    """Remove the hidden files that a stopped attempt was still writing. Nothing else writes to the library now."""
    for pending in MEDIA_DIR.rglob(COPY_PREFIX + "*"):
        if pending.is_file() and not pending.is_symlink() and pending.stat().st_mtime >= since:
            pending.unlink()


def rename_file(config_file: Path, beets_id: int, request: dict, *, again: bool) -> None:
    """Give a file the name from the beets settings, or its earlier one. Until everything else knows it, both files are there."""
    old, title = Path(request["from"]), request["title"]

    def saved_path() -> str | bytes | None:
        with closing(open_library()) as db:
            row = db.execute("SELECT path FROM items WHERE id = ?", (beets_id,)).fetchone()
        return row and row[0]

    before = saved_path()
    if before is None:
        LOG.info("Did not rename %s, because it left the library", title)
        return

    def keep_name() -> None:
        with closing(open_library()) as db, db:
            db.execute("UPDATE items SET path = ? WHERE id = ?", (before if playable_path(before) == old else os.fsencode(old.relative_to(MEDIA_DIR)), beets_id))

    if again:
        remove_pending_files(request["renamed_at"])
    if playable_path(before) == old:
        if again:
            remove_unfinished_copies(old, request["renamed_at"])
        if "to" in request:
            copy_back(beets_id, old, request["to"])
        else:
            try:
                run_beets({"source": title}, "move", "-c", f"id:{beets_id}", purpose="rename")
            except subprocess.SubprocessError:
                remove_unfinished_copies(old, request["renamed_at"])
                raise NotEditable("name") from None
    after = saved_path()
    new, copy = playable_path(after), Path(os.path.normpath(MEDIA_DIR / os.fsdecode(after)))
    if copy == old:
        return
    if old.exists() and copy.exists() and copy.samefile(old):
        # The disk ignores upper and lower case, so there is only one file.
        keep_name()
        raise NotEditable("same_name")
    if new is None or not exportable_file(new, {}) or old.exists() and audio_digest(new) != audio_digest(old):
        keep_name()
        if copy.is_relative_to(MEDIA_DIR) and old.exists():
            copy.unlink(missing_ok=True)
        raise NotEditable("name")
    if old.exists():
        for source, target in zip(lyrics_sidecar_paths(old), lyrics_sidecar_paths(new)):
            if source.is_file() and target.exists() and audio_digest(source) != audio_digest(target):
                LOG.warning("Did not rename %s, because %s has the lyrics of another file", old.name, target.name)
                keep_name()
                new.unlink()
                raise NotEditable("name")
        new.chmod(S_IMODE(old.stat().st_mode))
        for source, target in zip(lyrics_sidecar_paths(old), lyrics_sidecar_paths(new)):
            if source.is_file() and not source.is_symlink() and not target.exists():
                copy_audio(source, target, mode=S_IMODE(source.stat().st_mode))
        better_copies.follow_file(config_file, old, new)
    save_playlists(*playlist_updates(old, new, "", shared=True, required=False))
    rename_in_histories(old, new)
    rename_in_report(old, new)
    follow_replacement(old, new)
    follow_leaving_song(old, new)
    follow_kept_song(old, new)
    file_choices.follow_file(old, new)
    conversions.follow_file(old, new)
    if "to" not in request:
        remember_name(beets_id, old)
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


def write_again(config_file: Path, beets_id: int) -> bool:
    """Write what the operator changed into a new file, for example after an upgrade. Return False if it has to wait."""
    with closing(open_library()) as db:
        path, saved = library_path(db, beets_id), load_edits(db, beets_id)
    if path is not None and (path in files_of_unfinished_changes() or path in files_of_unfinished_imports()):
        return False
    names = []
    if path is not None and exportable_file(path, {}) and (any(saved.get(name) for name in CHOSEN) or kept_lyrics(saved)):
        tags, chosen, settings = saved.get("tags") or {}, kept_lyrics(saved).get("lyrics"), load_lyrics_settings(config_file)
        names = [*earlier_tags(path, tags), *(["lyrics"] if chosen else []), *(song_links.RECORDING_TAGS if "musicbrainz" in saved.get("links", {}) else [])]

        def change(copy: Path) -> None:
            edit_tags(copy, tags)
            if saved.get("cover"):
                embed_cover(copy, kept_cover(saved["cover"]))
            if saved.get("links"):
                song_links.write(copy, saved["links"])
            if chosen and (lyrics.has_any_inside(copy) or settings.inside):
                lyrics.write_inside(copy, chosen["text"])
        if chosen and chosen["text"] and settings.beside:
            # This goes first, because a problem here must not change the audio file again with every try.
            try:
                if not lyrics.own_files(path):
                    lyrics.write_beside(path, chosen["text"])
            except ValueError as error:
                LOG.warning("%s", error)
        change_file(path, change)
        LOG.info("Kept your metadata in the new file of %s", MediaFile(path).title or path.stem)
    if path is None:
        return True
    update_library(beets_id, path, names, lambda db: db.execute("DELETE FROM item_attributes WHERE entity_id = ? AND key = ?", (beets_id, EDITS_DUE)))
    return True


def write_due(config_file: Path) -> int:
    global due_again
    if not edits_due.is_set() or time.monotonic() < due_again or not library_database().is_file():
        return 0
    done, left = 0, False
    with closing(open_library()) as db:
        known = "key" in columns_of(db, "item_attributes")
        waiting = [row[0] for row in db.execute("SELECT entity_id FROM item_attributes WHERE key = ? ORDER BY entity_id", (EDITS_DUE,))] if known else []
    # New files arrive under the same lock, so none can be missed here.
    edits_due.clear()
    for beets_id in waiting:
        try:
            finished = write_again(config_file, beets_id)
        except FAILED:
            LOG.exception("Could not write your metadata into the new file of a song. BeetList tries again")
            due_again, finished = time.monotonic() + DUE_AGAIN, False
        done, left = done + finished, left or not finished
    if left:
        edits_due.set()
    return done


def has_moved(beets_id: int, request: dict) -> bool:
    if "from" not in request:
        return False
    with closing(open_library()) as db:
        return library_path(db, beets_id) != Path(request["from"])


def failure_code(error: Exception) -> str:
    if isinstance(error, PermissionError):
        return "permission"
    return "space" if isinstance(error, OSError) and error.errno in (errno.ENOSPC, errno.EDQUOT) else "error"


def process_edits(config_file: Path) -> int:
    """Change the requested songs. The names of the library's songs are updated before the requests disappear."""
    waiting = {beets_id: request for beets_id, request in saved_requests().items() if not request.get("failed")}
    if not waiting and not (edits_due.is_set() and time.monotonic() >= due_again):
        return 0
    files_with_ids.cache_clear()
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
                current = saved_request(file) or request
                # Once the file has changed or the library uses a new name, only the rest can be done.
                if not isinstance(error, Unfinished) and not has_moved(beets_id, current):
                    LOG.exception("Could not change the metadata of %s", request["title"])
                    _write_json(file, {**current, "failed": failure_code(error)})
                elif not current.get("unfinished"):
                    LOG.warning("Changed %s. The rest follows when the library or the playlists can be changed", request["title"], exc_info=True)
                    _write_json(file, {**current, "unfinished": True})
        done = len(finished) + write_due(config_file)
        if done:
            library_checks.rescan.set()
            publish_library_songs()
            # The page shows the saved details as soon as the requests are gone.
            publish_track_files(config_file)
            for file in finished:
                file.unlink(missing_ok=True)
            remove_unused_covers()
    return done
