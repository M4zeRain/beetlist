import fcntl
import json
import re
import stat
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any

from mornye_download import PROGRESS_FILENAME
from runtime_paths import DOWNLOAD_DIR
from runtime_paths import PLAYLIST_STATE_DIR as STATE_DIR


# The playlist checks and the song searches run in different threads.
SPOTIFY_BACKOFF_LOCK = threading.Lock()
TRANSFER_FIELDS = ("bytes_downloaded", "total_bytes", "bytes_per_second", "sampled_at")


class ReconciliationBusy(RuntimeError):
    """Another reconciliation is using this deployment's state."""


@contextmanager
def reconciliation_lock():
    STATE_DIR.mkdir(parents=True, exist_ok=True)
    with (STATE_DIR / ".reconcile.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReconciliationBusy("Another playlist reconciliation is running.") from None
        try:
            (STATE_DIR / ".active-audio.json").unlink(missing_ok=True)
        except OSError:
            pass
        yield


def load_active_audio() -> dict | None:
    try:
        with (STATE_DIR / ".reconcile.lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return _with_stage(_read_json(STATE_DIR / ".active-audio.json"))
    except (OSError, ValueError):
        pass
    return None


def _with_stage(active: dict | None) -> dict | None:
    """Add the downloader's own report while it runs."""
    report = _attempt_progress(active.get("attempt")) if isinstance(active, dict) else None
    if report is None:
        return active
    stage = {key: value for key, value in report.items() if key not in TRANSFER_FIELDS}
    return {**active, **stage, "progress": _transfer(report)}


def update_active_audio(**fields: Any) -> None:
    """Change what the current work shows. A field set to None is removed."""
    path = STATE_DIR / ".active-audio.json"
    try:
        active = _read_json(path)
        if isinstance(active, dict):
            _write_json(path, {key: value for key, value in {**active, **fields}.items() if value is not None})
    except (OSError, ValueError, TypeError):
        # The stage is optional for the work itself.
        pass


def set_active_stage(stage: str | None, **fields: Any) -> None:
    """Start a new stage. The provider and the finished results stay until they are replaced."""
    update_active_audio(**{
        "stage": stage, "stage_started_at": time.time() if stage else None, "attempt": None, "position": None,
        "count": None, "limit_ends_at": None, "progress": None, **fields,
    })


@contextmanager
def active_audio(kind: str, track: dict, *, batch: list[dict] | None = None):
    path = STATE_DIR / ".active-audio.json"
    try:
        try:
            data = {"kind": kind, "track_id": track.get("spotify_track_id"), "title": track.get("title"),
                    "artists": track.get("artists") or [], "started_at": _timestamp()}
            if batch:
                data["batch"] = [{"track_id": item.get("spotify_track_id"), "title": item.get("title"),
                                  "artists": item.get("artists") or []} for item in batch]
            _write_json(path, data)
        except OSError:
            pass
        yield
    finally:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass


def state_file_for_playlist(playlist_id: str) -> Path:
    return STATE_DIR / f"{playlist_id}.json"


def load_playlist_state(playlist_id: str) -> dict[str, Any] | None:
    return _read_json(state_file_for_playlist(playlist_id))


def playlist_track_ids(tracks: list[dict]) -> set[str]:
    return {track["spotify_track_id"] for track in tracks if track.get("spotify_track_id")}


def save_playlist_state(
    playlist_id: str,
    data: dict[str, Any],
    *,
    previous: dict[str, Any] | None = None,
    remember_paths: bool | None = None,
) -> None:
    if remember_paths:
        data = {**data, **updated_playlist_history(previous or {}, data)}
    elif remember_paths is False and previous:
        data = {**data, **{key: previous[key] for key in ("orphan_membership", "resolved_history") if key in previous}}
        if "orphan_membership" not in data:
            data["orphan_membership"] = sorted(playlist_track_ids(previous["tracks"])) if "tracks" in previous else None
    elif remember_paths is False:
        data = {**data, "orphan_membership": None}
    _write_json(state_file_for_playlist(playlist_id), data)


def updated_playlist_history(previous: dict, data: dict) -> dict:
    history = previous.get("resolved_history", {})
    old_ids = previous.get("orphan_membership")
    bootstrap = "orphan_membership" not in previous
    if bootstrap:
        old_ids = playlist_track_ids(previous.get("tracks", []))
    new_ids = playlist_track_ids(data.get("tracks", []))
    removed = set(old_ids or []) - new_ids
    removed_at = _timestamp()

    for tracks in (previous.get("resolved", []) if bootstrap else [], data.get("resolved", [])):
        for track in tracks:
            path, track_id = track.get("path"), track.get("spotify_track_id")
            if not path or not track_id:
                continue
            entry = history.setdefault(path, {})
            entry.update({key: track.get(key) for key in ("title", "artists")})
            entry.setdefault("memberships", {}).setdefault(track_id, None)

    for entry in history.values():
        for track_id in entry.get("memberships", {}):
            if track_id in new_ids:
                entry["memberships"][track_id] = None
            elif track_id in removed and entry["memberships"][track_id] is None:
                entry["memberships"][track_id] = removed_at
    return {"orphan_membership": sorted(new_ids), "resolved_history": history}


def load_orphan_report() -> dict[str, Any] | None:
    return _read_json(STATE_DIR / ".orphan-report.json")


def save_orphan_report(report: dict[str, Any]) -> None:
    _write_json(STATE_DIR / ".orphan-report.json", report)


def load_audio_quality_report() -> dict[str, Any] | None:
    return _read_json(STATE_DIR / ".audio-quality.json")


def save_audio_quality_report(report: dict[str, Any]) -> None:
    _write_json(STATE_DIR / ".audio-quality.json", report)


def load_track_file_report() -> dict[str, Any]:
    report = _read_json(STATE_DIR / ".track-files.json")
    return report if isinstance(report, dict) else {}


def save_track_file_report(report: dict[str, Any]) -> None:
    _write_json(STATE_DIR / ".track-files.json", report)


def library_songs_file() -> Path:
    return STATE_DIR / ".library-songs.json"


def load_library_songs() -> dict[int, dict]:
    """Return the names and the file of every library song, by its beets ID."""
    saved = _read_json(library_songs_file())
    songs = saved.get("songs") if isinstance(saved, dict) else None
    return {int(key): song for key, song in songs.items() if key.isdecimal() and isinstance(song, dict)
            and all(isinstance(song.get(name), str) for name in ("path", "title", "artist", "album"))} if isinstance(songs, dict) else {}


def save_library_songs(songs: dict[int, dict]) -> None:
    _write_json(library_songs_file(), {"songs": songs})


def load_playlist_poll_default() -> int | None:
    data = _read_json(STATE_DIR / ".spotify-poll-default.json")
    seconds = data.get("interval_seconds") if isinstance(data, dict) else None
    return seconds if type(seconds) is int and seconds > 0 else None


def save_playlist_poll_default(seconds: int) -> None:
    _write_json(STATE_DIR / ".spotify-poll-default.json", {"interval_seconds": seconds})


def load_audio_interval_default() -> int | None:
    data = _read_json(STATE_DIR / ".audio-interval-default.json") or {}
    seconds = data.get("interval_seconds")
    return seconds if type(seconds) is int and seconds > 0 else None


def save_audio_interval_default(seconds: int) -> None:
    _write_json(STATE_DIR / ".audio-interval-default.json", {"interval_seconds": seconds})


def load_playlist_checks() -> dict[str, float]:
    data = _read_json(STATE_DIR / ".spotify-playlist-checks.json")
    return data if isinstance(data, dict) else {}


def save_playlist_checks(checks: dict[str, float]) -> None:
    _write_json(STATE_DIR / ".spotify-playlist-checks.json", checks)


def load_spotify_check_outcomes() -> dict:
    data = _read_json(STATE_DIR / ".spotify-check-outcomes.json")
    return data if isinstance(data, dict) else {}


def save_spotify_check_outcomes(outcomes: dict) -> None:
    _write_json(STATE_DIR / ".spotify-check-outcomes.json", outcomes)


SPOTIFY_REQUEST_WINDOW = 24 * 60 * 60


def _count_spotify_requests(requests: list, now: int) -> int:
    cutoff = now - SPOTIFY_REQUEST_WINDOW
    return sum(type(sent) is int and cutoff < sent <= now for sent in requests)


def load_spotify_request_usage(now: int) -> dict | None:
    report = _read_json(STATE_DIR / ".spotify-requests.json")
    if not isinstance(report, dict) or type(report.get("started_at")) is not int:
        return None
    requests = report.get("requests")
    if not isinstance(requests, list):
        return None
    usage = {"count": _count_spotify_requests(requests, now), "started_at": report["started_at"]}
    by_playlist = report.get("by_playlist")
    started_at = report.get("playlist_tracking_started_at")
    if isinstance(by_playlist, dict) and type(started_at) is int:
        usage["playlist_tracking_started_at"] = started_at
        usage["by_playlist"] = {
            playlist_id: _count_spotify_requests(timestamps, now)
            for playlist_id, timestamps in by_playlist.items()
            if isinstance(timestamps, list)
        }
    return usage


def record_spotify_request(now: int, *, playlist_id: str | None = None) -> None:
    path = STATE_DIR / ".spotify-requests.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        saved = _read_json(path)
        if saved is None:
            saved = {"started_at": now, "requests": []}
        if (not isinstance(saved, dict) or type(saved.get("started_at")) is not int
                or not isinstance(saved.get("requests"), list)):
            raise ValueError("Invalid Spotify request history")
        cutoff = now - SPOTIFY_REQUEST_WINDOW
        requests = [sent for sent in saved["requests"] if type(sent) is int and sent > cutoff]
        requests.append(now)
        updated = {**saved, "started_at": min(now, saved["started_at"]), "requests": requests}

        by_playlist = saved.get("by_playlist")
        if not isinstance(by_playlist, dict):
            by_playlist = {}
        for identifier, timestamps in list(by_playlist.items()):
            recent = ([sent for sent in timestamps if type(sent) is int and sent > cutoff]
                      if isinstance(timestamps, list) else [])
            if recent:
                by_playlist[identifier] = recent
            else:
                del by_playlist[identifier]
        if playlist_id is not None:
            by_playlist.setdefault(playlist_id, []).append(now)

        started_at = saved.get("playlist_tracking_started_at")
        updated["playlist_tracking_started_at"] = min(now, started_at) if type(started_at) is int else now
        updated["by_playlist"] = by_playlist
        _write_json(path, updated)


def load_spotify_backoff(service: str = "spotify") -> dict[str, Any] | None:
    return _read_json(STATE_DIR / f".{service}-backoff.json")


def save_spotify_backoff(retry_until: datetime, reason: str, service: str = "spotify") -> None:
    _write_json(STATE_DIR / f".{service}-backoff.json", {
        "retry_until": retry_until.isoformat(),
        "reason": reason,
    })


def extend_spotify_backoff(retry_until: datetime, reason: str, service: str = "spotify") -> datetime:
    """Save how long to leave Spotify, or another service, alone, unless a longer wait is already saved. Return the wait that counts."""
    with SPOTIFY_BACKOFF_LOCK:
        try:
            saved = datetime.fromisoformat(load_spotify_backoff(service)["retry_until"])
            if saved >= retry_until:
                return saved
        except (OSError, KeyError, TypeError, ValueError):
            pass
        save_spotify_backoff(retry_until, reason, service)
        return retry_until


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return None


def _write_json(path: Path, data: dict[str, Any], *, ensure_ascii: bool = False) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            if path.exists():
                temporary.chmod(stat.S_IMODE(path.stat().st_mode))
            json.dump(data, pending, indent=2, ensure_ascii=ensure_ascii)
            pending.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def _run_status_path(playlist_id: str) -> Path:
    return STATE_DIR.parent / "runs" / f"{playlist_id}.json"


def load_run_status(playlist_id: str) -> dict[str, Any] | None:
    path = _run_status_path(playlist_id)
    status = _read_json(path)
    if status is None or status["status"] != "running":
        return status

    # A worker may have disappeared without writing a terminal status.
    try:
        with (STATE_DIR / ".reconcile.lock").open("rb") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                return _with_download_progress(status)
            status = _read_json(path)
    except FileNotFoundError:
        pass
    if status is not None and status["status"] == "running":
        return {**status, "status": "interrupted", "download": None}
    return status


def start_run_status(
    playlist_id: str, *, dry_run: bool, library_only: bool, operation: str | None = None,
) -> dict[str, Any]:
    # The caller holds the reconciliation lock, so any earlier running record
    # was left behind by a process that exited.
    path = _run_status_path(playlist_id)
    for previous_path in path.parent.glob("*.json"):
        if previous_path == path:
            continue
        previous = _read_json(previous_path)
        if previous is not None and previous["status"] == "running":
            _write_json(previous_path, {**previous, "status": "interrupted", "download": None})

    status = {
        "playlist_id": playlist_id,
        "status": "running",
        "operation": operation,
        "started_at": _timestamp(),
        "finished_at": None,
        "dry_run": dry_run,
        "library_only": library_only,
        "resolved": None,
        "missing": None,
        "error": None,
        "download": None,
    }
    _write_json(path, status)
    return status


def _with_download_progress(status: dict[str, Any]) -> dict[str, Any]:
    download = status.get("download")
    report = _attempt_progress(download.get("attempt")) if download else None
    if report is None or (progress := _transfer(report)) is None:
        return status
    return {**status, "download": {**download, "progress": progress}}


def _attempt_progress(attempt: object) -> dict[str, Any] | None:
    if not isinstance(attempt, str) or not re.fullmatch(r"attempt-[A-Za-z0-9_]+", attempt):
        return None
    try:
        report = _read_json(DOWNLOAD_DIR / attempt / PROGRESS_FILENAME)
    except (OSError, ValueError):
        return None
    return report if isinstance(report, dict) else None


def _transfer(report: dict[str, Any]) -> dict[str, Any] | None:
    return {key: report.get(key) for key in TRANSFER_FIELDS} if "bytes_downloaded" in report else None


def set_run_download(status: dict[str, Any], download: dict[str, Any] | None) -> None:
    try:
        _write_json(_run_status_path(status["playlist_id"]), {**status, "download": download})
    except OSError:
        # A telemetry update is optional for the reconciliation.
        pass


def finish_run_status(status: dict[str, Any], outcome: str, **details: Any) -> None:
    _write_json(_run_status_path(status["playlist_id"]), {
        **status, **details, "status": outcome, "finished_at": _timestamp(),
    })


def _timestamp() -> str:
    return datetime.now(timezone.utc).isoformat()
