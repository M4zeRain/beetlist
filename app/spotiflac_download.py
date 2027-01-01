import logging
import math
import os
import subprocess
from collections.abc import Callable, Collection
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from mutagen import File as MutagenFile, MutagenError

from audio_formats import AUDIO_EXTS
import download_order
from download_staging import STAGING_MARKER, clear_managed_staging
from library_artwork import embed_provider_cover, embedded_artwork
from music_services import of_song, song_link
from provider_cooldowns import ProvidersPaused, load_cooldowns, record_outcomes
from provider_outcomes import PROVIDER_COVER_FILENAME, described, read_output, read_provider_outcomes, read_providers
from runtime_paths import DOWNLOAD_DIR as HOST_DOWNLOAD_DIR
from service_problems import failed, worked
from state_store import set_active_stage


LOG = logging.getLogger(__name__)


def clear_download_dir() -> None:
    clear_managed_staging(HOST_DOWNLOAD_DIR)


def list_run_files(directory: Path | None = None) -> set[Path]:
    if directory is None:
        directory = HOST_DOWNLOAD_DIR
    return {path for path in directory.rglob("*")
            if path.name != STAGING_MARKER and not path.is_symlink() and path.is_file()}


def download_command(url: str, output_dir: Path) -> list[str]:
    executable = os.environ.get("BEETLIST_DOWNLOADER_EXECUTABLE", "").strip()
    if not executable:
        raise RuntimeError("No lossless downloader is connected.")
    return [executable, url, str(output_dir)]


class DurationMismatch(RuntimeError):
    def __init__(self, expected: float, received: float):
        self.expected = expected
        self.received = received
        super().__init__(f"Download duration mismatch: expected {expected:.1f}s, got {received:.1f}s")


def duration_matches(expected: float, received: float, *, minimum_seconds: float = 3.0) -> bool:
    return abs(received - expected) <= max(minimum_seconds, expected * 0.01)


def validate_audio(path: Path, duration_ms: int | None, *, minimum_tolerance_seconds: float = 3.0) -> None:
    try:
        audio = MutagenFile(path)
    except MutagenError as error:
        raise RuntimeError(f"Downloader produced unreadable audio: {path.name}") from error

    length = getattr(getattr(audio, "info", None), "length", 0)
    if not math.isfinite(length) or length <= 0:
        raise RuntimeError(f"Downloader produced unreadable audio: {path.name}")

    if duration_ms:
        expected = duration_ms / 1000
        if not duration_matches(expected, length, minimum_seconds=minimum_tolerance_seconds):
            raise DurationMismatch(expected, length)


