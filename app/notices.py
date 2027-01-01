"""Tell the operator what needs attention, and remember what was dismissed."""

import fcntl
import sqlite3
from pathlib import Path

from yaml import YAMLError

import better_copies
import download_sources
import library_checks
import own_music
import service_problems
import state_store
from failure_backoff import now_utc
from fallback_reviews import TRACK_ID, review_candidate
from music_services import DEFAULT, SERVICES, of_playlist
from own_songs import without_file
from playlist_config import configured_playlist_id, load_playlists, playlist_library_only
from quality_goals import Goals, load_goals
from runtime_paths import MEDIA_DIR


FILE_NAME = ".dismissed-notices.json"
MAX_KEYS = 5000
HARD_TO_FIND = 3
UNREADABLE = (OSError, KeyError, TypeError, ValueError, AttributeError, sqlite3.Error, YAMLError)
_report = None


class Sources:
    """Everything that can cause a notice. One that can't be read only takes its own notices away."""

    def __init__(self, config_file: Path):
        self.config_file = config_file
        self.unreadable = set()
        # What a dismissal can be about, also while it isn't shown.
        self.known = {"service": set(), "track": set(), "file": set(), "own": set(), "import": set()}
        self.problems = self.read("service", self.service_problems, {})
        # Without the playlists, a service that refuses its sign-in counts as used.
        self.sign_ins = {service_problems.sign_in(service): service for service in SERVICES.values()}
        self.used_sign_ins = set(self.sign_ins)
        # Without a saved choice the notice is more useful than nothing.
        self.used_sources = self.read("service", lambda: {
            source for kind in download_sources.SOURCES for source in download_sources.usable(config_file, kind)}, {"lossless", "web"})
        # A Mornye version that doesn't fit counts as not connected, so ask for the operator's choice.
        self.wants_lossless = self.read("service", lambda: any(
            "lossless" in download_sources.reported_settings(config_file).enabled(kind) for kind in download_sources.SOURCES), True)
        self.hard_to_find = self.read("track", self.hard_tracks, [])
        self.songs_without_file = self.read("own", self.own_songs, {})
        self.imports = self.read("import", self.waiting_imports, [])
        self.report_exists, self.findings = False, {}
        self.read("file", self.library_findings, None)

    def read(self, kind: str, source, fallback):
        try:
            return source()
        except UNREADABLE:
            self.unreadable.add(kind)
            return fallback

    def service_problems(self) -> dict[str, dict]:
        self.known["service"] = {service_key(name, problem) for name, problem in service_problems.load().items()
                                 if service_problems.valid(problem)}
        return service_problems.current(now_utc())

    def hard_tracks(self) -> list[str]:
        playlists = load_playlists(self.config_file)
        self.used_sign_ins = {service_problems.sign_in(of_playlist(playlist)) for playlist in playlists if playlist.get("enabled", True)}
        found = set()
        sources, goals = download_sources.usable(self.config_file, "missing"), load_goals(self.config_file)
        for playlist in playlists:
            for track_id in self.read("track", lambda: self.failed_tracks(playlist, sources, goals), ()):
                if track_id not in found and self.read("track", lambda: review_candidate(track_id), True) is None:
                    found.add(track_id)
        return sorted(f"track:{track_id}" for track_id in found)

    def failed_tracks(self, playlist: dict, sources: tuple[str, ...], goals: Goals) -> list[str]:
        """Return the tracks that this playlist looks for in vain."""
        state = state_store.load_playlist_state(configured_playlist_id(playlist))
        if state is None:
            return []
        missing = [track_id for track_id in state_store.playlist_track_ids(state.get("missing", [])) if TRACK_ID.fullmatch(track_id)]
        self.known["track"].update(f"track:{track_id}" for track_id in missing)
        if not playlist.get("enabled", True) or playlist_library_only(playlist):
            return []
        missing = [track_id for track_id in missing if download_sources.in_order(sources, goals.for_track(track_id), track_id)]
        failures = state.get("failures", {})
        return [track_id for track_id in missing if failures.get(track_id, {}).get("count", 0) >= HARD_TO_FIND]

    def own_songs(self) -> dict[str, str]:
        """Return the operator's own songs whose file is gone, with their playlist."""
        found = {}
        for playlist in load_playlists(self.config_file):
            entries, playlist_id = playlist.get("local_entries", []), configured_playlist_id(playlist)
            if not entries:
                continue
            # A dismissal lasts until the file is back.
            absent = without_file(entries, state_store.load_playlist_state(playlist_id) or {})
            self.known["own"].update(f"own:{entry_id}" for entry_id in absent)
            if playlist.get("enabled", True):
                found.update((f"own:{entry_id}", playlist_id) for entry_id in absent)
        return found

    def waiting_imports(self) -> list[str]:
        """Return the music in the import folder that needs a decision."""
        records = own_music.load_imports()
        self.known["import"] = {f"import:{record['key']}" for record in records}
        return sorted(f"import:{record['key']}" for record in records if record["status"] in (*own_music.UNDECIDED, "failed"))

    def library_findings(self) -> None:
        saved = library_report()
        if saved is None:
            return
        complete, findings = saved
        self.known["file"] = set(findings)
        self.report_exists = True
        if not complete:
            return
        accepted = better_copies.accepted_copies(self.config_file)
        handled = set(better_copies.saved_marks(self.config_file).values()) | {(Path(path), digest) for path, digest in accepted.items()}
        self.findings = {key: row["codes"] for key, row in findings.items()
                         if (MEDIA_DIR / row["file"], row["digest"]) not in handled}

    def notices(self, dismissed: set[str]) -> list[dict]:
        rows = []
        for name, problem in self.problems.items():
            key = service_key(name, problem)
            needed = name in self.used_sign_ins if name in self.sign_ins else {"downloader": "lossless" in self.used_sources,
                      "ytptube": "web" in self.used_sources, "mornye_version": self.wants_lossless}.get(name, True)
            if key not in dismissed and needed:
                other = name in self.sign_ins and self.sign_ins[name].key != DEFAULT
                rows.append({"id": key, "kind": "sign_in" if other else name, "count": 1, "since": problem["since"], "keys": [key],
                             **({"service": self.sign_ins[name].name} if other else {})})
        if tracks := [key for key in self.hard_to_find if key not in dismissed]:
            rows.append({"id": "hard_to_find", "kind": "hard_to_find", "count": len(tracks), "since": None, "keys": tracks})
        if own := sorted(self.songs_without_file.keys() - dismissed):
            rows.append({"id": "own_songs", "kind": "own_songs", "count": len(own), "since": None, "keys": own,
                         "playlist_id": self.songs_without_file[own[0]]})
        if imports := [key for key in self.imports if key not in dismissed]:
            rows.append({"id": "own_music", "kind": "own_music", "count": len(imports), "since": None, "keys": imports})
        if files := sorted(self.findings.keys() - dismissed):
            codes = [self.findings[key] for key in files]
            rows.append({"id": "library_check", "kind": "library_check", "count": len(files), "since": None, "keys": files,
                         "transcodes": sum("transcode" in found for found in codes), "vinyl": sum("vinyl" in found for found in codes)})
        return rows

    def forget(self, dismissed: set[str]) -> set[str]:
        """Drop what no longer exists, so that it brings a new notice if it returns."""
        kept = set()
        for key in dismissed:
            kind = key.partition(":")[0]
            # Without its source nothing says that the cause is gone.
            unknown = kind in self.unreadable or kind == "file" and not self.report_exists
            if unknown or key in self.known.get(kind, ()):
                kept.add(key)
        return kept


