"""Keep the files found for missing tracks outside the library until reviewed."""

import fcntl
import logging
import re
import shutil
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from stat import S_IMODE
from urllib.parse import urlsplit

from mutagen import MutagenError
from mutagen.oggopus import OggOpus
from requests import RequestException

from download_history import audio_settings_for_history, download_attempt
import download_sources
from download_staging import new_staging_directory
from failure_backoff import now_utc
from library_artwork import embedded_artwork, reuse_library_cover
from playlist_config import configured_playlist_id, load_playlists, playlist_library_only
from rejected_audio import remember_or_warn
from release_details import release_details
from replacement_apply import audio_digest, copy_audio
from runtime_paths import DOWNLOAD_DIR
import soulseek_queue
from snapshot_requests import snapshot_request_file
from song_source import delivered_by, write_source
from spotiflac_download import duration_matches

import state_store
from tag_writer import write_track_metadata
from ytptube_fallback import (
    download_from_source, fallback_provider, manual_fallback_url, public_web_url, record_fallback_outcome, youtube_id,
)


LOG = logging.getLogger(__name__)
TRACK_ID = re.compile(r"[A-Za-z0-9]{22}")
CANDIDATES = ("candidate.flac", "candidate.opus")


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


def soulseek_details(record: dict) -> dict | None:
    """Return what is known about a file from Soulseek. An older version keeps this part when it stages another file."""
    details = record.get("soulseek")
    return details if isinstance(details, dict) and details.get("sha256") == record.get("sha256") else None


def soulseek_review(track_id: str) -> dict:
    return soulseek_details(review_record(track_id)) or {}


def review_candidate(track_id: str) -> Path | None:
    record = review_record(track_id)
    candidate = review_folder(track_id) / ("candidate.flac" if soulseek_details(record) else "candidate.opus")
    if record.get("sha256") and candidate.is_file() and not candidate.is_symlink():
        return candidate
    return None


def rejected_sources(track_id: str) -> set[str]:
    return set(review_record(track_id).get("rejected", [])) if TRACK_ID.fullmatch(track_id) else set()


def stage_review(
    track: dict, audio: Path, source: str, *, duration_warning: dict | None = None, queue_upgrade: bool = False,
) -> None:
    save_review(track, audio, "candidate.opus", source=manual_fallback_url(source), duration_warning=duration_warning,
                queue_upgrade=queue_upgrade)
    audio.unlink()


def save_review(track: dict, audio: Path, name: str, *, soulseek: dict | None = None, **details) -> None:
    track_id = track["spotify_track_id"]
    folder = review_folder(track_id)
    folder.mkdir(parents=True, exist_ok=True)
    if review_candidate(track_id) is not None or any((folder / name).is_symlink() for name in CANDIDATES):
        raise ValueError("A file is already staged for this track.")
    for leftover in CANDIDATES:
        # An older version doesn't know about FLAC files here and leaves them behind, where no review shows them.
        (folder / leftover).unlink(missing_ok=True)
    digest = audio_digest(audio)
    # Save the record first. Without its file it counts for nothing, so an interrupted attempt can be repeated.
    state_store._write_json(folder / "record.json", {
        **{key: value for key, value in review_record(track_id).items() if key != "soulseek"},
        "title": track.get("title"), "artists": track.get("artists") or [], "sha256": digest, "staged_at": now_utc().isoformat(),
        **details, **({"soulseek": {**soulseek, "sha256": digest}} if soulseek else {}),
    })
    copy_audio(audio, folder / name, mode=S_IMODE(audio.stat().st_mode))


def stage_soulseek_review(
    config_file: Path, track_id: str, audio: Path, *, key: str, original_file: str | None, found_as: str | None, results: list[dict],
    started_at: str, review: dict | None = None, asked: list[str] | None = None,
) -> bool:
    """Stage a checked download for review, unless the track no longer needs it. The review can say that none is needed."""
    with state_store.reconciliation_lock():
        track = needs_soulseek(config_file, track_id)
        if track is None:
            return False
        folder = new_staging_directory(DOWNLOAD_DIR, "reviewed-fallback-")
        try:
            # The new tags name Spotify's release, so look at the file's own ones first.
            release = release_details(track, audio)
            tagged = folder / f"{track_id}.flac"
            shutil.copyfile(audio, tagged)
            write_track_metadata(tagged, track)
            write_source(tagged, delivered_by(results) or "Soulseek")
            reuse_library_cover(tagged)
            artwork = embedded_artwork(tagged)
            save_review(track, tagged, "candidate.flac", source=None, duration_warning=None, queue_upgrade=False,
                        soulseek={"key": key, "original_file": original_file, "found_as": found_as, "release": release, **(review or {}),
                                  **({"asked": asked} if asked is not None else {})})
        finally:
            shutil.rmtree(folder, ignore_errors=True)
        with download_attempt("missing", track, config_file=config_file) as attempt:
            attempt.update(status="staged", started_at=started_at, providers=[
                *results[:-1], {**results[-1], **({"embedded_artwork": artwork} if artwork is not None else {})}])
        return True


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


