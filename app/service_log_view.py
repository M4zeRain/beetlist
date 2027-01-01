"""Read BeetList's own logs for the signed-in dashboard."""

import json
import os
import re
import stat
from collections.abc import Iterator, Mapping
from datetime import datetime, timezone
from heapq import merge
from pathlib import Path

from yaml import YAMLError

from music_services import TRACK_ID_FORM
import state_store
from playlist_config import configured_playlist_id, load_playlists
from service_logs import FILE_BYTES, LEVELS, LOG_FILE, OLDER_FILES, PARTS


PAGE = 200
SEARCH_LIMIT = 200
MAX_ID = 2**63
# Not inside a path or a longer word.
SAVED_ID = re.compile(rf"(?<![\w/.-]){TRACK_ID_FORM}(?![\w/-])")


class InvalidFilter(ValueError):
    pass


def saved_names(config_file: Path) -> dict[str, dict]:
    """Return the readable names of the playlists and of their tracks."""
    names = {}
    for playlist in load_playlists(config_file):
        identifier = configured_playlist_id(playlist)
        try:
            state = state_store.load_playlist_state(identifier) or {}
            tracks = state.get("tracks") or [*state.get("resolved", []), *state.get("missing", [])]
            names[identifier] = {"kind": "playlist", "name": state.get("name") or playlist["name"]}
            for track in tracks:
                if track.get("spotify_track_id") and track.get("title"):
                    names[track["spotify_track_id"]] = {
                        "kind": "track", "name": " – ".join(filter(None, (", ".join(track.get("artists", [])), track["title"]))),
                        "title": track["title"]}
        except (OSError, ValueError, TypeError, AttributeError):
            continue
    return names


class Filter:
    def __init__(self, config_file: Path, params: Mapping[str, object]):
        self.part, level = str(params.get("part") or ""), str(params.get("level") or "info")
        if (self.part and self.part not in PARTS) or level not in LEVELS:
            raise InvalidFilter("Choose a part and a level from the list.")
        self.levels = set(LEVELS[LEVELS.index(level):])
        search = str(params.get("search") or "")
        if len(search) > SEARCH_LIMIT:
            raise InvalidFilter(f"Search for up to {SEARCH_LIMIT} characters.")
        self.terms = search.casefold().split()
        self.before, self.after = self.identifier(params, "before"), self.identifier(params, "after")
        try:
            self.names = saved_names(config_file)
        except (OSError, ValueError, KeyError, TypeError, YAMLError):
            # The identifiers are still useful.
            self.names = {}

    @staticmethod
    def identifier(params: Mapping[str, object], name: str) -> int | None:
        value = str(params.get(name, "") if params.get(name) is not None else "")
        if not value:
            return None
        if not re.fullmatch(r"[0-9]{1,19}", value) or int(value) >= MAX_ID:
            raise InvalidFilter("That place in the log is not valid.")
        return int(value)

    def pieces(self, text: str) -> list:
        pieces, end = [], 0
        for found in SAVED_ID.finditer(text):
            if named := self.names.get(found[0]):
                if found.start() > end:
                    pieces.append(text[end:found.start()])
                pieces.append({"id": found[0], **named})
                end = found.end()
        if end < len(text) or not pieces:
            pieces.append(text[end:])
        return pieces

    def allows(self, entry: dict) -> bool:
        if entry["level"] not in self.levels or (self.part and entry["part"] != self.part):
            return False
        if not self.terms:
            return True
        names = [self.names[found]["name"] for found in SAVED_ID.findall(entry["text"]) if found in self.names]
        content = " ".join((entry["text"], entry["part"], entry.get("details", ""), *names)).casefold()
        return all(term in content for term in self.terms)


def valid_entry(line: bytes) -> dict | None:
    try:
        entry = json.loads(line)
        if (type(entry["id"]) is int and entry["level"] in LEVELS and entry["part"] in PARTS and isinstance(entry["text"], str)
                and isinstance(entry.get("details", ""), str) and datetime.fromisoformat(entry["at"]).utcoffset() is not None):
            return entry
    except (ValueError, KeyError, TypeError):
        pass
    return None


