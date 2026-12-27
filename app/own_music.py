"""Find the music a user puts into the import folder, and keep one record for each import."""

import logging
import os
import re
import shutil
import subprocess
import threading
from collections import Counter
from collections.abc import Iterator
from errno import EACCES
from hashlib import sha256
from pathlib import Path, PurePath
from time import monotonic
from uuid import uuid4

from mediafile import FileTypeError, MediaFile, UnreadableFileError
from mutagen import MutagenError

import own_music_archive
from own_music_archive import ImportProblem, unpack
from playlist_config import save_imported_ids
from rejected_audio import content_digest
from runtime_paths import MEDIA_DIR
from state_store import _read_json, _timestamp, _write_json


LOG = logging.getLogger(__name__)
SETTLE_SECONDS = 60
RETRY_AFTER = 300
DECODE_TIMEOUT = 600
# The formats beets names, and whether they are lossless.
FORMATS = {"FLAC": True, "ALAC": True, "WAVE": True, "AIFF": True, "MP3": False, "AAC": False, "OGG": False, "Opus": False}
AUDIO = frozenset({".flac", ".mp3", ".m4a", ".ogg", ".opus", ".wav", ".aif", ".aiff"})
# Audio that beets or the players can't use. It is listed, so that a song doesn't go missing without a word.
OTHER_AUDIO = frozenset({".aac", ".wma", ".ape", ".wv", ".mpc", ".dsf", ".dff", ".m4p", ".m4b", ".aax", ".aa", ".ac3", ".dts", ".mka", ".tta"})
IMAGES = frozenset({".jpg", ".jpeg", ".png", ".webp"})
UNFINISHED = frozenset({".part", ".partial", ".crdownload", ".download", ".tmp", ".temp", ".!sync", ".!ut", ".filepart", ".aria2", ".opdownload"})
DISC = re.compile(r"(?:cd|dis[ck])[ ._-]*\d{1,2}\b.*", re.IGNORECASE)
KEY = re.compile(r"[a-f0-9]{32}")
# Before an approval, a record only describes what is in the folder.
UNDECIDED = {"waiting", "problem"}
# The files of such a record changed. It keeps the places of its songs until they are read again.
OUTDATED = "outdated"
# A folder in the library for files that beets has yet to give their names.
IMPORT_PREFIX = ".beetlist-import-"
# Held while a request is carried out, and while the import takes over a record.
CHANGES = threading.Lock()


def root() -> Path | None:
    folder = os.environ.get("BEETLIST_OWN_MUSIC_DIR")
    return Path(folder) if folder else None


def inbox() -> Path:
    return root() / "inbox"


def imported_folder() -> Path:
    return root() / "imported"


def work_folder(key: str) -> Path:
    if not KEY.fullmatch(key):
        raise ValueError("Invalid import.")
    return root() / "work" / key


def library_folder(key: str) -> Path:
    """Return where an import puts its files first, so that beets only has to rename them."""
    if not KEY.fullmatch(key):
        raise ValueError("Invalid import.")
    return MEDIA_DIR / f"{IMPORT_PREFIX}{key}"


def create_folders() -> None:
    for name in ("inbox", "imported", "uploads", "work"):
        (root() / name).mkdir(exist_ok=True)


def has_ffmpeg() -> bool:
    return shutil.which("ffmpeg") is not None


def load_import(key: str) -> dict | None:
    record = _read_json(work_folder(key) / "import.json")
    return record if isinstance(record, dict) and record.get("key") == key else None


def load_imports() -> list[dict]:
    """Return every import, oldest first."""
    folder = root() and root() / "work"
    if not folder or not folder.is_dir():
        return []
    records = []
    for path in folder.iterdir():
        if KEY.fullmatch(path.name):
            try:
                records.append(load_import(path.name))
            except (OSError, ValueError):
                LOG.warning("Could not read the record of the import %s", path.name)
    return sorted((record for record in records if record), key=lambda record: (record["found_at"], record["source"]))


def save_import(record: dict) -> dict:
    record = {**record, "updated_at": _timestamp()}
    # File names on Linux can hold bytes that are no text. Only the escaped form keeps them.
    _write_json(work_folder(record["key"]) / "import.json", record, ensure_ascii=True)
    return record


def load_status() -> dict:
    try:
        return _read_json(root() / "work/status.json") or {}
    except (OSError, ValueError):
        return {}