def missing_track(config_file: Path, track_id: str) -> dict | None:
    """Return the saved track from a playlist that can import it."""
    playlist = next((row for row in missing_playlists(config_file).get(track_id, []) if row["can_import"]), None)
    saved = (state_store.load_playlist_state(playlist["id"]) or {}) if playlist else {}
    return next((track for track in saved.get("missing", []) if track.get("spotify_track_id") == track_id), None)


def needs_soulseek(config_file: Path, track_id: str) -> dict | None:
    """Return a missing track that Soulseek may still look for. Without a length, a wrong file couldn't be recognized."""
    try:
        if review_candidate(track_id) is not None or link_queued(track_id):
            return None
    except ValueError:
        return None  # A damaged review must not hold up the tracks behind this one.
    track = missing_track(config_file, track_id)
    return track if track and type(track.get("duration_ms")) is int and track["duration_ms"] > 0 else None


def due_next_turns(config_file: Path) -> set[str]:
    """Return the tracks that Soulseek had its turn for and whose round can continue now."""
    turns = soulseek_queue.next_turns()
    if not turns:
        return turns
    sources, over = download_sources.MissingSources(config_file), set()
    for track_id in turns:
        before, after = sources.around_soulseek(track_id, soulseek_queue.asked_before(track_id))
        if not after and (before or not sources.plan(track_id)):
            # The round's failure is saved already, and nobody is left to ask.
            over.add(track_id)
    if turns == over:
        soulseek_queue.end_next_turns(turns)
        return set()
    ready = soulseek_queue.next_turns(due_only=True)
    memberships, due = missing_playlists(config_file), set()
    for track_id in turns - over:
        try:
            reviewed, linked = review_candidate(track_id) is not None, link_queued(track_id)
        except ValueError:
            reviewed = linked = True
        if reviewed or not any(row["can_import"] for row in memberships.get(track_id, [])):
            over.add(track_id)
        elif not linked and track_id in ready:
            due.add(track_id)
    soulseek_queue.end_next_turns(over)
    return due


def source_request(track_id: str) -> Path | None:
    marker = snapshot_request_file()
    if marker is not None and TRACK_ID.fullmatch(track_id):
        return marker.parent / f"missing-source-{track_id}.json"
    return None


def requested_source(track_id: str) -> dict:
    request = source_request(track_id)
    if request is None or request.is_symlink():
        return {}
    record = state_store._read_json(request)
    return record if isinstance(record, dict) else {}


def link_queued(track_id: str) -> bool:
    return requested_source(track_id).get("status") == "queued"


