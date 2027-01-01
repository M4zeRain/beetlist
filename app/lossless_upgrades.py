"""Stage FLAC upgrade candidates for lossy playlist files."""

import fcntl
import logging
import os
import re
import shutil
import sqlite3
import subprocess
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from mediafile import ImageType, MediaFile, UnreadableFileError
from mutagen import MutagenError
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

import better_copies
import download_sources
import file_choices
import leftovers
from audio_quality import read_lossy_tracks
from audio_queue import describe_work, pending_retry
from beets_query import normalize
from failure_backoff import now_utc, retry_time, temporary_provider_retry
from download_history import (
    SourcesSkipped, audio_settings_for_history, download_attempt, record_audio_successes, success_entry, success_playlists,
)
from library_artwork import embedded_artwork, has_ytptube_artwork, reuse_library_cover, set_artwork_source
from music_services import TRACK_ID, TRACK_ID_FORM, of_song
from own_music_library import files_to_leave_alone
from playlist_config import CONFIG_FILE, configured_playlist_id, load_enabled_playlists
from provider_cooldowns import ProvidersPaused
from quality_goals import load_goals
from rejected_audio import content_digest, is_rejected, remember_or_warn
from runtime_paths import DOWNLOAD_DIR, MEDIA_DIR, STATE_ROOT, TRASH_DIR
from song_source import delivered_by, write_source
from spotiflac_download import DurationMismatch, download_track
import release_details
import soulseek_queue
import state_store
from state_store import ReconciliationBusy, _read_json, _write_json, active_audio, load_playlist_state, reconciliation_lock
from tag_writer import write_track_metadata
from track_replacements import has_pending_replacement, library_copy_id
from snapshot_requests import snapshot_request_file
from upgrade_review import SHARED_REASON, sharing, staged_lossless_reviews, upgrade_approval_path
from ytptube_fallback import download_fallback


LOG = logging.getLogger(__name__)


def resolved_tracks(config_file: Path, playlist_id: str | None = None) -> Iterator[dict]:
    for playlist in load_enabled_playlists(config_file):
        current_id = configured_playlist_id(playlist)
        if playlist_id is not None and current_id != playlist_id:
            continue
        state = load_playlist_state(current_id)
        if state:
            yield from state.get("resolved", [])


def tagged_fallback(path: Path, track_id: str) -> bool:
    if path.suffix.casefold() != ".opus":
        return False
    try:
        tags = OggOpus(path)
    except (OSError, MutagenError):
        return False
    return (
        tags.get("spotify_track_id") == [track_id]
        and tags.get("BEETLIST_DOWNLOAD_SOURCE") == ["ytptube"]
        and tags.get("BEETLIST_UPGRADE_NEEDED") == ["1"]
    )


class LibraryUnavailable(RuntimeError):
    """The library can't be read now, so a missing track means nothing."""


def indexed_lossy_paths(*, strict: bool = False) -> set[Path]:
    try:
        if strict and next(MEDIA_DIR.iterdir(), None) is None:
            raise LibraryUnavailable("The media folder is empty.")
        return {Path(os.path.normpath(MEDIA_DIR / track["path"])) for track in read_lossy_tracks()}
    except (OSError, sqlite3.Error) as error:
        # A setup without a beets database still has tagged fallbacks.
        if strict and getattr(error, "sqlite_errorcode", None) != sqlite3.SQLITE_CANTOPEN:
            raise LibraryUnavailable(f"The library can't be read ({type(error).__name__}).") from None
        LOG.debug("Could not read the beets lossy inventory. Checking explicitly tagged fallbacks.")
        return set()


def lossy_choices(config_file: Path) -> dict[Path, str]:
    """Return what counts for lossy files. The user chose "look" or "fine" for a file.

    Only a request of the user may replace an imported file ("own") or one that is only in lossy playlists ("playlist").
    """
    try:
        own = {**dict.fromkeys(files_to_leave_alone(), "own"), **file_choices.file_choices()}
    except (OSError, sqlite3.Error):
        # Without the library no file counts as lossy either.
        LOG.debug("Could not read what the user chose for single files.")
        own = {}
    goals = dict.fromkeys(load_goals(config_file).lossy_files, "playlist")
    return {**own, **goals, **{path: choice for path, choice in own.items() if choice != "own"}}


def is_kept(config_file: Path, path: Path) -> bool:
    """Return whether this file should stay, so that a new one can't replace it without review."""
    choice = lossy_choices(config_file).get(path)
    return (choice == "fine" or choice == "playlist" and not is_better_copy_search(path)
            or str(path) in better_copies.accepted_copies(config_file))


def chosen_copies(config_file: Path) -> set[str]:
    """Return the copy IDs of the lossy files that the user wants a better copy of."""
    return {library_copy_id(path) for path, choice in lossy_choices(config_file).items() if choice == "look"}


def upgrade_reason(path: Path, track_id: str, lossy_paths: set[Path], marks: dict) -> str | None:
    """Return "lossy" or "marked" for a library file that should be replaced."""
    if not path.is_relative_to(MEDIA_DIR.resolve()):
        return None
    try:
        if path.resolve() != path or not path.is_file():
            return None
    except (OSError, RuntimeError):
        return None
    if path in lossy_paths or tagged_fallback(path, track_id):
        return "lossy"
    return "marked" if better_copies.is_marked(path, marks.get(track_id)) else None


def is_better_copy_search(path: Path) -> bool:
    """Every other upgrade replaces a lossy file."""
    return path.suffix.casefold() == ".flac"


class UpgradeCandidateError(RuntimeError):
    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


class RejectedAudioError(UpgradeCandidateError):
    def __init__(self):
        super().__init__("rejected_audio", "The provider returned audio that was already rejected.")


class SearchStopped(UpgradeCandidateError):
    def __init__(self):
        super().__init__("stopped", "The operator stopped this search.")


class NotBetterError(UpgradeCandidateError):
    def __init__(self, reason: str, *, kept: bool = False):
        # The operator still decides about a kept file, so it isn't remembered as refused.
        self.kept = kept
        self.outcome = "different_audio" if reason == "different" else "not_better"
        self.details = {} if reason == "different" else {"reason": reason}
        super().__init__(self.outcome, f"The file is not a better copy ({reason}).")


