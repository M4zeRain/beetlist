"""Check staged audio beside the monitor's normal work and save the results for the dashboard."""

import logging
import re
import shutil
import subprocess
import threading
import time
from collections.abc import Iterator
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from tempfile import mkdtemp

from mediafile import UnreadableFileError
from mutagen import MutagenError

import own_music
import state_store
from audio_formats import AUDIO_EXTS
from audio_checks import fingerprint, measure, similarity, warnings
from fallback_reviews import TRACK_ID, missing_playlists, review_candidate, review_root
from library_checks import LibraryCheck
from provider_outcomes import validated_outcomes
from state_store import _read_json, _write_json
from track_replacements import replacement_copies, review_candidate_path, saved_requests
from upgrade_review import staged_lossless_reviews


LOG = logging.getLogger(__name__)
CHECK_INTERVAL = 15
SAVE_RETRY = 600
REVIEW_KEY = re.compile(r"[a-f0-9]{64}")
PENDING_PREFIX = ".pending-"
# When to try again after a result could not be saved, by review.
postponed: dict[str, float] = {}


@dataclass(frozen=True)
class StagedReview:
    id: str
    candidate: Path
    current: Path | None
    from_soulseek: bool = False


def checks_root() -> Path:
    return state_store.STATE_DIR.parent / "audio-checks"


def review_key(review_id: str) -> str:
    return sha256(review_id.encode()).hexdigest()


def signature(path: Path | None) -> list[int] | None:
    try:
        info = path.stat() if path is not None else None
    except FileNotFoundError:
        return None
    return [info.st_size, info.st_mtime_ns] if info else None


def staged_fallbacks(config_file: Path) -> Iterator[StagedReview]:
    folders = [folder.name for folder in review_root().iterdir()] if review_root().is_dir() else []
    memberships = missing_playlists(config_file) if folders else {}
    for track_id in sorted(folders):
        if not TRACK_ID.fullmatch(track_id) or track_id not in memberships:
            continue
        try:
            candidate = review_candidate(track_id)
        except (OSError, ValueError):
            continue
        if candidate is not None:
            yield StagedReview(f"fallback:{track_id}", candidate, None, candidate.suffix == ".flac")


def staged_replacements(config_file: Path) -> Iterator[StagedReview]:
    for request, job in saved_requests():
        copy_id, track_id = request.stem.removeprefix("replacement-"), job.get("track_id")
        if not isinstance(track_id, str) or not TRACK_ID.fullmatch(track_id):
            continue
        try:
            candidate = review_candidate_path(job, track_id, copy_id)
        except (OSError, ValueError):
            continue
        copy = replacement_copies(config_file, track_id, include_disabled=True).get(copy_id) if candidate else None
        if copy is not None:
            yield StagedReview(f"replacement:{track_id}:{copy_id}", candidate, copy[1])


def imported_songs() -> Iterator[StagedReview]:
    """Return the songs in the import folder that are in the library already, so that the user can compare them."""
    for record in own_music.load_imports():
        for song in record["songs"] if record["status"] == "waiting" else ():
            if song.get("current_file"):
                yield StagedReview(f"own:{record['key']}:{song['id']}", own_music.song_path(record, song), Path(song["current_file"]))


def came_from_soulseek(candidate: Path) -> bool:
    try:
        record = _read_json(candidate.with_name("retry.json")) or {}
    except (OSError, ValueError):
        return False
    return any(row["outcome"] == "downloaded" and row["provider"] == "slskd" for row in validated_outcomes(record.get("providers")))


def staged_reviews(config_file: Path) -> list[StagedReview]:
    return [
        *(StagedReview(f"upgrade:{track_id}", candidate, original, came_from_soulseek(candidate))
          for track_id, original, candidate in staged_lossless_reviews(config_file)),
        *staged_fallbacks(config_file),
        *staged_replacements(config_file),
        *imported_songs(),
    ]


def read_result(review_id: str) -> dict | None:
    path = checks_root() / review_key(review_id) / "result.json"
    if path.parent.is_symlink() or path.is_symlink():
        return None
    try:
        result = _read_json(path)
    except (OSError, ValueError):
        return None
    return result if isinstance(result, dict) else None


def load_result(review_id: str, candidate: Path) -> dict | None:
    result = read_result(review_id)
    return result if result and result.get("candidate_signature") == signature(candidate) else None


