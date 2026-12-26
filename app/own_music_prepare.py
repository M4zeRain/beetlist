"""Carry out the user's choices for imported music, except for the import into the library itself."""

import errno
import json
import logging
import os
import re
import shutil
import sqlite3
import subprocess
import unicodedata
from contextlib import suppress
from pathlib import Path
from time import monotonic

from mediafile import Image, ImageType, MediaFile

import own_music
import own_music_archive
from failure_backoff import now_utc
from own_music import (
    CHANGES, IMAGES, KEY, arrange, disc_parent, find_sources, imported_folder, inbox, load_import, load_imports, save_import, signature, song_path,
    work_folder,
)
from own_music_library import undo_library
from own_music_match import CHOICES, TRACK_ID, Catalog
from replacement_apply import write_file
from snapshot_requests import snapshot_request_file
from state_store import ReconciliationBusy, _read_json, reconciliation_lock
from track_ids import read_ids, write_track_ids


LOG = logging.getLogger(__name__)
ACTIONS = ("approve", "tags", "remove", "cancel", "retry")
TEXT_FIELDS = ("title", "artist", "album", "albumartist")
NUMBER_FIELDS = ("track", "disc", "year")
# Control characters, line and paragraph separators, and halves of characters.
NO_NAME = {"Cc", "Zl", "Zp", "Cs"}
OPTIONS = ("convert", "delete_originals", "upgrade")
KEPT_IMPORTS = 50
CONVERT_TIMEOUT = 900
COVER_NAMES = ("cover", "front", "folder", "album")
# When BeetList tries again to put originals away, and for which imports it waits.
FINISH_AGAIN = 300
later: dict[str, float] = {}
# What to tell the user if a request fails for a reason outside of BeetList.
REQUEST_ERRORS = {"remove": "not_removed", "retry": "not_undone", "cancel": "not_undone"}


class Outdated(ValueError):
    """The approval no longer fits. The code tells the user why."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


# Requests from the dashboard


def request_file(key: str) -> Path | None:
    marker = snapshot_request_file()
    if not KEY.fullmatch(key):
        raise ValueError("Invalid import.")
    return marker and marker.with_name(f"own-music-{key}.json")


def originals_request() -> Path | None:
    marker = snapshot_request_file()
    return marker and marker.with_name("own-music-delete-originals")


def originals_failed() -> Path:
    """Return the file that says that the last deletion didn't get far."""
    return own_music.root() / "work/originals-failed"


def request_action(key: str, request: dict) -> bool:
    """Ask the monitor for one change. Return False while it still works on the last one."""
    file = request_file(key)
    if file is None:
        raise OSError("The monitor can't be asked to import music.")
    try:
        write_file(file, lambda output: output.write(json.dumps(request).encode()), mode=0o600, overwrite=False)
    except FileExistsError:
        return False
    return True


def request_originals_deletion() -> bool:
    file = originals_request()
    if file is None:
        raise OSError("The monitor can't be asked to delete files.")
    file.touch()
    return True


def valid_tags(tags: object) -> dict:
    if not isinstance(tags, dict):
        raise ValueError("Invalid tags.")
    found = {}
    for name in TEXT_FIELDS:
        if name in tags:
            if not isinstance(tags[name], str) or len(tags[name]) > 500 or any(unicodedata.category(letter) in NO_NAME for letter in tags[name]):
                raise ValueError("A name has characters that can't be saved.")
            found[name] = tags[name].strip()
    for name in NUMBER_FIELDS:
        if tags.get(name) is not None:
            if type(tags[name]) is not int or not 0 <= tags[name] <= 9999:
                raise ValueError("A number is too large.")
            found[name] = tags[name] or None
    return found