def matching_review_tags(track: dict, tags: FLAC) -> bool:
    title = normalize(track.get("title"))
    artist = normalize(", ".join(track.get("artists") or []))
    album = normalize(track.get("album"))
    isrc = normalize(track.get("isrc"))
    source_artist = normalize(", ".join(tags.get("artist", [])))
    release_matches = (album and album in {normalize(tag) for tag in tags.get("album", [])})
    recording_matches = (isrc and isrc in {normalize(tag) for tag in tags.get("isrc", [])})
    return bool(title and title in {normalize(tag) for tag in tags.get("title", [])}
                and artist and artist == source_artist and (release_matches or recording_matches))


def stage_candidate(
    track: dict, duration: int, folder: Path, *, provider_outcomes: list[dict] | None = None,
    duration_warning: dict | None = None, artwork_source: Path | None = None, better_than: Path | None = None,
    leftover: dict | None = None, still_wanted: Callable[[], bool] = lambda: True,
    was_reported: bool = False,
) -> Path:
    def check_wanted() -> None:
        if not still_wanted():
            raise SearchStopped

    def review_mismatch(path: Path, error: DurationMismatch) -> None:
        if path.suffix.casefold() != ".flac" or not matching_review_tags(track, FLAC(path)):
            raise error
        if duration_warning is not None:
            duration_warning.update(expected_seconds=round(error.expected, 1),
                                    received_seconds=round(error.received, 1))

    outcomes = [] if provider_outcomes is None else provider_outcomes
    excluded = set()
    refusal = None
    while True:
        reported = len(outcomes)
        try:
            [audio] = download_track(track["spotify_track_id"], duration_ms=duration, provider_outcomes=outcomes,
                                     review_duration_mismatch=review_mismatch, excluded_providers=excluded)
        except (OSError, RuntimeError, subprocess.SubprocessError) as error:
            if refusal is None:
                raise
            raise refusal from error
        try:
            check_wanted()
            check_candidate(track, audio)
            if better_than is None and artwork_source is not None and (
                    is_same_flac(artwork_source, audio) or was_reported and is_converted_from(artwork_source, audio)):
                # The track was reported as incorrect, so this audio can't replace it.
                raise RejectedAudioError
            if better_than is not None:
                provider = next((row["provider"] for row in reversed(outcomes) if row["outcome"] == "downloaded"), None)
                require_better_copy(track, better_than, audio,
                                    leftover=None if leftover is None else {**leftover, "provider": provider})
                check_wanted()  # Measuring takes a while.
            return publish_candidate(audio, folder, track, artwork_source=artwork_source, outcomes=outcomes[reported:])
        except (RejectedAudioError, NotBetterError) as error:
            # A file that was no better last time is remembered, so it comes back as rejected audio.
            refusal = NotBetterError("refused_before") if better_than and isinstance(error, RejectedAudioError) else error
            for row in outcomes[reported:]:
                if isinstance(refusal, NotBetterError) and row["outcome"] == "downloaded":
                    provider = row["provider"]
                    row.clear()
                    row.update(provider=provider, outcome=refusal.outcome, **refusal.details)
        finally:
            remove_candidate_download(audio, r"attempt-[A-Za-z0-9_]+-ready")

        # Leave out every provider that already had its turn, then ask the rest.
        answered = {row["provider"] for row in outcomes[reported:] if row["outcome"] != "skipped"}
        if not answered - excluded:
            raise refusal
        excluded |= answered
        if duration_warning:
            duration_warning.clear()


def check_candidate(track: dict, audio: Path) -> None:
    if audio.suffix.casefold() != ".flac":
        raise UpgradeCandidateError("not_flac", "The lossless downloader did not return FLAC audio.")

    refuse_rejected(track, audio)


def is_same_flac(current: Path, audio: Path) -> bool:
    if current.suffix.casefold() != ".flac":
        return False
    try:
        return content_digest(current) == content_digest(audio)
    except (OSError, ValueError, MutagenError, subprocess.SubprocessError) as error:
        LOG.warning("Could not compare a new file with the current copy (%s)", type(error).__name__)
        return False


def is_converted_from(current: Path, audio: Path) -> bool:
    """Return whether BeetList made its copy for a lossy playlist from this recording."""
    from lossy_copy import is_converted
    from track_replacements import refuse_same_recording

    if not is_converted(current):
        return False
    try:
        refuse_same_recording(current, audio)
    except UpgradeCandidateError:
        return True
    return False


def refuse_rejected(track: dict, audio: Path) -> None:
    if is_rejected(track["spotify_track_id"], audio):
        raise RejectedAudioError


def require_better_copy(track: dict, current: Path, audio: Path, *, from_soulseek: bool = False,
                        leftover: dict | None = None) -> None:
    """Refuse a file that isn't better. With details for a leftover, the best refused file is kept for the operator."""
    track_id = track["spotify_track_id"]
    try:
        reason, rank = better_copies.compare_copy(current, audio, from_soulseek=from_soulseek)
    except better_copies.UNREADABLE as error:
        raise UpgradeCandidateError("could_not_compare",
                                    f"The file could not be compared with the current copy ({type(error).__name__}).") from error
    if reason is None:
        return
    if leftover is not None and rank is not None:
        if reason == "different" and "isrc" in release_details.release_details(track, audio):
            # Other audio with another recording code is probably another recording, so any other file goes first.
            rank = (0, *rank[1:])
        leftovers.keep(track_id, audio, rank, {**leftover, "reason": reason})
        raise NotBetterError(reason, kept=True)
    # Other audio can be the right recording, and a clean file can suit a later copy. Only bad files are remembered.
    if reason in ("same", "transcode", "vinyl"):
        remember_or_warn(track_id, audio)
    raise NotBetterError(reason)


