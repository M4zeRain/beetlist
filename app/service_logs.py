"""Keep BeetList's own log for the dashboard. Secrets never reach the file."""

import fcntl
import json
import logging
import os
import re
import sys
import time
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


LOG_FILE = ".service-log.jsonl"
FILE_BYTES = 5_000_000
OLDER_FILES = 3
QUIET_REPEATS = 600
TEXT_LIMIT = 2_000
DETAILS_LIMIT = 32_000
RAW_LIMIT = 200_000
LEVELS = ("routine", "info", "warning", "error")
PARTS = ("monitor", "downloader", "soulseek", "ytptube", "checks", "dashboard")
MODULE_PARTS = {
    "spotiflac_download": "downloader", "provider_cooldowns": "downloader", "ytptube_fallback": "ytptube",
    "audio_checks": "checks", "audio_check_worker": "checks", "library_checks": "checks", "possible_transcodes": "checks",
}

TERMINAL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]")
SECRET_NAME = re.compile(r"(?i)(?:key|secret|token|password)$")
SECRET_FILE = re.compile(r"(?i)(?:key|secret|token|password|env)_file$")
MIN_SECRET = 8
HIDDEN = "***"
SECRET_PATTERNS = (
    # Everything after these names, because a header can hold several values.
    (re.compile(r"(?i)(\b(?:proxy-)?(?:authorization|(?:set-)?cookie)[\"']?\s*[:=]\s*)[^\n]+"), r"\1" + HIDDEN),
    (re.compile(r"(?i)(\bbearer\s+)[^\s\"',]+"), r"\1" + HIDDEN),
    (re.compile(r"\beyJ[\w-]*\.[\w-]+\.[\w-]+"), HIDDEN),
    (re.compile(r"(://)[^\s/@]+@"), r"\1" + HIDDEN + "@"),
    (re.compile(r"(https?://[^\s?#\"'<>]+)[?#][^\s\"'<>)]+"), r"\1?" + HIDDEN),
    (re.compile(r"(?<!\S)(/[^\s?\"'<>]*)\?[^\s\"'<>)]+"), r"\1?" + HIDDEN),
    (re.compile(r"(?i)((?:api[_-]?key|access[_-]?key|session[_-]?id|token|secret|passw(?:or)?d|signature)[\"']?\s*[:=]\s*)"
                r"(?:\"[^\"\n]*\"|'[^'\n]*'|[^\s\"',;&})\]]+)"), r"\1" + HIDDEN),
)
_file_secrets: dict[Path, tuple[tuple[int, int], set[str]]] = {}


def part_of(logger: str) -> str:
    module = logger.partition(".")[0]
    if module in ("django", "axes", "dashboard_auth", "gunicorn"):
        return "dashboard"
    if module.startswith(("soulseek", "slskd")):
        return "soulseek"
    return MODULE_PARTS.get(module, "monitor")


def secrets_in(path: Path) -> set[str]:
    """Return the secret values of a key file, an env file, or a saved sign-in."""
    try:
        details = path.stat()
        version = (details.st_mtime_ns, details.st_size)
        known = _file_secrets.get(path)
        if known is None or known[0] != version:
            content = path.read_text(encoding="utf-8", errors="replace")[:65536].strip()
            _file_secrets[path] = known = (version, parsed_secrets(content))
        return known[1]
    except OSError:
        return set()


def parsed_secrets(content: str) -> set[str]:
    try:
        saved = json.loads(content)
    except ValueError:
        saved = None
    if isinstance(saved, dict):
        return {value for name, value in saved.items() if isinstance(value, str) and SECRET_NAME.search(name)}
    lines = [line.partition("=") for line in content.splitlines() if "=" in line and not line.lstrip().startswith("#")]
    named = {value.strip().strip("\"'") for name, _, value in lines if SECRET_NAME.search(name.strip())}
    return named or ({content} if len(content.splitlines()) == 1 else set())


def configured_secrets() -> list[str]:
    found = set()
    for name, value in os.environ.items():
        if SECRET_FILE.search(name):
            found |= secrets_in(Path(value))
        elif SECRET_NAME.search(name):
            found.add(value)
    # The longest first, so that a secret inside another one leaves no rest.
    return sorted((value for value in found if len(value) >= MIN_SECRET), key=len, reverse=True)


def redact(text: str) -> str:
    for secret in configured_secrets():
        text = text.replace(secret, HIDDEN)
    for pattern, replacement in SECRET_PATTERNS:
        text = pattern.sub(replacement, text)
    return text


def cleaned(text: str, limit: int) -> str:
    text = redact(TERMINAL.sub("", text[:RAW_LIMIT].replace("\r\n", "\n"))).strip()
    return text if len(text) <= limit else text[:limit] + "…"


class ConsoleFormatter(logging.Formatter):
    """Show the details too. The container's log has no other place for them."""

    def format(self, record: logging.LogRecord) -> str:
        details = getattr(record, "details", None)
        return super().format(record) + (f"\n{details}" if details else "")