def valid_decision(record: dict, request: dict) -> dict:
    """Check an approval. Every song that can be imported needs an answer."""
    songs = request.get("songs")
    if not isinstance(songs, dict) or any(type(request.get(name)) is not bool for name in OPTIONS):
        raise ValueError("Invalid approval.")
    known = {str(song["id"]) for song in record["songs"] if song["problem"] is None}
    if songs.keys() != known or not known:
        raise ValueError("The songs of this import changed. Look at them again.")
    decisions = {}
    for number, choice in songs.items():
        if (not isinstance(choice, dict) or choice.get("choice") not in (None, *CHOICES)
                or not isinstance(choice.get("tracks"), list) or not isinstance(choice.get("replaces"), list)
                or not all(isinstance(track, str) and TRACK_ID.fullmatch(track) for track in choice["tracks"])
                or not isinstance(choice.get("files", []), list) or not all(isinstance(path, str) for path in [*choice["replaces"], *choice.get("files", [])])):
            raise ValueError("Invalid approval.")
        decisions[number] = {name: choice[name] for name in ("tracks", "files", "choice", "replaces") if name in choice}
    if all(choice["choice"] == "skip" for choice in decisions.values()):
        raise ValueError("Every song is skipped, so there is nothing to import.")
    return {"songs": decisions, **{name: request[name] for name in OPTIONS}}


def process_requests(config_file: Path) -> None:
    marker = snapshot_request_file()
    if marker is None:
        return
    for file in sorted(marker.parent.glob("own-music-*.json")):
        match = re.fullmatch(r"own-music-([a-f0-9]{32})\.json", file.name)
        if match is None:
            continue
        action = None
        try:
            request = _read_json(file)
            if isinstance(request, dict) and request.get("action") in ACTIONS:
                action = request["action"]
                # The import itself runs elsewhere, and must not start halfway through this.
                with CHANGES:
                    if record := load_import(match[1]):
                        handle(record, request)
        except ReconciliationBusy:
            continue
        except (KeyError, TypeError, ValueError, AttributeError):
            LOG.warning("Left out a damaged request for an import")
        except (OSError, sqlite3.Error):
            LOG.exception("Could not carry out a request for an import")
            with CHANGES:
                if record := load_import(match[1]):
                    save_import({**record, "error": REQUEST_ERRORS.get(action, "failed")})
        file.unlink(missing_ok=True)
    originals = originals_request()
    if originals.exists():
        originals_failed().unlink(missing_ok=True)
        if not delete_kept_originals():
            originals_failed().touch()
        originals.unlink(missing_ok=True)


def handle(record: dict, request: dict) -> None:
    action, status = request["action"], record["status"]
    # Once files are replaced, the import can only go forward.
    begun = bool(record.get("begun"))
    if record.get("leftovers") and action in ("retry", "cancel"):
        with reconciliation_lock():
            record = undo_library(record)
    if action == "retry" and status == "failed":
        save_import({**record, "status": "importing" if begun else "ready", "error": None})
    elif action == "cancel" and not begun and status in ("approved", "ready", "failed"):
        back_to_waiting(record)
        LOG.info("The import of %s waits for you again", record["source"])
    elif action == "remove" and status in own_music.UNDECIDED:
        remove_import(record)
    elif action == "tags" and status == "waiting":
        songs = [dict(song) for song in record["songs"]]
        for number, tags in request["songs"].items():
            song = next(song for song in songs if str(song["id"]) == number and song["problem"] in (None, "names"))
            tags = valid_tags(tags)
            song.update(tags, edited={**song.get("edited", {}), **tags})
            song["problem"] = None if (song["title"] or "").strip() and (song["artist"] or "").strip() else "names"
            song.pop("same_audio", None)
        arrange(songs)
        save_import({**record, "songs": songs, "error": None})
    elif action == "approve" and status == "waiting":
        save_import({**record, "status": "approved", "error": None, "decision": valid_decision(record, request),
                     "approved_at": now_utc().isoformat()})
        LOG.info("You approved the import of %s", record["source"])


def back_to_waiting(record: dict, error: str | None = None) -> None:
    shutil.rmtree(work_folder(record["key"]) / "ready", ignore_errors=True)
    songs = [{name: value for name, value in song.items() if name not in ("ready", "plan", "converted")} for song in record["songs"]]
    save_import({**record, "status": "waiting", "error": error, "decision": None, "songs": songs})


# The user's own files