def load_goals() -> dict[str, dict]:
    """Return what uploaded files are for, by their name in the inbox."""
    goals = _read_json(root() / "work/goals.json")
    return goals if isinstance(goals, dict) else {}


def save_goals(goals: dict[str, dict]) -> None:
    _write_json(root() / "work/goals.json", goals, ensure_ascii=True)


def is_download(record: dict) -> bool:
    """Return whether BeetList got the file from a link or for a wanted song. Such a file is no original of the user."""
    goal = record.get("goal") or {}
    return "link" in goal or "song" in goal


def waiting_id(key: str, song_id: int) -> int:
    """Stand for a song in a playlist until the library gives it a number. Those are always positive."""
    return -1 - int(sha256(f"{key}:{song_id}".encode()).hexdigest()[:12], 16)


def waiting_songs() -> dict[int, dict]:
    """Return the songs that aren't in the library yet, by the number that stands for each of them."""
    return {waiting_id(record["key"], song["id"]): song for record in load_imports() if record["status"] != "done" for song in record["songs"]}


def remove_unfinished() -> None:
    """Delete what is left of files that BeetList was reading when it stopped."""
    for folder in (root() / "work").iterdir():
        if KEY.fullmatch(folder.name) and not (folder / "import.json").exists():
            shutil.rmtree(folder)


def files_in_doubt() -> set[Path]:
    """Return the library files that playlists must not use, because an import stopped halfway."""
    found = set()
    for record in load_imports():
        if record["status"] in ("importing", "failed") and not record.get("in_library"):
            for song in record["songs"]:
                # Until the first file is replaced the new files can still go, and after that the old ones do.
                found |= {*(song.get("plan") or {}).get("replaces", ())} if record.get("begun") else {song.get("library_path")} - {None}
    return {Path(path) for path in found}


def files_of_unfinished_imports() -> set[Path]:
    """Return the library files that an import still needs under their present names."""
    return {Path(path) for record in load_imports() if record["status"] in ("importing", "failed") and not record.get("in_library")
            for song in record["songs"] for path in (song.get("library_path"), *(song.get("plan") or {}).get("replaces", ())) if path}


def forget_import(key: str) -> None:
    """Delete BeetList's own copies and notes. The user's files are elsewhere."""
    shutil.rmtree(work_folder(key))


def song_path(record: dict, song: dict) -> Path:
    """Return the file as the user supplied it, or its unpacked copy."""
    if record["kind"] == "zip":
        return work_folder(record["key"]) / "unpacked" / song["file"]
    return inbox() / record["source"] if record["kind"] == "file" else inbox() / record["source"] / song["file"]


# Finding files


def files_below(folder: Path) -> tuple[list[Path], list[Path]]:
    """Return the regular files and the folders in a folder. Links and hidden names don't count."""
    files, folders = [], []
    for entry in os.scandir(folder):
        if entry.name.startswith(".") or entry.is_symlink():
            continue
        if entry.is_dir():
            folders.append(Path(entry.path))
        elif entry.is_file():
            files.append(Path(entry.path))
    return sorted(files), sorted(folders)


def is_audio(path: Path) -> bool:
    return path.suffix.lower() in AUDIO | OTHER_AUDIO


def find_sources(folder: Path) -> Iterator[tuple[Path, str, list[Path]]]:
    """Return each album folder, ZIP file and loose song, with the files that belong to it."""
    try:
        files, folders = files_below(folder)
    except OSError as error:
        if folder == inbox():
            raise
        if not isinstance(error, FileNotFoundError):
            yield folder, "unreadable", []
        return
    for path in files:
        if path.suffix.lower() == ".zip":
            yield path, "zip", [path]
        elif folder == inbox() and is_audio(path):
            yield path, "file", [path]
        elif folder == inbox() and path.suffix.lower() in UNFINISHED:
            yield path, "file", [path]
    found = [source for child in folders for source in find_sources(child)]
    if folder == inbox():
        yield from found
        return
    mine = [path for path in files if path.suffix.lower() != ".zip"]
    for child in folders:
        child_source = next((source for source in found if source[0] == child and source[1] == "folder"), None)
        if child_source and DISC.fullmatch(child.name):
            mine += child_source[2]
            found.remove(child_source)
        elif not any(source[0].is_relative_to(child) for source in found):
            mine += files_in(child)
    yield from found
    if any(is_audio(path) for path in mine) or any(path.suffix.lower() in UNFINISHED for path in mine):
        yield folder, "folder", sorted(mine)