def queue_missing_source(config_file: Path, playlist_id: str, track_id: str, source: str) -> bool:
    request = source_request(track_id)
    if request is None:
        raise OSError("Manual fallback requests are unavailable.")
    source = manual_fallback_url(source)
    with (request.parent / ".fallback-sources.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        membership = missing_playlists(config_file).get(track_id, [])
        if (not any(row["id"] == playlist_id and row["can_import"] for row in membership)
                or request.is_symlink() or review_candidate(track_id) is not None):
            return False
        existing = requested_source(track_id)
        if existing.get("status") == "queued":
            return existing.get("source") == source
        state_store._write_json(request, {"source": source, "status": "queued"})
    return True


def stage_requested_source(config_file: Path) -> None:
    """Handle one saved manual source under the reconciliation lock."""
    marker = snapshot_request_file()
    if marker is None:
        return
    memberships = None
    for request in sorted(marker.parent.glob("missing-source-*.json")):
        track_id = request.stem.removeprefix("missing-source-")
        if not TRACK_ID.fullmatch(track_id):
            continue
        record = {}
        try:
            record = requested_source(track_id)
            if not record:
                continue
            if memberships is None:
                memberships = missing_playlists(config_file)
            rows = memberships.get(track_id, [])
            if not rows or review_candidate(track_id) is not None:
                request.unlink(missing_ok=True)
                continue
            if record.get("status") != "queued":
                continue
            playlist = next((row for row in rows if row["can_import"]), None)
            if playlist is None:
                continue
            saved = state_store.load_playlist_state(playlist["id"]) or {}
            track = next((row for row in saved.get("missing", []) if row.get("spotify_track_id") == track_id), None)
            if track is None:
                continue
            source = manual_fallback_url(record["source"])
            with download_attempt("missing", track, config_file=config_file) as attempt:
                audio = record_fallback_outcome(
                    attempt["providers"], lambda _: download_from_source(track, source, allow_duration_mismatch=True),
                    provider=fallback_provider(source),
                )
                try:
                    expected = (track.get("duration_ms") or 0) / 1000
                    actual = OggOpus(audio).info.length
                    warning = None
                    if expected and not duration_matches(expected, actual):
                        warning = {"expected_seconds": round(expected, 1), "received_seconds": round(actual, 1)}
                    stage_review(track, audio, source, duration_warning=warning)
                finally:
                    audio.unlink(missing_ok=True)
                attempt["status"] = "staged"
            request.unlink(missing_ok=True)
        except (OSError, RuntimeError, ValueError, KeyError, TypeError, MutagenError, RequestException):
            # Keep the canonical URL for editing or an explicit retry. The private
            # log and structured attempt history hold diagnostics.
            LOG.exception("Could not stage a manual fallback for %s", track_id)
            if record.get("status") != "queued":
                continue
            if not request.is_symlink():
                state_store._write_json(request, {**record, "status": "failed"})
        return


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


def approved_for_import(track_id: str, config_file: Path) -> bool:
    decision = decision_for(track_id)
    if decision.get("decision") != "approve":
        return False
    # The operator can have turned their review on again since.
    if decision.get("automatic") and download_sources.load_settings(config_file).review_soulseek:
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
        soulseek = soulseek_details(record)
        rows.append({
            **{key: record[key] for key in ("title", "artists", "source", "staged_at")},
            **({"provider": "slskd", **{key: soulseek[key] for key in ("original_file", "found_as", "release", "waits_because") if soulseek.get(key)}}
               if soulseek else {}),
            "track_id": track_id, "playlists": [row["name"] for row in playlists], "decision": decision,
            **({"duration_warning": record["duration_warning"]} if record.get("duration_warning") else {}),
            "retry_at": queued.get("retry_at") if decision == "approve" else None,
            "can_approve": review_request(track_id) is not None and any(row["can_import"] for row in playlists),
        })
    return sorted(rows, key=lambda row: row["staged_at"], reverse=True)


def queue_decision(config_file: Path, track_id: str, decision: str, *, automatic: bool = False) -> bool:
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
            if existing.get("decision") == decision and existing.get("automatic") and not automatic:
                # The operator confirms it, so it doesn't depend on the setting any more.
                state_store._write_json(request, {key: value for key, value in existing.items() if key != "automatic"})
            return existing.get("decision") == decision
        state_store._write_json(request, {"decision": decision, "sha256": record["sha256"], **({"automatic": True} if automatic else {})})
    return True


def withdraw_automatic_approval(track_id: str, reason: str | None = None) -> None:
    """Let the operator review a file after all. Their own decision stays."""
    request, record = review_request(track_id), review_record(track_id)
    if request is not None:
        with (request.parent / ".fallback-decisions.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            if decision_for(track_id).get("automatic"):
                request.unlink(missing_ok=True)
    details = {**{key: value for key, value in record["soulseek"].items() if key != "without_review"},
               **({"waits_because": reason} if reason else {})}
    state_store._write_json(review_folder(track_id) / "record.json", {**record, "soulseek": details})


def approved_import(track_id: str) -> Path:
    candidate = review_candidate(track_id)
    if candidate is None or audio_digest(candidate) != decision_for(track_id).get("sha256"):
        raise ValueError("The approved fallback no longer matches the staged file.")
    folder = new_staging_directory(DOWNLOAD_DIR, "reviewed-fallback-")
    copy = folder / f"{track_id}{candidate.suffix}"
    shutil.copyfile(candidate, copy)
    return copy


def remove_review(track_id: str, *, reject: bool = False) -> None:
    folder = review_folder(track_id)
    record = review_record(track_id)
    request = review_request(track_id)
    soulseek = soulseek_details(record)
    if reject and soulseek:
        # Save the turn first. An interrupted rejection is repeated only while the record still has these details.
        soulseek_queue.give_next_turn(track_id, soulseek.get("asked"))
        remember_or_warn(track_id, folder / "candidate.flac", sources={soulseek["key"]})
        state_store._write_json(folder / "record.json", {
            "rejected": record.get("rejected", []), "rejected_digest": record["sha256"],
        })
    elif reject and record.get("source"):
        source = public_web_url(record["source"])
        # Keep compatibility with existing rejected YouTube video IDs.
        key = youtube_id(source) if urlsplit(source).netloc == "www.youtube.com" else source
        rejected = [item for item in record.get("rejected", []) if item != key]
        state_store._write_json(folder / "record.json", {
            "rejected": [*rejected[-19:], key], "rejected_digest": record["sha256"],
        })
    for name in CANDIDATES:
        (folder / name).unlink(missing_ok=True)
    if request is not None:
        request.unlink(missing_ok=True)
    if not reject and folder.is_dir():
        (folder / "record.json").unlink(missing_ok=True)
        folder.rmdir()


def ask_soulseek_next(config_file: Path, track_id: str) -> None:
    """Go on with the round after a rejected YTPTube file, if YTPTube comes before Soulseek. The file's review held that up."""
    sources = download_sources.MissingSources(config_file)
    before, _ = sources.around_soulseek(track_id)
    if "web" in before and "soulseek" in sources.plan(track_id) and (track := needs_soulseek(config_file, track_id)):
        soulseek_queue.takes_turn(track, audio_settings_for_history(config_file).retry_limit, asked=before)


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
            ask_soulseek_next(config_file, track_id)
        elif record.get("sha256") == digest and approved_for_import(track_id, config_file):
            if membership is None:
                membership = missing_playlists(config_file)
            playlist = next((row for row in membership.get(track_id, []) if row["can_import"]), None)
            if playlist is not None:
                choices[playlist["id"]].add(track_id)
    return choices
