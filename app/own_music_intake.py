"""Take finished uploads into the import folder. The dashboard is reachable from the network, so nothing it wrote is trusted."""

import errno
import logging
import shutil
import stat
import time
from contextlib import suppress
from datetime import datetime
from hashlib import sha256
from pathlib import Path, PurePosixPath
from time import monotonic

import own_music
from library_artwork import PillowImage, read_separate_cover
from own_music import AUDIO, CHANGES, KEY, inbox, load_import, save_import, work_folder
from own_music_prepare import move_file
from own_music_upload import (CANCELLED, FINISHED, MANIFEST, PROBLEM, TAKEN, UploadProblem, check_limits, last_change, load_manifest, read_problem,
                              upload_folders, uploads_folder)
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)
KEEP_UNFINISHED = 24 * 3600
PREFIX = "incoming-"
TRY_AGAIN = 60
# When an upload with a problem gets its next turn.
later: dict[str, float] = {}
DISK_PROBLEMS = {errno.ENAMETOOLONG: "name", errno.EINVAL: "name", errno.EILSEQ: "name", errno.ENOSPC: "no_space", errno.EDQUOT: "no_space"}


def incoming_folder(upload_id: str) -> Path:
    return own_music.root() / "work" / f"{PREFIX}{upload_id}"


def building_folder(upload_id: str) -> Path:
    return own_music.root() / "work" / f"new-{upload_id}"


def pending_copy(upload_id: str) -> Path:
    """Return where files for an inbox on another disk are copied to. The search for music leaves hidden names alone."""
    return inbox() / f".beetlist-{upload_id}"


def take_next(scanner: own_music.Scanner) -> bool:
    """Take one finished upload, and return whether there was one. An upload with a problem doesn't stop the others."""
    # A restart can have come in between.
    started = [folder.name.removeprefix(PREFIX) for folder in sorted((own_music.root() / "work").glob(PREFIX + "*"))]
    for upload_id in dict.fromkeys([*filter(KEY.fullmatch, started), *(folder.name for folder in upload_folders())]):
        folder = uploads_folder() / upload_id
        if monotonic() < later.get(upload_id, 0) and not (folder / CANCELLED).exists():
            continue
        try:
            taken = take(upload_id, scanner)
        except (OSError, ValueError) as error:
            if folder.is_dir() or incoming_folder(upload_id).is_dir():
                report_problem(folder, error)
                later[upload_id] = monotonic() + TRY_AGAIN
            continue  # Otherwise it was cancelled just now.
        later.pop(upload_id, None)
        if taken:
            return True
    return False


def take(upload_id: str, scanner: own_music.Scanner) -> bool:
    folder, incoming = uploads_folder() / upload_id, incoming_folder(upload_id)
    if (folder / CANCELLED).exists():
        for path in (building_folder(upload_id), incoming, pending_copy(upload_id), folder):
            remove(path)
        LOG.info("Deleted an upload that was discarded")
        return True
    if incoming.is_dir():
        put_into_inbox(incoming, scanner)
    elif (folder / TAKEN).exists() or not (folder / FINISHED).exists():
        if time.time() - last_change(folder) > KEEP_UNFINISHED:
            if not (folder / TAKEN).exists():
                LOG.info("Deleted an upload that nobody finished for a day")
            shutil.rmtree(folder)
        return False
    else:
        manifest = load_manifest(folder)
        check_limits(manifest["files"])
        if "cover" in (manifest["goal"] or {}):
            if not is_file_of_size(folder / "1", manifest["files"][0]["size"]):
                raise ValueError("The cover is missing.")
            use_cover(manifest["goal"], folder / "1")
        else:
            put_into_inbox(collect(folder, manifest), scanner)
    mark_taken(folder)
    remove(incoming)
    return True


def mark_taken(folder: Path) -> None:
    """Keep a note for a day, because the browser asks again if it didn't get the answer."""
    if not folder.is_dir():
        return
    _write_json(folder / TAKEN, {})
    for path in folder.iterdir():
        if path.name not in {MANIFEST, FINISHED, TAKEN}:
            remove(path)


def report_problem(folder: Path, error: OSError | ValueError) -> None:
    """Tell the page why a complete upload doesn't go on. The files stay until the user discards them."""
    code = error.code if isinstance(error, UploadProblem) else DISK_PROBLEMS.get(error.errno, "failed") if isinstance(error, OSError) else "damaged"
    if read_problem(folder) == code:
        return
    LOG.warning("An upload can't be taken over (%s): %s", code, error)
    if folder.is_dir():
        with suppress(OSError):
            _write_json(folder / PROBLEM, {"code": code})


