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
from typing import TextIO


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
    "spotiflac_download": "downloader", "provider_cooldowns": "downloader", "ytptube_fallback": "ytptube", "own_music_fetch": "ytptube",
    "audio_checks": "checks", "audio_check_worker": "checks", "library_checks": "checks", "possible_transcodes": "checks",
}

TERMINAL = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|[\x00-\x08\x0b-\x1f\x7f]")
SECRET_NAME = re.compile(r"(?i)(?:key|secret|token|password)$")
SECRET_FILE = re.compile(r"(?i)(?:key|secret|token|password|env)_file$")
MIN_SECRET = 8
HIDDEN = "***"
# Bounded, because a long text without spaces would make the search very slow.
LINK = r"https?://[^\s?#\"'<>]{1,2000}+"
NAMES = (r"(?:(?:api|access|private|secret|session)[_-]?key|session[_-]?id|token|secret|passw(?:or)?d|passwd|signature|(?<![\w-])sp_dc"
         r"|phpsessid|(?<![\w-])(?:session|auth|pwd|sig))")
EQUALS = r"(?:=|%3[Dd])"
# "Artist - Token: Reprise" is a title. A real value is long or has digits.
LIKELY = r"(?=[^\s\"',;&})\]]{0,200}?\d|\S{16})[^\s\"',;&})\]]{8,}"
SECRET_PATTERNS = (
    # Everything after these names, because a header can hold several values.
    (re.compile(r"(?i)(\b(?:proxy-)?authorization(?:\\{0,4}[\"']?\s*[:=,]\s*|\s+(?=basic|bearer)))[^\n]+"), r"\1" + HIDDEN),
    (re.compile(r"(?i)(\b(?:set-)?cookie\\{0,4}[\"']?\s*[:=,]\s*)[^\n=]{1,200}=[^\n]*"), r"\1" + HIDDEN),
    (re.compile(r"(?i)(\b(?:bearer|basic)\s+)" + LIKELY), r"\1" + HIDDEN),
    (re.compile(r"(?i)(\bx-api-key\\{0,4}[\"']?\s*[:=,]\s*b?\\{0,4}[\"']?)[^\s\"'\\]+"), r"\1" + HIDDEN),
    (re.compile(r"(?i)(\bx-api-key\s+)" + LIKELY), r"\1" + HIDDEN),
    (re.compile(r"(?i)(--(?:password|token|secret|api-?key)\s+)\S+"), r"\1" + HIDDEN),
    (re.compile(r"(?i)(\bpassword is\s+)" + LIKELY), r"\1" + HIDDEN),
    (re.compile(r"(?<![A-Za-z0-9_-])eyJ[\w-]*\.[\w-]+\.[\w-]+"), HIDDEN),
    # A password can contain "@" and "/", but a link can have an "@" in its path too.
    (re.compile(r"(://)(?:[^\s\"'<>/@:]{0,200}:[^\s\"'<>]{0,500}|[^\s\"'<>/@]{1,500})@"), r"\1" + HIDDEN + "@"),
    # The video of a YouTube link is worth keeping.
    (re.compile(r"(" + LINK + r"(?:\?v=[\w-]{11}(?![\w-]))?+)[?#&][^\s\"'<>)]+"), r"\1?" + HIDDEN),
    (re.compile(r"(?<![^\s\"'(\[])(/[^\s?\"'<>]{0,2000}+)\?(?=[^\s\"'<>)=]{0,200}=)[^\s\"'<>)]+"), r"\1?" + HIDDEN),
    # In quotes, which can be escaped, or cut off before the end.
    (re.compile(r"(?i)(" + NAMES + r"(?:\\{0,4}[\"'])?\s{0,20}[:=]\s{0,20}b?)(?P<quote>\\{0,4}[\"'])(?:(?!(?P=quote))(?:\\.|[^\n]))+"),
     r"\1\g<quote>" + HIDDEN),
    (re.compile(r"(?i)(" + NAMES + r"\s{0,20}" + EQUALS + r"\s{0,20})[^\s\"',;&})\]]+"), r"\1" + HIDDEN),
    (re.compile(r"(?i)((?:(?:api|access|private|secret|session)[_-]?key|passw(?:or)?d|passwd|session[_-]?id)(?:\\{0,4}[\"'])?\s{0,20}:\s{0,20})[^\s\"',;&})\]]+"), r"\1" + HIDDEN),
    (re.compile(r"(?i)((?:token|secret|signature)(?:\\{0,4}[\"'])?\s{0,20}:\s{0,20})" + LIKELY), r"\1" + HIDDEN),
    (re.compile(r"(?i)((?<![\w-])code" + EQUALS + r")" + LIKELY), r"\1" + HIDDEN),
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
    """Show the details too, because the container's log has no other place for them. People also share that log."""

    def format(self, record: logging.LogRecord) -> str:
        details = getattr(record, "details", None)
        return redact(super().format(record) + (f"\n{details}" if details else ""))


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


def show_on_console(level: int = logging.INFO, form: str = "%(levelname)s %(message)s", stream: TextIO | None = None) -> logging.Handler:
    console = logging.StreamHandler(stream or sys.stderr)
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
    addresses = logging.getLogger("urllib3.connection")
    levels = [(logger, logger.level) for logger in (root, addresses, *own)]
    for handler in handlers:
        root.addHandler(handler)
    root.setLevel(logging.INFO)
    for logger in own:
        logger.setLevel(logging.DEBUG)
    # Its warnings have the whole address, with the words of a search.
    addresses.setLevel(logging.ERROR)
    try:
        yield
    finally:
        for handler in handlers:
            root.removeHandler(handler)
        for logger, level in levels:
            logger.setLevel(level)
