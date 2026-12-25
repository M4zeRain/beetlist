"""Check that the installed Mornye has what BeetList uses, and share the answer with the monitor."""

import importlib.metadata
import inspect
import json
import os
import re
import subprocess
import sys
from pathlib import Path


REPORT_SCHEMA = 1
OPTIONS = ("--service", "--quality", "--no-fallback", "--json", "--timeout")
PROBLEMS = {
    "options": "its command has other options",
    "report": "its report has another format",
    "extensions": "it installs extensions in another way",
}
DOES_NOT_FIT = "This Mornye version doesn't work with BeetList"
CHECK_LIMIT = 60


def exchange_file() -> Path:
    return Path(os.environ.get("BEETLIST_DOWNLOAD_EXCHANGE_DIR", "/exchange")) / "mornye.json"


def mornye_command() -> str:
    return os.environ.get("BEETLIST_MORNYE_EXECUTABLE") or "mornye"


def lacks_options() -> bool:
    try:
        result = subprocess.run([mornye_command(), "--help"], stdin=subprocess.DEVNULL, capture_output=True, text=True,
                                timeout=CHECK_LIMIT / 2, env={**os.environ, "NO_COLOR": "1", "COLUMNS": "200"})
    except (OSError, ValueError, subprocess.SubprocessError):
        return False
    return result.returncode == 0 and any(
        not re.search(rf"(?<![\w-]){option}(?![\w-])", result.stdout) for option in OPTIONS)


def has_other_report() -> bool:
    try:
        from mornye.core.report import RunReport
    except ImportError:
        return False
    # Only a format that says it is another one counts. The report itself is checked after each download.
    return getattr(RunReport, "SCHEMA_VERSION", REPORT_SCHEMA) != REPORT_SCHEMA


def has_other_extensions() -> bool:
    try:
        from mornye.extensions import ExtensionManager

        inspect.signature(ExtensionManager).bind(auto_install_downloads=False)
        inspect.signature(ExtensionManager.install_from_file).bind(None, Path("bundle"))
    except (ImportError, AttributeError, TypeError):
        return True
    return False


def check() -> dict[str, str | None]:
    """Ask another process, because importing Mornye takes a lot of memory. What can't be checked is no problem."""
    try:
        result = subprocess.run([sys.executable, __file__], stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, text=True,
                                timeout=CHECK_LIMIT)
        return valid(json.loads(result.stdout.splitlines()[-1])) or unknown()
    except (OSError, ValueError, IndexError, subprocess.SubprocessError):
        return unknown()


def unknown() -> dict[str, None]:
    return {"version": None, "problem": None}


def valid(answer: object) -> dict[str, str | None] | None:
    if not isinstance(answer, dict) or not {"version", "problem"} <= answer.keys():
        return None
    version, problem = answer["version"], answer["problem"]
    if version is not None and not (isinstance(version, str) and re.fullmatch(r"[\w.+-]{1,40}", version)):
        return None
    if problem is not None and not (isinstance(problem, str) and problem in PROBLEMS):
        return None
    return {"version": version, "problem": problem}


def socket_identity(path: Path) -> list[int] | None:
    try:
        found = path.stat()
    except OSError:
        return None
    return [found.st_ino, found.st_mtime_ns]


def save(answer: dict, socket: Path | None = None) -> None:
    """Save the answer together with the socket of the worker that found it."""
    path = exchange_file()
    answer = {**answer, "socket": socket_identity(socket or path.with_name("download.sock"))}
    pending = path.with_suffix(".tmp")
    pending.write_text(json.dumps(answer), encoding="utf-8")
    pending.replace(path)


def load() -> dict[str, str | None] | None:
    """Return what the worker found, if this monitor uses it and no other worker has taken over."""
    if Path(os.environ.get("BEETLIST_DOWNLOADER_EXECUTABLE", "").strip()).name != "mornye_worker.py":
        return None
    try:
        saved = json.loads(exchange_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    # An older downloader image opens the socket without saving an answer.
    running = socket_identity(exchange_file().with_name("download.sock"))
    if running is not None and isinstance(saved, dict) and saved.get("socket") != running:
        return None
    return valid(saved)


def main() -> None:
    try:
        version = importlib.metadata.version("mornye")
    except importlib.metadata.PackageNotFoundError:
        version = None
    problem = ("extensions" if has_other_extensions() else "report" if has_other_report()
               else "options" if lacks_options() else None)
    print(json.dumps({"version": version, "problem": problem}))


if __name__ == "__main__":
    main()
