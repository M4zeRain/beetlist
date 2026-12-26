"""Take finished uploads into the import folder. The dashboard is reachable from the network, so nothing it wrote is trusted."""

import errno
import logging
import shutil
import stat
import time
from datetime import datetime
from hashlib import sha256
from pathlib import Path, PurePosixPath

import own_music
from library_artwork import PillowImage, read_separate_cover
from own_music import AUDIO, CHANGES, KEY, inbox, load_import, save_import, work_folder
from own_music_prepare import move_file
from own_music_upload import FINISHED, last_change, read_manifest, uploads_folder
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)
KEEP_UNFINISHED = 24 * 3600
PREFIX = "incoming-"


def take_next(scanner: own_music.Scanner) -> bool:
    """Take one finished upload, and return whether there was one."""
    for folder in sorted((own_music.root() / "work").glob(PREFIX + "*")):
        if KEY.fullmatch(folder.name.removeprefix(PREFIX)):
            # A restart came in between.
            put_into_inbox(folder, scanner)
            return True
    for folder in sorted(uploads_folder().iterdir()):
        if not KEY.fullmatch(folder.name) or folder.is_symlink() or not folder.is_dir():
            continue
        try:
            if not (folder / FINISHED).exists():
                if time.time() - last_change(folder) > KEEP_UNFINISHED:
                    LOG.info("Deleted an upload that nobody finished for a day")
                    shutil.rmtree(folder)
                continue
        except FileNotFoundError:
            continue  # It was cancelled just now.
        manifest = read_manifest(folder)
        if manifest is None:
            LOG.warning("Left out a damaged upload")
            shutil.rmtree(folder)
        elif "cover" in (manifest["goal"] or {}):
            use_cover(manifest["goal"], folder / "1")
            shutil.rmtree(folder)
        elif incoming := collect(folder, manifest):
            put_into_inbox(incoming, scanner)
        return True
    return False


def arranged(manifest: dict) -> list[str]:
    """Return where each file goes. Several loose files share a folder, so that an album stays together."""
    names = [file["name"] for file in manifest["files"]]
    loose = [name for name in names if "/" not in name and not name.lower().endswith(".zip")]
    if len(loose) < 2 and all(PurePosixPath(name).suffix.lower() in AUDIO for name in loose):
        return names
    try:
        started = datetime.fromisoformat(manifest["started_at"]).astimezone()
    except ValueError:
        started = datetime.now()
    # A colon isn't allowed in names on Windows shares.
    folder = f"Uploaded {started:%Y-%m-%d %H.%M}"
    return [f"{folder}/{name}" if name in loose else name for name in names]


def is_file_of_size(path: Path, size: int) -> bool:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    return stat.S_ISREG(info.st_mode) and info.st_size == size


def collect(folder: Path, manifest: dict) -> Path | None:
    """Give the files their names in a folder that only the monitor changes. This can be repeated after a restart."""
    building = own_music.root() / "work" / f"new-{folder.name}"
    for number, (file, name) in enumerate(zip(manifest["files"], arranged(manifest)), 1):
        target = building / "files" / name
        if is_file_of_size(target, file["size"]):
            continue
        if not is_file_of_size(folder / str(number), file["size"]):
            LOG.warning("Left out a damaged upload")
            shutil.rmtree(folder)
            shutil.rmtree(building, ignore_errors=True)
            return None
        target.parent.mkdir(parents=True, exist_ok=True)
        move_file(folder / str(number), target)
    _write_json(building / "goal.json", {"goal": manifest["goal"]})
    incoming = own_music.root() / "work" / f"{PREFIX}{folder.name}"
    building.rename(incoming)
    shutil.rmtree(folder)
    return incoming


def free_place(entry: Path) -> Path:
    place, number = inbox() / entry.name, 2
    while place.exists() or place.is_symlink():
        place = inbox() / (f"{entry.name} ({number})" if entry.is_dir() else f"{entry.stem} ({number}){entry.suffix}")
        number += 1
    return place


def move_entry(entry: Path, place: Path) -> None:
    """Move a file or folder at once, also if the inbox is on another disk."""
    try:
        entry.rename(place)
        return
    except OSError as error:
        if error.errno != errno.EXDEV:
            raise
    # The search for music leaves hidden names alone.
    pending = inbox() / f".beetlist-{entry.parent.parent.name}"
    remove(pending)
    if entry.is_dir():
        shutil.copytree(entry, pending)
    else:
        shutil.copy2(entry, pending)
    pending.rename(place)
    remove(entry)


def remove(path: Path) -> None:
    if path.is_dir() and not path.is_symlink():
        shutil.rmtree(path)
    else:
        path.unlink(missing_ok=True)


def put_into_inbox(incoming: Path, scanner: own_music.Scanner) -> None:
    goal = (_read_json(incoming / "goal.json") or {}).get("goal")
    places = []
    for entry in sorted((incoming / "files").iterdir()):
        place = free_place(entry)
        if goal:
            own_music.save_goals({**own_music.load_goals(), place.name: goal})
        move_entry(entry, place)
        places.append(place.name)
        LOG.info("%s was uploaded", place.name)
    shutil.rmtree(incoming)
    scanner.skip_wait(places)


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
        shutil.copyfile(path, folder / name)
        songs = [{**song, "cover": name} if song["id"] in goal["songs"] else song for song in record["songs"]]
        save_import({**record, "songs": songs, "error": None})
        used = {song.get("cover") for song in songs}
        for old in folder.iterdir():
            if old.name not in used:
                old.unlink()
