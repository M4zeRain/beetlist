import argparse
import fcntl
import logging
import math
import os
import sqlite3
import time
from contextlib import contextmanager, nullcontext
from datetime import datetime, timedelta
from pathlib import Path
from typing import Callable

from yaml import YAMLError

from audio_check_worker import start as start_audio_checks
from audio_jobs import run_audio_jobs
from audio_quality import publish_audio_quality
from audio_settings import AudioSettings, DEFAULT_AUDIO_INTERVAL, load_audio_settings
from download_history import (
    archive_success_entries, audio_settings_for_history, record_audio_successes, trim_download_history, trim_success_history,
)
from failure_backoff import RETRY_LIMIT, now_utc, should_retry
from lossless_upgrades import publish_upgrade_queue
from music_services import SERVICES, Service, of_playlist
from local_playlist_tracks import process_export_requests, publish_library_songs, repair_exports
from orphan_status import publish_report
from own_music_import import import_next
from own_music_worker import start as start_own_music
from song_search_worker import start as start_song_search
from playlist_artwork import spotify_artwork_reference
from playlist_cover_cache import process_cover_deletions, refresh_spotify_cover
from playlist_config import (
    CONFIG_FILE, DEFAULT_POLL_INTERVAL, configured_playlist_id, load_default_interval, load_enabled_playlists, next_playlist_check,
    is_settings_database, load_enabled_sqlite_playlist, playlist_library_only, playlist_poll_interval,
)
import playlist_services
from playlist_services import AskLater, SignInNeeded
from provider_cooldowns import all_paused_until
from service_logs import kept
from service_problems import failed, sign_in, worked
from soulseek_upgrades import step as step_soulseek
from snapshot_requests import (
    claim_request_file, full_refresh_request_file, request_pending, request_snapshot, snapshot_request_file,
)
from track_files import publish_track_files
from track_replacements import trim_replacement_history
import file_choices
import kept_songs
import lyrics_worker
import state_store
from song_deletion import process_deletions
from song_edit_worker import process_edits
from conversion_worker import process_requests as process_conversions
from trash_actions import process_requests as process_trash_requests
from state_store import (
    ReconciliationBusy, extend_spotify_backoff, load_playlist_checks, load_playlist_state, load_spotify_backoff,
    load_spotify_check_outcomes, reconciliation_lock, save_audio_interval_default, save_playlist_checks,
    save_playlist_poll_default, save_playlist_state, save_spotify_check_outcomes,
)


LOG = logging.getLogger(__name__)
REPORT_INTERVAL = 300
MANUAL_REQUEST_CHECK_INTERVAL = 15
SOULSEEK_INTERVAL = 15
SOULSEEK_ERROR_INTERVAL = 60


def needs_reconciliation(
    snapshot_id: str, state: dict | None, *, library_only: bool = False, snapshot_only: bool = False,
    retry_limit: timedelta = RETRY_LIMIT,
) -> bool:
    if (
        state is None
        or state.get("snapshot_id") != snapshot_id
        or "last_reconciled_snapshot_id" not in state
        or state.get("library_only", False) != library_only
    ):
        return True
    if library_only or snapshot_only:
        return False

    missing = state.get("missing", [])
    if missing:
        failures = state.get("failures", {})
        return any(should_retry(track, failures, retry_limit) for track in missing)

    return state["last_reconciled_snapshot_id"] != snapshot_id


