import logging
import sys
from collections import defaultdict
from contextlib import ExitStack
from pathlib import Path
from urllib.parse import quote

from requests import HTTPError

from beets_import import import_downloads
from beets_query import build_library_index
from download_history import audio_settings_for_history, download_attempt, record_audio_successes, success_entry, success_playlists
from download_round import Round, askable_tracks
import download_sources
from failure_backoff import iso, now_utc, register_failure, should_retry, wait_for_provider
from fallback_reviews import (
    TRACK_ID, approved_for_import, approved_import, decision_for, defer_approval, link_queued, rejected_sources, remove_review,
    review_candidate, review_folder, review_record, soulseek_details, stage_review,
)
from local_playlist_tracks import configured_local_entries, export_with_own_songs
from lossless_upgrades import keep_applied_record, queue_upgrade, upgrade_folder
from lossy_copy import replace_with_lossy
from playlist_artwork import live_spotify_artwork, spotify_artwork_reference
from playlist_config import CONFIG_FILE, configured_playlist_id, is_settings_database, load_enabled_playlists, playlist_library_only
from playlist_cover_cache import refresh_spotify_cover
from playlist_writer import write_m3u8
from quality_goals import converts
from service_logs import show_on_console
import soulseek_queue
import state_store
from state_store import (
    ReconciliationBusy,
    finish_run_status,
    load_playlist_state,
    reconciliation_lock,
    save_playlist_state,
    set_run_download,
    start_run_status,
)
from song_source import delivered_by, write_source
from spotiflac_download import clear_download_dir, download_track
from tag_writer import write_track_metadata
from ytptube_fallback import download_discovered_fallback, fallback_provider


LOG = logging.getLogger(__name__)
MISSING_SHOWN = 20


def get_playlist(playlist_id):
    from spotify_api import get_playlist as fetch

    return fetch(playlist_id)


def get_all_playlist_items(playlist_id):
    from spotify_api import get_all_playlist_items as fetch

    return fetch(playlist_id)


def track_label(track: dict) -> str:
    return f"{', '.join(track['artists'])} - {track['title']}"


def log_matches(name: str, matches: list[int]) -> None:
    LOG.debug("%s: matched %s tracks by Spotify ID, %s by ISRC, %s by album, %s by title, %s by a slow search, %s ambiguous", name, *matches)


def log_result(name: str, resolved: list[dict], missing: list[dict], failures: dict, note: str = "", handled: set[str] = frozenset()) -> None:
    total = len(resolved) + len(missing)
    rows = []
    # The tracks of this pass first. The Tracks page has the full list, and repeating it for every pass would fill the log.
    for track in sorted(missing, key=lambda track: track["spotify_track_id"] not in handled)[:MISSING_SHOWN]:
        error = failures.get(track["spotify_track_id"], {}).get("last_error")
        rows.append(f"Missing: {track_label(track)}" + (f" ({error})" if error else ""))
    if len(missing) > MISSING_SHOWN:
        rows.append(f"… and {len(missing) - MISSING_SHOWN} more")
    LOG.info("%s: %s %s, %s found%s%s", name, total, "track" if total == 1 else "tracks", len(resolved),
             f", {len(missing)} missing" if missing else "", note, extra={"details": "\n".join(rows)})
    if shared := find_duplicate_resolved_paths(resolved):
        LOG.warning("%s uses one file for several tracks", name, extra={"details": "\n".join(
            line for path, tracks in shared.items() for line in (path, *(f"  {track_label(track)}" for track in tracks)))})


def find_duplicate_resolved_paths(resolved_tracks):
    by_path = defaultdict(list)
    for track in resolved_tracks:
        by_path[track["path"]].append(track)

    return {path: tracks for path, tracks in by_path.items() if len(tracks) > 1}

def spotify_items_to_tracks(items):
    tracks = []
    for item in items:
        track = item.get("item")
        if not track or track.get("is_local"):
            continue

        album = track.get("album", {})
        release_date = album.get("release_date", "") or ""
        year = release_date[:4] if release_date else ""

        tracks.append({
            "spotify_track_id": track["id"],
            "title": track["name"],
            "artists": [a["name"] for a in track["artists"]],
            "album": album.get("name", ""),
            "isrc": (track.get("external_ids") or {}).get("isrc"),
            "duration_ms": track.get("duration_ms"),
            "date": release_date,
            "year": year,
            "track_number": track.get("track_number"),
            "disc_number": track.get("disc_number"),
        })
    return tracks


