"""Receive music from the browser in pieces. The dashboard can only write to the uploads folder, and the monitor takes the files from there."""

import errno
import fcntl
import os
import re
import shutil
import time
import unicodedata
from collections.abc import Iterator
from pathlib import Path, PurePosixPath
from typing import BinaryIO
from uuid import uuid4

import own_music
import own_music_archive
from own_music import AUDIO, IMAGES, KEY
from own_music_match import TRACK_ID
from provider_outcomes import MAX_PROVIDER_COVER_BYTES
from snapshot_requests import snapshot_request_file
from state_store import _read_json, _timestamp, _write_json


MAX_OPEN = 20
MAX_DEPTH = 8
# The browser sends something at least this often while an upload runs.
ACTIVE_SECONDS = 60
CHUNK = 256 * 1024
MANIFEST, FINISHED = "upload.json", "finished"
KINDS = AUDIO | IMAGES | {".zip", ".cue"}
COVERS = {".jpg", ".jpeg", ".png"}
PLAYLIST_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")


class UploadProblem(ValueError):
    """The upload can't go on like this. The dashboard explains the code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class WrongOffset(ValueError):
    """The browser and the dashboard disagree about how much arrived."""

    def __init__(self, received: int):
        self.received = received
        super().__init__(received)


def uploads_folder() -> Path:
    return own_music.root() / "uploads"


def is_enabled() -> bool:
    return own_music.root() is not None and snapshot_request_file() is not None and os.access(uploads_folder(), os.W_OK | os.X_OK)


def upload_folder(upload_id: str) -> Path:
    folder = uploads_folder() / upload_id
    if not KEY.fullmatch(upload_id) or folder.is_symlink() or not folder.is_dir():
        raise LookupError("This upload is gone.")
    return folder


# What the browser announces


def valid_name(name: object) -> bool:
    """Accept a relative path whose parts are ordinary, visible names."""
    if not isinstance(name, str) or "\\" in name or any(unicodedata.category(letter) in {"Cc", "Cs", "Zl", "Zp"} for letter in name):
        return False
    parts = name.split("/")
    return len(parts) <= MAX_DEPTH and all(part and part == part.strip() and not part.startswith(".") and len(part.encode()) <= 250 for part in parts)


def check_files(files: object) -> list[dict]:
    if (not isinstance(files, list) or not files or not all(isinstance(file, dict) and file.keys() == {"name", "size", "modified"} for file in files)
            or not all(type(file[name]) is int and file[name] >= least for file in files for name, least in (("size", 1), ("modified", 0)))):
        raise ValueError("Invalid files.")
    if len(files) > own_music_archive.MAX_FILES:
        raise UploadProblem("too_many")
    if not all(valid_name(file["name"]) for file in files):
        raise UploadProblem("name")
    # Some disks don't tell capital letters apart.
    names = {file["name"].casefold() for file in files}
    folders = {str(parent) for name in names for parent in PurePosixPath(name).parents}
    if len(names) != len(files) or names & folders:
        raise UploadProblem("name")
    if any(file["size"] > own_music_archive.MAX_FILE_BYTES for file in files) or sum(file["size"] for file in files) > own_music_archive.MAX_TOTAL_BYTES:
        raise UploadProblem("too_large")
    return files


def check_goal(goal: object, files: list[dict]) -> dict | None:
    """Check what the files are for, and that they are of the right kind."""
    kinds = [PurePosixPath(file["name"]).suffix.lower() for file in files]
    if isinstance(goal, dict) and goal.keys() == {"cover", "songs"}:
        songs = goal["songs"]
        if (not isinstance(goal["cover"], str) or not KEY.fullmatch(goal["cover"]) or not isinstance(songs, list)
                or not 0 < len(songs) <= own_music_archive.MAX_FILES or any(type(song) is not int for song in songs)):
            raise ValueError("Invalid cover.")
        if len(files) != 1 or kinds[0] not in COVERS or files[0]["size"] > MAX_PROVIDER_COVER_BYTES:
            raise UploadProblem("cover")
        return goal
    if any(kind not in KINDS for kind in kinds):
        raise UploadProblem("kind")
    if not any(kind in AUDIO | {".zip"} for kind in kinds):
        raise UploadProblem("no_music")
    if goal is None:
        return None
    if isinstance(goal, dict) and goal.keys() == {"track"} and isinstance(goal["track"], str) and TRACK_ID.fullmatch(goal["track"]):
        if len(files) != 1 or kinds[0] not in AUDIO:
            raise UploadProblem("one_song")
        return goal
    if isinstance(goal, dict) and goal.keys() == {"playlist"} and isinstance(goal["playlist"], str) and PLAYLIST_ID.fullmatch(goal["playlist"]):
        return goal
    raise ValueError("Invalid goal.")


# Uploads on the disk


def read_manifest(folder: Path) -> dict | None:
    """Return what an upload consists of. None stands for a folder that is no upload, or a damaged one."""
    if not KEY.fullmatch(folder.name) or folder.is_symlink():
        return None
    try:
        manifest = _read_json(folder / MANIFEST)
        files = check_files(manifest["files"])
        return {"id": folder.name, "files": files, "goal": check_goal(manifest["goal"], files), "started_at": str(manifest["started_at"])}
    except (OSError, KeyError, TypeError, ValueError):
        return None


def received_bytes(folder: Path, files: list[dict]) -> list[int]:
    sizes = []
    for number in range(1, len(files) + 1):
        try:
            sizes.append((folder / str(number)).lstat().st_size)
        except FileNotFoundError:
            sizes.append(0)
    return sizes


def last_change(folder: Path) -> float:
    changes = []
    for path in (folder, *folder.iterdir()):
        try:
            changes.append(path.lstat().st_mtime)
        except FileNotFoundError:
            continue
    return max(changes, default=0)


def describe(folder: Path, manifest: dict) -> dict:
    files = manifest["files"]
    first = files[0]["name"].split("/")[0]
    return {**{name: manifest[name] for name in ("id", "goal", "started_at")}, "name": first, "files": len(files), "size": sum(file["size"] for file in files),
            "received": received_bytes(folder, files), "finished": (folder / FINISHED).exists(), "active": time.time() - last_change(folder) < ACTIVE_SECONDS}


def uploads() -> Iterator[tuple[Path, dict]]:
    for folder in sorted(uploads_folder().iterdir()):
        if manifest := read_manifest(folder):
            yield folder, manifest


def load_uploads() -> list[dict]:
    """Return every upload that the monitor hasn't taken yet, oldest first."""
    found = []
    for folder, manifest in uploads():
        try:
            found.append(describe(folder, manifest))
        except FileNotFoundError:
            continue  # It was cancelled or taken just now.
    return sorted(found, key=lambda upload: upload["started_at"])