def keep_existing_front_cover(original: Path, staged: Path) -> None:
    candidate = MediaFile(staged)
    album = normalize(candidate.album)
    images = candidate.images or []
    weak_candidate_cover = has_ytptube_artwork(candidate)
    if not album or (any(image.type == ImageType.front for image in images) and not weak_candidate_cover):
        return

    try:
        existing = MediaFile(original)
        if normalize(existing.album) != album:
            return
        existing_release, candidate_release = normalize(existing.mb_albumid), normalize(candidate.mb_albumid)
        if existing_release and candidate_release and existing_release != candidate_release:
            return
        weak_existing_cover = has_ytptube_artwork(existing)
        if weak_candidate_cover and images and (weak_existing_cover or not isinstance(existing.mgfile, FLAC)):
            return
        front = next((image for image in existing.images or [] if image.type == ImageType.front and image.data), None)
    except (OSError, ValueError, UnreadableFileError):
        LOG.debug("Could not read album artwork from the existing library copy.", exc_info=True)
        return
    if front is not None:
        candidate.images = [front] if weak_candidate_cover else [front, *images]
        set_artwork_source(candidate, "ytptube" if weak_existing_cover else "library")
        candidate.save()


def publish_candidate(
    audio: Path, folder: Path, track: dict | None = None, *, artwork_source: Path | None = None, outcomes: list[dict] | None = None,
) -> Path:
    """Save a file for review. With a track, it gets the track's tags and the source that the outcomes name."""
    candidate = folder / f"candidate{audio.suffix.lower()}"
    # The new tags name the playlist's release, so look at the file's own ones first.
    details = release_details.release_details(track, audio) if track is not None and candidate.suffix == ".flac" else {}
    with TemporaryDirectory(dir=folder) as directory:
        staged = Path(directory) / candidate.name
        shutil.copyfile(audio, staged)
        if track is not None:
            write_track_metadata(staged, track)
            write_source(staged, delivered_by(outcomes) or "Lossless")
        reuse_library_cover(staged)
        if artwork_source is not None:
            keep_existing_front_cover(artwork_source, staged)
        # Save these first. Once the candidate exists, nothing else shows which release it came from.
        release_details.save(candidate, details, staged)
        candidate.hardlink_to(staged)
    return candidate


def remove_candidate_download(audio: Path, directory_pattern: str) -> None:
    ready_dir = audio.parent
    if ready_dir.parent == DOWNLOAD_DIR and re.fullmatch(directory_pattern, ready_dir.name):
        try:
            shutil.rmtree(ready_dir)
        except OSError:
            LOG.warning("Could not remove temporary candidate download %s", ready_dir)


class SoulseekTurn(SourcesSkipped):
    """The other sources wait, because Soulseek takes its time. It says what happened until then."""

    def __init__(self, asked: tuple[str, ...], paused: ProvidersPaused | None, errors: list[Exception]):
        self.asked, self.paused, self.errors = asked, paused, errors
        super().__init__("Soulseek has its turn")


def stage_replacement_candidate(
    track: dict, folder: Path, provider_outcomes: list[dict], *, order: tuple[str, ...] = ("lossless", "web"),
    source_url: str | None = None, search_replacement: bool = False, search_while_paused: bool = True, original: Path | None = None,
    ask_soulseek: Callable[[], bool] = lambda: False, paused: ProvidersPaused | None = None,
) -> Path:
    """Stage the first file that a source has. Without a search, YTPTube still gets a link or a mapped source.

    A round that Soulseek interrupted continues with the sources that are left, and with the pause from its first part.
    """
    errors = []
    for number, source in enumerate(order):
        try:
            if source == "soulseek":
                if ask_soulseek():
                    raise SoulseekTurn(order[:number + 1], paused, errors)
                continue
            if source == "lossless":
                return stage_candidate(track, track["duration_ms"], folder, provider_outcomes=provider_outcomes, artwork_source=original, was_reported=True)
            waits = paused is not None or "lossless" in order[number + 1:]
            if waits and not source_url and not search_while_paused:
                continue
            candidate = stage_web_candidate(track, folder, provider_outcomes, source_url=source_url,
                                            search_replacement=search_replacement, original=original)
            if candidate is not None:
                return candidate
        except SoulseekTurn:
            raise
        except ProvidersPaused as error:
            paused = error
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, MutagenError) as error:
            errors.append(error)
    # A link was tried either way, so its result doesn't wait for the providers.
    if paused is not None and not source_url:
        for error in errors:
            LOG.warning("A replacement for %s waits for the providers, and the other source failed: %s", track["spotify_track_id"], error)
        raise paused
    if paused is not None:
        errors.append(paused)
    if not errors:
        reason = "no_file" if search_replacement or {"lossless", "soulseek"} & set(order) else "no_source"
        raise UpgradeCandidateError(reason, "No source had a file." if reason == "no_file" else "No source is turned on for incorrect tracks.")
    if len(errors) == 1:
        raise errors[0]
    message = "; ".join(map(str, errors))
    refusal = next((error for error in reversed(errors) if isinstance(error, UpgradeCandidateError)), None)
    if refusal is not None:
        raise UpgradeCandidateError(refusal.reason, message) from errors[-1]
    raise RuntimeError(message) from errors[-1]


def stage_web_candidate(track: dict, folder: Path, provider_outcomes: list[dict], *, original: Path | None, **options) -> Path | None:
    try:
        audio = download_fallback(track, provider_outcomes, original=original, **options)
    except Exception as error:
        raise RuntimeError(f"YTPTube fallback failed: {error}") from error
    if audio is None:
        return None
    try:
        refuse_rejected(track, audio)
        # The connector has already validated and tagged the Opus.
        return publish_candidate(audio, folder, artwork_source=original)
    finally:
        remove_candidate_download(audio, r"ytptube-[A-Za-z0-9_]+")