def get_configured_playlist(name: str):
    for playlist in load_enabled_playlists(CONFIG_FILE):
        if playlist["name"] == name:
            return playlist
    raise ValueError(f"Playlist not found or disabled: {name}")


def resolve_and_missing(playlist_tracks, library_index):
    resolved = []
    missing = []
    spotify_id_matches = 0
    isrc_matches = 0
    artist_title_album_matches = 0
    fast_matches = 0
    slow_matches = 0
    ambiguous_matches = 0

    from beets_query import normalize, slow_find_track, usable

    for track in playlist_tracks:
        primary_artist = track["artists"][0]

        spotify_key = normalize(track.get("spotify_track_id"))
        isrc_key = normalize(track.get("isrc"))
        artist_norm = normalize(primary_artist)
        title_norm = normalize(track["title"])
        album_norm = normalize(track["album"])

        # 1. Spotify track ID
        if spotify_key:
            matches = library_index["by_spotify_track_id"].get(spotify_key, [])
            if len(matches) == 1:
                spotify_id_matches += 1
                resolved.append({**track, "path": matches[0]["path"]})
                continue

        # 2. ISRC
        if isrc_key:
            matches = usable(library_index["by_isrc"].get(isrc_key, []), spotify_key)
            if len(matches) == 1:
                isrc_matches += 1
                resolved.append({**track, "path": matches[0]["path"]})
                continue

        # 3. artist + title + album
        title_candidates = usable(library_index["by_artist_title"].get((artist_norm, title_norm), []), spotify_key)
        album_title_matches = [
            item for item in title_candidates
            if normalize(item["album"]) == album_norm
        ]
        if len(album_title_matches) == 1:
            artist_title_album_matches += 1
            resolved.append({**track, "path": album_title_matches[0]["path"]})
            continue

        # 4. artist + title only if unique
        if len(title_candidates) == 1:
            fast_matches += 1
            resolved.append({**track, "path": title_candidates[0]["path"]})
            continue

        # 5. slow artist + title fallback only if unique
        slow_candidates = usable(slow_find_track(primary_artist, track["title"]), spotify_key)
        if len(slow_candidates) == 1:
            slow_matches += 1
            resolved.append({**track, "path": slow_candidates[0]["path"]})
            continue

        # 6. ambiguous or missing
        if len(title_candidates) > 1 or len(slow_candidates) > 1:
            ambiguous_matches += 1
            LOG.warning("Several library files match %s, so it counts as missing", track_label(track), extra={
                "details": "\n".join(f"{item['album']} | {item['path']}" for item in title_candidates)})
        missing.append(track)

    return (
        resolved,
        missing,
        spotify_id_matches,
        isrc_matches,
        artist_title_album_matches,
        fast_matches,
        slow_matches,
        ambiguous_matches,
    )


def main() -> None:
    usage = (
        "Usage: python sync_playlist.py <playlist-name> "
        "[--dry-run] [--lyrics-dry-run] [--refresh] [--library-only]"
    )
    if len(sys.argv) < 2:
        print(usage)
        sys.exit(1)

    playlist_name = sys.argv[1]
    valid_flags = {"--dry-run", "--lyrics-dry-run", "--refresh", "--library-only"}
    flags = set(sys.argv[2:])

    if any(flag not in valid_flags for flag in flags):
        print(usage)
        sys.exit(1)

    dry_run = "--dry-run" in flags
    lyrics_dry_run = "--lyrics-dry-run" in flags
    refresh = "--refresh" in flags

    # Somebody who runs this by hand wants to follow each step.
    logging.basicConfig(level=logging.INFO, handlers=[show_on_console(logging.DEBUG, "%(message)s", sys.stdout)])
    LOG.setLevel(logging.DEBUG)
    playlist_cfg = get_configured_playlist(playlist_name)
    try:
        sync_playlist(
            configured_playlist_id(playlist_cfg),
            playlist_cfg["m3u_name"],
            dry_run=dry_run,
            refresh=refresh,
            library_only="--library-only" in flags,
            configured_library_only=playlist_library_only(playlist_cfg),
        )
    except ReconciliationBusy as error:
        raise SystemExit(str(error)) from None
    if not dry_run and "--library-only" not in flags and not playlist_library_only(playlist_cfg):
        import lyrics_worker

        logging.getLogger("lyrics_worker").addHandler(show_on_console(logging.INFO, "%(message)s", sys.stdout))
        try:
            lyrics_worker.run_once(CONFIG_FILE, dry_run=lyrics_dry_run, playlist=configured_playlist_id(playlist_cfg))
        except Exception:
            LOG.exception("Could not look for lyrics")