def service_key(name: str, problem: dict) -> str:
    return f"service:{name}:{problem['since']}"


def library_report() -> tuple[bool, dict[str, dict]] | None:
    """Return whether the check is complete and its findings. The report is long, so read it only after a change."""
    global _report
    path = library_checks.report_path()
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    version = str(path), info.st_ino, info.st_mtime_ns, info.st_size
    if _report is None or _report[0] != version:
        report = state_store._read_json(path)
        if report is None:
            return None
        findings = {f"file:{key}": {"file": row["file"], "digest": row["digest"], "codes": {warning["code"] for warning in row["warnings"]}}
                    for key, row in library_checks.findings({"files": report["files"]}).items()}
        _report = version, (report.get("complete") is True, findings)
    return _report[1]


def saved_dismissals(directory: Path) -> set[str] | None:
    try:
        saved = state_store._read_json(directory / FILE_NAME)
    except ValueError:
        return None
    keys = saved.get("keys") if isinstance(saved, dict) else None
    return {key for key in keys if isinstance(key, str)} if isinstance(keys, list) else None


def save_dismissals(directory: Path, sources: Sources, keys: set[str]) -> set[str]:
    """Add what was dismissed. The first time, the library's present findings count as seen."""
    with (directory / (FILE_NAME + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = saved_dismissals(directory)
        if saved is None:
            if "file" in sources.unreadable:
                raise OSError("The library's present findings can't be saved as seen.")
            saved = set(sources.known["file"])
        elif not keys:
            return saved
        saved = sources.forget(saved) | (keys & set().union(*sources.known.values()))
        state_store._write_json(directory / FILE_NAME, {"keys": sorted(saved)})
        return saved


def response(sources: Sources, dismissed: set[str]) -> tuple[int, dict]:
    return 200, {"notices": sources.notices(dismissed), "incomplete": bool(sources.unreadable)}


def notices_response(config_file: Path, directory: Path) -> tuple[int, dict]:
    sources = Sources(config_file)
    try:
        dismissed = saved_dismissals(directory)
        if dismissed is None:
            dismissed = save_dismissals(directory, sources, set())
    except OSError:
        # Nothing says which findings were seen, and those of the whole library may be among them.
        sources.unreadable.add("file")
        sources.findings, dismissed = {}, set()
    return response(sources, dismissed)


def unseen_tracks(config_file: Path, directory: Path) -> set[str]:
    """Return the tracks and files that a present notice is about."""
    sources = Sources(config_file)
    try:
        dismissed = saved_dismissals(directory)
    except OSError:
        dismissed = None
    # Without the saved dismissals nothing says which findings were seen.
    findings = sources.findings if dismissed is not None else ()
    return {*sources.hard_to_find, *findings} - (dismissed or set())


def dismiss(config_file: Path, directory: Path, keys: object) -> tuple[int, dict]:
    if not isinstance(keys, list) or len(keys) > MAX_KEYS or not all(isinstance(key, str) for key in keys):
        return 400, {"error": "Invalid request."}
    sources = Sources(config_file)
    try:
        return response(sources, save_dismissals(directory, sources, set(keys)))
    except OSError:
        return 503, {"error": "Could not save the change."}