def current_signature(record: dict) -> list | None:
    """Describe the source as it is now, also with files that were added since."""
    path = inbox() / record["source"]
    if record["kind"] == "unreadable":
        raise PermissionError(errno.EACCES, "Permission denied", str(path))
    try:
        if record["kind"] != "folder":
            return signature(path, [path])
        found = next((files for source, kind, files in find_sources(inbox()) if source == path and kind == "folder"), None)
        return None if found is None else signature(path, found)
    except FileNotFoundError:
        return None


def unchanged_files(record: dict) -> list[Path]:
    """Return the user's files of this import that are still the ones BeetList read."""
    source, files = inbox() / record["source"], []
    for name, size, changed in record["signature"]:
        path = source if record["kind"] != "folder" else source / name
        try:
            info = path.lstat()
        except (FileNotFoundError, NotADirectoryError):
            continue
        if [info.st_size, info.st_mtime_ns] == [size, changed]:
            files.append(path)
    return files


def remove_empty_folders(folder: Path) -> None:
    """Remove a folder and its parents in the inbox, as far as nothing is left in them."""
    if folder == inbox() or not folder.is_relative_to(inbox()):
        return
    # An empty folder does no harm, so one that can't be deleted is no reason to stop.
    with suppress(OSError):
        for child in sorted((path for path in folder.rglob("*") if path.is_dir() and not path.is_symlink()), reverse=True):
            if next(child.iterdir(), None) is None:
                child.rmdir()
        while folder != inbox() and folder.is_dir() and next(folder.iterdir(), None) is None:
            folder.rmdir()
            folder = folder.parent


def source_folder(record: dict) -> Path:
    source = inbox() / record["source"]
    return source if record["kind"] == "folder" else source.parent


def remove_import(record: dict) -> None:
    """Delete a waiting import with its files. The page asked for a confirmation."""
    if current_signature(record) != record["signature"]:
        save_import({**record, "error": "changed"})
        return
    for path in unchanged_files(record):
        path.unlink()
    remove_empty_folders(source_folder(record))
    own_music.forget_import(record["key"])
    LOG.info("Removed %s from the import folder", record["source"])


def delete_kept_originals() -> bool:
    """Delete the originals of finished imports, and return whether all of them are gone."""
    complete = True
    for path in imported_folder().iterdir():
        try:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            else:
                path.unlink()
        except OSError:
            LOG.exception("Could not delete the originals in %s", path.name)
            complete = False
    if complete:
        LOG.info("Deleted the originals of finished imports")
    return complete


# Copies for the library