def saved_check_file(key: str, copy: str, kind: str) -> Path | None:
    """Return a saved spectrogram, or the playable copy of the current library file."""
    folder = checks_root() / key
    if not REVIEW_KEY.fullmatch(key) or copy not in ("candidate", "current") or folder.is_symlink():
        return None
    names = [f"{copy}.png"] if kind == "spectrum" else [f"current{suffix}" for suffix in AUDIO_EXTS] if copy == "current" else []
    return next((path for name in names if (path := folder / name).is_file() and not path.is_symlink()), None)


def prune(reviews: list[StagedReview]) -> None:
    keys = {review_key(review.id) for review in reviews}
    root = checks_root()
    for folder in root.iterdir() if root.is_dir() else ():
        abandoned = REVIEW_KEY.fullmatch(folder.name) and folder.name not in keys
        if (abandoned or folder.name.startswith(PENDING_PREFIX)) and folder.is_dir() and not folder.is_symlink():
            shutil.rmtree(folder, ignore_errors=True)


def compare(review: StagedReview, folder: Path, *, has_current: bool) -> dict:
    result = {
        "candidate": measure(review.candidate, folder / "candidate.png", release_format=review.from_soulseek),
        "current": None, "similarity": None,
    }
    if has_current:
        # The dashboard has no library mount, so keep a copy it can play.
        copy = folder / f"current{review.current.suffix.lower()}"
        shutil.copyfile(review.current, copy)
        result["current"] = measure(copy, folder / "current.png")
        result["similarity"] = similarity(fingerprint(review.candidate), fingerprint(copy))
    result["warnings"] = warnings(result["candidate"], result["similarity"])
    return result


def check_review(review: StagedReview, signatures: dict) -> None:
    root = checks_root()
    root.mkdir(parents=True, exist_ok=True)
    folder = Path(mkdtemp(dir=root, prefix=PENDING_PREFIX))
    try:
        folder.chmod(0o755)
        failure = None
        try:
            result = compare(review, folder, has_current=signatures["current_signature"] is not None)
        except (OSError, ValueError, subprocess.SubprocessError, MutagenError, UnreadableFileError) as error:
            failure, result = error, {"error": True}
        if signatures != current_signatures(review):
            return  # The review was decided or changed while its files were being read.
        if failure is not None:
            LOG.warning("Could not check the audio for %s: %s", review.id, type(failure).__name__)
        _write_json(folder / "result.json", {**signatures, **result})
        (folder / "result.json").chmod(0o644)
        target = root / review_key(review.id)
        if target.is_dir():
            shutil.rmtree(target)
        folder.rename(target)
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def current_signatures(review: StagedReview) -> dict:
    return {"candidate_signature": signature(review.candidate), "current_signature": signature(review.current)}


def check_next(config_file: Path) -> bool:
    reviews = staged_reviews(config_file)
    prune(reviews)
    for review in reviews:
        signatures = current_signatures(review)
        result = read_result(review.id) or {}
        if signatures["candidate_signature"] is None or all(result.get(key) == value for key, value in signatures.items()):
            continue
        if postponed.get(review.id, 0) > time.monotonic():
            continue
        try:
            check_review(review, signatures)
        except OSError:
            LOG.exception("Could not save the audio check for %s", review.id)
            postponed[review.id] = time.monotonic() + SAVE_RETRY
        return True
    return False


def check_anything(config_file: Path, library: LibraryCheck) -> bool:
    """A waiting review goes before the library, because someone may be looking at it."""
    return check_next(config_file) or library.check_next_file(config_file)


def run(config_file: Path) -> None:
    pause, library = threading.Event(), LibraryCheck()
    while True:
        try:
            checked = check_anything(config_file, library)
        except Exception:
            LOG.exception("Could not check audio")
            checked = False
        if not checked:
            pause.wait(CHECK_INTERVAL)


def start(config_file: Path) -> threading.Thread | None:
    if shutil.which("ffmpeg") is None:
        LOG.warning("FFmpeg is not installed. Staged audio will not be checked.")
        return None
    try:
        # The dashboard can only be given a folder that exists.
        checks_root().mkdir(parents=True, exist_ok=True)
    except OSError as error:
        LOG.warning("Audio checks can't be saved in %s: %s", checks_root(), error.strerror)
    thread = threading.Thread(target=run, args=(config_file,), name="audio-checks", daemon=True)
    thread.start()
    return thread
