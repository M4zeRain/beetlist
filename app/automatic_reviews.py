"""Import files from Soulseek without the operator's review, unless something about them is doubtful."""

import fcntl
import logging
from pathlib import Path

from mutagen.flac import FLAC

import download_sources
import state_store
from audio_checks import fingerprint, measure, similarity, warnings
from better_copies import UNREADABLE
from fallback_reviews import (
    TRACK_ID, decision_for, queue_decision, review_candidate, review_root, soulseek_review, withdraw_automatic_approval,
)
from music_services import of_song
from release_details import release_details
from replacement_apply import other_tracks
from soulseek_match import contains_name, is_plain, words
from state_store import _read_json, _write_json, reconciliation_lock
from upgrade_review import SHARED_REASON, approve_lossless_upgrade, upgrade_approval_path


LOG = logging.getLogger(__name__)
WARNING_REASONS = {
    "transcode": "it can be a transcode of a lossy file",
    "vinyl": "its tags say that it can come from vinyl",
    "different": "it doesn't sound like your current copy",
}


FAILED = "its automatic import didn't work"


def names_another_song(track: dict, audio: Path) -> bool:
    """Compare the file's own title and artist with the track's. Missing tags say nothing."""
    tags = FLAC(audio)
    title, artist = (next(iter(tags.get(name, [])), "") for name in ("title", "artist"))
    known = [words(name) for name in track.get("artists") or []]
    return bool(words(title) and not is_plain(title, track)
                or words(artist) and not any(contains_name(words(artist), name) or contains_name(name, words(artist)) for name in known if name))


def needs_review(track: dict, audio: Path, *, plain_name: bool, found_as: str | None, current: Path | None = None) -> str | None:
    """Return the first doubt about a file, or None. The audio is measured as for the review, so both agree."""
    if found_as:
        return "BeetList found it under a name that you added"
    release, service = release_details(track, audio), of_song(track.get("spotify_track_id")).name
    if "isrc" in release:
        return f"its recording code (ISRC) is another one than on {service}"
    if "album" in release:
        return f"it comes from another album than on {service}"
    if not plain_name:
        return "its file name has other words beside the title, so it can be another version"
    if names_another_song(track, audio):
        return "its tags name another title or artist"
    if current is not None and other_tracks(current, track["spotify_track_id"]):
        return SHARED_REASON
    try:
        measured = measure(audio, release_format=True)
        alike = similarity(fingerprint(current), fingerprint(audio)) if current is not None else None
    except UNREADABLE as error:
        LOG.warning("Could not check a Soulseek file for %s (%s)", track.get("spotify_track_id"), type(error).__name__)
        return "BeetList couldn't check its audio"
    if measured["bands"] is None:
        return "it is too short to check its audio"
    if current is not None and alike is None:
        return "BeetList couldn't compare it with your current copy"
    return next((WARNING_REASONS[warning["code"]] for warning in warnings(measured, alike)), None)


def settle(config_file: Path) -> bool:
    """Approve the files that need no review, and withdraw that if the operator wants to review them after all.

    Each file is staged as a review first, so an interrupted or failed import leaves an ordinary review behind.
    """
    settings, changed = download_sources.load_settings(config_file), False
    with reconciliation_lock():
        for folder in sorted(review_root().iterdir()) if review_root().is_dir() else ():
            if TRACK_ID.fullmatch(folder.name) and not folder.is_symlink():
                changed = settle_missing(config_file, folder.name, settings.review_soulseek) or changed
        root = state_store.STATE_DIR.parent / "lossless-upgrades"
        for folder in sorted(root.iterdir()) if root.is_dir() else ():
            if TRACK_ID.fullmatch(folder.name) and not folder.is_symlink():
                changed = settle_upgrade(config_file, folder, settings.review_soulseek_upgrades) or changed
    return changed


def settle_missing(config_file: Path, track_id: str, review: bool) -> bool:
    try:
        if review_candidate(track_id) is None or not soulseek_review(track_id).get("without_review"):
            return False
        decision = decision_for(track_id)
        failed = bool(decision.get("automatic") and decision.get("apply_error"))
        if review or failed:
            withdraw_automatic_approval(track_id, FAILED if failed else None)
            return True
        return not decision and queue_decision(config_file, track_id, "approve", automatic=True)
    except (OSError, ValueError, KeyError, TypeError):
        LOG.warning("Could not settle the Soulseek file for %s, so it waits for review.", track_id, exc_info=True)
        return False


def settle_upgrade(config_file: Path, folder: Path, review: bool) -> bool:
    from lossless_upgrades import is_kept, upgrade_started

    track_id, path = folder.name, folder / "retry.json"
    try:
        record = _read_json(path) or {}
        request = upgrade_approval_path(track_id)
        if record.get("status") != "staged" or not record.get("without_review") or request is None:
            return False
        # The user can have marked the present copy as fine while the new file was being prepared.
        review = review or isinstance(record.get("current_path"), str) and is_kept(config_file, Path(record["current_path"]))
        if not review and not request.exists():
            return approve_lossless_upgrade(config_file, track_id, automatic=True)
        with (request.parent / ".upgrade-approvals.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            approved = _read_json(request) or {}
            failed = bool(approved.get("automatic") and approved.get("apply_error"))
            if not review and not failed:
                return False
            if approved.get("automatic"):
                if upgrade_started(approved):
                    return False
                request.unlink(missing_ok=True)
            _write_json(path, {**{key: value for key, value in record.items() if key != "without_review"},
                               **({"waits_because": FAILED} if failed else {})})
        return True
    except (OSError, ValueError, KeyError, TypeError):
        LOG.warning("Could not settle the Soulseek upgrade for %s, so it waits for review.", track_id, exc_info=True)
        return False