def clean_applied_upgrades(config_file: Path = CONFIG_FILE) -> None:
    root = STATE_ROOT / "lossless-upgrades"
    if not root.is_dir():
        return
    with reconciliation_lock():
        for record_path in root.glob("*/retry.json"):
            folder = record_path.parent
            if not TRACK_ID.fullmatch(folder.name) or folder.resolve() != folder:
                continue
            record = _read_json(record_path) or {}
            if record.get("status") != "applied" or record.get("archive_reason") != "superseded_by_upgrade":
                continue
            extra = {"attempted_at", "next_attempt_at", "error", "current_path", "candidate", "providers", "sources", "original_signature", "original_digest"} & record.keys()
            if not extra:
                continue
            if not all(Path(record.get(key) or "/").is_file() for key in ("archived_path", "replacement_path")):
                continue
            archive = Path(record["archived_path"])
            if archive.is_relative_to(TRASH_DIR) and record.get("archived_at"):
                track = {"spotify_track_id": folder.name, "title": record.get("title") or archive.stem,
                         "artists": [record["artist"]] if record.get("artist") else []}
                event_id = "superseded_by_upgrade:" + archive.relative_to(TRASH_DIR).as_posix()
                playlists = success_playlists(config_file, {folder.name}, library_path=record["replacement_path"])[folder.name]
                entry = success_entry("upgrade", event_id, track, record["archived_at"], record.get("providers") or [],
                                      playlist_ids=playlists or None, library_path=record["replacement_path"],
                                      without_review=record.get("without_review") is True)
                record_audio_successes([entry], config_file)
            (folder / "candidate.flac").unlink(missing_ok=True)
            _write_json(record_path, {key: value for key, value in record.items() if key not in extra})


def upgrade_archive_path(original: Path, approval_id: str) -> Path:
    relative = original.relative_to(MEDIA_DIR)
    folder = TRASH_DIR / "upgraded-lossy"
    if folder.resolve() != folder:
        raise ValueError("The upgrade archive directory is a symbolic link.")
    archive = folder / approval_id / relative
    if archive.resolve() != archive:
        raise ValueError("The upgrade archive path is a symbolic link.")
    archive.parent.mkdir(parents=True, exist_ok=True)
    marker = folder / ".ndignore"
    if marker.is_symlink():
        raise ValueError("The Navidrome ignore marker is a symbolic link.")
    try:
        with marker.open("xb"):
            pass
    except FileExistsError:
        if not marker.is_file() or marker.read_bytes().strip():
            raise ValueError("The upgrade archive needs an empty Navidrome ignore marker.")
    return archive


def upgrade_started(approved: dict) -> bool:
    """Return whether the new file is on its way into the library, so that the upgrade has to be finished."""
    from replacement_apply import shared_copy_path

    original = Path(approved["original_path"])
    if approved.get("scope") == "one":
        return shared_copy_path(original, approved["track_id"], ".flac").exists()
    return upgrade_archive_path(original, approved["approval_id"]).exists()


def ask_again(request: Path, retry_path: Path, retry: dict) -> None:
    """Take an approval back, because other songs use the file since. The review then asks what happens to them."""
    _write_json(retry_path, {**{key: value for key, value in retry.items() if key != "without_review"},
                             "waits_because": SHARED_REASON})
    request.unlink(missing_ok=True)


def end_other_reviews(original: Path, track_id: str) -> None:
    """Drop the files that wait for the other songs of a replaced file, because they were compared with the old one."""
    for record_path in (STATE_ROOT / "lossless-upgrades").glob("*/retry.json"):
        folder = record_path.parent
        if folder.name == track_id or folder.is_symlink() or not TRACK_ID.fullmatch(folder.name):
            continue
        record = _read_json(record_path) or {}
        if record.get("status") == "staged" and record.get("current_path") == str(original):
            if (request := upgrade_approval_path(folder.name)) is not None:
                request.unlink(missing_ok=True)
            (folder / "candidate.flac").unlink(missing_ok=True)
            record_path.unlink()


