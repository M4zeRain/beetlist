"""Keep automatically discovered Opus files outside the library until reviewed."""

import fcntl
import re
import shutil
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from stat import S_IMODE

from download_history import clear_completed_history
from download_staging import new_staging_directory
from failure_backoff import now_utc
from playlist_config import configured_playlist_id, load_playlists, playlist_library_only
from replacement_apply import audio_digest, copy_audio
from runtime_paths import DOWNLOAD_DIR
from snapshot_requests import snapshot_request_file
from urllib.parse import urlsplit

import state_store
from ytptube_fallback import canonical_fallback_url, youtube_id


TRACK_ID = re.compile(r"[A-Za-z0-9]{22}")


def review_root() -> Path:
    return state_store.STATE_DIR.parent / "fallback-reviews"


def review_folder(track_id: str) -> Path:
    if not TRACK_ID.fullmatch(track_id):
        raise ValueError("Invalid source track ID.")
    folder = review_root() / track_id
    if folder.resolve() != folder:
        raise ValueError("The fallback review folder is a symbolic link.")
    return folder


def review_record(track_id: str) -> dict:
    file = review_folder(track_id) / "record.json"
    if file.is_symlink():
        raise ValueError("The fallback review record is a symbolic link.")
    return state_store._read_json(file) or {}


def review_candidate(track_id: str) -> Path | None:
    candidate = review_folder(track_id) / "candidate.opus"
    record = review_record(track_id)
    if record.get("sha256") and candidate.is_file() and not candidate.is_symlink():
        return candidate
    return None


def rejected_sources(track_id: str) -> set[str]:
    return set(review_record(track_id).get("rejected", [])) if TRACK_ID.fullmatch(track_id) else set()


def stage_review(track: dict, audio: Path, source: str) -> None:
    track_id = track["spotify_track_id"]
    folder = review_folder(track_id)
    folder.mkdir(parents=True, exist_ok=True)
    candidate = folder / "candidate.opus"
    record = review_record(track_id)
    if candidate.is_symlink() or candidate.exists():
        raise ValueError("A fallback is already staged for this track.")
    digest = audio_digest(audio)
    source = canonical_fallback_url(source)
    state_store._write_json(folder / "record.json", {
        **record, "title": track.get("title"), "artists": track.get("artists") or [], "source": source,
        "sha256": digest, "staged_at": now_utc().isoformat(),
    })
    copy_audio(audio, candidate, mode=S_IMODE(audio.stat().st_mode))
    audio.unlink()