def poll_once(
    config_file: Path, *, library_only: bool = False, playlists: list[dict] | None = None,
    checked: Callable[[str], None] | None = None, snapshot_only: bool = False,
    check_outcome: Callable[[str, str], None] | None = None,
    full_refresh_ids: set[str] | None = None,
    finished: Callable[[str], None] | None = None,
    deferred: Callable[[str], None] | None = None,
    told_to_wait: Callable[[Service], bool] = lambda service: False,
    wait: Callable[[Service, str, AskLater], None] | None = None,
) -> bool:
    """Check these playlists. When a service asks for a pause, `wait` learns about it and the playlists of the other services go on."""
    if playlists is None:
        try:
            playlists = load_enabled_playlists(config_file)
        except (OSError, ValueError, YAMLError):
            LOG.exception("Could not load playlists from %s", config_file)
            return False

    # Load the settings of a service only when there are playlists to check.
    if not playlists:
        LOG.debug("No enabled playlists found.")
        return not library_only

    services = {service.key: service for service in map(of_playlist, playlists) if service.key}
    not_set_up = {}
    for service in services.values():
        try:
            playlist_services.reader(service).load_settings()
        except ValueError as error:
            not_set_up[service.key] = error
            if len(not_set_up) == len(services):
                raise
    from sync_playlist import sync_options, sync_playlist

    succeeded = True
    waiting = set()
    for playlist in playlists:
        service = of_playlist(playlist)
        if service.key not in waiting and told_to_wait(service):
            LOG.info("%s asked for a wait. Its other playlists are checked after it.", service.name)
            waiting.add(service.key)
        if service.key in waiting:
            succeeded = False
            continue
        name = playlist.get("name", "<unnamed>")
        attempted_metadata = False
        outcome = None
        playlist_id = None
        try:
            playlist_id = configured_playlist_id(playlist)
            if is_settings_database(config_file):
                # An earlier playlist in this batch may have taken time to process.
                playlist = load_enabled_sqlite_playlist(config_file, playlist_id)
                if playlist is None:
                    continue
            # A scheduled library-only check applies the mode to every enabled playlist.
            configured_library_only = playlist_library_only(playlist) or (library_only and snapshot_only)
            if service.key in not_set_up:
                attempted_metadata = True
                if checked is not None:
                    checked(playlist_id)
                raise not_set_up[service.key]
            if full_refresh_ids and playlist_id in full_refresh_ids:
                attempted_metadata = True
                if checked is not None:
                    checked(playlist_id)
                LOG.info("Refreshing %s metadata and items for %s", service.name, name)
                sync_playlist(
                    playlist_id, playlist["m3u_name"], refresh=True, snapshot_only=True,
                    library_only=True, configured_library_only=configured_library_only, **sync_options(playlist),
                )
                worked(sign_in(service))
                outcome = "succeeded"
                continue
            if not library_only or snapshot_only:
                attempted_metadata = True
                if checked is not None:
                    checked(playlist_id)
                metadata = playlist_services.reader(service).check(playlist_id)
                worked(sign_in(service))
                snapshot_id = metadata["snapshot_id"]
                if not needs_reconciliation(
                    snapshot_id, load_playlist_state(playlist_id),
                    library_only=configured_library_only, snapshot_only=snapshot_only,
                    retry_limit=audio_settings_for_history(config_file).retry_limit,
                ):
                    if "images" in metadata:
                        with reconciliation_lock():
                            state = load_playlist_state(playlist_id)
                            if state is not None and state.get("snapshot_id") == snapshot_id:
                                artwork = spotify_artwork_reference(metadata["images"], now_utc())
                                if state.get("spotify_artwork") != artwork:
                                    state = dict(state)
                                    if artwork is None:
                                        state.pop("spotify_artwork", None)
                                    else:
                                        state["spotify_artwork"] = artwork
                                    save_playlist_state(playlist_id, state)
                                if artwork is not None or metadata["images"] == []:
                                    refresh_spotify_cover(playlist_id, playlist["m3u_name"], artwork)
                    LOG.debug("Playlist %s has no reconciliation due", name)
                    outcome = "succeeded"
                    continue
            LOG.debug("Reconciling playlist %s", name)
            sync_playlist(
                playlist_id, playlist["m3u_name"], library_only=library_only,
                configured_library_only=configured_library_only,
                **({"snapshot_only": True} if snapshot_only and not library_only else {}), **sync_options(playlist),
            )
            outcome = "succeeded"
        except ReconciliationBusy:
            LOG.debug("Playlist %s deferred while another reconciliation is running", name)
            succeeded = False
            if attempted_metadata and deferred is not None:
                deferred(playlist_id)
        except Exception as error:
            if pause := playlist_services.asked_to_wait(error):
                worked(sign_in(service))
                if wait is None:
                    raise
                wait(service, playlist_id, pause)
                waiting.add(service.key)
                succeeded = False
                continue
            if isinstance(error, SignInNeeded):
                failed(sign_in(service))
            LOG.exception("Playlist %s failed", name)
            succeeded = False
            outcome = "failed"
        finally:
            if outcome is not None and playlist_id is not None:
                if attempted_metadata and check_outcome is not None:
                    check_outcome(playlist_id, outcome)
                if finished is not None:
                    finished(playlist_id)

    return succeeded