def apply_queued_upgrade(config_file: Path) -> bool:
    from replacement_apply import apply_candidate, apply_shared_candidate, audio_digest, keep_identity

    marker = snapshot_request_file()
    if marker is None:
        return False
    for request in sorted(marker.parent.glob("approve-upgrade-*.json")):
        name = re.fullmatch(rf"approve-upgrade-({TRACK_ID_FORM})\.json", request.name)
        if name is None or request.is_symlink():
            continue
        track_id = name[1]
        with reconciliation_lock(), (request.parent / ".upgrade-approvals.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            approved = _read_json(request) or {}
            if not approved or pending_retry(approved.get("apply_retry_at"), now_utc()):
                continue
            # The operator can have turned their review on again since.
            if (approved.get("automatic") and download_sources.load_settings(config_file).review_soulseek_upgrades
                    and not upgrade_started(approved)):
                continue
            folder = STATE_ROOT / "lossless-upgrades" / track_id
            candidate = folder / "candidate.flac"
            retry_path = folder / "retry.json"
            try:
                if folder.resolve() != folder or retry_path.is_symlink() or candidate.is_symlink():
                    raise ValueError("The reviewed upgrade is a symbolic link.")
                retry = _read_json(retry_path) or {}
                if retry.get("status") == "applied":
                    if retry.get("archive_reason") == "separate_copy":
                        candidate.unlink(missing_ok=True)
                    request.unlink(missing_ok=True)
                    continue
                original = Path(approved["original_path"])
                approval_id = approved["approval_id"]
                if (approved.get("track_id") != track_id or retry.get("spotify_track_id") != track_id
                        or retry.get("status") != "staged" or retry.get("candidate") != candidate.name
                        or retry.get("current_path") != str(original)
                        or not re.fullmatch(r"[a-f0-9]{32}", approval_id)
                        or not original.is_relative_to(MEDIA_DIR) or original.resolve() != original):
                    raise ValueError("The approved upgrade no longer matches the staged track.")

                started = upgrade_started(approved)
                if approved.get("automatic") and not started and is_kept(config_file, original):
                    continue
                if not started:
                    shared = sharing(original, track_id)
                    if shared is None:
                        if approved.pop("scope", None):
                            # After an interruption, the saved scope would ask for a file that was never prepared.
                            _write_json(request, approved)
                    elif approved.get("scope") not in shared["scopes"]:
                        ask_again(request, retry_path, retry)
                        LOG.info("The upgrade for %s waits for you again, because %s", track_id, SHARED_REASON)
                        continue
                    review = next(staged_lossless_reviews(config_file, track_id=track_id, enabled_only=True), None)
                    # A mark can end while its review waits. The file's signature below still protects a changed copy.
                    if review is None or not (is_better_copy_search(original) and retry.get("original_signature")
                                              or upgrade_reason(original, track_id, indexed_lossy_paths(), {})):
                        raise ValueError("No enabled playlist uses the reviewed copy.")
                    if has_pending_replacement(original):
                        raise ValueError("The original has a pending incorrect-track replacement.")
                    signature, digest = retry.get("original_signature"), retry.get("original_digest")
                    if digest:
                        if content_digest(original) != digest:
                            raise ValueError("The current copy's audio changed after review was staged.")
                    elif signature:
                        info = original.stat()
                        if signature != [info.st_ino, info.st_size, info.st_mtime_ns]:
                            raise ValueError("The current copy changed after review was staged.")

                audio = FLAC(candidate)
                title = next(iter(audio.get("title", [])), original.stem)
                artists = audio.get("artist", [])
                scope, prepared = approved.get("scope"), folder / "shared.flac"
                archive = None if scope == "one" else upgrade_archive_path(original, approval_id)
                if scope == "all" and not started:
                    if audio_digest(candidate) != approved["approved_sha256"]:
                        raise ValueError("The review candidate changed after approval.")
                    approved["shared_as"] = keep_identity(candidate, original, prepared) or track_id
                    approved["shared_sha256"] = audio_digest(prepared)
                    # An interrupted change has to continue with the same file.
                    _write_json(request, approved)
                with active_audio("applying_upgrade", {"spotify_track_id": track_id, "title": title, "artists": artists}):
                    if scope == "one":
                        target = apply_shared_candidate(candidate, original, track_id, approved["approved_sha256"])
                    elif scope == "all":
                        target = apply_candidate(prepared, original, archive, track_id, approved["shared_sha256"],
                                                 shared_as=approved["shared_as"])
                        end_other_reviews(original, track_id)
                    else:
                        target = apply_candidate(candidate, original, archive, track_id, approved["approved_sha256"])
                applied_at = now_utc().isoformat()
                named = {"replacement_path": str(target), "title": title, "artist": artists[0] if artists else ""}
                if scope == "one":
                    # Nothing went to the trash, so its report can't tell the history about this upgrade.
                    playlists = success_playlists(config_file, {track_id}, library_path=str(target))[track_id]
                    record_audio_successes([success_entry(
                        "upgrade", f"separate_upgrade:{approval_id}", {"spotify_track_id": track_id, "title": title, "artists": artists},
                        applied_at, retry.get("providers") or [], playlist_ids=playlists or None, library_path=target)], config_file)
                    _write_json(retry_path, {"spotify_track_id": track_id, "status": "applied", "archive_reason": "separate_copy", **named})
                    candidate.unlink()
                else:
                    _write_json(retry_path, {
                        **retry, "without_review": bool(approved.get("automatic")), "status": "applied", "archived_at": applied_at,
                        "archive_reason": "superseded_by_upgrade", "archived_path": str(archive), **named,
                    })
                    prepared.unlink(missing_ok=True)
                request.unlink(missing_ok=True)
                LOG.info("Applied reviewed FLAC upgrade for %s", track_id)
                return True
            except (OSError, ValueError, KeyError, TypeError, MutagenError, sqlite3.Error) as error:
                approved["apply_error"] = (
                    "permission" if isinstance(error, PermissionError)
                    else "missing_file" if isinstance(error, FileNotFoundError)
                    else "library_db" if isinstance(error, sqlite3.Error)
                    else "validation" if isinstance(error, (ValueError, MutagenError))
                    else "unknown"
                )
                approved["apply_retry_at"] = (now_utc() + timedelta(minutes=5)).isoformat()
                _write_json(request, approved)
                LOG.exception("Could not apply the reviewed FLAC upgrade for %s", track_id)
    return False


def apply_rejected_upgrades() -> bool:
    """Discard rejected candidates. The caller holds the reconciliation lock."""
    from replacement_apply import audio_digest

    marker = snapshot_request_file()
    changed = False
    for request in sorted(marker.parent.glob("reject-upgrade-*.json")) if marker is not None else ():
        name = re.fullmatch(rf"reject-upgrade-({TRACK_ID_FORM})\.json", request.name)
        if name is None or request.is_symlink():
            continue
        track_id = name[1]
        folder = STATE_ROOT / "lossless-upgrades" / track_id
        candidate, retry_path = folder / "candidate.flac", folder / "retry.json"
        try:
            with (request.parent / ".upgrade-approvals.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                rejected = _read_json(request) or {}
                if folder.resolve() != folder or candidate.is_symlink() or retry_path.is_symlink():
                    raise ValueError("The rejected upgrade is a symbolic link.")
                if candidate.is_file() and audio_digest(candidate) == rejected.get("sha256"):
                    retry = _read_json(retry_path) or {}
                    remember_or_warn(track_id, candidate, sources=set(retry.get("sources") or []))
                    retry.pop("candidate", None)
                    _write_json(retry_path, {**retry, "status": "rejected"})
                    candidate.unlink()
                    changed = True
                    LOG.info("Discarded the rejected FLAC upgrade for %s", track_id)
                request.unlink(missing_ok=True)
        except (OSError, ValueError, KeyError, TypeError):
            LOG.exception("Could not discard the rejected FLAC upgrade for %s", track_id)
    return changed


def queue_upgrade(track_id: str) -> None:
    """Try this track before other automatic upgrades. The caller holds the reconciliation lock."""
    folder = STATE_ROOT / "lossless-upgrades" / track_id
    try:
        if not TRACK_ID.fullmatch(track_id) or folder.is_symlink() or (folder / "candidate.flac").exists():
            return
        if (_read_json(folder / "retry.json") or {}).get("status") == "applied":
            return
        queued_at = now_utc().isoformat()
        _write_json(folder / "retry.json", {"status": "queued", "queued_at": queued_at, "next_attempt_at": queued_at})
    except (OSError, ValueError):
        LOG.warning("Could not queue a lossless upgrade for %s", track_id, exc_info=True)


def upgrade_record(folder: Path) -> dict:
    record = _read_json(folder / "retry.json") or {}
    if record.get("status") == "attempted" and record.get("queued_at"):
        # The monitor stopped during a queued attempt, so the track is still waiting for its turn.
        return {**record, "status": "queued", "next_attempt_at": record["queued_at"]}
    return record


def original_details(path: Path) -> dict:
    """Identify the copy that a review is compared with. New tags on a FLAC don't make it another copy."""
    info = path.stat()
    details = {"original_signature": [info.st_ino, info.st_size, info.st_mtime_ns]}
    if is_better_copy_search(path):
        try:
            details["original_digest"] = content_digest(path)
        except better_copies.UNREADABLE as error:
            LOG.debug("Could not identify the current copy's audio (%s)", type(error).__name__)
    return details


def approval_waits(track_id: str, path: Path, folder: Path) -> bool:
    """Approving a better copy ends its mark, but the track stays in the queue until the file is replaced."""
    request = upgrade_approval_path(track_id)
    if not is_better_copy_search(path) or request is None or not request.is_file():
        return False
    record = upgrade_record(folder)
    return record.get("status") == "staged" and record.get("current_path") == str(path)


def upgrade_folder(track_id: str) -> Path:
    return STATE_ROOT / "lossless-upgrades" / track_id


def keep_applied_record(folder: Path) -> None:
    """Set an earlier upgrade's record aside before a new attempt, because the trash report needs it."""
    path = folder / "retry.json"
    record = _read_json(path) or {}
    if record.get("status") == "applied":
        path.rename(folder / f"applied-{sha256(str(record.get('archived_path')).encode()).hexdigest()[:32]}.json")


def files_in_review(config_file: Path) -> dict[Path, set[str]]:
    """Return the library files that a new one waits for, and for which of their songs."""
    files = {}
    for track_id, path, _ in staged_lossless_reviews(config_file):
        files.setdefault(path, set()).add(track_id)
    return files


def publish_upgrade_queue(config: Path, automatic_enabled: bool) -> None:
    """Report the upgrades. Without any source, only files that wait for review are left. The Compose default is only used without a saved mode."""
    settings, sources = download_sources.load_settings(config, automatic=automatic_enabled), download_sources.plan(config, "upgrade")
    now = now_utc()
    limit = audio_settings_for_history(config).retry_limit
    rows = {}
    root = STATE_ROOT / "lossless-upgrades"
    with reconciliation_lock():
        lossy_paths, marks, reviewed = indexed_lossy_paths(), better_copies.saved_marks(config), files_in_review(config)
        choices, soulseek = lossy_choices(config), soulseek_queue.waiting_upgrades()
        for playlist in load_enabled_playlists(config):
            identifier = configured_playlist_id(playlist)
            saved = load_playlist_state(identifier) or {}
            name = saved.get("name") or playlist["name"]
            for track in saved.get("resolved", []):
                track_id, path = track.get("spotify_track_id"), track.get("path")
                duration = track.get("duration_ms")
                if (not isinstance(track_id, str) or not TRACK_ID.fullmatch(track_id)
                        or not isinstance(path, str) or not path or type(duration) is not int or duration < 1):
                    continue
                key = (track_id, path)
                if key in rows:
                    if not any(ref["id"] == identifier for ref in rows[key]["playlist_refs"]):
                        rows[key]["playlist_refs"].append({"id": identifier, "name": name})
                    if name not in rows[key]["playlists"]:
                        rows[key]["playlists"].append(name)
                    continue
                folder = root / track_id
                if folder.is_symlink() or track_id not in reviewed.get(Path(path), {track_id}):
                    continue
                reason = upgrade_reason(Path(path), track_id, lossy_paths, marks)
                if reason is None and not approval_waits(track_id, Path(path), folder):
                    continue
                choice = choices.get(Path(path)) if reason == "lossy" else None
                retry = upgrade_record(folder)
                if retry.get("status") == "applied":
                    if reason == "lossy" and choice != "look":
                        continue
                    retry = {}
                candidate = folder / "candidate.flac"
                # A new file that already waits for review stays there.
                if candidate.is_symlink() or not candidate.is_file() and (
                        choice == "fine" or choice == "playlist" and (track_id, library_copy_id(Path(path))) not in soulseek):
                    continue
                own_sources = download_sources.for_song(sources, track_id)
                if not own_sources and not candidate.is_file():
                    continue
                # That record is about the lossless providers. Soulseek keeps its own.
                retry_at = pending_retry(soulseek_queue.next_search(track_id, limit) if own_sources == ("soulseek",) else
                                         retry_time(retry.get("attempted_at"), retry.get("next_attempt_at"), limit), now)
                status = (
                    "staged" if candidate.is_file()
                    else "replacement_pending" if has_pending_replacement(Path(path))
                    else "manual_only" if reason != "marked" and choice != "look" and (settings.upgrades == "ask" or choice in ("own", "playlist"))
                    else "retry_wait" if retry_at else "next_pass"
                )
                rows[key] = describe_work(track, "upgrade", {identifier: name}, status,
                                          retry_at if status == "retry_wait" else None)
                rows[key]["copy_id"] = library_copy_id(Path(path))
                if status == "retry_wait" and "lossless" in own_sources and retry.get("provider_failures"):
                    rows[key]["provider_outage"] = True
        _write_json(state_store.STATE_DIR / ".audio-upgrade-queue.json", {"generated_at": now.isoformat(),
                                                                        "tracks": list(rows.values())})


def upgrade_candidates(
    config_file: Path, playlist_id: str | None, now: datetime, bypass_retry: bool,
    target: tuple[str, str] | None = None, *, strict: bool = False, marked_only: bool = False,
) -> Iterator[tuple[dict, Path, dict]]:
    """Return the files to look for: lossy files that the user chose, then the other lossy ones, then FLACs that may not be genuine."""
    root = STATE_ROOT / "lossless-upgrades"
    limit = audio_settings_for_history(config_file).retry_limit
    lossy_paths, marks = indexed_lossy_paths(strict=strict), better_copies.saved_marks(config_file)
    reviewed, choices = files_in_review(config_file), lossy_choices(config_file)
    # The saved wait is about them. Soulseek keeps its own.
    sources = download_sources.plan(config_file, "upgrade")
    chosen, marked, others = [], [], []
    for track in resolved_tracks(config_file, playlist_id):
        track_id = track.get("spotify_track_id")
        duration = track.get("duration_ms")
        if not isinstance(track_id, str) or not TRACK_ID.fullmatch(track_id):
            continue
        if type(duration) is not int or duration < 1:
            continue
        folder = root / track_id
        candidate = folder / "candidate.flac"
        if folder.is_symlink() or candidate.exists() or candidate.is_symlink():
            continue
        retry = upgrade_record(folder)
        saved_path = track.get("path")
        if not isinstance(saved_path, str) or not saved_path:
            continue
        path = Path(saved_path)
        choice = choices.get(path)
        applied = retry.get("status") == "applied"
        if applied:
            if track_id not in marks and choice != "look":
                continue
            retry = {}
        eligible = retry_time(retry.get("attempted_at"), retry.get("next_attempt_at"), limit)
        if eligible and not bypass_retry and now < eligible and "lossless" in download_sources.for_song(sources, track_id):
            continue
        if target is not None and target != (track_id, library_copy_id(path)):
            continue
        reason = upgrade_reason(path, track_id, lossy_paths, marks)
        # The answer about this file decides for all of its songs.
        if reason is None or has_pending_replacement(path) or track_id not in reviewed.get(path, {track_id}):
            continue
        if reason == "marked":
            marked.append((track, folder, retry))
        elif choice == "look":
            chosen.append((track, folder, retry))
        elif not applied and not marked_only and choice != "fine" and (choice not in ("own", "playlist") or target is not None):
            others.append((track, folder, retry))
    yield from (*chosen, *others, *marked)


def due_upgrades(
    config_file: Path, playlist_id: str | None, now: datetime, bypass_retry: bool = False,
    target: tuple[str, str] | None = None, marked_only: bool = False,
) -> list[tuple[dict, Path, dict]]:
    """Return the upgrades to try, the next one first."""
    matches = list(upgrade_candidates(config_file, playlist_id, now, bypass_retry, target, marked_only=marked_only))
    if bypass_retry:
        # Give untried and least recently tried tracks a turn on repeated manual checks.
        return sorted(matches, key=lambda match: match[2].get("attempted_at") or "")
    chosen = {path for path, choice in lossy_choices(config_file).items() if choice == "look"}
    # Sorting keeps the order of the tracks that the user chose, and of those that aren't queued.
    return sorted(matches, key=lambda match: (0, "", "") if Path(match[0]["path"]) in chosen
                  else (1, match[2].get("attempted_at") or "", match[2].get("queued_at") or "") if match[2].get("status") == "queued" else (2, "", ""))


def queue_soulseek_upgrade(
    config_file: Path, *, playlist_id: str | None = None, bypass_retry: bool = False, target: tuple[str, str] | None = None,
    marked_only: bool = False,
) -> bool:
    """Send one due track to Soulseek when the lossless providers can't be asked."""
    if "soulseek" not in download_sources.plan(config_file, "upgrade"):
        return False
    return send_to_soulseek(config_file, due_upgrades(config_file, playlist_id, now_utc(), bypass_retry, target, marked_only), bypass_retry)


def send_to_soulseek(config_file: Path, matches: list[tuple[dict, Path, dict]], bypass_retry: bool) -> bool:
    now, limit = now_utc(), audio_settings_for_history(config_file).retry_limit
    if bypass_retry:
        matches = sorted(matches, key=lambda match: soulseek_queue.last_search(match[0]["spotify_track_id"]))
    chosen = chosen_copies(config_file)
    return any(soulseek_queue.add(track["spotify_track_id"], copy_id := library_copy_id(Path(track["path"])), limit,
                                  requested_at=now if bypass_retry else None, chosen=copy_id in chosen) for track, _, _ in matches)


def leftover_details(config_file: Path, current: Path, started: datetime) -> dict | None:
    if not is_better_copy_search(current) or not better_copies.review_refused(config_file):
        return None
    return {"copy_id": library_copy_id(current), "started_at": started.isoformat()}


def offer_leftovers(config_file: Path) -> bool:
    """Let the operator judge the best refused file once every source had its turn."""
    kept = leftovers.kept()
    if not kept:
        return False
    enabled, offered, waiting = better_copies.review_refused(config_file), False, set()
    if soulseek_queue.configured():
        state = soulseek_queue.load()
        waiting = {entry["track_id"] for entry in (*state["queue"], *([state["job"]] if state["job"] else [])) if soulseek_queue.is_upgrade(entry)}
    for track_id in kept:
        if enabled and track_id in waiting:
            continue
        record = leftovers.load(track_id) if enabled else None
        if record is not None:
            try:
                offered = stage_arrived_upgrade(
                    config_file, (track_id, record["copy_id"]), leftovers.upgrades_root() / track_id / leftovers.AUDIO,
                    source=record.get("source"), original_file=record.get("original_file"),
                    results=[{"provider": record["provider"], "outcome": "downloaded"}], started_at=record["started_at"],
                    found_as=record.get("found_as"), offered_because=record["reason"]) is not None or offered
            except (ReconciliationBusy, LibraryUnavailable):
                continue
            except (*better_copies.UNREADABLE, RuntimeError, KeyError) as error:
                LOG.warning("Could not offer the refused file for %s (%s)", track_id, type(error).__name__)
        leftovers.drop(track_id)
    return offered


def stage_due_upgrade(
    config_file: Path, *, now: datetime | None = None, playlist_id: str | None = None,
    bypass_retry: bool = False, target: tuple[str, str] | None = None, marked_only: bool = False,
) -> Path | None:
    """Make at most one lossless attempt and keep the current library copy. Without lossless providers, Soulseek gets the track."""
    sources = download_sources.plan(config_file, "upgrade")
    if "lossless" not in sources:
        queue_soulseek_upgrade(config_file, playlist_id=playlist_id, bypass_retry=bypass_retry, target=target, marked_only=marked_only)
        return None
    clock = now_utc if now is None else lambda: now
    started = clock()
    limit = audio_settings_for_history(config_file).retry_limit
    with reconciliation_lock():
        known, others = [], []
        for match in due_upgrades(config_file, playlist_id, started, bypass_retry, target, marked_only):
            (known if of_song(match[0]["spotify_track_id"]).lossless else others).append(match)
        # The providers don't know these songs. A request by hand is for one song, so it prefers one that they know.
        if others and "soulseek" in sources and not (bypass_retry and known):
            send_to_soulseek(config_file, others, bypass_retry)
        for track, folder, previous in known:
            track_id = track["spotify_track_id"]
            retry_file = folder / "retry.json"
            original_path = Path(track["path"])
            attempt = {
                **original_details(original_path),
                "spotify_track_id": track_id,
                "current_path": track["path"],
                "attempted_at": started.isoformat(),
                "next_attempt_at": (started + limit).isoformat(),
                "status": "attempted",
            }
            queued = {"queued_at": previous["queued_at"]} if previous.get("status") == "queued" and previous.get("queued_at") else {}
            keep_applied_record(folder)
            _write_json(retry_file, {**attempt, **queued})
            outcomes = []
            duration_warning = {}

            def ask_soulseek() -> None:
                if "soulseek" in sources and still_wanted():
                    soulseek_queue.add(track_id, library_copy_id(original_path), limit, requested_at=started if bypass_retry else None,
                                       chosen=started_choice == "look")

            def marked() -> bool:
                return better_copies.is_marked(original_path, better_copies.saved_marks(config_file).get(track_id))

            started_marked = marked()  # A lossy file is looked for without a mark.
            started_choice = lossy_choices(config_file).get(original_path)

            def still_wanted() -> bool:
                if started_marked:
                    return marked()
                choice = lossy_choices(config_file).get(original_path)
                if started_choice != "look" or choice == "look":
                    # The user can also have made its playlist lossy during the search.
                    return choice != "fine" and (choice != "playlist" or started_choice == "playlist")
                # Without its choice, the file is only looked for if the settings say so.
                return choice is None and download_sources.load_settings(config_file).upgrades == "automatic"

            def restore_previous() -> None:
                if previous:
                    _write_json(retry_file, previous)
                else:
                    retry_file.unlink(missing_ok=True)

            try:
                with download_attempt("upgrade", track, config_file=config_file) as history:
                    outcomes = history["providers"]
                    try:
                        candidate = stage_candidate(track, track["duration_ms"], folder, provider_outcomes=outcomes,
                                                    duration_warning=duration_warning, artwork_source=original_path,
                                                    better_than=original_path if is_better_copy_search(original_path) else None,
                                                    leftover=leftover_details(config_file, original_path, started),
                                                    still_wanted=still_wanted)
                    except UpgradeCandidateError as error:
                        history["failure_reason"] = error.reason
                        raise
                    except DurationMismatch as error:
                        history["failure_reason"] = "duration_mismatch"
                        history["duration_warning"] = {"expected_seconds": round(error.expected, 1),
                                                       "received_seconds": round(error.received, 1)}
                        raise
                    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, MutagenError):
                        if any(row.get("outcome") == "downloaded" for row in outcomes):
                            history["failure_reason"] = "could_not_stage"
                        raise
                    history["status"] = "staged"
                    if duration_warning:
                        history["duration_warning"] = duration_warning
            except ProvidersPaused:
                restore_previous()
                ask_soulseek()
                raise
            except SearchStopped:
                LOG.info("The search for a better copy of %s was stopped", track_id)
                restore_previous()
                return None
            except (OSError, RuntimeError, ValueError, subprocess.SubprocessError, MutagenError) as error:
                previous_copy = previous if previous.get("original_signature") == attempt["original_signature"] else {}
                provider_retry = temporary_provider_retry(outcomes, previous_copy, limit)
                if provider_retry is not None:
                    attempt["provider_failures"], delay = provider_retry
                    attempt["next_attempt_at"] = (clock() + delay).isoformat()
                # A queued track keeps its place until the providers answer.
                kept = {"status": "queued", **queued} if queued and provider_retry is not None else {"status": "failed"}
                _write_json(retry_file, {**attempt, **kept, "error": str(error)[:350]})
                LOG.warning("Lossless upgrade attempt for %s failed: %s", track_id, error)
                ask_soulseek()
                return None

            _write_json(retry_file, {**attempt, "status": "staged", "candidate": candidate.name,
                                     "providers": history["providers"],
                                     "duration_warning": duration_warning or None})
            LOG.info("Staged lossless candidate for %s at %s", track_id, candidate)
            return candidate
    return None


def stage_arrived_upgrade(
    config_file: Path, target: tuple[str, str], audio: Path, *, source: str | None, original_file: str | None, results: list[dict],
    started_at: str, found_as: str | None = None, offered_because: str | None = None, review: dict | None = None,
) -> Path | None:
    """Stage a checked download for review, unless the track no longer needs it."""
    with reconciliation_lock():
        now = now_utc()
        match = next(upgrade_candidates(config_file, None, now, True, target, strict=True), None)
        if match is None:
            return None
        track, folder, _ = match
        original_path = Path(track["path"])
        details = original_details(original_path)
        check_candidate(track, audio)
        folder.mkdir(parents=True, exist_ok=True)
        artwork = embedded_artwork(audio)
        providers = [*results[:-1], {**results[-1], **({"embedded_artwork": artwork} if artwork is not None else {})}]
        candidate = publish_candidate(audio, folder, track, artwork_source=original_path, outcomes=results)
        keep_applied_record(folder)
        _write_json(folder / "retry.json", {
            **details, "spotify_track_id": track["spotify_track_id"], "current_path": track["path"], "attempted_at": now.isoformat(),
            "next_attempt_at": (now + audio_settings_for_history(config_file).retry_limit).isoformat(),
            "status": "staged", "candidate": candidate.name, "providers": providers,
            **({"sources": [source]} if source else {}), **({"original_file": original_file} if original_file else {}),
            **({"found_as": found_as} if found_as else {}), **({"offered_because": offered_because} if offered_because else {}),
            **(review or {}), "duration_warning": None,
        })
        with download_attempt("upgrade", track, config_file=config_file) as history:
            history.update(status="staged", started_at=started_at, providers=providers)
        return candidate
