"""Run music downloads and stage lossless upgrades from saved playlist state."""

import fcntl
import logging
import sqlite3
from contextlib import contextmanager
from pathlib import Path

from audio_quality import publish_audio_quality
import automatic_reviews
from download_history import audio_settings_for_history
import download_order
from download_round import askable_tracks
import download_sources
from failure_backoff import should_retry
from fallback_reviews import due_next_turns, pending_approvals, stage_requested_source
import library_checks
from lossless_upgrades import (
    apply_queued_upgrade, apply_rejected_upgrades, chosen_copies, clean_applied_upgrades, offer_leftovers, publish_upgrade_queue, queue_soulseek_upgrade,
    stage_due_upgrade,
)
import mornye_version
from music_services import Service, of_playlist, of_song
from playlist_config import (
    configured_playlist_id, is_settings_database, load_enabled_playlists, load_enabled_sqlite_playlist,
    playlist_library_only,
)
from provider_cooldowns import ProvidersPaused, all_paused_until
from rejected_audio import forget_requested
import service_problems
from snapshot_requests import (
    audio_request_file, claim_request_file, queued_missing_searches, queued_upgrade_retries, request_pending, requested_at,
)
import soulseek_queue
from state_store import ReconciliationBusy, load_playlist_state, playlist_track_ids, reconciliation_lock
from sync_playlist import sync_options, sync_playlist
from track_files import publish_track_files
from track_replacements import apply_queued_replacement, apply_rejected_replacements, stage_queued_replacement
from wanted_rounds import search_wanted_songs


LOG = logging.getLogger(__name__)


@contextmanager
def claim_audio_request(marker: Path | None):
    if marker is None:
        yield False
        return
    with (marker.parent / ".audio-requests.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReconciliationBusy("Another audio request is running.") from None

        # A new request written after the rename stays queued for a later pass.
        claimed = claim_request_file(marker)
        if claimed is None:
            yield False
            return
        acknowledge = True
        try:
            yield True
        except BaseException as error:
            # Preserve requests after contention, a provider pause or shutdown. An ordinary handled
            # job failure is a completed attempt and follows the existing backoff.
            acknowledge = isinstance(error, Exception) and not isinstance(error, (ReconciliationBusy, ProvidersPaused))
            raise
        finally:
            if acknowledge:
                claimed.unlink(missing_ok=True)


def download_missing(playlist: dict, *, manual: bool = False, config_file: Path, download_ids: set[str] | None = None,
                     continued_ids: set[str] = frozenset()) -> bool:
    playlist_id = configured_playlist_id(playlist)
    if playlist_library_only(playlist):
        if manual:
            LOG.debug("Skipping downloads for library-only playlist %s", playlist["name"])
        return False
    state = load_playlist_state(playlist_id)
    retry_limit = audio_settings_for_history(config_file).retry_limit
    askable = askable_tracks(config_file, (state or {}).get("missing", []), download_sources.MissingSources(config_file), continued_ids)
    if not state or not any(
        track.get("spotify_track_id") in askable
        and (download_ids is None or track.get("spotify_track_id") in download_ids)
        and (manual or track.get("spotify_track_id") in state.get("new_missing_downloads", [])
             or should_retry(track, state.get("failures", {}), retry_limit))
        for track in state.get("missing", [])
    ):
        if manual:
            LOG.debug("No missing downloads due for %s", playlist["name"])
        return False
    LOG.debug("Attempting missing downloads for %s from its saved snapshot", playlist["name"])
    sync_playlist(playlist_id, playlist["m3u_name"], cached_only=True, config_file=config_file, bypass_retry=manual,
                  **({"download_ids": download_ids} if download_ids is not None else {}), **({"continued_ids": continued_ids} if continued_ids else {}),
                  **sync_options(playlist))
    updated = load_playlist_state(playlist_id) or state
    return len(updated.get("missing", state["missing"])) < len(state["missing"])


def reconcile_shared_missing(config: Path) -> bool:
    playlists = load_enabled_playlists(config)
    snapshots = {configured_playlist_id(playlist): load_playlist_state(configured_playlist_id(playlist)) or {}
                 for playlist in playlists}
    resolved_ids = set().union(*(playlist_track_ids(saved.get("resolved", [])) for saved in snapshots.values()))
    if not resolved_ids:
        return False

    reconciled = False
    for playlist in playlists:
        playlist_id = configured_playlist_id(playlist)
        saved = snapshots[playlist_id]
        if not saved.get("snapshot_id") or not isinstance(saved.get("tracks"), list):
            continue
        if resolved_ids.isdisjoint(playlist_track_ids(saved.get("missing", []))):
            continue
        try:
            if is_settings_database(config):
                playlist = load_enabled_sqlite_playlist(config, playlist_id)
                if playlist is None:
                    continue
            LOG.debug("Rechecking shared missing tracks in %s against the local library", playlist["name"])
            sync_playlist(playlist_id, playlist["m3u_name"], cached_only=True, config_file=config,
                          library_only=True, configured_library_only=playlist_library_only(playlist), **sync_options(playlist))
            reconciled = True
        except ReconciliationBusy:
            LOG.debug("Shared track check deferred for %s while another reconciliation is running", playlist["name"])
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error):
            LOG.exception("Could not recheck shared missing tracks in %s", playlist["name"])
    return reconciled