def refresh_reports(config_file: Path, orphan_config: Path | None, audio_quality: bool) -> None:
    if orphan_config is not None:
        try:
            with reconciliation_lock():
                options = {"maintain": True} if os.environ.get("BEETLIST_MANAGE_TRASH") == "1" else {}
                report = publish_report(config_file=orphan_config, **options)
                if isinstance(report, dict):
                    record_audio_successes(archive_success_entries(report["tracks"]), orphan_config, seed_archives=True)
        except ReconciliationBusy:
            LOG.debug("Orphan report deferred while another reconciliation is running")
        except Exception:
            LOG.exception("Could not publish the orphan report")
    if audio_quality:
        try:
            publish_audio_quality()
        except (OSError, sqlite3.Error):
            LOG.exception("Could not publish the audio quality inventory")
    try:
        publish_library_songs()
    except (OSError, sqlite3.Error, TypeError, ValueError):
        LOG.exception("Could not publish the names of the library songs")
    try:
        repair_exports(config_file)
    except ReconciliationBusy:
        LOG.debug("Playlist files not checked for own songs while another reconciliation is running")
    except (OSError, sqlite3.Error, KeyError, TypeError, ValueError, YAMLError):
        LOG.exception("Could not check the playlist files for own songs")
    try:
        publish_track_files(config_file)
    except (OSError, ValueError, KeyError, TypeError, YAMLError):
        LOG.exception("Could not publish track file details")


def scheduled_playlists(
    config_file: Path, interval: int, last_checked: dict[str, float],
    now: float, global_request: Path | None, *, deferred_until: dict[str, float] | None = None,
    resume: dict[str, float] | None = None,
) -> tuple[list[dict], float]:
    """Return the playlists to check now, and when to look again. `resume` says until when each service wants to be left alone."""
    # Re-read config so changes take effect while the monitor is running.
    try:
        playlists = load_enabled_playlists(config_file)
    except (OSError, ValueError, YAMLError):
        LOG.exception("Could not load playlists from %s", config_file)
        return [], now + interval

    due = []
    deadline = now + (MANUAL_REQUEST_CHECK_INTERVAL if global_request is not None else interval)
    deferred_until = deferred_until or {}
    global_pending = global_request is not None and global_request.is_file()
    full_group = full_refresh_request_file() if global_request is not None else None
    full_group_pending = full_group is not None and full_group.is_file()
    full_group_queued = full_group_pending
    for playlist in playlists:
        try:
            period = playlist_poll_interval(playlist, interval)
            playlist_id = configured_playlist_id(playlist)
            marker = snapshot_request_file(playlist_id)
            full_marker = full_refresh_request_file(playlist_id)
        except (KeyError, TypeError, ValueError):
            LOG.exception("Invalid polling configuration for %s", playlist.get("name", "<unnamed>"))
            continue
        if global_pending and period and marker is not None:
            try:
                request_snapshot(marker)
            except OSError:
                LOG.exception("Could not queue a check for %s", playlist_id)
                global_pending = False
        if full_group_pending and full_marker is not None:
            try:
                request_snapshot(full_marker)
            except OSError:
                LOG.exception("Could not queue a full refresh for %s", playlist_id)
                full_group_queued = False
        manual = request_pending(marker) or request_pending(full_marker)
        next_check = next_playlist_check(last_checked.get(playlist_id, -math.inf), period, manual=manual)
        if next_check is not None:
            next_check = max(next_check, deferred_until.get(playlist_id, next_check), (resume or {}).get(of_playlist(playlist).key, next_check))
            deadline = min(deadline, next_check)
            if now >= next_check:
                due.append(playlist)
    if global_pending and global_request is not None:
        try:
            global_request.unlink(missing_ok=True)
        except OSError:
            LOG.exception("Could not clear the request to check scheduled playlists")
    if full_group_queued:
        try:
            full_group.unlink(missing_ok=True)
        except OSError:
            LOG.exception("Could not clear the bulk refresh request")
    return due, deadline


