"""Unpack a ZIP file of music. Its content is unknown, so nothing in it decides where a file goes."""

import lzma
import os
import shutil
import stat
import zipfile
import zlib
from pathlib import Path, PurePosixPath


def limit(name: str, default: int) -> int:
    """Return a limit in bytes from a setting in GB."""
    try:
        size = float(os.environ.get(name) or default)
        return int((size if 0 < size < 1_000_000 else default) * 1024 ** 3)
    except ValueError:
        return default * 1024 ** 3


MAX_FILES = 500
MAX_FILE_BYTES = limit("BEETLIST_OWN_MUSIC_MAX_FILE_GB", 2)
MAX_TOTAL_BYTES = limit("BEETLIST_OWN_MUSIC_MAX_IMPORT_GB", 10)
KEEP_FREE = 5 * 1024 ** 3
CHUNK = 1024 * 1024
ARCHIVES = {".zip", ".rar", ".7z", ".tar", ".gz", ".tgz", ".bz2", ".xz"}


class ImportProblem(ValueError):
    """Something the user has to solve. The dashboard explains the code."""

    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


def free_bytes(folder: Path) -> int:
    return shutil.disk_usage(folder).free


def entry_name(entry: zipfile.ZipInfo) -> str:
    """Return the name as it was meant. Some tools save UTF-8 names without saying so."""
    if entry.flag_bits & 0x800:
        return entry.filename
    try:
        return entry.filename.encode("cp437").decode("utf-8")
    except UnicodeError:
        return entry.filename


def unpack(source: Path, folder: Path, wanted: frozenset[str] | set[str]) -> tuple[list[tuple[str, Path]], list[str]]:
    """Unpack the wanted kinds of files. Return their original names with the new paths, and the names left out."""
    try:
        with zipfile.ZipFile(source) as archive:
            return _unpack(archive, folder, wanted)
    except (zipfile.BadZipFile, zlib.error, lzma.LZMAError, EOFError, NotImplementedError, UnicodeError):
        raise ImportProblem("zip_damaged") from None
    except OSError as error:
        # Python reports damaged bzip2 data this way, without the number that every problem with a disk has.
        if error.errno is None:
            raise ImportProblem("zip_damaged") from None
        raise


def _unpack(archive: zipfile.ZipFile, folder: Path, wanted) -> tuple[list[tuple[str, Path]], list[str]]:
    entries, ignored = [], []
    for entry in archive.infolist():
        if entry.is_dir():
            continue
        name = entry_name(entry)
        path = PurePosixPath(name)
        if stat.S_ISLNK(entry.external_attr >> 16):
            raise ImportProblem("zip_link")
        if "__MACOSX" in path.parts or path.name.startswith("."):
            continue
        if entry.flag_bits & 1:
            raise ImportProblem("zip_encrypted")
        if path.suffix.lower() in ARCHIVES:
            raise ImportProblem("zip_nested")
        if path.suffix.lower() in wanted:
            entries.append((name, path.suffix.lower(), entry))
        else:
            ignored.append(name)
    if len(entries) + len(ignored) > MAX_FILES:
        raise ImportProblem("too_many")
    if sum(entry.file_size for *_, entry in entries) > MAX_TOTAL_BYTES:
        raise ImportProblem("too_large")

    files, total = [], 0
    for number, (name, suffix, entry) in enumerate(entries, 1):
        target = folder / f"{number}{suffix}"
        size, room = 0, free_bytes(folder) - KEEP_FREE
        with archive.open(entry) as packed, target.open("xb") as output:
            # The sizes in the archive can be wrong, so only what arrives counts.
            while chunk := packed.read(CHUNK):
                size, total = size + len(chunk), total + len(chunk)
                if size > MAX_FILE_BYTES or total > MAX_TOTAL_BYTES:
                    raise ImportProblem("too_large")
                if size > room:
                    raise ImportProblem("no_space")
                output.write(chunk)
        files.append((name, target))
    return files, ignored