def files_in(folder: Path) -> list[Path]:
    files, folders = files_below(folder)
    return files + [path for child in folders for path in files_in(child)]


def signature(source: Path, files: list[Path]) -> list[list]:
    """Describe the files, so that a change is noticed."""
    rows = []
    for path in files:
        info = path.stat()
        rows.append([source.name if path == source else str(path.relative_to(source)), info.st_size, info.st_mtime_ns])
    return rows


# Reading songs


def decoded_seconds(path: Path) -> float:
    """Decode the whole file, because a damaged one can have good tags."""
    output = subprocess.run(
        ["nice", "-n", "15", "ffmpeg", "-nostdin", "-v", "error", "-nostats", "-progress", "pipe:1", "-threads", "2",
         "-protocol_whitelist", "file,pipe", "-i", f"file:{path}", "-map", "0:a:0", "-f", "null", "-"],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=DECODE_TIMEOUT, text=True,
    ).stdout
    times = re.findall(r"^out_time_us=(\d+)$", output, re.MULTILINE)
    return int(times[-1]) / 1_000_000 if times else 0.0


def is_protected(path: Path, audio: MediaFile) -> bool:
    codec = str(getattr(audio.mgfile.info, "codec", "")).casefold()
    return path.suffix.lower() == ".m4a" and codec.startswith(("drm", "enca"))


def read_song(path: Path) -> dict:
    """Return the tags and audio details of a file, with the reason if it can't be imported."""
    song = dict.fromkeys(("title", "artist", "album", "albumartist", "track", "disc", "year", "isrc", "format", "lossless",
                          "bit_depth", "sample_rate", "bitrate", "length", "has_cover", "digest", "problem"))
    song["size"] = path.stat().st_size
    with path.open("rb"):
        pass  # Tell missing permissions from a damaged file.
    if path.suffix.lower() in OTHER_AUDIO:
        return {**song, "problem": "protected" if path.suffix.lower() in {".m4p", ".aax", ".aa"} else "format"}
    try:
        audio = MediaFile(path)
        song.update({name: getattr(audio, name) for name in ("title", "artist", "album", "albumartist", "track", "disc", "year", "isrc")})
        song.update(format=audio.format, bit_depth=audio.bitdepth or None, sample_rate=audio.samplerate, bitrate=audio.bitrate,
                    length=round(audio.length or 0, 3), has_cover=any(image.data for image in audio.images or ()), lossless=FORMATS.get(audio.format, False))
        if is_protected(path, audio):
            return {**song, "problem": "protected"}
    except FileTypeError:
        return {**song, "problem": "format"}
    except (UnreadableFileError, MutagenError, ValueError):
        return {**song, "problem": "unreadable"}
    if song["format"] not in FORMATS:
        return {**song, "problem": "format"}
    if not song["length"]:
        return {**song, "problem": "unreadable"}
    if has_ffmpeg():
        try:
            if decoded_seconds(path) < song["length"] - 2:
                return {**song, "problem": "damaged"}
            song["digest"] = content_digest(path)
        except (OSError, ValueError, subprocess.SubprocessError):
            return {**song, "problem": "damaged"}
    if not (song["title"] or "").strip() or not (song["artist"] or "").strip():
        song["problem"] = "names"
    return song


def whole_discs(cues: list[tuple[str, Path]]) -> set[str]:
    """Return the names, without their endings, of audio files that hold several songs, as their cue sheets say."""
    found = set()
    for cue_name, path in cues:
        cue, text = PurePath(cue_name), path.read_bytes()[:200_000].decode("utf-8", "replace")
        names = re.findall(r'^\s*FILE\s+"?(.+?)"?\s+\w+\s*$', text, re.MULTILINE)
        if len(names) == 1 and len(re.findall(r"^\s*TRACK\s+\d+", text, re.MULTILINE)) > 1:
            # A converted rip often keeps the name of the old WAV file.
            found |= {str(cue.parent / Path(names[0].replace("\\", "/")).stem), str(cue.with_suffix(""))}
    return found