@contextmanager
def metadata_request_lock(directory: Path):
    with (directory / ".metadata-requests.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReconciliationBusy("Another metadata check is running.") from None
        yield


def saved_retry_window(service: Service) -> str | None:
    try:
        return (load_spotify_backoff(service.key) or {}).get("retry_until")
    except (AttributeError, OSError, ValueError):
        LOG.warning("Could not read the saved %s retry window.", service.name)
        return None


def startup_backoff(service: Service, retry_until: str | None) -> int:
    try:
        return max(0, math.ceil((datetime.fromisoformat(retry_until) - now_utc()).total_seconds())) if retry_until else 0
    except (TypeError, ValueError):
        LOG.warning("Could not read the saved %s retry window.", service.name)
        return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check enabled playlists and reconcile when due.")
    parser.add_argument("--config", type=Path, default=CONFIG_FILE, help="Path to playlists.yaml")
    parser.add_argument("--interval", type=int, default=DEFAULT_POLL_INTERVAL, help="Poll interval in seconds")
    parser.add_argument("--audio-interval", type=int, default=DEFAULT_AUDIO_INTERVAL,
                        help="Shared audio work interval in seconds")
    parser.add_argument("--once", action="store_true", help="Check once and exit")
    parser.add_argument(
        "--library-only",
        action="store_true",
        help="Reconcile enabled playlists without downloads or lyrics",
    )
    args = parser.parse_args(argv)
    if args.interval <= 0 or args.audio_interval <= 0:
        parser.error("Polling intervals must be positive")

    with kept(state_store.STATE_DIR):
        LOG.info("The monitor started")
        return run(args)


def run(args: argparse.Namespace) -> int:
    if not args.once:
        start_audio_checks(args.config)
        start_own_music(args.config)
        start_song_search()
        if not args.library_only:
            lyrics_worker.start(args.config)
    orphan_config = args.config if os.environ.get("BEETLIST_PUBLISH_ORPHAN_REPORT") == "1" else None
    audio_quality = os.environ.get("BEETLIST_PUBLISH_AUDIO_QUALITY") == "1"
    stage_upgrades = os.environ.get("BEETLIST_STAGE_LOSSLESS_UPGRADES") == "1"

    try:
        interval = args.interval
        published_interval = None
        services = tuple(SERVICES.values())
        retry_windows = {service.key: saved_retry_window(service) for service in services}
        remaining = {service.key: startup_backoff(service, retry_windows[service.key]) for service in services}
        for service in services:
            if remaining[service.key]:
                LOG.info("%s retry window is still active. Waiting %s seconds.", service.name, remaining[service.key])
        if args.once and all(remaining.values()):
            refresh_reports(args.config, orphan_config, audio_quality)
            return 1

        try:
            saved_checks = {} if args.once else load_playlist_checks()
        except (OSError, ValueError):
            LOG.warning("Could not read the saved playlist check times.")
            saved_checks = {}
        try:
            saved_outcomes = {} if args.once else load_spotify_check_outcomes()
        except (OSError, ValueError):
            LOG.warning("Could not read the saved playlist check outcomes.")
            saved_outcomes = {}
        now = time.monotonic()
        wall_now = now_utc().timestamp()
        last_checked = {
            playlist_id: now - max(0, wall_now - timestamp)
            for playlist_id, timestamp in saved_checks.items()
            if type(timestamp) in (int, float) and math.isfinite(timestamp)
        }
        next_report = now
        next_audio = now
        next_audio_request = now
        next_soulseek = now
        next_cover_request = now
        next_lyrics = now
        last_audio = None
        providers_paused = False
        priority_audio_pending = False
        audio_interval = args.audio_interval
        audio_settings = AudioSettings()
        applied_retention = None
        audio_enabled = not args.once and not args.library_only
        if args.library_only and not args.once:
            for name in ("slskd", "library", "downloader"):
                worked(name)
        if audio_enabled:
            try:
                save_audio_interval_default(args.audio_interval)
            except OSError:
                LOG.warning("Could not publish the monitor's default audio interval.")
        resume = {key: now + seconds for key, seconds in remaining.items()}
        deferred_until = {}
        while True:
            now = time.monotonic()
            request = snapshot_request_file() if not args.once else None
            if request is not None and now >= next_cover_request:
                try:
                    process_cover_deletions(args.config, request.parent)
                except ReconciliationBusy:
                    pass
                except (OSError, KeyError, ValueError, YAMLError):
                    LOG.exception("Could not process local cover deletion requests")
                try:
                    process_export_requests(args.config)
                except ReconciliationBusy:
                    pass
                except (OSError, KeyError, ValueError, YAMLError):
                    LOG.exception("Could not process requests for playlist files")
                try:
                    if process_conversions(args.config):
                        next_report = now
                except ReconciliationBusy:
                    pass
                except (OSError, KeyError, TypeError, ValueError, sqlite3.Error, YAMLError):
                    LOG.exception("Could not process requests to convert songs")
                try:
                    if process_edits(args.config):
                        next_report = now
                except ReconciliationBusy:
                    pass
                except (OSError, KeyError, ValueError, sqlite3.Error, YAMLError):
                    LOG.exception("Could not process requests to change metadata")
                try:
                    if kept_songs.process_requests():
                        next_report = now
                except ReconciliationBusy:
                    pass
                except (OSError, KeyError, ValueError, sqlite3.Error):
                    LOG.exception("Could not process requests to keep songs")
                try:
                    if file_choices.process_requests():
                        next_report = now
                        publish_upgrade_queue(args.config, stage_upgrades)
                except ReconciliationBusy:
                    pass
                except (OSError, KeyError, TypeError, ValueError, sqlite3.Error, YAMLError):
                    LOG.exception("Could not process what was chosen for single files")
                try:
                    if process_deletions(args.config):
                        next_report = now
                except ReconciliationBusy:
                    pass
                except (OSError, KeyError, ValueError, sqlite3.Error, YAMLError):
                    LOG.exception("Could not process requests to delete songs")
                try:
                    if process_trash_requests(args.config):
                        next_report = now
                except ReconciliationBusy:
                    pass
                except (OSError, KeyError, ValueError, sqlite3.Error, YAMLError):
                    LOG.exception("Could not process requests for the trash")
                try:
                    if import_next(args.config):
                        next_report = now
                except ReconciliationBusy:
                    pass
                except (OSError, KeyError, ValueError, sqlite3.Error, YAMLError):
                    LOG.exception("Could not go on with the imported music")
                next_cover_request = now + MANUAL_REQUEST_CHECK_INTERVAL
            if lyrics_worker.found and not args.once and now >= next_lyrics:
                try:
                    lyrics_worker.save_found(args.config)
                except ReconciliationBusy:
                    pass
                except (OSError, KeyError, TypeError, ValueError, sqlite3.Error, YAMLError):
                    LOG.exception("Could not save the lyrics that were found")
                next_lyrics = now + MANUAL_REQUEST_CHECK_INTERVAL
            if not args.once:
                try:
                    interval = load_default_interval(args.config) or args.interval
                except (OSError, ValueError):
                    LOG.warning("Could not read the configured polling interval. Keeping %s seconds.", interval)
                if interval != published_interval:
                    try:
                        save_playlist_poll_default(interval)
                    except OSError:
                        LOG.warning("Could not publish the default polling interval.")
                    else:
                        published_interval = interval
            # A song search can be told to wait too.
            for service in () if args.once else services:
                if (saved_window := saved_retry_window(service)) != retry_windows[service.key]:
                    retry_windows[service.key] = saved_window
                    # The work before this can take a while.
                    resume[service.key] = max(resume[service.key], time.monotonic() + startup_backoff(service, saved_window))
            if args.once:
                due, deadline = None, now
            elif now < min(resume.values()):
                due, deadline = [], min(resume.values())
            else:
                due, deadline = scheduled_playlists(
                    args.config, interval, last_checked, now, request, deferred_until=deferred_until, resume=resume,
                )

            if due == [] and audio_enabled:
                try:
                    audio_settings = load_audio_settings(args.config)
                except OSError:
                    LOG.warning("Could not read the audio automation settings.")
                updated_interval = audio_settings.interval_seconds or args.audio_interval
                if updated_interval != audio_interval:
                    audio_interval = updated_interval
                    if last_audio is not None:
                        next_audio = last_audio + audio_interval
                retention = (audio_settings.download_history_limit, audio_settings.replacement_history_limit,
                             audio_settings.success_history_limit)
                if applied_retention != retention:
                    try:
                        with reconciliation_lock():
                            trim_download_history(retention[0])
                            trim_replacement_history(retention[1])
                            trim_success_history(retention[2])
                        applied_retention = retention
                    except ReconciliationBusy:
                        pass
                    except (OSError, KeyError, TypeError, ValueError):
                        LOG.warning("Could not trim the audio attempt history.", exc_info=True)
                paused_until = all_paused_until(now_utc())
                if providers_paused and paused_until is None:
                    next_audio = min(next_audio, now)
                providers_paused = paused_until is not None
                automatic_audio = now >= next_audio
                manual_audio = priority_audio_pending or (request is not None and now >= next_audio_request)
                if automatic_audio or manual_audio:
                    try:
                        run_audio_jobs(args.config, automatic=automatic_audio, stage_upgrades=stage_upgrades)
                    except (OSError, KeyError, ValueError, YAMLError):
                        LOG.exception("Could not check for audio work")
                    if automatic_audio:
                        last_audio = now
                        next_audio = last_audio + audio_interval
                    next_audio_request = now + MANUAL_REQUEST_CHECK_INTERVAL
                    priority_audio_pending = False
                    if next_soulseek is None:
                        # Only audio work adds tracks for Soulseek.
                        next_soulseek = now
                if next_soulseek is not None and now >= next_soulseek:
                    try:
                        working = step_soulseek(args.config, automatic_upgrades=stage_upgrades)
                        next_soulseek = now + SOULSEEK_INTERVAL if working else None
                    except Exception:
                        LOG.exception("Could not continue the Soulseek work")
                        next_soulseek = now + SOULSEEK_ERROR_INTERVAL

            if due == []:
                if now >= next_report:
                    refresh_reports(args.config, orphan_config, audio_quality)
                    next_report = now + min(args.interval, REPORT_INTERVAL)
                if audio_enabled:
                    deadline = min(deadline, next_audio)
                    if next_soulseek is not None:
                        deadline = min(deadline, next_soulseek)
                    if paused_until := all_paused_until(now_utc()):
                        providers_paused = True
                        deadline = min(deadline, now + (paused_until - now_utc()).total_seconds())
                if request is not None:
                    deadline = min(deadline, next_cover_request)
                    if audio_enabled:
                        deadline = min(deadline, next_audio_request)
                elif is_settings_database(args.config):
                    deadline = min(deadline, now + MANUAL_REQUEST_CHECK_INTERVAL)
                if lyrics_worker.found:
                    deadline = min(deadline, next_lyrics)
                if orphan_config is not None or audio_quality:
                    deadline = min(deadline, next_report)
                time.sleep(max(0, deadline - time.monotonic()))
                continue

            full_refreshes = {}
            for playlist in due or ():
                playlist_id = configured_playlist_id(playlist)
                marker = full_refresh_request_file(playlist_id)
                if request_pending(marker):
                    full_refreshes[playlist_id] = marker
            checked_at = {}
            outcomes = {}
            claimed_requests = {}

            def checked(playlist_id):
                deferred_until.pop(playlist_id, None)
                checked_at[playlist_id] = time.monotonic(), now_utc().timestamp()
                if request is None:
                    return
                claims = claimed_requests.setdefault(playlist_id, {})
                for marker in (snapshot_request_file(playlist_id), full_refreshes.get(playlist_id)):
                    if marker is None:
                        continue
                    try:
                        claimed = claim_request_file(marker)
                        if claimed is not None:
                            claims[marker] = claimed
                    except OSError:
                        LOG.exception("Could not claim the metadata request for %s", playlist_id)

            def deferred(playlist_id):
                # Preserve the last completed check and any claimed request for retry.
                checked_at.pop(playlist_id, None)
                deferred_until[playlist_id] = time.monotonic() + MANUAL_REQUEST_CHECK_INTERVAL

            def finished(playlist_id, *, requeue=False):
                for marker, claimed in claimed_requests.pop(playlist_id, {}).items():
                    try:
                        if requeue:
                            request_snapshot(marker)
                        claimed.unlink(missing_ok=True)
                    except OSError:
                        LOG.exception("Could not update the metadata request for %s", playlist_id)

            def told_to_wait(service: Service) -> bool:
                if service.key not in resume:
                    return False
                saved = saved_retry_window(service)
                return time.monotonic() < resume[service.key] or saved != retry_windows[service.key] and startup_backoff(service, saved) > 0

            def record_outcome(playlist_id: str, outcome: str) -> None:
                outcomes[playlist_id] = {"at": checked_at[playlist_id][1], "outcome": outcome}

            def wait(service: Service, playlist_id: str, pause: AskLater) -> None:
                # The limited playlist remains queued or due after the pause.
                if playlist_id in checked_at:
                    finished(playlist_id, requeue=True)
                    record_outcome(playlist_id, "rate_limited")
                    checked_at.pop(playlist_id)
                delay = max(args.interval, pause.seconds or 0)
                LOG.warning("%s asked for a pause (reason=%s). Wait at least %s seconds before retrying.", service.name, pause.reason, delay)
                until = now_utc() + timedelta(seconds=delay)
                try:
                    until = extend_spotify_backoff(until, pause.reason, service.key)
                except OSError:
                    LOG.exception("Could not save the %s retry window.", service.name)
                resume[service.key] = time.monotonic() + (until - now_utc()).total_seconds()

            try:
                lock = metadata_request_lock(request.parent) if request is not None else nullcontext()
                with lock:
                    succeeded = poll_once(
                        args.config, library_only=args.library_only, playlists=due, checked=checked,
                        snapshot_only=not (args.once and args.library_only),
                        check_outcome=record_outcome, finished=finished, deferred=deferred,
                        full_refresh_ids=set(full_refreshes), told_to_wait=told_to_wait, wait=wait,
                    )
            except (ReconciliationBusy, OSError) as error:
                LOG.warning("Could not start metadata checks: %s", error)
                if args.once:
                    return 1
                time.sleep(MANUAL_REQUEST_CHECK_INTERVAL)
                continue

            if checked_at and not args.once:
                if audio_enabled:
                    try:
                        priority_audio_pending = priority_audio_pending or any(
                            (load_playlist_state(playlist_id) or {}).get("new_missing_downloads")
                            for playlist_id in checked_at
                        )
                    except (OSError, ValueError):
                        LOG.warning("Could not check for newly queued audio work.", exc_info=True)
                for playlist_id, (monotonic_time, timestamp) in checked_at.items():
                    last_checked[playlist_id] = monotonic_time
                    saved_checks[playlist_id] = timestamp
                try:
                    save_playlist_checks(saved_checks)
                except OSError:
                    LOG.exception("Could not save the playlist check times")

            if outcomes and not args.once:
                saved_outcomes.update(outcomes)
                try:
                    save_spotify_check_outcomes(saved_outcomes)
                except OSError:
                    LOG.exception("Could not save the playlist check outcomes")

            refresh_reports(args.config, orphan_config, audio_quality)
            next_report = time.monotonic() + min(args.interval, REPORT_INTERVAL)
            if args.once:
                if not args.library_only:
                    try:
                        lyrics_worker.run_once(args.config)
                    except Exception:
                        # The playlists are done, and the next run looks again.
                        LOG.exception("Could not look for lyrics")
                return 0 if succeeded else 1
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