def apply_rejections() -> bool:
    with reconciliation_lock():
        rejected_upgrade = apply_rejected_upgrades()
        return apply_rejected_replacements() or rejected_upgrade


def queue_missing_searches(config: Path) -> None:
    """Search Soulseek again for the missing tracks that got another name."""
    sources = None
    for track_id, request in queued_missing_searches():
        sources = sources or download_sources.MissingSources(config)
        if "soulseek" in sources.plan(track_id):
            asked = soulseek_queue.asked_before(track_id)
            soulseek_queue.add(track_id, None, audio_settings_for_history(config).retry_limit, requested_at=requested_at(request),
                               asked=sources.around_soulseek(track_id)[0] if asked is None else asked)
        try:
            request.unlink(missing_ok=True)
        except OSError:
            LOG.exception("Could not remove the search request for %s", track_id)


def report_connections(*, automatic_upgrades: bool) -> None:
    connected, mornye = download_sources.connected(), mornye_version.load()
    if mornye and mornye["problem"]:
        service_problems.failed("mornye_version")
    else:
        service_problems.worked("mornye_version")
    download_order.remember(automatic_upgrades=automatic_upgrades, mornye=mornye, **{
        source: source in connected for source in download_sources.SOURCES["missing"]})


def run_audio_jobs(config: Path, *, automatic: bool, stage_upgrades: bool) -> None:
    report_connections(automatic_upgrades=stage_upgrades)
    rejected = False
    try:
        rejected = apply_rejections()
    except ReconciliationBusy:
        LOG.debug("Rejected files deferred while another reconciliation is running")
    except OSError:
        LOG.exception("Could not process rejected files")

    try:
        automatic_reviews.settle(config)
    except ReconciliationBusy:
        LOG.debug("Soulseek imports deferred while another reconciliation is running")
    except OSError:
        LOG.exception("Could not settle the Soulseek imports")

    changed_library = False
    try:
        changed_library = apply_queued_replacement(config)
    except ReconciliationBusy:
        LOG.debug("Reviewed replacement deferred while another reconciliation is running")
    except (OSError, KeyError, TypeError, ValueError):
        LOG.exception("Could not process approved track replacements")

    applied_upgrade = False
    try:
        applied_upgrade = apply_queued_upgrade(config)
    except ReconciliationBusy:
        LOG.debug("Reviewed FLAC upgrade deferred while another reconciliation is running")
    except (OSError, KeyError, TypeError, ValueError):
        LOG.exception("Could not process approved FLAC upgrades")

    queue_missing_searches(config)
    approvals, lossy = {}, set()
    try:
        with reconciliation_lock():
            approvals = pending_approvals(config)
            stage_requested_source(config)
            lossy = due_next_turns(config)
    except ReconciliationBusy:
        LOG.debug("Fallback approvals deferred while another reconciliation is running")
    except (OSError, KeyError, TypeError, ValueError):
        LOG.exception("Could not read fallback review decisions")

    try:
        # Someone waits for these songs, so they go before the missing tracks.
        search_wanted_songs(config)
    except ReconciliationBusy:
        LOG.debug("Wanted songs deferred while another reconciliation is running")
    except Exception:
        LOG.exception("Could not look for the wanted songs")

    forget_requested()
    upgrades = download_sources.load_settings(config, automatic=stage_upgrades).upgrades
    upgrade_sources = download_sources.plan(config, "upgrade")

    def upgrades_paused(service: Service | None = None) -> bool:
        return (service is None or service.lossless) and "lossless" in upgrade_sources and all_paused_until() is not None

    requested_upgrade = False
    for track_id, copy_id, marker in queued_upgrade_retries():
        if upgrades_paused(of_song(track_id)):
            # The request keeps waiting for the providers, and Soulseek can already try.
            if "soulseek" in upgrade_sources:
                soulseek_queue.add(track_id, copy_id, audio_settings_for_history(config).retry_limit, requested_at=requested_at(marker),
                                   chosen=copy_id in chosen_copies(config))
            continue
        try:
            with claim_audio_request(marker) as manual:
                if manual:
                    requested_upgrade = True
                    stage_due_upgrade(config, bypass_retry=True, target=(track_id, copy_id))
        except ReconciliationBusy:
            LOG.debug("Lossless retry for %s deferred while another reconciliation is running", track_id)
        except ProvidersPaused as paused:
            LOG.debug("Lossless retry for %s waits: %s", track_id, paused)
        except Exception:
            LOG.exception("Could not run the queued lossless retry for %s", track_id)

    for playlist in load_enabled_playlists(config):
        playlist_id = configured_playlist_id(playlist)
        saved = load_playlist_state(playlist_id) or {}
        # Any playlist that can import the track may continue its round, but only one does.
        turns = set() if playlist_library_only(playlist) else lossy & playlist_track_ids(saved.get("missing", []))
        lossy -= turns
        priority = set(saved.get("new_missing_downloads", [])) | approvals.get(playlist_id, set()) | turns
        for action in ("download", "upgrade"):
            marker = audio_request_file(action, playlist_id)
            queued = request_pending(marker) and (action == "download" or not upgrades_paused(of_playlist(playlist)))
            if not queued and (action != "download" or (not automatic and not priority)):
                continue
            try:
                if is_settings_database(config):
                    playlist = load_enabled_sqlite_playlist(config, playlist_id)
                    if playlist is None:
                        break
                with claim_audio_request(marker if queued else None) as manual:
                    if queued and not manual:
                        continue
                    if action == "download":
                        if priority and not manual:
                            download_ids = priority
                            if automatic:
                                failures = saved.get("failures", {})
                                retry_limit = audio_settings_for_history(config).retry_limit
                                download_ids = priority | {
                                    track["spotify_track_id"] for track in saved.get("missing", []) if should_retry(track, failures, retry_limit)
                                }
                            downloaded = download_missing(playlist, manual=True, config_file=config, download_ids=download_ids,
                                                          **({"continued_ids": turns} if turns else {}))
                        else:
                            downloaded = download_missing(playlist, manual=manual, config_file=config)
                        changed_library = downloaded or changed_library
                    else:
                        requested_upgrade = True
                        LOG.info("Checking lossless upgrades for %s from its saved snapshot", playlist["name"])
                        stage_due_upgrade(config, playlist_id=playlist_id, bypass_retry=True)
            except ReconciliationBusy:
                LOG.debug("Deferred %s for %s while another reconciliation is running", action, playlist["name"])
            except ProvidersPaused as paused:
                LOG.debug("Deferred %s for %s: %s", action, playlist["name"], paused)
            except Exception:
                LOG.exception("Could not run %s for %s", action, playlist["name"])

    if automatic or changed_library:
        try:
            changed_library = reconcile_shared_missing(config) or changed_library
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error):
            LOG.exception("Could not read saved playlists for shared missing tracks")

    try:
        stage_queued_replacement(config)
    except ReconciliationBusy:
        LOG.debug("Track replacement deferred while another reconciliation is running")
    except (OSError, KeyError, TypeError, ValueError):
        LOG.exception("Could not process track replacement requests")

    if automatic or applied_upgrade:
        try:
            clean_applied_upgrades(config)
        except ReconciliationBusy:
            LOG.debug("Completed upgrade cleanup deferred while another reconciliation is running")
        except (OSError, KeyError, TypeError, ValueError):
            LOG.exception("Could not clean completed upgrade attempts")

    if automatic and not requested_upgrade and upgrades_paused():
        try:
            queue_soulseek_upgrade(config, marked_only=upgrades == "ask")
        except (OSError, KeyError, TypeError, ValueError, sqlite3.Error):
            LOG.exception("Could not queue an upgrade for Soulseek")
    elif automatic and not requested_upgrade:
        try:
            stage_due_upgrade(config, marked_only=upgrades == "ask")
        except ReconciliationBusy:
            LOG.debug("Automatic lossless upgrade deferred while another reconciliation is running")
        except ProvidersPaused as paused:
            LOG.debug("Automatic lossless upgrade waits: %s", paused)
        except Exception:
            LOG.exception("Could not check for an automatic lossless upgrade")

    offered = False
    try:
        offered = offer_leftovers(config)
    except Exception:
        LOG.exception("Could not offer the refused files for review")

    if applied_upgrade or changed_library:
        library_checks.rescan.set()
        try:
            publish_track_files(config)
        except (OSError, KeyError, TypeError, ValueError):
            LOG.exception("Could not refresh track file details after audio work")
        try:
            publish_audio_quality()
        except (OSError, sqlite3.Error):
            LOG.exception("Could not refresh the lossy inventory after audio work")

    if automatic or requested_upgrade or applied_upgrade or changed_library or rejected or offered:
        try:
            publish_upgrade_queue(config, stage_upgrades)
        except ReconciliationBusy:
            LOG.debug("Upgrade queue report deferred while another reconciliation is running")
        except (OSError, KeyError, TypeError, ValueError):
            LOG.exception("Could not publish the upgrade queue")