def disc_parent(name: str) -> str:
    parent = Path(name).parent
    return str(parent.parent if DISC.fullmatch(parent.name) else parent)


def group_songs(songs: list[dict]) -> None:
    """Mark the songs that belong to one album. All others are imported on their own."""
    for song in songs:
        song["group"] = None
    usable = [song for song in songs if song["problem"] is None and (song["album"] or "").strip()]

    def folder(song):
        return disc_parent(song["name"]), song["album"].strip().casefold()

    def owner(song):
        return *folder(song), (song["albumartist"] or song["artist"]).strip().casefold()

    folders = {}
    for song in songs:
        folders.setdefault(disc_parent(song["name"]), set()).add((song["album"] or "").strip().casefold())
    # Without an album artist, the songs of a compilation only share the folder and the album.
    keys = [folder(song) if len(folders[disc_parent(song["name"])]) == 1 else owner(song) for song in usable]
    sizes, numbers = Counter(keys), {}
    for song, key in zip(usable, keys):
        if sizes[key] > 1:
            song["group"] = f"album-{numbers.setdefault(key, len(numbers) + 1)}"


def arrange(songs: list[dict]) -> None:
    """Put the songs in the order of the album."""
    songs.sort(key=lambda song: (disc_parent(song["name"]), song["disc"] or 0, song["track"] or 0, song["name"].casefold()))
    group_songs(songs)