def download_track(
    spotify_track_id: str, *, duration_ms: int | None = None, on_attempt: Callable[[Path], None] | None = None,
    provider_outcomes: list[dict] | None = None,
    review_duration_mismatch: Callable[[Path, DurationMismatch], None] | None = None,
    excluded_providers: Collection[str] = (),
) -> list[Path]:
    if not (service := of_song(spotify_track_id)).lossless:
        raise RuntimeError(f"The lossless providers don't know the songs of {service.name}.")
    HOST_DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    url = song_link(spotify_track_id)
    LOG.debug("Asking the downloader for %s", spotify_track_id)

    with TemporaryDirectory(prefix="attempt-", dir=HOST_DOWNLOAD_DIR) as directory:
        attempt = Path(directory)
        command = download_command(url, attempt)
        (attempt / STAGING_MARKER).touch(exist_ok=False)
        if on_attempt is not None:
            on_attempt(attempt)
        set_active_stage("starting", attempt=attempt.name, provider=None, results=[])
        now = datetime.now(timezone.utc)
        paused = {provider: until for provider, until in load_cooldowns(now).items() if provider not in excluded_providers}
        error_file = attempt / ".downloader-error"
        env = {
            **os.environ, "BEETLIST_DOWNLOAD_ERROR_FILE": str(error_file.resolve()),
            "BEETLIST_EXCLUDED_PROVIDERS": " ".join(sorted(excluded_providers)),
            "BEETLIST_PAUSED_PROVIDERS": " ".join(f"{provider}={math.ceil((until - now).total_seconds())}"
                                                  for provider, until in paused.items()),
        }
        # Other downloaders never name providers, and without the excluded ones nobody may be left to ask.
        executable = Path(command[0]).name
        names_providers = executable in ("mornye_worker.py", "mornye_download.py") and not excluded_providers
        failure = None
        try:
            subprocess.run(command, check=True, env=env)
        except OSError:
            LOG.exception("The downloader could not be started")
            if not excluded_providers:
                failed("downloader")
            raise
        except subprocess.CalledProcessError as error:
            failure = error
        outcomes, providers = read_provider_outcomes(attempt), read_providers(attempt)
        silent = not outcomes and (names_providers or (failure is not None and not excluded_providers))
        LOG.log(logging.WARNING if silent else logging.INFO, "%s · %s", spotify_track_id,
                described(outcomes) or ("The downloader gave no result" if silent else
                                        "No other provider gave a result" if failure else "The downloader finished"),
                extra={"details": read_output(attempt)})
        # The rows for BeetList's own pauses come without asking anyone.
        answered = any(row["outcome"] != "provider_cooldown" or row["provider"] not in paused for row in outcomes)
        if answered or failure is None:
            worked("downloader")
        elif names_providers and not (providers and paused.keys() >= set(providers)):
            failed("downloader")
        if providers:
            download_order.remember(providers=providers)
        if provider_outcomes is not None:
            provider_outcomes.extend(outcomes)
        record_outcomes(outcomes, paused, partial=bool(excluded_providers))
        set_active_stage(None if failure else "verifying", results=outcomes, provider=next(
            (row["provider"] for row in outcomes if row["outcome"] == "downloaded"), None))

        if failure is not None:
            if outcomes and not excluded_providers and all(
                row["outcome"] == "provider_cooldown" and row["provider"] in paused for row in outcomes
            ):
                raise ProvidersPaused(min(paused[row["provider"]] for row in outcomes)) from failure
            if error_file.is_file() and not error_file.is_symlink():
                with error_file.open("r", encoding="utf-8", errors="replace") as report:
                    message = " ".join(report.read(512).split())
                if message:
                    raise RuntimeError(message) from failure
            raise failure

        audio_files = [
            path for path in list_run_files(attempt)
            if path.suffix.lower() in AUDIO_EXTS and path.stat().st_size > 0
        ]
        if not audio_files:
            raise RuntimeError("The downloader exited successfully but produced no new non-empty audio files")
        if len(audio_files) != 1:
            raise RuntimeError(f"Expected one downloaded audio file, found {len(audio_files)}")

        audio = audio_files[0]
        reported_downloads = [row for row in outcomes if row["outcome"] == "downloaded"]
        sidecar_cover = attempt / PROVIDER_COVER_FILENAME
        artwork = embedded_artwork(audio) if reported_downloads or sidecar_cover.exists() else None
        if len(reported_downloads) == 1 and artwork is not None:
            reported_downloads[0]["embedded_artwork"] = artwork
        try:
            validate_audio(audio, duration_ms)
        except DurationMismatch as error:
            if review_duration_mismatch is None:
                raise
            review_duration_mismatch(audio, error)

        if artwork in {"none", "other"} and embed_provider_cover(audio, sidecar_cover) and len(reported_downloads) == 1:
            reported_downloads[0]["cover_file_embedded"] = True

        verified = attempt / ".verified"
        verified.mkdir()
        # Carry ownership into the ready directory when it is published.
        (verified / STAGING_MARKER).touch(exist_ok=False)
        audio.rename(verified / audio.name)
        for suffix in (".lrc", ".txt"):
            sidecar = audio.with_suffix(suffix)
            if not sidecar.is_symlink() and sidecar.is_file():
                sidecar.rename(verified / sidecar.name)

        destination = HOST_DOWNLOAD_DIR / f"{attempt.name}-ready"
        verified.rename(destination)
        return [destination / audio.name]