# What the browser does


def start(files: object, goal: object = None) -> dict:
    """Begin an upload, or return the unfinished one with the same files. After a reload the browser no longer knows what it was for."""
    files = check_files(files)
    goal = check_goal(goal, files)
    known = [(folder, manifest) for folder, manifest in uploads() if not (folder / FINISHED).exists()]
    for folder, manifest in known:
        if manifest["files"] == files and goal in (None, manifest["goal"]):
            return describe(folder, manifest)
    if len(known) >= MAX_OPEN:
        raise UploadProblem("too_many_open")
    missing = sum(sum(file["size"] for file in manifest["files"]) - sum(received_bytes(folder, manifest["files"])) for folder, manifest in known)
    if own_music_archive.free_bytes(uploads_folder()) - missing - sum(file["size"] for file in files) < own_music_archive.KEEP_FREE:
        raise UploadProblem("no_space")
    folder = uploads_folder() / uuid4().hex
    folder.mkdir()
    try:
        # File names in the browser are text, so nothing is lost, but only the escaped form is safe in every editor and log.
        _write_json(folder / MANIFEST, {"files": files, "goal": goal, "started_at": _timestamp()}, ensure_ascii=True)
    except OSError:
        shutil.rmtree(folder, ignore_errors=True)
        raise
    return describe(folder, read_manifest(folder))


def open_upload(upload_id: str) -> tuple[Path, dict]:
    folder = upload_folder(upload_id)
    manifest = read_manifest(folder)
    if manifest is None:
        raise LookupError("This upload is gone.")
    return folder, manifest


def receive(upload_id: str, number: int, offset: int, stream: BinaryIO, length: int) -> int:
    """Append a piece to a file, and return how much of the file is there. A piece that breaks off counts as far as it came."""
    folder, manifest = open_upload(upload_id)
    if not 0 < number <= len(manifest["files"]):
        raise LookupError("This file isn't part of the upload.")
    if (folder / FINISHED).exists():
        raise UploadProblem("finished")
    if own_music_archive.free_bytes(folder) - length < own_music_archive.KEEP_FREE:
        raise UploadProblem("no_space")
    try:
        descriptor = os.open(folder / str(number), os.O_WRONLY | os.O_CREAT | os.O_APPEND | os.O_NOFOLLOW, 0o644)
    except FileNotFoundError:
        raise LookupError("This upload is gone.") from None
    with open(descriptor, "ab", buffering=0) as output:
        try:
            fcntl.flock(output, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise UploadProblem("busy") from None
        received = os.fstat(output.fileno()).st_size
        if offset != received:
            raise WrongOffset(received)
        if length > manifest["files"][number - 1]["size"] - received:
            raise ValueError("The file is larger than announced.")
        left = length
        try:
            while left and (data := stream.read(min(CHUNK, left))):
                left -= len(data)
                while data:
                    # A nearly full disk can take only a part.
                    data = data[output.write(data):]
        except OSError as error:
            if error.errno in (errno.ENOSPC, errno.EDQUOT):
                raise UploadProblem("no_space") from None
            raise
        return os.fstat(output.fileno()).st_size


def finish(upload_id: str) -> None:
    """Hand a complete upload to the monitor."""
    folder, manifest = open_upload(upload_id)
    if received_bytes(folder, manifest["files"]) != [file["size"] for file in manifest["files"]]:
        raise UploadProblem("incomplete")
    (folder / FINISHED).touch()


def cancel(upload_id: str) -> None:
    folder = upload_folder(upload_id)
    if (folder / FINISHED).exists():
        raise UploadProblem("finished")
    # Without this file nothing can be added, and the monitor deletes what a piece leaves behind that arrives just now.
    (folder / MANIFEST).unlink(missing_ok=True)
    shutil.rmtree(folder, ignore_errors=True)