def arranged(manifest: dict) -> list[str]:
    """Return where each file goes. Several loose files share a folder, so that an album stays together."""
    names = [file["name"] for file in manifest["files"]]
    loose = [name for name in names if "/" not in name and not name.lower().endswith(".zip")]
    if len(loose) < 2 and all(PurePosixPath(name).suffix.lower() in AUDIO for name in loose):
        return names
    try:
        started = datetime.fromisoformat(manifest["started_at"]).astimezone()
        # A colon isn't allowed in names on Windows shares.
        folder = f"Uploaded {started:%Y-%m-%d %H.%M}"
    except (OverflowError, ValueError):
        folder = "Uploaded"
    return [f"{folder}/{name}" if name in loose else name for name in names]


def is_file_of_size(path: Path, size: int) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size == size


def collect(folder: Path, manifest: dict) -> Path:
    """Give the files their names in a folder that only the monitor changes. This can be repeated after a restart."""
    building = building_folder(folder.name)
    for number, (file, name) in enumerate(zip(manifest["files"], arranged(manifest)), 1):
        target = building / "files" / name
        if is_file_of_size(target, file["size"]):
            continue
        if not is_file_of_size(folder / str(number), file["size"]):
            raise ValueError(f"{name} is incomplete.")
        target.parent.mkdir(parents=True, exist_ok=True)
        move_file(folder / str(number), target)
    _write_json(building / "goal.json", {"goal": manifest["goal"]})
    building.rename(incoming_folder(folder.name))
    return incoming_folder(folder.name)


def free_place(entry: Path) -> Path:
    place, number = inbox() / entry.name, 2
    while place.exists() or place.is_symlink():
        place = inbox() / (f"{entry.name} ({number})" if entry.is_dir() else f"{entry.stem} ({number}){entry.suffix}")
        number += 1
    return place


def move_entry(entry: Path, place: Path, pending: Path) -> None:
    """Move a file or folder at once, also if the inbox is on another disk."""
    try:
        entry.rename(place)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    remove(pending)
    for path in (entry, *sorted(entry.rglob("*"))):
        target = pending / path.relative_to(entry)
        if path.is_dir():
            target.mkdir()
        else:
            shutil.copy2(path, target)
    pending.rename(place)
    remove(entry)


def remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def has_arrived(entry: Path, place: Path) -> bool:
    """Return whether everything that is left of a file or folder is in its place already."""
    files = [path for path in (entry, *entry.rglob("*")) if not path.is_dir()]
    return place.exists() and all(is_file_of_size(place / path.relative_to(entry), path.lstat().st_size) for path in files)


def put_into_inbox(incoming: Path, scanner: own_music.Scanner) -> None:
    """Move the files of an upload to where the user could have copied them. This can be repeated after a restart."""
    notes = _read_json(incoming / "goal.json") or {}
    goal, places = notes.get("goal"), notes.get("places", {})
    files, pending = incoming / "files", pending_copy(incoming.name.removeprefix(PREFIX))
    for entry in sorted(files.iterdir()) if files.is_dir() else ():
        place = inbox() / places[entry.name] if entry.name in places else None
        if place and not pending.exists() and has_arrived(entry, place):
            # Only the copy on this disk was left.
            remove(entry)
            continue
        if place is None or place.exists() or place.is_symlink():
            place = free_place(entry)
            places[entry.name] = place.name
            _write_json(incoming / "goal.json", {"goal": goal, "places": places})
        if goal:
            own_music.save_goals({**own_music.load_goals(), place.name: goal})
        move_entry(entry, place, pending)
        LOG.info("%s arrived in the import folder", place.name)
    # If this doesn't work, the search for music only waits a minute, as it does for copied files.
    with suppress(OSError):
        scanner.skip_wait(list(places.values()))


def use_cover(goal: dict, path: Path) -> None:
    """Keep an image for the library copies of some songs."""
    with CHANGES:
        record = load_import(goal["cover"])
        if record is None or record["status"] != "waiting":
            LOG.info("A cover came too late for its import")
            return
        try:
            cover = read_separate_cover(path)
        except (OSError, ValueError, SyntaxError, PillowImage.DecompressionBombError):
            cover = None
        if cover is None:
            save_import({**record, "error": "cover"})
            return
        folder = work_folder(record["key"]) / "covers"
        folder.mkdir(exist_ok=True)
        name = sha256(cover.data).hexdigest()[:32] + (".png" if cover.data.startswith(b"\x89PNG") else ".jpg")
        (folder / name).write_bytes(cover.data)
        songs = [{**song, "cover": name} if song["id"] in goal["songs"] else song for song in record["songs"]]
        save_import({**record, "songs": songs, "error": None})
        used = {song.get("cover") for song in songs}
        for old in folder.iterdir():
            if old.name not in used:
                old.unlink()
