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
from local_playlist_tracks import configured_local_entries, export_tracks, local_export_state
from lyrics_sidecar import process_resolved_tracks as process_lyrics_for_tracks
from lossless_upgrades import queue_upgrade
from playlist_artwork import live_spotify_artwork, spotify_artwork_reference
from playlist_config import CONFIG_FILE, configured_playlist_id, is_settings_database, load_enabled_playlists, playlist_library_only
from playlist_cover_cache import refresh_spotify_cover
from playlist_writer import write_m3u8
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
from spotiflac_download import clear_download_dir, download_track
from tag_writer import write_track_metadata
from ytptube_fallback import download_discovered_fallback, fallback_provider


def get_playlist(playlist_id):
    from spotify_api import get_playlist as fetch

    return fetch(playlist_id)


def get_all_playlist_items(playlist_id):
    from spotify_api import get_all_playlist_items as fetch

    return fetch(playlist_id)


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

    from beets_query import normalize, slow_find_track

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
            matches = library_index["by_isrc"].get(isrc_key, [])
            if len(matches) == 1:
                isrc_matches += 1
                resolved.append({**track, "path": matches[0]["path"]})
                continue

        # 3. artist + title + album
        title_candidates = library_index["by_artist_title"].get((artist_norm, title_norm), [])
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
        slow_candidates = slow_find_track(primary_artist, track["title"])
        if len(slow_candidates) == 1:
            slow_matches += 1
            resolved.append({**track, "path": slow_candidates[0]["path"]})
            continue

        # 6. ambiguous or missing
        if len(title_candidates) > 1 or len(slow_candidates) > 1:
            ambiguous_matches += 1
            print(f"AMBIGUOUS: {', '.join(track['artists'])} - {track['title']} [{track['album']}]")
            if title_candidates:
                print("  title candidates:")
                for item in title_candidates:
                    print(f"    - {item['album']} | {item['path']}")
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

    playlist_cfg = get_configured_playlist(playlist_name)
    try:
        sync_playlist(
            configured_playlist_id(playlist_cfg),
            playlist_cfg["m3u_name"],
            dry_run=dry_run,
            lyrics_dry_run=lyrics_dry_run,
            refresh=refresh,
            library_only="--library-only" in flags,
            configured_library_only=playlist_library_only(playlist_cfg),
        )
    except ReconciliationBusy as error:
        raise SystemExit(str(error)) from None