class Scanner:
    """Look at the folder again and again, and read what has stopped changing."""

    def __init__(self):
        self.seen: dict[str, tuple[list, float]] = {}
        self.retry: dict[str, float] = {}

    def scan(self, *, limit: int | None = None) -> bool:
        """Read what is new. With a limit, stop early and return True if there could be more."""
        self.hand_over()
        copying, present = [], set()
        records = {record["source"]: record for record in load_imports() if record["status"] in UNDECIDED | {OUTDATED}}
        busy = {record["source"] for record in load_imports() if record["status"] not in UNDECIDED | {"done", OUTDATED}}
        for source, kind, files in sorted(find_sources(inbox())):
            name = str(source.relative_to(inbox()))
            present.add(name)
            if name in busy:
                continue
            try:
                current = signature(source, files)
            except FileNotFoundError:
                continue
            except OSError:
                # The names in a folder can be readable without the files.
                kind, files, current = "unreadable", [], []
            record = records.get(name)
            if record and record["status"] != OUTDATED:
                if record["signature"] != current:
                    save_import({**record, "status": OUTDATED})
                elif not self.may_retry(record):
                    continue
            known, since = self.seen.get(name, (None, 0))
            if known != current:
                self.seen[name] = known, since = current, monotonic()
            if any(path.suffix.lower() in UNFINISHED for path in files) or monotonic() - since < SETTLE_SECONDS:
                copying.append(name)
                continue
            self.save_status(copying, reading=name)
            if record:
                record = save_import({**record, "status": OUTDATED})
            self.read(source, kind, files, name, current, changed=bool(record and record["error"] == "changed"))
            self.hand_over()
            if limit is not None:
                limit -= 1
                if not limit:
                    return True
        for name, record in records.items():
            if name not in present:
                forget_import(record["key"])
        self.seen = {name: value for name, value in self.seen.items() if name in present}
        goals = load_goals()
        if goals.keys() - (tops := {PurePath(name).parts[0] for name in present}):
            save_goals({name: goal for name, goal in goals.items() if name in tops})
        self.save_status(copying)
        return False

    def skip_wait(self, names: list[str]) -> None:
        """Read these files at the next look. They were uploaded, so nothing is copying them any more."""
        for source, _, files in find_sources(inbox()):
            name = str(source.relative_to(inbox()))
            if PurePath(name).parts[0] in names:
                self.seen[name] = signature(source, files), monotonic() - SETTLE_SECONDS

    def hand_over(self) -> None:
        """Give the places of songs that were read again to their new records, and forget the old ones."""
        records = load_imports()
        newer = {record["source"]: record for record in records if record["status"] != OUTDATED}
        for old in records:
            new = newer.get(old["source"])
            if old["status"] != OUTDATED or new is None or new["found_at"] < old["found_at"]:
                continue
            names, digests = {song["name"]: song for song in new["songs"]}, {song["digest"]: song for song in new["songs"] if song["digest"]}
            pairs = [(song, names.get(song["name"]) or digests.get(song["digest"])) for song in old["songs"]]
            if numbers := {waiting_id(old["key"], song["id"]): waiting_id(new["key"], same["id"]) for song, same in pairs if same}:
                save_imported_ids(numbers)
            forget_import(old["key"])

    def may_retry(self, record: dict) -> bool:
        return record["problem"] in {"access", "no_space"} and monotonic() >= self.retry.get(record["source"], 0)

    def save_status(self, copying: list[str], reading: str | None = None) -> None:
        _write_json(root() / "work/status.json", {"checked_at": _timestamp(), "copying": copying, "reading": reading}, ensure_ascii=True)

    def read(self, source: Path, kind: str, files: list[Path], name: str, current: list, *, changed: bool = False) -> None:
        key = uuid4().hex
        record = {"key": key, "source": name, "kind": kind, "signature": current, "found_at": _timestamp(), "status": "waiting",
                  "problem": None, "detail": None, "error": "changed" if changed else None, "decision": None,
                  "goal": load_goals().get(PurePath(name).parts[0]), "songs": [], "images": [], "ignored": [], "size": sum(row[1] for row in current)}
        folder = work_folder(key)
        folder.mkdir()
        try:
            record.update(self.contents(source, kind, files, folder))
        except ImportProblem as problem:
            record.update(status="problem", problem=problem.code)
        except PermissionError as error:
            record.update(status="problem", problem="access", detail=Path(error.filename or name).name)
        except FileNotFoundError:
            # The user is still moving files around.
            shutil.rmtree(folder)
            return
        except OSError:
            LOG.exception("Could not read %s from the import folder", name)
            record.update(status="problem", problem="access", detail=name)
        except Exception:
            # The same files would fail again, so only a change to them starts another try.
            LOG.exception("Could not read %s from the import folder", name)
            record.update(status="problem", problem="unknown", songs=[])
        if record["status"] == "problem":
            shutil.rmtree(folder / "unpacked", ignore_errors=True)
            self.retry[name] = monotonic() + RETRY_AFTER
        try:
            save_import(record)
        except OSError:
            shutil.rmtree(folder, ignore_errors=True)
            raise
        LOG.info("Found %s in the import folder: %s", name, f"{len(record['songs'])} song{'' if len(record['songs']) == 1 else 's'}" if record["songs"] else record["problem"])

    def contents(self, source: Path, kind: str, files: list[Path], folder: Path) -> dict:
        if kind == "unreadable":
            raise PermissionError(EACCES, "Permission denied", str(source))
        if kind == "zip":
            unpacked = folder / "unpacked"
            unpacked.mkdir()
            found, ignored = unpack(source, unpacked, AUDIO | OTHER_AUDIO | IMAGES | {".cue"})
            cues = [(name, path) for name, path in found if path.suffix == ".cue"]
            # A ZIP file can't be moved in part, so its cue sheets count among the files that stay outside the library.
            found, ignored = [row for row in found if row not in cues], ignored + [name for name, _ in cues]
        else:
            if len(files) > own_music_archive.MAX_FILES:
                raise ImportProblem("too_many")
            if sum(path.stat().st_size for path in files) > own_music_archive.MAX_TOTAL_BYTES:
                raise ImportProblem("too_large")
            named = [(path.name if path == source else str(path.relative_to(source)), path) for path in files]
            found = [(name, path) for name, path in named if is_audio(path) or path.suffix.lower() in IMAGES]
            ignored = [name for name, path in named if not is_audio(path) and path.suffix.lower() not in IMAGES | {".cue"}]
            cues = [(name, path) for name, path in named if path.suffix.lower() == ".cue"]
        whole = whole_discs(cues)
        songs, images = [], []
        for name, path in found:
            file = path.name if kind != "folder" else name
            if path.suffix.lower() in IMAGES:
                images.append({"name": name, "file": file})
                continue
            song = {"name": name, "file": file, **read_song(path)}
            if str(PurePath(name).with_suffix("")) in whole and song["problem"] in (None, "names"):
                song["problem"] = "cue"
            songs.append(song)
        if not songs:
            raise ImportProblem("no_audio")
        arrange(songs)
        for number, song in enumerate(songs, 1):
            song["id"] = number
        return {"songs": songs, "images": images, "ignored": sorted(ignored)}