def missing_playlists(config_file: Path) -> dict[str, list[dict]]:
    membership = defaultdict(list)
    for playlist in load_playlists(config_file):
        playlist_id = configured_playlist_id(playlist)
        if not isinstance(playlist_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", playlist_id):
            continue
        state = state_store.load_playlist_state(playlist_id) or {}
        for track_id in state_store.playlist_track_ids(state.get("missing", [])):
            membership[track_id].append({
                "id": playlist_id, "name": state.get("name") or playlist["name"],
                "can_import": playlist.get("enabled", True) and not playlist_library_only(playlist),
            })
    return membership


def review_request(track_id: str) -> Path | None:
    marker = snapshot_request_file()
    if marker is not None and TRACK_ID.fullmatch(track_id):
        return marker.parent / f"fallback-review-{track_id}.json"
    return None


def decision_for(track_id: str) -> dict:
    request = review_request(track_id)
    if request is not None and not request.is_symlink():
        return state_store._read_json(request) or {}
    return {}


def approved_for_import(track_id: str) -> bool:
    decision = decision_for(track_id)
    if decision.get("decision") != "approve":
        return False
    retry_at = decision.get("retry_at")
    return not retry_at or now_utc() >= datetime.fromisoformat(retry_at)


def defer_approval(track_id: str, reason: str) -> None:
    request = review_request(track_id)
    decision = decision_for(track_id)
    if request is not None and decision.get("decision") == "approve":
        state_store._write_json(request, {**decision, "apply_error": reason,
                                         "retry_at": (now_utc() + timedelta(minutes=5)).isoformat()})


def list_reviews(config_file: Path) -> list[dict]:
    memberships = missing_playlists(config_file)
    rows = []
    for folder in review_root().iterdir() if review_root().is_dir() else ():
        track_id = folder.name
        if not TRACK_ID.fullmatch(track_id) or folder.is_symlink() or review_candidate(track_id) is None:
            continue
        record = review_record(track_id)
        queued = decision_for(track_id)
        decision = queued.get("decision") if record["sha256"] == queued.get("sha256") else None
        playlists = memberships.get(track_id, [])
        rows.append({
            **{key: record[key] for key in ("title", "artists", "source", "staged_at")},
            "track_id": track_id, "playlists": [row["name"] for row in playlists], "decision": decision,
            "retry_at": queued.get("retry_at") if decision == "approve" else None,
            "can_approve": review_request(track_id) is not None and any(row["can_import"] for row in playlists),
        })
    return sorted(rows, key=lambda row: row["staged_at"], reverse=True)


def queue_decision(config_file: Path, track_id: str, decision: str) -> bool:
    request = review_request(track_id)
    if request is None:
        raise OSError("Fallback review requests are unavailable.")
    candidate = review_candidate(track_id)
    if candidate is None or decision not in ("approve", "reject"):
        return False
    if decision == "approve" and not any(row["can_import"] for row in missing_playlists(config_file).get(track_id, [])):
        return False
    record = review_record(track_id)
    if audio_digest(candidate) != record["sha256"]:
        return False
    with (request.parent / ".fallback-decisions.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        existing = decision_for(track_id)
        if existing.get("sha256") == record["sha256"]:
            return existing.get("decision") == decision
        state_store._write_json(request, {"decision": decision, "sha256": record["sha256"]})
    return True


def approved_import(track_id: str) -> Path:
    candidate = review_candidate(track_id)
    if candidate is None or audio_digest(candidate) != decision_for(track_id).get("sha256"):
        raise ValueError("The approved fallback no longer matches the staged file.")
    folder = new_staging_directory(DOWNLOAD_DIR, "reviewed-fallback-")
    copy = folder / f"{track_id}.opus"
    shutil.copyfile(candidate, copy)
    return copy


def remove_review(track_id: str, *, reject: bool = False) -> None:
    folder = review_folder(track_id)
    record = review_record(track_id)
    request = review_request(track_id)
    if reject and record.get("source"):
        source = canonical_fallback_url(record["source"])
        # Keep compatibility with existing rejected YouTube video IDs.
        key = youtube_id(source) if urlsplit(source).netloc == "www.youtube.com" else source
        rejected = [item for item in record.get("rejected", []) if item != key]
        state_store._write_json(folder / "record.json", {
            "rejected": [*rejected[-19:], key], "rejected_digest": record["sha256"],
        })
    (folder / "candidate.opus").unlink(missing_ok=True)
    if request is not None:
        request.unlink(missing_ok=True)
    if not reject and folder.is_dir():
        (folder / "record.json").unlink(missing_ok=True)
        folder.rmdir()
        clear_completed_history("missing", {track_id})


def pending_approvals(config_file: Path) -> dict[str, set[str]]:
    marker = snapshot_request_file()
    choices = defaultdict(set)
    if marker is None or not review_root().is_dir():
        return choices
    membership = None
    for request in marker.parent.glob("fallback-review-*.json"):
        track_id = request.stem.removeprefix("fallback-review-")
        if not TRACK_ID.fullmatch(track_id) or request.is_symlink():
            continue
        decision = decision_for(track_id)
        record = review_record(track_id)
        digest = decision.get("sha256")
        if not digest:
            continue
        if decision.get("decision") == "reject" and digest in (record.get("sha256"), record.get("rejected_digest")):
            remove_review(track_id, reject=True)
        elif record.get("sha256") == digest and approved_for_import(track_id):
            if membership is None:
                membership = missing_playlists(config_file)
            playlist = next((row for row in membership.get(track_id, []) if row["can_import"]), None)
            if playlist is not None:
                choices[playlist["id"]].add(track_id)
    return choices