def sync_playlist(
    playlist_id: str,
    m3u_name: str,
    *,
    dry_run: bool = False,
    lyrics_dry_run: bool = False,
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
                lyrics_dry_run=lyrics_dry_run,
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
    lyrics_dry_run: bool,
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

    print(f"Playlist: {meta['name']}")
    print(f"Snapshot: {meta['snapshot_id']}")
    print(f"Previous snapshot: {old_snapshot}")
    print(f"Dry run: {dry_run}")
    print(f"Lyrics dry run: {lyrics_dry_run}")
    print(f"Refresh: {refresh}")

    if not cached_only and (refresh or old_state is None or old_snapshot != meta["snapshot_id"] or not cached_tracks):
        items = get_all_playlist_items(playlist_id)
        playlist_tracks = spotify_items_to_tracks(items)
        print(f"Loaded {len(playlist_tracks)} tracks from Spotify.")
    else:
        playlist_tracks = cached_tracks
        print(f"Using {len(playlist_tracks)} cached tracks from state.")

    print("Building beets library index...")
    library_index = build_library_index()
    print(f"Indexed {len(library_index['items'])} beets items.")

    (
        resolved,
        missing,
        spotify_id_matches,
        isrc_matches,
        artist_title_album_matches,
        fast_matches,
        slow_matches,
        ambiguous_matches,
    ) = resolve_and_missing(playlist_tracks, library_index)

    print(
        "Match summary: "
        f"spotify_id={spotify_id_matches}, "
        f"isrc={isrc_matches}, "
        f"artist_title_album={artist_title_album_matches}, "
        f"artist_title={fast_matches}, "
        f"slow={slow_matches}, "
        f"ambiguous={ambiguous_matches}"
    )

    duplicate_paths = find_duplicate_resolved_paths(resolved)
    if duplicate_paths:
        print("WARNING: multiple playlist tracks resolved to the same file path:")
        for path, tracks in duplicate_paths.items():
            print(f"  PATH: {path}")
            for t in tracks:
                print(f"    - {', '.join(t['artists'])} - {t['title']}")

    if not library_only:
        print("Fetching lyrics for resolved playlist tracks...")
        lyric_stats = process_lyrics_for_tracks(resolved, dry_run=lyrics_dry_run)
        print(f"Lyrics stats: {lyric_stats}")

    print(f"Resolved in beets: {len(resolved)}")
    print(f"Missing: {len(missing)}")

    for track in missing[:20]:
        print(f"  MISSING: {', '.join(track['artists'])} - {track['title']}")

    missing_ids = state_store.playlist_track_ids(missing)
    queued_ids = set((old_state or {}).get("new_missing_downloads", [])) & missing_ids
    if snapshot_only and not dry_run and not configured_library_only:
        previous_ids = state_store.playlist_track_ids(cached_tracks or [])
        queued_ids.update(missing_ids - previous_ids)

    retry_limit = audio_settings_for_history(config_file).retry_limit
    local_entries = configured_local_entries(config_file).get(playlist_id, []) if is_settings_database(config_file) else []
    if library_only or snapshot_only or dry_run or not missing:
        export, local_tracks = export_tracks(playlist_tracks, resolved, local_entries)
        playlist_path = write_m3u8(m3u_name, export, source_id=playlist_id, source_url=source_url)
        if refresh_cover:
            refresh_spotify_cover(playlist_id, m3u_name, artwork, force=refresh)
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
            **local_export_state(old_state, local_entries, local_tracks),
            "missing": missing,
            "m3u_path": str(playlist_path),
            **({"new_missing_downloads": sorted(queued_ids)} if queued_ids else {}),
            **artwork_state,
            **total_state,
            "failures": {key: value for key, value in failures.items() if key in missing_ids}
            if not dry_run else failures,
        }, previous=old_state, remember_paths=not dry_run)
        if not dry_run:
            if cached_only and not library_only:
                for track_id in state_store.playlist_track_ids(resolved) & (download_ids or set()):
                    if TRACK_ID.fullmatch(track_id) and decision_for(track_id).get("decision") == "approve":
                        remove_review(track_id)
            remove_resolved_fallback_reviews(resolved)
        if library_only:
            print(f"Library-only run complete. Playlist written to: {playlist_path}")
        elif snapshot_only:
            print(f"Snapshot reconciliation complete. Playlist written to: {playlist_path}")
        elif dry_run:
            print(f"Dry run complete. Playlist written to: {playlist_path}")
        else:
            print(f"Nothing to download. Playlist written to: {playlist_path}")
        return len(resolved), len(missing)

    download_candidates = []
    skipped_due_to_backoff = []
    settings, sources = download_sources.load_settings(config_file), download_sources.plan(config_file, "missing")
    before_soulseek, after_soulseek = download_sources.around_soulseek(config_file)
    upgrade_sources = download_sources.plan(config_file, "upgrade")
    if not cached_only:
        # Only the monitor's downloads have a worker that asks Soulseek.
        sources = tuple(source for source in sources if source != "soulseek")
    askable = askable_tracks(config_file, missing, sources, continued_ids)
    # A manual retry of the playlist skips Soulseek's own wait only if there is nobody else to ask.
    retried_at = now_utc() if bypass_retry and download_ids is None and sources == ("soulseek",) else None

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
        print("\nSkipping due to backoff:")
        for track in skipped_due_to_backoff:
            print(f"  BACKOFF: {', '.join(track['artists'])} - {track['title']}")

    ready_for_import = []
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
        if track_id in approved_reviews:
            try:
                staged = review_record(track_id)
                ready_for_import.append(approved_import(track_id))
            except (OSError, ValueError) as error:
                defer_approval(track_id, "validation")
                print(f"  APPROVED FALLBACK DEFERRED: {track['title']}: {error}")
                continue
            prepared_reviews.add(track_id)
            if decision_for(track_id).get("automatic"):
                without_review.add(track_id)
            if staged.get("queue_upgrade"):
                wants_upgrade.add(track_id)
            imported_attempts[track_id] = (track, {
                "finished_at": staged["staged_at"],
                "providers": [{"provider": "slskd" if soulseek_details(staged) else fallback_provider(staged["source"]),
                               "outcome": "downloaded"}],
            })
            continue
        transfer = {
            "spotify_track_id": track["spotify_track_id"],
            "title": track["title"],
            "artists": track["artists"],
            "index": index,
            "count": len(download_candidates),
        }
        continues = track_id in continued_ids
        current = Round(failures.get(track_id) or {}, retry_limit, before=before_soulseek if continues else (), continues=continues,
                        in_review=track_id in awaiting_review, waiting=soulseek_queue.waits(track_id), requested=requested)

        def use_turn() -> None:
            """The saved turn leads here. Keep it until the outcome is saved."""
            if cached_only:
                soulseek_queue.postpone_next_turn(track_id)
                turns_used.add(track_id)

        def ask_soulseek() -> bool:
            if soulseek_queue.takes_turn(track, retry_limit, requested_at=retried_at):
                print(f"  waiting for Soulseek: {track['title']}")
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
                    upgrade_early = settings.upgrades == "automatic" and bool(upgrade_sources) and current.missed(upgrade_sources[0])
                    if not settings.import_web:
                        stage_review(track, audio, link, queue_upgrade=upgrade_early)
                        attempt["status"] = "staged"
                        print(f"  staged fallback for listening review: {track['title']}")
                        continue
                    new_files = [audio]
                    if upgrade_early:
                        wants_upgrade.add(track_id)
                    print(f"  staged for lossless upgrade: {audio.name}")
                else:
                    new_files = found
                    for new_file in new_files:
                        try:
                            write_track_metadata(new_file, track)
                            print(f"  retagged: {new_file.name}")
                        except Exception as tag_exc:
                            raise RuntimeError(f"Could not retag {new_file.name}: {tag_exc}") from tag_exc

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
            print(f"  DOWNLOAD FAILED: {', '.join(track['artists'])} - {track['title']}")
            print(f"    Error: {exc}")

    print(
        f"Download summary: candidates={len(download_candidates)}, "
        f"attempted={len(download_candidates)}, "
        f"succeeded={'yes' if ready_for_import else 'no'}"
    )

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
            import_downloads(ready_for_import)
        except Exception:
            for track_id in prepared_reviews:
                defer_approval(track_id, "library_import")
            raise
        print("Rebuilding beets library index after import...")
        library_index = build_library_index()
        print(f"Indexed {len(library_index['items'])} beets items.")
    if download_candidates:
        set_run_download(run_status, None)

    (
        resolved,
        missing,
        spotify_id_matches,
        isrc_matches,
        artist_title_album_matches,
        fast_matches,
        slow_matches,
        ambiguous_matches,
    ) = resolve_and_missing(playlist_tracks, library_index)

    print(
        "Match summary: "
        f"spotify_id={spotify_id_matches}, "
        f"isrc={isrc_matches}, "
        f"artist_title_album={artist_title_album_matches}, "
        f"artist_title={fast_matches}, "
        f"slow={slow_matches}, "
        f"ambiguous={ambiguous_matches}"
    )

    duplicate_paths = find_duplicate_resolved_paths(resolved)
    if duplicate_paths:
        print("WARNING: multiple playlist tracks resolved to the same file path:")
        for path, tracks in duplicate_paths.items():
            print(f"  PATH: {path}")
            for t in tracks:
                print(f"    - {', '.join(t['artists'])} - {t['title']}")

    print("Fetching lyrics for resolved playlist tracks...")
    lyric_stats = process_lyrics_for_tracks(
        resolved,
        dry_run=lyrics_dry_run,
    )
    print(f"Lyrics stats: {lyric_stats}")

    export, local_tracks = export_tracks(playlist_tracks, resolved, local_entries)
    playlist_path = write_m3u8(m3u_name, export, source_id=playlist_id, source_url=source_url)
    if refresh_cover:
        refresh_spotify_cover(playlist_id, m3u_name, artwork, force=refresh)
    print(f"\nPlaylist written to: {playlist_path}")

    print("\nAfter download + import:")
    print(f"Resolved in beets: {len(resolved)}")
    print(f"Missing: {len(missing)}")
    for track in missing[:20]:
        label = f"{', '.join(track['artists'])} - {track['title']}"
        error = failures.get(track["spotify_track_id"], {}).get("last_error")
        print(f"  STILL MISSING: {label}" + (f" ({error})" if error else ""))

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
        **local_export_state(old_state, local_entries, local_tracks),
        "missing": missing,
        "m3u_path": str(playlist_path),
        **({"new_missing_downloads": sorted(queued_ids & missing_ids)} if queued_ids & missing_ids else {}),
        **artwork_state,
        **total_state,
        "failures": {key: value for key, value in failures.items() if key in missing_ids},
    }, previous=old_state, remember_paths=True)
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