def decoded_digest(path: Path) -> str:
    """Identify the decoded sound, so that two formats can be compared."""
    return subprocess.run(
        ["nice", "-n", "15", "ffmpeg", "-nostdin", "-v", "error", "-protocol_whitelist", "file,pipe", "-i", f"file:{path}",
         "-map", "0:a:0", "-c:a", "pcm_s32le", "-f", "md5", "pipe:1"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=CONVERT_TIMEOUT, text=True).stdout.strip()


def convert_to_flac(path: Path) -> Path | None:
    """Convert a copy, and keep the FLAC only if it decodes to exactly the same sound."""
    target = path.with_suffix(".flac")
    try:
        subprocess.run(
            ["nice", "-n", "15", "ffmpeg", "-nostdin", "-v", "error", "-y", "-protocol_whitelist", "file,pipe", "-i", f"file:{path}",
             "-map", "0:a:0", "-map_metadata", "-1", "-c:a", "flac", "-compression_level", "8", f"file:{target}"],
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, check=True, timeout=CONVERT_TIMEOUT)
        if decoded_digest(target) != decoded_digest(path):
            raise ValueError("FLAC can't hold this sound.")
        before, after = MediaFile(path), MediaFile(target)
        after.update({name: value for name, value in before.as_dict().items() if value not in (None, [], "")})
        after.save()
        write_track_ids(target, read_ids(path)[0])
    except (OSError, ValueError, subprocess.SubprocessError):
        LOG.warning("Kept %s in its format, because it can't be converted without a change", path.name)
        target.unlink(missing_ok=True)
        return None
    path.unlink()
    return target


def edit_tags(path: Path, tags: dict) -> None:
    audio = MediaFile(path)
    for name, value in tags.items():
        setattr(audio, name, value)
    audio.save()


def embed_cover(path: Path, cover: Path) -> None:
    """Replace the front cover, and keep other pictures such as the back."""
    audio = MediaFile(path)
    others = [image for image in audio.images or () if image.type not in (None, ImageType.front, ImageType.other)]
    audio.images = [Image(cover.read_bytes(), type=ImageType.front), *others]
    audio.save()


def cover_image(record: dict, folder: str) -> dict | None:
    """Return the image that belongs to an album: a known name first, or the only one."""
    images = [image for image in record["images"] if Path(image["name"]).suffix.lower() in IMAGES]
    images = [image for image in images if disc_parent(image["name"]) == folder] or images
    named = [image for name in COVER_NAMES for image in images if Path(image["name"]).stem.casefold() == name]
    return next(iter(named), images[0] if len(images) == 1 else None)


def make_plans(record: dict, config_file: Path) -> list[dict | None]:
    """Work out what happens to each song now, and stop if it isn't what the user saw."""
    catalog, plans = Catalog(config_file), []
    for song in record["songs"]:
        decision = record["decision"]["songs"].get(str(song["id"]))
        if decision is None:
            plans.append(None)
            continue
        try:
            plan = catalog.plan(song, decision)
        except ValueError:
            raise Outdated("library_changed") from None
        if plan is not None and set(plan["replaces"]) != set(decision["replaces"] if decision["choice"] == "use" else []):
            raise Outdated("library_changed")
        if plan is not None and plan["replaces"] and os.environ.get("BEETLIST_MANAGE_TRASH") != "1":
            raise Outdated("no_trash")
        plans.append(plan)
    replaced = [path for plan in plans if plan for path in plan["replaces"]]
    used = [track_id for plan in plans if plan for track_id in plan["track_ids"]]
    if len(set(replaced)) != len(replaced) or len(set(used)) != len(used):
        raise Outdated("used_twice")
    return plans


def prepare(record: dict, config_file: Path) -> None:
    if record["kind"] != "zip" and current_signature(record) != record["signature"]:
        raise Outdated("changed")
    plans = make_plans(record, config_file)
    ready = work_folder(record["key"]) / "ready"
    shutil.rmtree(ready, ignore_errors=True)
    chosen = [song for song, plan in zip(record["songs"], plans) if plan is not None]
    if own_music_archive.free_bytes(own_music.root()) - sum(song["size"] for song in chosen) < own_music_archive.KEEP_FREE:
        raise Outdated("no_space")
    songs, sizes, covers = [], {}, []
    for song in chosen:
        sizes[song["group"]] = sizes.get(song["group"], 0) + 1
    for song, plan in zip(record["songs"], plans):
        song = {**song, "plan": plan, "converted": None}
        if plan is not None:
            source = song_path(record, song)
            folder = song["group"] if song["group"] and sizes[song["group"]] > 1 else "songs"
            target = ready / folder / f"{song['id']}{source.suffix.lower()}"
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            if song.get("edited"):
                edit_tags(target, song["edited"])
            if record["decision"]["convert"] and song["format"] in ("WAVE", "AIFF") and own_music.has_ffmpeg():
                flac = convert_to_flac(target)
                song["converted"], target = flac is not None, flac or target
            if plan["track_ids"] or read_ids(target)[0]:
                write_track_ids(target, plan["track_ids"])
            song["ready"] = str(target.relative_to(ready))
            if song.get("cover"):
                embed_cover(target, work_folder(record["key"]) / "covers" / song["cover"])
            if folder != "songs" and next(target.parent.glob("cover.*"), None) is None:
                album, cover = [other for other in chosen if other["group"] == song["group"]], cover_image(record, disc_parent(song["name"]))
                mine = next((other["cover"] for other in album if other.get("cover")), None)
                # A new cover for one song isn't the picture of an album that has another one.
                if mine and (all(other.get("cover") == mine for other in album)
                             or cover is None and not any(other.get("has_cover", True) for other in album if not other.get("cover"))):
                    shutil.copyfile(work_folder(record["key"]) / "covers" / mine, target.parent / f"cover{Path(mine).suffix}")
                elif cover:
                    shutil.copyfile(song_path(record, cover), target.parent / f"cover{Path(cover['name']).suffix.lower()}")
                    covers.append(cover["file"])
        songs.append(song)
    if record["kind"] != "zip" and current_signature(record) != record["signature"]:
        # A file was still being copied, so the prepared one can be half old and half new.
        raise Outdated("changed")
    save_import({**record, "status": "ready", "songs": songs, "covers": covers})


def prepare_next(config_file: Path) -> bool:
    """Prepare one approved import. An interrupted one starts over."""
    record = next((record for record in load_imports() if record["status"] == "approved"), None)
    if record is None:
        return False
    try:
        prepare(record, config_file)
    except Outdated as problem:
        LOG.info("The import of %s waits for you again: %s", record["source"], problem.code)
        back_to_waiting(record, problem.code)
    except (OSError, ValueError, subprocess.SubprocessError):
        LOG.exception("Could not prepare %s for the library", record["source"])
        back_to_waiting(record, "failed")
    return True


# After the import


def finish_next() -> bool:
    """Put the originals of one finished import where the user wants them."""
    for record in load_imports():
        if record["status"] != "imported" or monotonic() < later.get(record["key"], 0):
            continue
        try:
            put_away(record)
            later.pop(record["key"], None)
            return True
        except OSError:
            LOG.exception("Could not put the originals of %s away", record["source"])
            later[record["key"]] = monotonic() + FINISH_AGAIN
            save_import({**load_import(record["key"]), "error": "not_moved"})
    return False


def move_file(path: Path, place: Path) -> None:
    """Move a file. A copy is only made for another disk, so a file that can't be deleted isn't copied again and again."""
    try:
        path.rename(place)
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
        shutil.copy2(path, place)
        path.unlink()


def put_away(record: dict) -> None:
    complete = all(song.get("plan") is not None and song.get("item_id") for song in record["songs"])
    in_library = {song["file"] for song in record["songs"]} | set(record.get("covers", ()))
    # A ZIP file can't be deleted in part, so one that holds more stays.
    whole = record["kind"] != "zip" or not record["ignored"] and all(image["file"] in in_library for image in record["images"])
    # A download from a link is no original of the user, and the library keeps its page.
    downloaded = "link" in (record.get("goal") or {})
    delete = (downloaded or record["decision"]["delete_originals"]) and complete and whole
    if "originals_to" not in record:
        # Save the place first, so that a restart goes on with the same one.
        name, number = Path(record["source"]), 2
        while (target := imported_folder() / name).exists() or target.is_symlink():
            source = Path(record["source"])
            name = source.with_name(f"{source.name} ({number})" if record["kind"] == "folder" else f"{source.stem} ({number}){source.suffix}")
            number += 1
        record = save_import({**record, "originals_to": str(name)})
    target = imported_folder() / record["originals_to"]
    for path in unchanged_files(record):
        name = str(path.relative_to(inbox() / record["source"])) if record["kind"] == "folder" else path.name
        if delete and (record["kind"] != "folder" or name in in_library):
            path.unlink()
            continue
        # What isn't in the library is never deleted with the rest.
        place = target / name if record["kind"] == "folder" else target
        place.parent.mkdir(parents=True, exist_ok=True)
        move_file(path, place)
    remove_empty_folders(source_folder(record))
    clean_up(record)
    save_import({**record, "status": "done", "error": None, "originals": "deleted" if delete else "kept", "finished_at": now_utc().isoformat()})
    LOG.info("Finished the import of %s", record["source"])
    done = [row for row in load_imports() if row["status"] == "done"]
    for old in sorted(done, key=lambda row: row["finished_at"])[:-KEPT_IMPORTS]:
        own_music.forget_import(old["key"])


def clean_up(record: dict) -> None:
    for name in ("ready", "unpacked", "covers"):
        shutil.rmtree(work_folder(record["key"]) / name, ignore_errors=True)