def sync_playlist(
    playlist_id: str,
    m3u_name: str,
    *,
    dry_run: bool = False,
    refresh: bool = False,
    library_only: bool = False,
    configured_library_only: bool = False,
    snapshot_only: bool = False,
    cached_only: bool = False,
    config_file: Path | None = None,
    bypass_retry: bool = False,
    download_ids: set[str] | None = None,
    continued_ids: set[str] = frozenset(),
) -> None:
    library_only = library_only or configured_library_only
    if cached_only:
        operation = "missing_downloads"
    elif snapshot_only:
        operation = "spotify_reconciliation"
    elif library_only:
        operation = "library_reconciliation"
    else:
        operation = "playlist_sync"

    with reconciliation_lock(), ExitStack() as audio_activity:
        status = start_run_status(
            playlist_id, dry_run=dry_run, library_only=library_only, operation=operation,
        )
        try:
            resolved, missing = _reconcile_playlist(
                playlist_id,
                m3u_name,
                dry_run=dry_run,
                refresh=refresh,
                library_only=library_only,
                configured_library_only=configured_library_only,
                run_status=status,
                snapshot_only=snapshot_only,
                cached_only=cached_only,
                config_file=config_file or CONFIG_FILE,
                bypass_retry=bypass_retry,
                download_ids=download_ids,
                continued_ids=continued_ids,
                audio_activity=audio_activity,
            )
        except KeyboardInterrupt:
            finish_run_status(status, "interrupted")
            raise
        except Exception as error:
            reason: dict[str, str | int] = {"type": type(error).__name__}
            if isinstance(error, HTTPError) and error.response is not None:
                reason["http_status"] = error.response.status_code
            try:
                finish_run_status(status, "failed", error=reason)
            except OSError as write_error:
                error.add_note(f"Could not save reconciliation status: {write_error}")
            raise
        else:
            finish_run_status(status, "completed", resolved=resolved, missing=missing)


def own_entries(config_file: Path, playlist_id: str) -> list[dict]:
    """Read the operator's songs right before the export, because they can change while a check downloads."""
    return configured_local_entries(config_file).get(playlist_id, []) if is_settings_database(config_file) else []


def url_queued(track_id: str) -> bool:
    try:
        return bool(TRACK_ID.fullmatch(track_id)) and link_queued(track_id)
    except (OSError, ValueError):
        return False  # A damaged request can't be tried, so it must not hold up the track.


def remove_resolved_fallback_reviews(resolved: list[dict]) -> None:
    resolved_ids = state_store.playlist_track_ids(resolved)
    if not resolved_ids:
        return
    try:
        for path in state_store.STATE_DIR.glob("*.json"):
            if path.name.startswith("."):
                continue
            state = state_store.load_playlist_state(path.stem) or {}
            resolved_ids -= state_store.playlist_track_ids(state.get("missing") or [])
        for track_id in resolved_ids:
            if TRACK_ID.fullmatch(track_id) and review_folder(track_id).is_dir():
                remove_review(track_id)
    except (OSError, TypeError, ValueError):
        # Keep review candidates when the saved membership cannot be checked.
        return