class LogFile(logging.Handler):
    """Write one JSON object per line and replace the file when it is full."""

    def __init__(self, directory: str | Path, *, file_bytes: int = FILE_BYTES, older_files: int = OLDER_FILES, quiet_repeats: float = 0):
        super().__init__()
        self.directory = Path(directory)
        self.file_bytes, self.older_files, self.quiet_repeats = file_bytes, older_files, quiet_repeats
        self.last_id = 0
        self.lost = 0
        self.repeats: dict[int, list] = {}
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
        except OSError:
            # Each entry notices that it can't be saved.
            pass

    def emit(self, record: logging.LogRecord) -> None:
        try:
            entry = self.entry(record)
            if self.quiet_repeats and entry["level"] in ("warning", "error") and not self.is_news(entry):
                return
            lost = self.lost
            rows = [entry]
            if lost:
                rows.insert(0, {**self.stamp(), "part": entry["part"], "level": "warning", "text":
                                f"{lost} log {'entry' if lost == 1 else 'entries'} could not be saved."})
                entry.update(self.stamp())
            self.save(rows)
            self.lost = 0
        except Exception:
            # The log must never stop the work it describes.
            self.lost += 1

    def stamp(self) -> dict:
        self.last_id = max(self.last_id + 1, time.time_ns())
        return {"id": self.last_id, "at": datetime.now(timezone.utc).isoformat(timespec="microseconds")}

    def entry(self, record: logging.LogRecord) -> dict:
        try:
            message = record.getMessage()
        except (TypeError, ValueError):
            message = str(record.msg)
        text, _, rest = message.strip().partition("\n")
        details = [rest, str(getattr(record, "details", "") or "")]
        if record.exc_info:
            details.append(logging.Formatter().formatException(record.exc_info))
        details = cleaned("\n".join(filter(None, details)), DETAILS_LIMIT)
        level = "error" if record.levelno >= logging.ERROR else "warning" if record.levelno >= logging.WARNING else (
            "info" if record.levelno >= logging.INFO else "routine")
        return {**self.stamp(), "part": part_of(record.name), "level": level, "text": cleaned(text, TEXT_LIMIT),
                **({"details": details} if details else {})}

    def is_news(self, entry: dict) -> bool:
        now = entry["id"] / 10**9
        self.repeats = {key: seen for key, seen in self.repeats.items() if seen[1] or now - seen[0] < self.quiet_repeats}
        seen = self.repeats.setdefault(hash((entry["level"], entry["text"], entry.get("details"))), [None, 0])
        if seen[0] is not None and now - seen[0] < self.quiet_repeats:
            seen[1] += 1
            return False
        if seen[1]:
            entry["text"] += f" ({seen[1]} more since the last entry)"
        seen[:] = [now, 0]
        return True

    def path(self, number: int = 0) -> Path:
        return self.directory / (LOG_FILE.replace(".jsonl", f".{number}.jsonl") if number else LOG_FILE)

    def save(self, rows: list[dict]) -> None:
        data = b"".join(json.dumps(row, ensure_ascii=False).encode("utf-8", "replace") + b"\n" for row in rows)
        lock = os.open(self.directory / (LOG_FILE + ".lock"), os.O_RDWR | os.O_CREAT | os.O_CLOEXEC, 0o600)
        try:
            fcntl.flock(lock, fcntl.LOCK_EX)
            file = self.open()
            try:
                size = os.fstat(file).st_size
                if size and size + len(data) > self.file_bytes:
                    os.close(file)
                    file = -1
                    for number in range(self.older_files, 0, -1):
                        if self.path(number - 1).exists():
                            self.path(number - 1).replace(self.path(number))
                    file, size = self.open(), 0
                if size and os.pread(file, 1, size - 1) != b"\n":
                    # The last entry was cut off by a crash or a full disk.
                    data = b"\n" + data
                if os.write(file, data) != len(data):
                    raise OSError("The entry was cut off.")
            finally:
                if file >= 0:
                    os.close(file)
        finally:
            os.close(lock)

    def open(self) -> int:
        return os.open(self.path(), os.O_RDWR | os.O_APPEND | os.O_CREAT | os.O_CLOEXEC, 0o600)


def show_on_console(level: int = logging.INFO, form: str = "%(levelname)s %(message)s") -> logging.Handler:
    console = logging.StreamHandler(sys.stderr)
    console.setLevel(level)
    console.setFormatter(ConsoleFormatter(form))
    return console


@contextmanager
def kept(directory: Path) -> Iterator[None]:
    """Write the log of this process to the console and to the dashboard's file, which has the routine lines too."""
    root = logging.getLogger()
    # The monitor tries some work every 15 seconds, so a lasting problem would push out everything else.
    handlers = [show_on_console(), LogFile(directory, quiet_repeats=QUIET_REPEATS)]
    own = [logging.getLogger(name) for name in ("__main__", *sorted(path.stem for path in Path(__file__).parent.glob("*.py")))]
    levels = [(logger, logger.level) for logger in (root, *own)]
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    for logger in own:
        logger.setLevel(logging.DEBUG)
    try:
        yield
    finally:
        for handler in handlers:
            root.removeHandler(handler)
        for logger, level in levels:
            logger.setLevel(level)