class SavedLog:
    """The entries of one folder, newest first. Opens every file at once, because the writer can replace them."""

    def __init__(self, directory: Path):
        self.files, self.unavailable, seen = [], False, set()
        for number in range(OLDER_FILES + 1):
            path = directory / (LOG_FILE.replace(".jsonl", f".{number}.jsonl") if number else LOG_FILE)
            try:
                file = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_CLOEXEC)
            except FileNotFoundError:
                continue
            except OSError:
                self.unavailable = True
                continue
            details = os.fstat(file)
            if not stat.S_ISREG(details.st_mode) or details.st_ino in seen:
                self.unavailable |= not stat.S_ISREG(details.st_mode)
                os.close(file)
                continue
            seen.add(details.st_ino)
            self.files.append(open(file, "rb"))

    def close(self) -> None:
        for file in self.files:
            file.close()

    def newest_first(self) -> Iterator[dict]:
        for file in self.files:
            try:
                # An operator could have put something else there.
                lines = file.read(FILE_BYTES * 2).splitlines()
            except OSError:
                self.unavailable = True
                continue
            for line in reversed(lines):
                if (entry := valid_entry(line)) is not None:
                    yield entry


def opened(dashboard_directory: Path) -> list[SavedLog]:
    return [SavedLog(state_store.STATE_DIR), SavedLog(dashboard_directory)]


def newest_first(logs: list[SavedLog]) -> Iterator[dict]:
    return merge(*(log.newest_first() for log in logs), key=lambda entry: entry["id"], reverse=True)


def service_logs_response(config_file: Path, dashboard_directory: Path, params: Mapping[str, object]) -> tuple[int, dict]:
    try:
        wanted = Filter(config_file, params)
    except InvalidFilter as error:
        return 400, {"error": str(error)}
    logs = opened(dashboard_directory)
    try:
        if wanted.after is not None:
            return 200, {"new": count_new(newest_first(logs), wanted)}
        rows, latest = [], 0
        for entry in newest_first(logs):
            latest = max(latest, entry["id"])
            if (wanted.before is None or entry["id"] < wanted.before) and wanted.allows(entry):
                rows.append(entry)
                if len(rows) > PAGE:
                    break
        older = str(rows[PAGE - 1]["id"]) if len(rows) > PAGE else None
        return 200, {
            # As text, because a browser rounds numbers of this size.
            "entries": [{**entry, "id": str(entry["id"]), "text": wanted.pieces(entry["text"])} for entry in rows[:PAGE]],
            "older": older, "latest": str(latest) if latest else 0, "unavailable": any(log.unavailable for log in logs)}
    finally:
        for log in logs:
            log.close()


def count_new(entries: Iterator[dict], wanted: Filter) -> int:
    new = 0
    for entry in entries:
        if entry["id"] <= wanted.after or new == PAGE:
            break
        new += wanted.allows(entry)
    return new


def log_text(config_file: Path, dashboard_directory: Path, params: Mapping[str, object]) -> Iterator[str]:
    """Return the filtered log as text, oldest first. An invalid filter raises before anything is sent."""
    wanted = Filter(config_file, params)
    logs = opened(dashboard_directory)
    try:
        entries = [entry for entry in newest_first(logs) if wanted.allows(entry)]
    finally:
        for log in logs:
            log.close()

    def lines() -> Iterator[str]:
        yield "BeetList log. It contains track names and folder paths. Known passwords and tokens are removed, but read it before you share it.\n\n"
        for entry in reversed(entries):
            at = datetime.fromisoformat(entry["at"]).astimezone(timezone.utc)
            text = "".join(piece if isinstance(piece, str) else f"{piece['name']} ({piece['id']})" for piece in wanted.pieces(entry["text"]))
            yield f"{at:%Y-%m-%d %H:%M:%S} UTC  {entry['level']:<8} {entry['part']:<11} {text}\n"
            for line in entry.get("details", "").splitlines():
                yield f"    {line}\n"
    return lines()