def _reconcile_playlist(
    playlist_id: str,
    m3u_name: str,
    *,
    dry_run: bool,
    refresh: bool,
    library_only: bool,
    configured_library_only: bool,
    run_status: dict,
    snapshot_only: bool,
    cached_only: bool,
    config_file: Path,
    bypass_retry: bool,
    download_ids: set[str] | None,
    continued_ids: set[str],
    audio_activity: ExitStack,
) -> tuple[int, int]:
    source_url = "https://open.spotify.com/playlist/" + quote(playlist_id, safe="")
    old_state = load_playlist_state(playlist_id)
    if cached_only:
        if not old_state or not old_state.get("snapshot_id") or not isinstance(old_state.get("tracks"), list):
            raise ValueError("Check Spotify for this playlist before attempting downloads.")
        meta = {"id": playlist_id, "name": old_state.get("name") or m3u_name,
                "snapshot_id": old_state["snapshot_id"]}
    else:
        meta = get_playlist(playlist_id)
    timestamp = now_utc()
    if "images" in meta:
        artwork = spotify_artwork_reference(meta["images"], timestamp)
    else:
        previous_artwork = (old_state or {}).get("spotify_artwork")
        artwork = previous_artwork if live_spotify_artwork(previous_artwork, timestamp) else None
    artwork_state = {"spotify_artwork": artwork} if artwork else {}
    refresh_cover = not dry_run and "images" in meta and (artwork is not None or meta["images"] == [])
    raw_tracks = meta.get("tracks")
    total = raw_tracks.get("total") if isinstance(raw_tracks, dict) else None
    if type(total) is not int or total < 0:
        total = (old_state or {}).get("spotify_track_total") if cached_only else None
    total_state = {"spotify_track_total": total} if type(total) is int and total >= 0 else {}
    old_snapshot = old_state["snapshot_id"] if old_state else None
    last_reconciled_snapshot = old_state.get("last_reconciled_snapshot_id") if old_state else None
    cached_tracks = old_state.get("tracks") if old_state else None
    failures = old_state.get("failures", {}) if old_state else {}

    LOG.debug("%s: snapshot %s, previous snapshot %s", meta["name"], meta["snapshot_id"], old_snapshot)

    if not cached_only and (refresh or old_state is None or old_snapshot != meta["snapshot_id"] or not cached_tracks):
        items = get_all_playlist_items(playlist_id)
        playlist_tracks = spotify_items_to_tracks(items)
        LOG.debug("%s: loaded %s tracks from Spotify", meta["name"], len(playlist_tracks))
    else:
        playlist_tracks = cached_tracks

    library_index = build_library_index()

    resolved, missing, *matches = resolve_and_missing(playlist_tracks, library_index)
    log_matches(meta["name"], matches)

    missing_ids = state_store.playlist_track_ids(missing)
    queued_ids = set((old_state or {}).get("new_missing_downloads", [])) & missing_ids
    if snapshot_only and not dry_run and not configured_library_only:
        previous_ids = state_store.playlist_track_ids(cached_tracks or [])
        queued_ids.update(missing_ids - previous_ids)

    retry_limit = audio_settings_for_history(config_file).retry_limit
    if library_only or snapshot_only or dry_run or not missing:
        export, own_songs = export_with_own_songs(old_state, own_entries(config_file, playlist_id), playlist_tracks, resolved)
        playlist_path = write_m3u8(m3u_name, export, source_id=playlist_id, source_url=source_url)
        if not dry_run and not missing:
            last_reconciled_snapshot = meta["snapshot_id"]
        save_playlist_state(playlist_id, {
            "playlist_id": meta["id"],
            "name": meta["name"],
            "snapshot_id": meta["snapshot_id"],
            "last_reconciled_snapshot_id": last_reconciled_snapshot,
            "library_only": configured_library_only,
            "tracks": playlist_tracks,
            "resolved": resolved,
            **own_songs,
            "missing": missing,
            "m3u_path": str(playlist_path),
            **({"new_missing_downloads": sorted(queued_ids)} if queued_ids else {}),
            **artwork_state,
            **total_state,
            "failures": {key: value for key, value in failures.items() if key in missing_ids}
            if not dry_run else failures,
        }, previous=old_state, remember_paths=not dry_run)
        # The dashboard places songs in the saved list, so a slow image doesn't hold up the save.
        if refresh_cover:
            refresh_spotify_cover(playlist_id, m3u_name, artwork, force=refresh)
        if not dry_run:
            if cached_only and not library_only:
                for track_id in state_store.playlist_track_ids(resolved) & (download_ids or set()):
                    if TRACK_ID.fullmatch(track_id) and decision_for(track_id).get("decision") == "approve":
                        remove_review(track_id)
            remove_resolved_fallback_reviews(resolved)
        LOG.debug("%s: playlist written to %s", meta["name"], playlist_path)
        log_result(meta["name"], resolved, missing, failures, " (dry run)" if dry_run else "")
        return len(resolved), len(missing)

    download_candidates = []
    skipped_due_to_backoff = []
    settings, upgrade_sources = download_sources.load_settings(config_file), download_sources.plan(config_file, "upgrade")
    # Only the monitor's downloads have a worker that asks Soulseek.
    missing_sources = download_sources.MissingSources(
        config_file, soulseek=cached_only, current={playlist_id: playlist_tracks})
    askable = askable_tracks(config_file, missing, missing_sources, continued_ids)

    approved_reviews = set()
    awaiting_review = set()
    url_first = set()
    turns_used = set()
    seen = set()
    for track in missing:
        track_id = track["spotify_track_id"]
        if track_id in seen or (download_ids is not None and track_id not in download_ids):
            continue
        seen.add(track_id)
        if track_id not in askable and not url_queued(track_id):
            continue
        if TRACK_ID.fullmatch(track_id) and review_candidate(track_id) is not None:
            if approved_for_import(track_id, config_file):
                approved_reviews.add(track_id)
            else:
                awaiting_review.add(track_id)
        if track_id in approved_reviews or track_id in queued_ids or bypass_retry or should_retry(track, failures, retry_limit):
            if url_queued(track_id):
                # The next audio pass tries the operator's URL. If that fails, the other searches are next.
                url_first.add(track_id)
            else:
                download_candidates.append(track)
        else:
            skipped_due_to_backoff.append(track)

    if skipped_due_to_backoff:
        LOG.debug("%s: %s missing tracks wait for their next try", meta["name"], len(skipped_due_to_backoff),
                  extra={"details": "\n".join(map(track_label, skipped_due_to_backoff))})

    ready_for_import = []
    # These become Opus if their goal is still lossy at the end of the round.
    lossless_files = {}
    prepared_reviews = set()
    without_review = set()
    imported_attempts = {}
    wants_upgrade = set()

    if download_candidates:
        clear_download_dir()

    for index, track in enumerate(download_candidates, 1):
        track_id = track["spotify_track_id"]
        requested = bypass_retry or track_id in queued_ids
        queued_ids.discard(track_id)
        missing_sources.read_goals()
        handling = missing_sources.handling(track_id)
        if track_id in approved_reviews:
            try:
                staged = review_record(track_id)
                approved = approved_import(track_id)
                ready_for_import.append(approved)
                lossless_files[approved] = track_id
            except (OSError, ValueError) as error:
                defer_approval(track_id, "validation")
                LOG.warning("Could not use the approved file for %s: %s", track_label(track), error)
                continue
            prepared_reviews.add(track_id)
            if decision_for(track_id).get("automatic"):
                without_review.add(track_id)
            if staged.get("queue_upgrade") and handling is None:
                wants_upgrade.add(track_id)
            imported_attempts[track_id] = (track, {
                "finished_at": staged["staged_at"],
                "providers": [{"provider": "slskd" if soulseek_details(staged) else fallback_provider(staged["source"]),
                               "outcome": "downloaded"}],
            })
            continue
        LOG.debug("Downloading %s (%s of %s)", track_label(track), index, len(download_candidates))
        transfer = {
            "spotify_track_id": track["spotify_track_id"],
            "title": track["title"],
            "artists": track["artists"],
            "index": index,
            "count": len(download_candidates),
        }
        continues, sources = track_id in continued_ids, missing_sources.plan(track_id)
        asked_before = missing_sources.asked_before(track_id)
        before_soulseek, after_soulseek = missing_sources.around_soulseek(track_id, asked_before)
        # A manual retry of the playlist skips Soulseek's own wait only if there is nobody else to ask.
        retried_at = now_utc() if bypass_retry and download_ids is None and sources == ("soulseek",) else None
        current = Round(failures.get(track_id) or {}, retry_limit, before=before_soulseek if continues else (), continues=continues,
                        in_review=track_id in awaiting_review, requested=requested,
                        # If the goal changed since the track joined the queue, YTPTube may not have had its turn yet.
                        waiting=soulseek_queue.waits(track_id) and ("soulseek" not in sources or asked_before is None or "web" in asked_before))

        def use_turn() -> None:
            """The saved turn leads here. Keep it until the outcome is saved."""
            if cached_only:
                soulseek_queue.postpone_next_turn(track_id)
                turns_used.add(track_id)

        def ask_soulseek() -> bool:
            if soulseek_queue.takes_turn(track, retry_limit, requested_at=retried_at, asked=sources[:sources.index("soulseek")]):
                LOG.info("%s waits for Soulseek", track_label(track))
                return True
            use_turn()
            return False

        try:
            with download_attempt("missing", track, config_file=config_file) as attempt:
                outcomes = attempt["providers"]
                if continues and not url_queued(track_id):
                    use_turn()
                source, found = current.run(after_soulseek if continues else sources, {
                    "lossless": lambda: download_track(
                        track_id, duration_ms=track.get("duration_ms"), provider_outcomes=outcomes,
                        on_attempt=lambda attempt: set_run_download(run_status, {**transfer, "attempt": attempt.name}),
                    ),
                    "soulseek": ask_soulseek,
                    "web": lambda: download_discovered_fallback(
                        track, outcomes, excluded=rejected_sources(track_id),
                        on_status=lambda phase, progress: set_run_download(
                            run_status, {**transfer, "provider": "YTPTube", "phase": phase, "progress": progress},
                        ),
                    ),
                }, outcomes, has_link=lambda: url_queued(track_id))
                if source == "web":
                    audio, link = found
                    # The best upgrade source had no chance yet, so it goes ahead of the others.
                    upgrade_early = handling is None and settings.upgrades == "automatic" and bool(upgrade_sources) and current.missed(upgrade_sources[0])
                    if not settings.import_web:
                        stage_review(track, audio, link, queue_upgrade=upgrade_early)
                        attempt["status"] = "staged"
                        LOG.info("%s waits for your review", track_label(track))
                        continue
                    new_files = [audio]
                    if upgrade_early:
                        wants_upgrade.add(track_id)
                else:
                    new_files = found
                    for new_file in new_files:
                        try:
                            write_track_metadata(new_file, track)
                            write_source(new_file, delivered_by(outcomes) or "Lossless")
                        except Exception as tag_exc:
                            raise RuntimeError(f"Could not retag {new_file.name}: {tag_exc}") from tag_exc
                    lossless_files.update(dict.fromkeys(new_files, track_id))

                ready_for_import.extend(new_files)
                attempt["status"] = "downloaded"
            imported_attempts[track_id] = (track, attempt)
        except Exception as exc:
            if current.link_added:
                url_first.add(track_id)
            if current.failure:
                failures[track_id] = current.failure
            lossless_asked = "lossless" in current.asked
            if current.paused_until is not None:
                wait_for_provider(track, failures, current.paused_until)
            elif current.is_failure() or lossless_asked:
                register_failure(
                    track, failures, str(exc), limit=retry_limit, repeated=not current.is_failure(),
                    provider_outcomes=current.lossless_outcomes if "lossless" in sources else attempt["providers"])
                if sources == ("soulseek",) and (next_search := soulseek_queue.next_search(track_id, retry_limit)):
                    failures[track_id]["next_retry_after"] = iso(next_search)
            LOG.warning("Could not download %s: %s", track_label(track), exc)

    if ready_for_import:
        import_status = {"phase": "importing", "count": len(ready_for_import)}
        if len(imported_attempts) == 1:
            track, _ = next(iter(imported_attempts.values()))
            import_status.update(title=track["title"], artists=track["artists"])
        set_run_download(run_status, import_status)
        reviewed_batch = [track for track, _ in imported_attempts.values() if track["spotify_track_id"] in prepared_reviews]
        if reviewed_batch:
            audio_activity.enter_context(state_store.active_audio("applying_import", reviewed_batch[0], batch=reviewed_batch))
        try:
            missing_sources.read_goals()
            converted = set()
            for number, audio in enumerate(ready_for_import):
                if converts(missing_sources.handling(lossless_files.get(audio))) and (copy := replace_with_lossy(audio)) != audio:
                    ready_for_import[number] = copy
                    converted.add(lossless_files[audio])
            import_downloads(ready_for_import)
            for track_id in converted:
                # If the goal changes back, an upgrade from the past doesn't count for this file.
                keep_applied_record(upgrade_folder(track_id))
        except Exception:
            for track_id in prepared_reviews:
                defer_approval(track_id, "library_import")
            raise
        library_index = build_library_index()
    if download_candidates:
        set_run_download(run_status, None)

    resolved, missing, *matches = resolve_and_missing(playlist_tracks, library_index)
    log_matches(meta["name"], matches)

    found_ids = state_store.playlist_track_ids(resolved)
    for track_id, (track, _) in imported_attempts.items():
        if track_id in found_ids:
            LOG.info("Added %s to the library", track_label(track))

    export, own_songs = export_with_own_songs(old_state, own_entries(config_file, playlist_id), playlist_tracks, resolved)
    playlist_path = write_m3u8(m3u_name, export, source_id=playlist_id, source_url=source_url)
    LOG.debug("%s: playlist written to %s", meta["name"], playlist_path)
    log_result(meta["name"], resolved, missing, failures, handled=state_store.playlist_track_ids(download_candidates))

    missing_ids = state_store.playlist_track_ids(missing)
    # A track that continued its round after Soulseek already had its turn with the URL.
    queued_ids |= url_first - continued_ids
    save_playlist_state(playlist_id, {
        "playlist_id": meta["id"],
        "name": meta["name"],
        "snapshot_id": meta["snapshot_id"],
        "last_reconciled_snapshot_id": last_reconciled_snapshot if missing else meta["snapshot_id"],
        "library_only": configured_library_only,
        "tracks": playlist_tracks,
        "resolved": resolved,
        **own_songs,
        "missing": missing,
        "m3u_path": str(playlist_path),
        **({"new_missing_downloads": sorted(queued_ids & missing_ids)} if queued_ids & missing_ids else {}),
        **artwork_state,
        **total_state,
        "failures": {key: value for key, value in failures.items() if key in missing_ids},
    }, previous=old_state, remember_paths=True)
    if refresh_cover:
        refresh_spotify_cover(playlist_id, m3u_name, artwork, force=refresh)
    if turns_used:
        soulseek_queue.end_next_turns(turns_used)
    resolved_ids = state_store.playlist_track_ids(resolved)
    completed_at = now_utc().isoformat()
    imported_playlists = success_playlists(config_file, imported_attempts.keys() & resolved_ids)
    imported_paths = {track["spotify_track_id"]: track.get("path") for track in resolved
                      if track.get("spotify_track_id") in imported_playlists}
    record_audio_successes([
        success_entry("missing", f"missing:{track_id}:{attempt['finished_at']}", track, completed_at, attempt["providers"],
                      playlist_ids=imported_playlists[track_id] or [playlist_id], reviewed=track_id in prepared_reviews - without_review,
                      library_path=imported_paths.get(track_id), without_review=track_id in without_review)
        for track_id, (track, attempt) in imported_attempts.items() if track_id in imported_playlists
    ], config_file)
    recovered_reviews = {track_id for track_id in (download_ids or set()) & resolved_ids
                         if TRACK_ID.fullmatch(track_id) and decision_for(track_id).get("decision") == "approve"}
    for track_id in prepared_reviews | recovered_reviews:
        if track_id in resolved_ids:
            remove_review(track_id)
        else:
            defer_approval(track_id, "unmatched")
    remove_resolved_fallback_reviews(resolved)
    if settings.upgrades == "automatic":
        for track_id in sorted(wants_upgrade & resolved_ids):
            queue_upgrade(track_id)

    return len(resolved), len(missing)


if __name__ == "__main__":
    main()
