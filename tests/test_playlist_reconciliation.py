import importlib
import json
import os
import subprocess
import sys
import unittest
from contextlib import ExitStack, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import ANY, MagicMock, patch

from mutagen.oggopus import OggOpus
from requests import HTTPError, Response

from stub_downloader import SILENCE_OPUS


APP_DIR = Path(__file__).resolve().parents[1] / "app"
YTPTUBE = {"BEETLIST_YTPTUBE_URL": "http://ytptube.invalid", "BEETLIST_YTPTUBE_API_KEY_FILE": "/run/key"}
TRACK = {"spotify_track_id": "track-id", "title": "Title", "artists": ["Artist"], "album": "Album"}
SPOTIFY_ITEM = {
    "item": {
        "id": "track-id",
        "name": "Title",
        "artists": [{"name": "Artist"}],
        "album": {"name": "Album"},
    },
}


class PlaylistReconciliationTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        stack.enter_context(patch.dict(os.environ, {"BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader"}))
        self.sources = importlib.import_module("download_sources")

        with patch.dict(os.environ, {
            "SPOTIFY_CLIENT_ID": "fake-client-id",
            "SPOTIFY_CLIENT_SECRET": "fake-client-secret",
        }, clear=True):
            settings = importlib.import_module("spotify_settings")
            with patch.object(settings, "SPOTIFY_ENV_FILE", root / "spotify.env"):
                self.sync = importlib.import_module("sync_playlist")
                self.spotify_playlists = importlib.import_module("spotify_playlists")

        self.state = importlib.import_module("state_store")
        writer = importlib.import_module("playlist_writer")
        stack.enter_context(patch.object(self.state, "STATE_DIR", root / "state"))
        self.playlist_dir = root / "playlists"
        media_dir = root / "media"
        stack.enter_context(patch.object(writer, "PLAYLIST_DIR", self.playlist_dir))
        stack.enter_context(patch.object(writer, "MEDIA_DIR", media_dir))
        self.cover_dir = root / "playlist-covers"
        stack.enter_context(patch.object(writer, "PLAYLIST_COVER_DIR", self.cover_dir))
        self.library = {
            "items": [],
            "by_spotify_track_id": {},
            "by_isrc": {},
            "by_artist_title": {},
        }
        self.library_track = {"path": str(media_dir / "track.flac")}
        stack.enter_context(patch.object(
            self.sync, "get_configured_playlist",
            return_value={"playlist_id": "playlist-id", "m3u_name": "playlist.m3u8"},
        ))
        stack.enter_context(patch.object(
            self.spotify_playlists, "get_playlist",
            return_value={"id": "playlist-id", "name": "Playlist", "snapshot_id": "current"},
        ))
        self.fetch = stack.enter_context(patch.object(
            self.spotify_playlists, "get_all_playlist_items", return_value=[SPOTIFY_ITEM],
        ))
        stack.enter_context(patch.object(self.sync, "build_library_index", return_value=self.library))
        query = importlib.import_module("beets_query")
        stack.enter_context(patch.object(query, "beet_list", return_value=[]))
        self.lyrics = stack.enter_context(patch.object(importlib.import_module("lyrics_worker"), "run_once"))
        stack.enter_context(patch.object(self.sync, "clear_download_dir"))
        self.tag = stack.enter_context(patch.object(self.sync, "write_track_metadata"))
        stack.enter_context(patch.object(self.sync, "write_source"))
        self.real_download = self.sync.download_track
        self.download = stack.enter_context(patch.object(self.sync, "download_track"))
        self.import_downloads = stack.enter_context(patch.object(self.sync, "import_downloads"))

    def run_sync(self, *flags):
        with patch.object(sys, "argv", ["sync_playlist.py", "Playlist", *flags]):
            with redirect_stdout(StringIO()):
                self.sync.main()
        return self.state.load_playlist_state("playlist-id")

    def add_library_track(self):
        self.library["items"].append(self.library_track)
        self.library["by_spotify_track_id"]["track-id"] = [self.library_track]

    def test_a_check_is_one_line_with_the_missing_tracks_as_details(self):
        with self.assertLogs(self.sync.LOG, "INFO") as logged:
            self.run_sync("--library-only")
        self.assertEqual([record.getMessage() for record in logged.records], ["Playlist: 1 track, 0 found, 1 missing"])
        self.assertEqual(logged.records[0].details, "Missing: Artist - Title")

        self.add_library_track()
        with self.assertLogs(self.sync.LOG, "INFO") as logged:
            self.run_sync("--library-only")
        self.assertEqual([record.getMessage() for record in logged.records], ["Playlist: 1 track, 1 found"])
        self.assertFalse(getattr(logged.records[0], "details", ""))

    def test_many_missing_tracks_do_not_fill_the_log(self):
        missing = [{"spotify_track_id": str(n), "artists": ["Artist"], "title": f"Song {n}"} for n in range(500)]
        with self.assertLogs(self.sync.LOG, "INFO") as logged:
            self.sync.log_result("Playlist", [], missing, {"400": {"last_error": "no provider has it"}}, handled={"400"})
        rows = logged.records[0].details.splitlines()
        self.assertEqual(rows[:2], ["Missing: Artist - Song 400 (no provider has it)", "Missing: Artist - Song 0"])
        self.assertEqual((len(rows), rows[-1]), (21, "… and 480 more"))

    def test_a_failed_download_and_an_import_name_the_track(self):
        self.download.side_effect = RuntimeError("no provider has it")
        with self.assertLogs(self.sync.LOG, "INFO") as logged:
            self.run_sync()
        self.assertIn("Could not download Artist - Title: no provider has it", [record.getMessage() for record in logged.records])

    def test_two_tracks_with_one_file_are_a_warning(self):
        self.fetch.return_value = [SPOTIFY_ITEM, SPOTIFY_ITEM]
        self.add_library_track()
        with self.assertLogs(self.sync.LOG, "WARNING") as logged:
            self.run_sync("--library-only")
        self.assertIn("uses one file for several tracks", logged.records[0].getMessage())
        self.assertIn("track.flac", logged.records[0].details)

    def test_running_a_check_by_hand_still_shows_the_result(self):
        environment = {**os.environ, "PYTHONPATH": str(APP_DIR)}
        code = ("import sync_playlist as s, logging, lyrics_worker\n"
                "lyrics_worker.run_once = lambda *a, **k: 1 / 0\n"
                "s.get_configured_playlist = lambda name: {'playlist_id': 'x', 'm3u_name': 'x.m3u8'}\n"
                "s.sync_playlist = lambda *a, **k: (s.LOG.debug('Road trip: playlist written to x.m3u8'),\n"
                "    s.LOG.info('Road trip: 2 tracks, 1 found, 1 missing', extra={'details': 'Missing: A - B'}))\n"
                "import sys; sys.argv = ['sync_playlist.py', 'x']; s.main()")
        shown = subprocess.run([sys.executable, "-c", code], env={**environment, "SPOTIFY_CLIENT_ID": "x", "SPOTIFY_CLIENT_SECRET": "x"},
                               capture_output=True, text=True, timeout=30)
        # The playlist is done, so a problem with the lyrics doesn't make the command fail.
        self.assertEqual((shown.returncode, shown.stdout.partition("Could not look for lyrics")[0]),
                         (0, "Road trip: playlist written to x.m3u8\nRoad trip: 2 tracks, 1 found, 1 missing\nMissing: A - B\n"), shown.stderr)
        self.assertIn("ZeroDivisionError", shown.stdout + shown.stderr)

    def test_local_beets_entry_survives_refresh_and_protects_the_last_reference(self):
        import sqlite3
        from contextlib import closing

        from local_playlist_tracks import edit_playlist
        from orphan_maintenance import orphan_candidates
        from playlist_config import import_playlist_settings

        media = self.playlist_dir.parent / "media"
        media.mkdir()
        original = media / "Local song.flac"
        original.touch()
        streamed = Path(self.library_track["path"])
        streamed.touch()
        self.add_library_track()
        yaml_path = media.parent / "playlists.yaml"
        config = media.parent / "settings.sqlite3"
        database = media.parent / "library.db"
        yaml_path.write_text("playlists: [{name: Playlist, playlist_id: playlist-id, m3u_name: playlist.m3u8}]")
        import_playlist_settings(yaml_path, config)
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB)")
            db.execute("INSERT INTO items VALUES (1, ?)", (os.fsencode(original.name),))
        with (
            patch.dict("os.environ", {"BEETLIST_BEETS_DB": str(database)}),
            patch("local_playlist_tracks.MEDIA_DIR", media),
            patch("orphan_maintenance.STATE_DIR", self.state.STATE_DIR),
            redirect_stdout(StringIO()),
        ):
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", library_only=True, config_file=config)
            baseline = self.state.load_playlist_state("playlist-id")
            baseline["resolved_history"][str(original)] = {"memberships": {"old": "2026-01-01T00:00:00+00:00"}}
            self.state.save_playlist_state("playlist-id", baseline)
            entry_id = edit_playlist(config, "Playlist", beets_id=1, after_position=1, remove=None)
            export = self.playlist_dir / "playlist.m3u8"

            def exported():
                return [line for line in export.read_text().splitlines() if not line.startswith("#")]

            saved = self.state.load_playlist_state("playlist-id")
            self.assertEqual(saved["tracks"], baseline["tracks"])
            self.assertEqual(saved["resolved"], baseline["resolved"])
            self.assertEqual(exported(), ["../media/track.flac", "../media/Local song.flac"])
            self.assertNotIn(str(original), orphan_candidates(config))
            moved = media / "Moved song.flac"
            original.rename(moved)
            with closing(sqlite3.connect(database)) as db, db:
                db.execute("UPDATE items SET path=? WHERE id=1", (os.fsencode(moved.name),))
            self.fetch.return_value = []
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", library_only=True, refresh=True, config_file=config)
            self.assertEqual(exported(), ["../media/Moved song.flac"])
            saved = self.state.load_playlist_state("playlist-id")
            self.assertEqual(saved["tracks"], [])
            self.assertEqual(saved["local_tracks"][0]["id"], entry_id)

            saved["resolved_history"][str(moved)] = {"memberships": {"old": "2026-01-01T00:00:00+00:00"}}
            self.state.save_playlist_state("playlist-id", saved)
            self.assertNotIn(str(moved), orphan_candidates(config))
            offline = media / "temporarily unavailable.flac"
            moved.rename(offline)
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", library_only=True, refresh=True, config_file=config)
            self.assertEqual(exported(), [])
            self.assertNotIn(str(moved), orphan_candidates(config))
            edit_playlist(config, "Playlist", beets_id=None, after_position=None, remove=entry_id)
            self.assertEqual(exported(), [])
            self.assertTrue(offline.is_file())
            offline.rename(moved)
            orphaned = orphan_candidates(config)[str(moved)]
            self.assertGreater(orphaned.year, 2025)
            self.assertEqual(self.state.load_playlist_state("playlist-id")["local_tracks"], [])

    def test_replacement_updates_local_and_streamed_occurrences_of_the_same_copy(self):
        from replacement_apply import playlist_updates

        media = self.playlist_dir.parent / "media"
        old, new = media / "Track.opus", media / "Track.flac"
        self.playlist_dir.mkdir()
        source_export = self.playlist_dir / "source.m3u8"
        local_export = self.playlist_dir / "local.m3u8"
        source_export.write_text("#EXTM3U\n../media/Track.opus\n../media/Track.opus\n")
        local_export.write_text("#EXTM3U\n../media/Track.opus\n")
        local = {"id": "local-item", "path": str(old), "beets_id": 1}
        self.state.save_playlist_state("source", {
            "resolved": [{"spotify_track_id": "track-id", "path": str(old)}],
            "local_tracks": [local], "local_last_seen": {"local-item": str(old)}, "m3u_path": str(source_export),
        })
        self.state.save_playlist_state("local", {
            "resolved": [], "local_tracks": [local], "m3u_path": str(local_export),
        })
        with patch("replacement_apply.PLAYLIST_DIR", self.playlist_dir):
            states, exports = playlist_updates(old, new, "track-id")
        self.assertEqual(exports[source_export].count(b"../media/Track.flac"), 2)
        self.assertEqual(exports[local_export].count(b"../media/Track.flac"), 1)
        self.assertEqual(states[self.state.STATE_DIR / "source.json"]["local_last_seen"], {"local-item": str(new)})
        self.assertEqual(states[self.state.STATE_DIR / "local.json"]["local_tracks"][0]["path"], str(new))

    def test_slow_matches_require_a_full_title_and_matching_primary_credit(self):
        query = importlib.import_module("beets_query")
        alternate_mix = {**self.library_track, "artist": "Artist", "title": "Title (Live)", "album": "Album"}
        similar_artist = {**self.library_track, "artist": "Artist Trio", "title": "Title", "album": "Album"}
        credit = {**self.library_track, "artist": "Artist, Guest", "title": "TITLE", "album": "Album"}

        query.beet_list.return_value = [alternate_mix, similar_artist]
        result = self.run_sync("--library-only")
        self.assertEqual(result["resolved"], [])
        self.assertEqual([track["spotify_track_id"] for track in result["missing"]], ["track-id"])
        self.assertEqual(query.find_track(self.library, "Artist", "Title", "Album"), [])

        query.beet_list.return_value = [alternate_mix, similar_artist, credit]
        result = self.run_sync("--library-only")
        self.assertEqual(result["missing"], [])
        self.assertEqual([track["path"] for track in result["resolved"]], [self.library_track["path"]])

    def test_cli_busy_exit_leaves_the_running_reconciliation_alone(self):
        with self.state.reconciliation_lock():
            with self.assertRaisesRegex(SystemExit, "Another playlist reconciliation is running"):
                self.run_sync()
        self.fetch.assert_not_called()
        self.download.assert_not_called()
        self.assertIsNone(self.state.load_playlist_state("playlist-id"))
        self.assertFalse((self.playlist_dir / "playlist.m3u8").exists())

        self.add_library_track()
        self.assertEqual(self.run_sync()["missing"], [])

    def test_failed_state_write_preserves_the_previous_snapshot(self):
        original = {"snapshot_id": "previous"}
        self.state.save_playlist_state("playlist-id", original)
        with self.assertRaises(TypeError):
            self.state.save_playlist_state("playlist-id", {"snapshot_id": object()})
        self.assertEqual(self.state.load_playlist_state("playlist-id"), original)
        self.assertEqual(len(list(self.state.STATE_DIR.iterdir())), 1)

    def test_run_status_records_progress_then_counts_for_incomplete_run(self):
        def read_during_run(_playlist_id):
            running = self.state.load_run_status("playlist-id")
            self.assertEqual(running["status"], "running")
            self.assertIsNone(running["finished_at"])
            self.assertIsNone(running["resolved"])
            return [SPOTIFY_ITEM]

        self.fetch.side_effect = read_during_run

        self.run_sync("--library-only")

        completed = self.state.load_run_status("playlist-id")
        self.assertEqual(completed["status"], "completed")
        self.assertEqual((completed["resolved"], completed["missing"]), (0, 1))
        self.assertLessEqual(completed["started_at"], completed["finished_at"])
        self.assertTrue(completed["library_only"])
        self.assertFalse(completed["dry_run"])
        self.assertIsNone(completed["error"])

    def test_run_status_records_http_failure_without_its_raw_message(self):
        response = Response()
        response.status_code = 429
        error = HTTPError("private request details", response=response)

        with patch.object(self.spotify_playlists, "get_playlist", side_effect=error):
            with self.assertRaises(HTTPError) as raised:
                self.run_sync()

        self.assertIs(raised.exception, error)
        status = self.state.load_run_status("playlist-id")
        self.assertEqual(status["status"], "failed")
        self.assertEqual(status["error"], {"type": "HTTPError", "http_status": 429})
        self.assertIsNone(status["resolved"])
        self.assertIsNone(status["missing"])
        self.assertIsNotNone(status["finished_at"])
        self.assertIsNone(self.state.load_playlist_state("playlist-id"))

    def test_orphaned_run_is_interrupted_and_stays_interrupted_during_next_run(self):
        with self.state.reconciliation_lock():
            self.state.start_run_status("previous-playlist", dry_run=False, library_only=False)
            self.assertEqual(self.state.load_run_status("previous-playlist")["status"], "running")

        self.assertEqual(self.state.load_run_status("previous-playlist")["status"], "interrupted")

        def read_during_run(_playlist_id):
            status = self.state.load_run_status("previous-playlist")
            self.assertEqual(status["status"], "interrupted")
            self.assertIsNone(status["finished_at"])
            return [SPOTIFY_ITEM]

        self.fetch.side_effect = read_during_run
        self.run_sync("--library-only")

    def test_full_metadata_refresh_fetches_items_for_an_unchanged_snapshot(self):
        self.state.save_playlist_state("playlist-id", {"snapshot_id": "current", "tracks": [TRACK]})
        self.add_library_track()
        image = "https://image-cdn-fa.spotifycdn.com/image/new-cover"
        metadata = {
            "id": "playlist-id", "name": "Renamed playlist", "snapshot_id": "current",
            "tracks": {"total": 51}, "images": [{"url": image}],
        }

        with (
            patch.object(self.spotify_playlists, "get_playlist", return_value=metadata),
            patch("playlist_cover_cache.download_cover", return_value=b"\xff\xd8\xfftest-cover") as download,
            redirect_stdout(StringIO()),
        ):
            self.sync.sync_playlist(
                "playlist-id", "playlist.m3u8", refresh=True, snapshot_only=True, library_only=True,
            )

        result = self.state.load_playlist_state("playlist-id")
        self.fetch.assert_called_once_with("playlist-id")
        self.assertEqual(result["name"], "Renamed playlist")
        self.assertEqual(result["spotify_track_total"], 51)
        self.assertEqual(result["spotify_artwork"]["url"], image)
        self.assertEqual((self.playlist_dir / "playlist.jpg").read_bytes(), b"\xff\xd8\xfftest-cover")
        download.assert_called_once_with(image)
        self.assertEqual(result["missing"], [])
        self.lyrics.assert_not_called()
        self.download.assert_not_called()

    def test_complete_run_confirms_legacy_cached_snapshot(self):
        self.state.save_playlist_state("playlist-id", {"snapshot_id": "current", "tracks": [TRACK]})
        self.add_library_track()

        result = self.run_sync()

        self.fetch.assert_not_called()
        self.assertEqual(result["last_reconciled_snapshot_id"], "current")
        self.assertEqual(result["missing"], [])
        playlist = self.playlist_dir / "playlist.m3u8"
        self.assertEqual(playlist.read_text(encoding="utf-8").splitlines(), [
            "#EXTM3U",
            "# Generated by BeetList",
            "# Source playlist ID: playlist-id",
            "# Source playlist URL: https://open.spotify.com/playlist/playlist-id",
            "../media/track.flac",
        ])

    def test_reconciliation_exports_and_updates_cover_beside_m3u8(self):
        self.cover_dir.mkdir()
        source = self.cover_dir / "playlist-id.jpg"
        source.write_bytes(b"\xff\xd8\xff\xe0first")
        self.add_library_track()
        self.run_sync("--library-only")
        cover = self.playlist_dir / "playlist.jpg"
        self.assertEqual(cover.read_bytes(), source.read_bytes())

        source.write_bytes(b"\xff\xd8\xff\xe0replacement")
        self.run_sync("--library-only")
        self.assertEqual(cover.read_bytes(), source.read_bytes())
        source.unlink()
        self.run_sync("--library-only")
        self.assertEqual(cover.read_bytes(), b"\xff\xd8\xff\xe0replacement")

    def test_playlist_cover_is_recorded_and_retained_by_cached_reconciliation(self):
        image = "https://mosaic.scdn.co/640/fixture"
        meta = {"id": "playlist-id", "name": "Playlist", "snapshot_id": "current",
                "images": [{"url": image}]}
        self.add_library_track()
        with (
            patch.object(self.spotify_playlists, "get_playlist", return_value=meta),
            patch("playlist_cover_cache.download_cover", return_value=b"\xff\xd8\xffmosaic"),
        ):
            saved = self.run_sync("--library-only")
        self.assertEqual(saved["spotify_artwork"]["url"], image)
        self.assertEqual((self.playlist_dir / "playlist.jpg").read_bytes(), b"\xff\xd8\xffmosaic")

        with patch.object(self.spotify_playlists, "get_playlist", side_effect=AssertionError("Unexpected Spotify call")):
            with redirect_stdout(StringIO()):
                self.sync.sync_playlist("playlist-id", "playlist.m3u8", cached_only=True)
        self.assertEqual(self.state.load_playlist_state("playlist-id")["spotify_artwork"], saved["spotify_artwork"])

    def test_partial_run_keeps_previous_confirmation_and_retries_cached_snapshot_when_due(self):
        self.state.save_playlist_state("playlist-id", {
            "snapshot_id": "previous",
            "last_reconciled_snapshot_id": "previous",
            "failures": {"track-id": {"count": 2}},
        })
        clock = importlib.import_module("failure_backoff")
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.download.side_effect = [
            RuntimeError("fake download failure"),
            [Path("downloaded.flac")],
        ]
        self.import_downloads.side_effect = lambda _files: self.add_library_track()

        with patch.object(clock, "now_utc", return_value=now) as time:
            partial = self.run_sync()
            self.assertEqual(partial["snapshot_id"], "current")
            self.assertEqual(partial["last_reconciled_snapshot_id"], "previous")
            self.assertEqual(partial["missing"][0]["spotify_track_id"], "track-id")
            self.assertEqual(partial["failures"]["track-id"]["count"], 3)

            waiting = self.run_sync()
            self.download.assert_called_once_with("track-id", duration_ms=None, on_attempt=ANY, provider_outcomes=ANY)
            self.assertEqual(waiting["missing"], partial["missing"])
            self.assertEqual(waiting["failures"], partial["failures"])
            self.assertEqual(waiting["last_reconciled_snapshot_id"], "previous")

            time.return_value = now + timedelta(days=7)
            completed = self.run_sync()

        self.fetch.assert_called_once_with("playlist-id")
        self.assertEqual(self.download.call_count, 2)
        self.assertEqual(completed["last_reconciled_snapshot_id"], "current")
        self.assertEqual(completed["missing"], [])
        self.assertEqual(completed["failures"], {})

    def test_queued_download_bypasses_the_saved_retry_window(self):
        jobs = importlib.import_module("audio_jobs")
        root = self.playlist_dir.parent
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Playlist, playlist_id: playlist-id, m3u_name: playlist.m3u8}]")
        requests = root / "requests"
        requests.mkdir()
        state = self.run_sync("--library-only")
        state["failures"] = {"track-id": {"count": 3, "next_retry_after": "2099-01-01T00:00:00+00:00"}}
        self.state.save_playlist_state("playlist-id", state)
        self.download.return_value = [Path("downloaded.flac")]
        self.import_downloads.side_effect = lambda _files: self.add_library_track()
        marker = requests / "download-playlist-id"
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(self.spotify_playlists, "get_playlist", side_effect=AssertionError("unexpected Spotify request")),
            redirect_stdout(StringIO()),
        ):
            jobs.run_audio_jobs(config, automatic=True, stage_upgrades=False)
            self.download.assert_not_called()
            self.download.side_effect = RuntimeError("No matching download.")
            marker.touch()
            jobs.run_audio_jobs(config, automatic=False, stage_upgrades=False)
            failure = self.state.load_playlist_state("playlist-id")["failures"]["track-id"]
            self.assertEqual(failure["count"], 4)
            backoff = importlib.import_module("failure_backoff")
            self.assertEqual(
                (backoff.parse_iso(failure["next_retry_after"]) - backoff.parse_iso(failure["last_attempt"])).days, 7,
            )
            jobs.run_audio_jobs(config, automatic=True, stage_upgrades=False)
            self.download.assert_called_once()

            self.download.side_effect = None
            marker.touch()
            jobs.run_audio_jobs(config, automatic=False, stage_upgrades=False)

        self.assertEqual(self.download.call_count, 2)
        self.assertFalse(marker.exists())
        self.assertEqual(self.state.load_playlist_state("playlist-id")["missing"], [])
        self.assertEqual(self.state.load_playlist_state("playlist-id")["failures"], {})

    def test_download_rematches_other_enabled_playlists_from_saved_tracks(self):
        jobs = importlib.import_module("audio_jobs")
        root = self.playlist_dir.parent
        config = root / "playlists.yaml"
        config.write_text("""playlists:
  - {name: Primary, playlist_id: playlist-id, m3u_name: playlist.m3u8}
  - {name: Library, playlist_id: library, m3u_name: library.m3u8, library_only: true}
  - {name: Cooling, playlist_id: cooling, m3u_name: cooling.m3u8}
  - {name: Disabled, playlist_id: disabled-playlist, m3u_name: off.m3u8, enabled: false}
""")
        baseline = self.run_sync("--library-only")
        for identifier in ("library", "cooling", "disabled-playlist"):
            self.state.save_playlist_state(identifier, {
                **baseline, "playlist_id": identifier, "library_only": identifier == "library",
                "failures": {"track-id": {"count": 3, "next_retry_after": "2099-01-01T00:00:00+00:00"}},
            })
        requests = root / "requests"
        requests.mkdir()
        (requests / "download-playlist-id").touch()
        self.download.return_value = [Path("downloaded.flac")]
        self.import_downloads.side_effect = lambda _files: self.add_library_track()

        def reconcile(playlist_id, *args, **kwargs):
            if playlist_id == "cooling":
                raise jobs.ReconciliationBusy()
            self.sync.sync_playlist(playlist_id, *args, **kwargs)

        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(self.spotify_playlists, "get_playlist", side_effect=AssertionError("unexpected Spotify request")),
            patch.object(jobs, "publish_audio_quality"),
            redirect_stdout(StringIO()),
        ):
            with patch.object(jobs, "sync_playlist", side_effect=reconcile):
                jobs.run_audio_jobs(config, automatic=False, stage_upgrades=False)
            self.assertEqual(self.state.load_playlist_state("library")["missing"], [])
            self.assertTrue(self.state.load_playlist_state("cooling")["missing"])
            jobs.run_audio_jobs(config, automatic=True, stage_upgrades=False)

        self.download.assert_called_once()
        for identifier, library_only in (("library", True), ("cooling", False)):
            saved = self.state.load_playlist_state(identifier)
            self.assertEqual(saved["missing"], [])
            self.assertEqual(saved["failures"], {})
            self.assertEqual(saved["library_only"], library_only)
            self.assertIn("../media/track.flac", (self.playlist_dir / f"{identifier}.m3u8").read_text())
        self.assertTrue(self.state.load_playlist_state("disabled-playlist")["missing"])
        self.assertFalse((self.playlist_dir / "off.m3u8").exists())

    def test_manual_download_survives_contention_and_shutdown_without_losing_a_new_request(self):
        jobs = importlib.import_module("audio_jobs")
        requests = self.playlist_dir.parent / "requests"
        requests.mkdir()
        config = self.playlist_dir.parent / "playlists.yaml"
        config.write_text("playlists: [{name: Playlist, playlist_id: playlist-id, m3u_name: playlist.m3u8}]")
        marker = requests / "download-playlist-id"
        claimed = importlib.import_module("snapshot_requests").claimed_request_file(marker)
        marker.touch()

        def run():
            jobs.run_audio_jobs(config, automatic=False, stage_upgrades=False)

        def request_again(*args, **kwargs):
            self.assertTrue(claimed.is_file())
            self.assertFalse(marker.exists())
            with self.assertRaises(jobs.ReconciliationBusy), jobs.claim_audio_request(marker):
                self.fail("A concurrent job claimed the same request")
            marker.touch()
            return False

        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(jobs, "download_missing", side_effect=jobs.ReconciliationBusy) as download,
        ):
            run()
            self.assertTrue(claimed.is_file())
            self.assertFalse(marker.exists())
            download.side_effect = KeyboardInterrupt
            with self.assertRaises(KeyboardInterrupt):
                run()
            self.assertTrue(claimed.is_file())
            download.side_effect = request_again
            run()
            self.assertFalse(claimed.exists())
            self.assertTrue(marker.is_file())
            download.side_effect = None
            download.return_value = False
            run()
            self.assertEqual(download.call_count, 4)
            self.assertTrue(all(call.kwargs["manual"] for call in download.call_args_list))
            self.assertFalse(claimed.exists())
            self.assertFalse(marker.exists())

    def test_snapshot_capture_and_cached_download_are_independent(self):
        with redirect_stdout(StringIO()):
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", snapshot_only=True)
        self.download.assert_not_called()
        self.assertEqual(self.state.load_run_status("playlist-id")["operation"], "spotify_reconciliation")
        self.assertEqual(len(self.state.load_playlist_state("playlist-id")["missing"]), 1)

        self.download.return_value = [Path("downloaded.flac")]
        self.import_downloads.side_effect = lambda _files: self.add_library_track()
        with patch.object(self.spotify_playlists, "get_playlist", side_effect=AssertionError("unexpected Spotify request")):
            with redirect_stdout(StringIO()):
                self.sync.sync_playlist("playlist-id", "playlist.m3u8", cached_only=True)

        self.fetch.assert_called_once()
        self.download.assert_called_once()
        self.assertEqual(self.state.load_run_status("playlist-id")["operation"], "missing_downloads")
        self.assertEqual(self.state.load_playlist_state("playlist-id")["missing"], [])

    def test_zero_exit_with_no_audio_records_failure_without_import(self):
        downloader = importlib.import_module("spotiflac_download")
        self.download.side_effect = self.real_download

        with TemporaryDirectory() as directory:
            with patch.object(downloader, "HOST_DOWNLOAD_DIR", Path(directory)):
                with patch.object(downloader.subprocess, "run") as run:
                    result = self.run_sync()

        run.assert_called_once()
        self.import_downloads.assert_not_called()
        self.assertEqual(result["missing"][0]["spotify_track_id"], "track-id")
        failure = result["failures"]["track-id"]
        self.assertEqual(failure["count"], 1)
        self.assertIn("no new non-empty audio files", failure["last_error"])

    def test_retag_failure_stays_missing_while_tagged_download_is_imported(self):
        second = {"item": {**SPOTIFY_ITEM["item"], "id": "second-id", "name": "Second"}}
        self.fetch.return_value = [SPOTIFY_ITEM, second]
        untagged = Path("untagged.flac")
        tagged = Path("tagged.flac")
        self.download.side_effect = [[untagged], [tagged]]
        self.tag.side_effect = [OSError("could not write tags"), None]

        def import_tagged(_files):
            self.library["items"].append(self.library_track)
            self.library["by_spotify_track_id"]["second-id"] = [self.library_track]

        self.import_downloads.side_effect = import_tagged
        result = self.run_sync()

        self.import_downloads.assert_called_once_with([tagged])
        self.assertEqual([track["spotify_track_id"] for track in result["resolved"]], ["second-id"])
        self.assertEqual([track["spotify_track_id"] for track in result["missing"]], ["track-id"])
        self.assertIn("could not write tags", result["failures"]["track-id"]["last_error"])
        self.assertIsNone(result["last_reconciled_snapshot_id"])

    def test_automatic_ytptube_fallback_imports_opus_with_upgrade_flag(self):
        from fallback_settings import FallbackSettings

        connector = importlib.import_module("ytptube_fallback")
        root = self.playlist_dir.parent
        source = "https://www.youtube.com/watch?v=abcdefghijk"
        key = root / "api-key"
        key.write_text("fixture-key", encoding="utf-8")
        self.fetch.return_value = [{"item": {**SPOTIFY_ITEM["item"], "id": "trackid", "duration_ms": 4500}}]
        def unavailable(*args, provider_outcomes, **kwargs):
            provider_outcomes.append({"provider": "ext:qobuz-web", "outcome": "unavailable"})
            raise RuntimeError("Lossless unavailable")

        self.download.side_effect = unavailable
        job = {
            "_id": "fixture-job", "status": "finished", "filename": "fixture.opus",
            "folder": "beetlist", "preset": "beetlist-opus", "url": source,
        }
        queued = []
        phases = []

        def send(session, method, url, **kwargs):
            self.assertEqual(session.headers["Authorization"], "Bearer fixture-key")
            reply = MagicMock()
            reply.__enter__.return_value = reply
            if method == "POST":
                active = self.state.load_run_status("playlist-id")["download"]
                self.assertEqual(active["phase"], "waiting")
                self.assertEqual(active["provider"], "YTPTube")
                self.assertIsNone(active["progress"])
                phases.append(active["phase"])
                queued.append(kwargs["json"])
                reply.json.return_value = [{"status": True}]
            elif url.endswith("/api/yt-dlp/url/info"):
                self.assertIn(kwargs["params"]["url"], ["ytsearch8:Artist Title", "ytsearch8:Title Album"])
                reply.json.return_value = {"entries": [{"id": "abcdefghijk", "title": "Artist - Title", "duration": 0.06}]}
            elif url.endswith("/api/history/"):
                is_done = kwargs["params"]["type"] == "done"
                reply.json.return_value = {"items": [job] if is_done and queued else []}
            elif url.endswith("/api/history/fixture-job"):
                reply.json.return_value = job
            else:
                self.assertTrue(url.endswith("/api/download/beetlist/fixture.opus"))
                active = self.state.load_run_status("playlist-id")["download"]
                self.assertEqual(active["phase"], "receiving")
                reply.headers = {"Content-Length": str(len(SILENCE_OPUS))}

                def chunks():
                    yield SILENCE_OPUS
                    active = self.state.load_run_status("playlist-id")["download"]
                    self.assertEqual(active["phase"], "receiving")
                    self.assertEqual(active["progress"]["bytes_downloaded"], len(SILENCE_OPUS))
                    self.assertEqual(active["progress"]["total_bytes"], len(SILENCE_OPUS))
                    phases.append(active["phase"])

                reply.iter_content.return_value = chunks()
            return reply

        def import_opus(files):
            active = self.state.load_run_status("playlist-id")["download"]
            self.assertEqual(active, {
                "phase": "importing", "count": 1, "title": "Title", "artists": ["Artist"],
            })
            phases.append(active["phase"])
            [audio] = files
            tags = OggOpus(audio)
            history = importlib.import_module("download_history")
            [attempt] = history.download_history_response()[1]["attempts"]
            self.assertEqual((attempt["kind"], attempt["status"], attempt["track_id"]), ("missing", "downloaded", "trackid"))
            self.assertEqual(attempt["providers"], [
                {"provider": "ext:qobuz-web", "outcome": "unavailable"},
                {"provider": "ytptube:bandcamp", "outcome": "no_search_match"},
                {"provider": "ytptube:soundcloud", "outcome": "no_search_match"},
                {"provider": "ytptube", "outcome": "downloaded", "embedded_artwork": "none"},
            ])
            self.assertEqual(tags["spotify_track_id"], ["trackid"])
            self.assertEqual(tags["BEETLIST_DOWNLOAD_SOURCE"], ["ytptube"])
            self.assertEqual(tags["BEETLIST_SOURCE_URL"], [source])
            self.assertEqual(tags["BEETLIST_UPGRADE_NEEDED"], ["1"])
            destination = root / "media" / audio.name
            destination.parent.mkdir(exist_ok=True)
            destination.write_bytes(audio.read_bytes())
            self.library_track["path"] = str(destination)
            self.library["items"].append(self.library_track)
            self.library["by_spotify_track_id"]["trackid"] = [self.library_track]

        self.import_downloads.side_effect = import_opus
        with (
            patch.dict(os.environ, {
                "BEETLIST_YTPTUBE_URL": "http://ytptube.invalid",
                "BEETLIST_YTPTUBE_API_KEY_FILE": str(key),
            }),
            patch.object(connector, "DOWNLOAD_DIR", root / "downloads"),
            patch.object(self.sources, "load_fallback_settings", return_value=FallbackSettings(auto_import=True)),
            patch.object(connector, "discover_bandcamp_source", return_value=None),
            patch.object(connector, "discover_soundcloud_source", return_value=None),
            patch.object(connector, "request", side_effect=send),
        ):
            self.assertEqual(self.run_sync("--library-only")["missing"][0]["spotify_track_id"], "trackid")
            self.assertEqual(queued, [])
            result = self.run_sync()
            self.run_sync()

        self.assertEqual(phases, ["waiting", "receiving", "importing"])
        self.assertIsNone(self.state.load_run_status("playlist-id")["download"])
        self.assertEqual(len(queued), 1)
        history = importlib.import_module("download_history")
        [attempt] = history.download_history_response()[1]["attempts"]
        self.assertEqual(attempt["status"], "downloaded")
        [completed] = history.successful_audio_response()[1]["entries"]
        self.assertEqual(completed["kind"], "missing")
        self.assertEqual(completed["providers"], ["ytptube"])
        self.assertEqual(completed["title"], SPOTIFY_ITEM["item"]["name"])
        self.download.assert_called_once()
        self.import_downloads.assert_called_once()
        self.assertEqual(result["missing"], [])
        self.assertEqual(result["resolved"][0]["spotify_track_id"], "trackid")
        self.assertEqual(result["failures"], {})

    def all_paused(self, until):
        cooldowns = importlib.import_module("provider_cooldowns")

        def download(*_args, provider_outcomes, **_kwargs):
            provider_outcomes += [
                {"provider": provider, "outcome": "provider_cooldown", "cooldown_seconds": 600}
                for provider in ("ext:tidal-web", "ext:qobuz-web")
            ]
            raise cooldowns.ProvidersPaused(until)
        return download

    def test_a_paused_provider_keeps_the_wait_short(self):
        backoff = importlib.import_module("failure_backoff")
        for outcome in ("provider_cooldown", "verification_paused", "verification_failed"):
            rows = [{"provider": "ext:tidal-web", "outcome": outcome, "cooldown_seconds": 5400},
                    {"provider": "ext:deezer", "outcome": "not_found"}]
            self.assertEqual(backoff.temporary_provider_retry(rows, {}), (1, timedelta(minutes=90)))
            rows[1]["outcome"] = "downloaded"
            self.assertIsNone(backoff.temporary_provider_retry(rows, {}))

    def test_a_track_without_a_lossy_match_waits_for_the_first_provider(self):
        until = datetime.now(timezone.utc) + timedelta(minutes=10)
        state = self.run_sync("--library-only")
        state["failures"] = {"track-id": {"count": 2, "provider_failures": 3}}
        history = importlib.import_module("download_history")
        settings = importlib.import_module("fallback_settings").FallbackSettings
        self.download.side_effect = self.all_paused(until)
        for name, options in (("no match", settings()), ("search off", settings(search_enabled=False))):
            with self.subTest(name):
                self.state.save_playlist_state("playlist-id", state)
                with (
                    patch.object(self.sources, "load_fallback_settings", return_value=options),
                    patch.dict(os.environ, YTPTUBE),
                    patch.object(self.sync, "download_discovered_fallback", return_value=None) as search,
                ):
                    failed = self.run_sync()["failures"]["track-id"]
                self.assertEqual(search.called, options.search_enabled)
                self.assertEqual((failed["count"], failed["provider_failures"]), (2, 3))
                self.assertEqual(failed["next_retry_after"], until.isoformat())
                self.assertEqual(history.download_history_response()[1]["attempts"], [])

    def test_missing_track_searches_back_off_while_providers_stay_paused(self):
        backoff = importlib.import_module("failure_backoff")
        start = datetime.now(timezone.utc)
        self.run_sync("--library-only")
        self.download.side_effect = self.all_paused(start)
        for name, result in (("no match", {"return_value": None}), ("error", {"side_effect": RuntimeError("Unreachable")})):
            with (
                self.subTest(name),
                patch.dict(os.environ, YTPTUBE),
                patch.object(self.sync, "download_discovered_fallback", **result) as search,
            ):
                state = self.state.load_playlist_state("playlist-id")
                self.state.save_playlist_state("playlist-id", {**state, "failures": {}})
                for minutes, manual, searches in ((0, False, 1), (20, False, 1), (31, False, 2), (80, False, 2),
                                                  (92, False, 3), (93, True, 4)):
                    with (
                        patch.object(backoff, "now_utc", return_value=start + timedelta(minutes=minutes)),
                        redirect_stdout(StringIO()),
                    ):
                        self.sync.sync_playlist("playlist-id", "playlist.m3u8", cached_only=True, bypass_retry=manual)
                    failed = self.state.load_playlist_state("playlist-id")["failures"]["track-id"]
                    self.assertEqual(search.call_count, searches, minutes)
                    self.assertEqual(failed["next_retry_after"], start.isoformat())

    def test_missing_tracks_use_ytptube_while_every_provider_is_paused(self):
        reviews = importlib.import_module("fallback_reviews")
        upgrades = importlib.import_module("lossless_upgrades")
        settings = importlib.import_module("fallback_settings").FallbackSettings
        track_id = "1" + "a" * 21
        root = self.playlist_dir.parent
        self.fetch.return_value = [{"item": {**SPOTIFY_ITEM["item"], "id": track_id}}]
        self.download.side_effect = self.all_paused(datetime.now(timezone.utc) + timedelta(minutes=10))
        config = root / "playlists.yaml"
        config.write_text("playlists:\n  - name: playlist\n    playlist_id: playlist-id\n    m3u_name: playlist.m3u8\n")
        requests = root / "requests"
        requests.mkdir()
        retry = root / "upgrade-state" / "lossless-upgrades" / track_id / "retry.json"

        def import_candidate(files):
            self.library["items"].append(self.library_track)
            self.library["by_spotify_track_id"][track_id] = [self.library_track]

        self.import_downloads.side_effect = import_candidate
        for auto_import in (True, False):
            with (
                self.subTest(auto_import=auto_import),
                patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests), "BEETLIST_STAGE_LOSSLESS_UPGRADES": "1"}),
                patch.object(reviews, "DOWNLOAD_DIR", root / "downloads"),
                patch.object(upgrades, "STATE_ROOT", root / "upgrade-state"),
                patch.object(self.sources, "load_fallback_settings", return_value=settings(auto_import=auto_import)),
                patch.dict(os.environ, YTPTUBE),
                patch.object(self.sync, "download_discovered_fallback") as search,
            ):
                self.library["items"].clear()
                self.library["by_spotify_track_id"].clear()
                retry.unlink(missing_ok=True)
                audio = root / "incoming.opus"
                audio.write_bytes(SILENCE_OPUS)
                search.return_value = (audio, "https://artist.bandcamp.com/track/title")
                self.sync.sync_playlist("playlist-id", "playlist.m3u8", bypass_retry=True, config_file=config)
                if not auto_import:
                    self.assertFalse(retry.exists())
                    self.assertTrue(reviews.queue_decision(config, track_id, "approve"))
                    self.sync.sync_playlist("playlist-id", "playlist.m3u8", cached_only=True, config_file=config)
                self.assertEqual(self.state.load_playlist_state("playlist-id")["missing"], [])
                self.assertEqual(json.loads(retry.read_text())["status"], "queued")

    def test_an_ordinary_fallback_is_not_queued_ahead_of_other_upgrades(self):
        upgrades = importlib.import_module("lossless_upgrades")
        settings = importlib.import_module("fallback_settings").FallbackSettings
        root = self.playlist_dir.parent
        track_id = "1" + "a" * 21
        self.fetch.return_value = [{"item": {**SPOTIFY_ITEM["item"], "id": track_id}}]

        def unavailable(*_args, provider_outcomes, **_kwargs):
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "not_found"})
            raise RuntimeError("Not found")

        self.download.side_effect = unavailable
        audio = root / "incoming.opus"
        audio.write_bytes(SILENCE_OPUS)
        self.import_downloads.side_effect = lambda _files: self.library["by_spotify_track_id"].update(
            {track_id: [self.library_track]})
        with (
            patch.object(upgrades, "STATE_ROOT", root / "upgrade-state"),
            patch.object(self.sources, "load_fallback_settings", return_value=settings(auto_import=True)),
            patch.dict(os.environ, YTPTUBE),
            patch.object(self.sync, "download_discovered_fallback", return_value=(audio, "https://artist.bandcamp.com/track/title")),
        ):
            self.assertEqual(self.run_sync()["missing"], [])
        self.assertFalse((root / "upgrade-state").exists())

    def test_provider_outage_does_not_count_as_missing_track_failure(self):
        backoff = importlib.import_module("failure_backoff")
        first = datetime(2026, 12, 20, tzinfo=timezone.utc)
        state = self.run_sync("--library-only")
        state["failures"] = {"track-id": {"count": 2}}
        self.state.save_playlist_state("playlist-id", state)

        def temporary_failure(*_args, provider_outcomes, **_kwargs):
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "provider_cooldown", "cooldown_seconds": 60})
            raise RuntimeError("Provider unavailable")

        def missing_recording(*_args, provider_outcomes, **_kwargs):
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "not_found"})
            raise RuntimeError("Track not found")

        self.download.side_effect = temporary_failure
        with patch.object(backoff, "now_utc", return_value=first):
            state = self.run_sync()
        failed = state["failures"]["track-id"]
        self.assertEqual(failed["count"], 2)
        self.assertEqual(failed["provider_failures"], 1)
        self.assertEqual(failed["next_retry_after"], (first + timedelta(minutes=30)).isoformat())

        second = first + timedelta(minutes=30)
        self.download.side_effect = missing_recording
        with patch.object(backoff, "now_utc", return_value=second):
            state = self.run_sync()
        failed = state["failures"]["track-id"]
        self.assertEqual(failed["count"], 3)
        self.assertNotIn("provider_failures", failed)
        self.assertEqual(failed["next_retry_after"], (second + timedelta(days=7)).isoformat())

    def test_a_shorter_limit_applies_to_waiting_tracks(self):
        backoff = importlib.import_module("failure_backoff")
        failed, saved = "2026-12-20T12:00:00+00:00", "2026-12-27T12:00:00+00:00"
        limit = timedelta(days=2)
        soon, late = datetime(2026, 12, 22, 12, tzinfo=timezone.utc), datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
        self.assertEqual(backoff.retry_time(failed, saved, limit), soon)
        self.assertEqual(backoff.retry_time(failed, saved, timedelta(days=30)), late)
        self.assertEqual(backoff.retry_time(None, saved, limit), late)
        self.assertIsNone(backoff.retry_time(failed, None, limit))
        self.assertIsNone(backoff.retry_time(failed, "later", limit))

        failures = {"track-id": {"count": 3, "last_attempt": failed, "next_retry_after": saved}}
        track = {"spotify_track_id": "track-id"}
        with patch.object(backoff, "now_utc", return_value=soon):
            self.assertTrue(backoff.should_retry(track, failures, limit))
            self.assertFalse(backoff.should_retry(track, failures))
            # The limit is about failures. A pause runs from now, however old the last failure is.
            backoff.wait_for_provider(track, failures, late)
            self.assertFalse(backoff.should_retry(track, failures, limit))
            backoff.register_failure(track, failures, "Not found", limit=limit)
        with patch.object(backoff, "now_utc", return_value=soon + limit):
            self.assertTrue(backoff.should_retry(track, failures, limit))

    def test_doubling_stops_at_the_longest_wait(self):
        backoff = importlib.import_module("failure_backoff")
        rows = [{"provider": "ext:deezer", "outcome": "timed_out"}]
        self.assertEqual(backoff.temporary_provider_retry(rows, {"provider_failures": 9}, timedelta(days=2)),
                         (10, timedelta(days=2)))
        # Repeated outages can reach the longest limit that can be chosen.
        self.assertEqual(backoff.temporary_provider_retry(rows, {"provider_failures": 50}, timedelta(days=90))[1],
                         timedelta(days=90))

    def test_the_third_failure_waits_for_the_saved_limit(self):
        config = self.use_retry_limit(3)
        state = self.run_sync("--library-only")
        state["failures"] = {"track-id": {"count": 2}}
        self.state.save_playlist_state("playlist-id", state)
        self.download.side_effect = RuntimeError("Not found")
        backoff = importlib.import_module("failure_backoff")
        with redirect_stdout(StringIO()):
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", cached_only=True, config_file=config)
            failed = self.state.load_playlist_state("playlist-id")["failures"]["track-id"]
            wait = backoff.parse_iso(failed["next_retry_after"]) - backoff.parse_iso(failed["last_attempt"])
            self.assertEqual(wait, timedelta(days=3))
            # Lowering the limit frees the track in the scheduled pass.
            failed["last_attempt"] = (datetime.now(timezone.utc) - timedelta(days=1, minutes=1)).isoformat()
            state = self.state.load_playlist_state("playlist-id")
            state["failures"]["track-id"] = failed
            self.state.save_playlist_state("playlist-id", state)
            jobs = importlib.import_module("audio_jobs")
            jobs.run_audio_jobs(config, automatic=True, stage_upgrades=False)
            self.download.assert_called_once()
            self.use_retry_limit(1)
            jobs.run_audio_jobs(config, automatic=True, stage_upgrades=False)
        self.assertEqual(self.download.call_count, 2)

    def use_retry_limit(self, days):
        audio_settings = importlib.import_module("audio_settings")
        config_module = importlib.import_module("playlist_config")
        source = self.playlist_dir.parent / "playlists.yaml"
        database = source.with_suffix(".sqlite3")
        if not database.exists():
            source.write_text("playlists: [{name: Playlist, playlist_id: playlist-id, m3u_name: playlist.m3u8}]")
            config_module.import_playlist_settings(source, database)
        audio_settings.save_audio_settings(database, {
            "interval_seconds": 1800, "download_history_limit": 100, "replacement_history_limit": 10,
            "retry_limit_days": days,
        })
        return database

    def test_a_provider_timeout_is_retried_soon_even_when_other_providers_answered(self):
        with patch.object(sys, "path", [str(APP_DIR), *sys.path]):
            from failure_backoff import temporary_provider_retry

        answered = [{"provider": "ext:tidal-web", "outcome": "not_found"},
                    {"provider": "ext:qobuz-web", "outcome": "http_error", "http_status": 403}]
        timed_out = {"provider": "ext:deezer", "outcome": "timed_out"}
        self.assertIsNone(temporary_provider_retry(answered, {}))
        self.assertEqual(temporary_provider_retry([*answered, timed_out], {}), (1, timedelta(minutes=30)))
        self.assertEqual(temporary_provider_retry([*answered, timed_out], {"provider_failures": 2}),
                         (3, timedelta(hours=2)))

    def test_new_snapshot_prioritizes_only_new_missing_tracks(self):
        old = self.run_sync("--library-only")
        retry_at = (datetime.now(timezone.utc) + timedelta(days=2)).isoformat()
        old["failures"] = {"track-id": {"attempts": 3, "next_retry_after": retry_at}}
        self.state.save_playlist_state("playlist-id", old)
        new_track = {"item": {**SPOTIFY_ITEM["item"], "id": "new-track", "name": "New"}}
        self.fetch.return_value = [SPOTIFY_ITEM, new_track]
        self.spotify_playlists.get_playlist.return_value["snapshot_id"] = "changed"
        self.sync.sync_playlist("playlist-id", "playlist.m3u8", snapshot_only=True, library_only=True)
        self.download.assert_not_called()
        self.assertEqual(self.state.load_playlist_state("playlist-id")["new_missing_downloads"], ["new-track"])

        audio_jobs = importlib.import_module("audio_jobs")
        config = self.playlist_dir.parent / "playlists.yaml"
        config.write_text("playlists: [{name: Playlist, playlist_id: playlist-id, m3u_name: playlist.m3u8}]")
        self.download.side_effect = RuntimeError("Unavailable")
        with redirect_stdout(StringIO()):
            audio_jobs.run_audio_jobs(config, automatic=False, stage_upgrades=False)

        self.download.assert_called_once()
        self.assertIn("new-track", str(self.download.call_args))
        state = self.state.load_playlist_state("playlist-id")
        self.assertEqual(state["failures"]["track-id"]["next_retry_after"], retry_at)
        self.assertNotIn("new_missing_downloads", state)

    def test_the_first_check_of_a_synced_playlist_queues_everything_it_misses(self):
        self.assertIsNone(self.state.load_playlist_state("playlist-id"))
        self.sync.sync_playlist("playlist-id", "playlist.m3u8", snapshot_only=True, library_only=True)
        self.download.assert_not_called()
        self.assertEqual(self.state.load_playlist_state("playlist-id")["new_missing_downloads"], ["track-id"])

    def test_discovered_fallback_waits_for_review_and_imports_without_redownloading(self):
        reviews = importlib.import_module("fallback_reviews")
        track_id = "1" + "a" * 21
        source = "https://artist.bandcamp.com/track/title"
        root = self.playlist_dir.parent
        audio = root / "incoming.opus"
        audio.write_bytes(SILENCE_OPUS)
        self.fetch.return_value = [{"item": {**SPOTIFY_ITEM["item"], "id": track_id}}]
        self.download.side_effect = RuntimeError("Unavailable")
        config = root / "playlists.yaml"
        config.write_text("playlists:\n  - name: playlist\n    playlist_id: playlist-id\n    m3u_name: playlist.m3u8\n")
        requests = root / "requests"
        requests.mkdir()

        def import_candidate(files):
            [candidate] = files
            self.assertEqual(candidate.read_bytes(), SILENCE_OPUS)
            applying = self.state.load_active_audio()
            self.assertEqual(applying["kind"], "applying_import")
            self.assertEqual([track["track_id"] for track in applying["batch"]], [track_id])
            self.library["items"].append(self.library_track)
            self.library["by_spotify_track_id"][track_id] = [self.library_track]

        self.import_downloads.side_effect = import_candidate
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(reviews, "DOWNLOAD_DIR", root / "downloads"),
            patch.dict(os.environ, YTPTUBE),
            patch.object(self.sync, "download_discovered_fallback", return_value=(audio, source)),
        ):
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", config_file=config)
            self.import_downloads.assert_not_called()
            self.assertIsNotNone(reviews.review_candidate(track_id))
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", bypass_retry=True, cached_only=True, config_file=config)
            self.assertEqual(self.download.call_count, 2)
            self.assertTrue(reviews.queue_decision(config, track_id, "approve"))
            [approval] = reviews.pending_approvals(config)["playlist-id"]
            self.assertEqual(approval, track_id)
            jobs = importlib.import_module("audio_jobs")

            activity_while_matching = []

            def note_activity(*_args, **_kwargs):
                active = self.state.load_active_audio()
                activity_while_matching.append(active["kind"] if active else None)
                return {}

            with (
                patch.object(jobs, "publish_track_files") as files,
                patch.object(jobs, "publish_audio_quality") as quality,
                patch.object(self.sync, "log_matches", side_effect=note_activity),
            ):
                jobs.run_audio_jobs(config, automatic=False, stage_upgrades=False)
            files.assert_called_once_with(config)
            quality.assert_called_once_with()
            self.assertEqual(activity_while_matching, [None, "applying_import"])
            self.assertIsNone(self.state.load_active_audio())
            self.assertIsNone(reviews.review_candidate(track_id))
        self.import_downloads.assert_called_once()
        self.assertEqual(self.download.call_count, 2)
        self.assertEqual(self.state.load_playlist_state("playlist-id")["missing"], [])
        history = importlib.import_module("download_history")
        completed, = history.successful_audio_response()[1]["entries"]
        self.assertEqual(completed["providers"], ["ytptube:bandcamp"])
        self.assertTrue(completed["reviewed"])
        self.assertEqual([(row["status"], row.get("applied_at")) for row in history.download_history_response(config)[1]["attempts"]],
                         [("failed", None), ("staged", completed["completed_at"])])
        queue = importlib.import_module("audio_queue")
        code, payload = queue.audio_queue_response(config)
        self.assertEqual((code, payload["tracks"]), (200, []))
        self.assertNotIn("applied", payload)

    def test_manual_missing_source_can_retry_and_stages_with_duration_warning(self):
        reviews = importlib.import_module("fallback_reviews")
        track_id = "1" + "a" * 21
        source = "https://artist.example.net/track/title?media=fixture"
        root = self.playlist_dir.parent
        audio = root / "incoming.opus"
        audio.write_bytes(SILENCE_OPUS)
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Playlist, playlist_id: playlist-id, m3u_name: playlist.m3u8}]")
        requests = root / "requests"
        requests.mkdir()
        self.state.save_playlist_state("playlist-id", {"missing": [
            {"spotify_track_id": track_id, "title": "Title", "duration_ms": 171400},
        ]})
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests), "BEETLIST_YTPTUBE_ALLOW_WEB_URLS": "1"}),
            patch.object(reviews, "DOWNLOAD_DIR", root / "downloads"),
            patch.object(reviews, "download_from_source", side_effect=[RuntimeError("Extractor failed"), audio]) as download,
        ):
            self.assertTrue(reviews.queue_missing_source(config, "playlist-id", track_id, " " + source + " "))
            self.assertFalse(reviews.queue_missing_source(config, "playlist-id", track_id, source + "-other"))
            with self.assertLogs(reviews.LOG, "ERROR"):
                reviews.stage_requested_source(config)
            self.assertEqual(reviews.requested_source(track_id), {"source": source, "status": "failed"})
            self.assertTrue(reviews.queue_missing_source(config, "playlist-id", track_id, source))
            reviews.stage_requested_source(config)
            [review] = reviews.list_reviews(config)
            self.assertEqual(review["duration_warning"]["expected_seconds"], 171.4)
            self.assertEqual(download.call_args.args[1], source)
            self.assertTrue(download.call_args.kwargs["allow_duration_mismatch"])
            self.assertEqual(reviews.requested_source(track_id), {})
        self.import_downloads.assert_not_called()

    def test_bad_approved_fallback_does_not_block_another_approval(self):
        reviews = importlib.import_module("fallback_reviews")
        root = self.playlist_dir.parent
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Playlist, playlist_id: playlist-id, m3u_name: playlist.m3u8}]")
        requests = root / "requests"
        requests.mkdir()
        bad, good = ("1" + "a" * 21, "1" + "b" * 21)
        self.fetch.return_value = [{"item": {**SPOTIFY_ITEM["item"], "id": track_id}} for track_id in (bad, good)]
        snapshot = self.run_sync("--library-only")

        def import_candidate(files):
            [file] = files
            self.assertEqual(file.name, good + ".opus")
            self.assertEqual(file.read_bytes(), SILENCE_OPUS)
            self.library["by_spotify_track_id"][good] = [self.library_track]

        self.import_downloads.side_effect = import_candidate
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(reviews, "DOWNLOAD_DIR", root / "downloads"),
            redirect_stdout(StringIO()),
        ):
            for track in snapshot["missing"]:
                audio = root / "fixture.opus"
                audio.write_bytes(SILENCE_OPUS)
                reviews.stage_review(track, audio, "https://artist.bandcamp.com/track/title")
                self.assertTrue(reviews.queue_decision(config, track["spotify_track_id"], "approve"))
            reviews.review_candidate(bad).write_bytes(b"Changed after approval")
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", cached_only=True, config_file=config)

            self.assertIn("retry_at", reviews.decision_for(bad))
            self.assertEqual(reviews.decision_for(bad)["apply_error"], "validation")
            self.assertIsNotNone(reviews.review_candidate(bad))
            self.assertIsNone(reviews.review_candidate(good))
        self.download.assert_not_called()
        self.import_downloads.assert_called_once()
        state = self.state.load_playlist_state("playlist-id")
        self.assertEqual(self.state.playlist_track_ids(state["missing"]), {bad})
        self.assertEqual(self.state.playlist_track_ids(state["resolved"]), {good})

    def test_ytptube_adds_firefox_impersonation_only_to_bandcamp_jobs(self):
        connector = importlib.import_module("ytptube_fallback")
        response = MagicMock()
        response.__enter__.return_value = response
        response.json.return_value = [{"status": True}]
        with patch.object(connector, "request", return_value=response) as request:
            for source in (
                "https://artist.bandcamp.com/track/title",
                "https://soundcloud.com/artist/title",
                "https://www.youtube.com/watch?v=abcdefghijk",
            ):
                with self.subTest(source=source):
                    connector.queue_fallback(MagicMock(), "https://ytptube.invalid", source, "beetlist-opus")
                    expected = {"url": source, "preset": "beetlist-opus", "folder": "beetlist", "auto_start": True}
                    if "bandcamp.com" in source:
                        expected["cli"] = "--impersonate firefox"
                    self.assertEqual(request.call_args.kwargs["json"], expected)

    def test_fallback_source_urls_keep_only_the_selected_track(self):
        connector = importlib.import_module("ytptube_fallback")
        for supplied, expected in (
            ("https://music.youtube.com/watch?v=abcdefghijk&list=example", "https://www.youtube.com/watch?v=abcdefghijk"),
            (" https://www.soundcloud.com/artist/track/?si=discard ", "https://soundcloud.com/artist/track"),
            ("https://artist.bandcamp.com/track/track?from=discover#more", "https://artist.bandcamp.com/track/track"),
        ):
            with self.subTest(supplied=supplied):
                self.assertEqual(connector.canonical_fallback_url(supplied), expected)
                self.assertTrue(connector.job_source_matches({"url": supplied}, expected))
                self.assertFalse(connector.job_source_matches({"url": "https://example.test/artist/track"}, expected))

    def test_open_web_link_queues_exact_url_and_rejects_collections(self):
        connector = importlib.import_module("ytptube_fallback")
        source = "https://audio.example.net/track?id=123&token=fixture"
        metadata = MagicMock()
        metadata.__enter__.return_value = metadata
        metadata.json.return_value = {"id": "123", "title": "Title", "duration": 180}
        queued = MagicMock()
        queued.__enter__.return_value = queued
        queued.json.return_value = [{"status": True}]
        with patch.dict(os.environ, {"BEETLIST_YTPTUBE_ALLOW_WEB_URLS": "0"}):
            with self.assertRaises(ValueError):
                connector.manual_fallback_url(source)
        with patch.dict(os.environ, {"BEETLIST_YTPTUBE_ALLOW_WEB_URLS": "1"}):
            self.assertEqual(connector.manual_fallback_url(" " + source + " "), source)
            self.assertTrue(connector.job_source_matches({"original_url": source}, source))
            for invalid in ("file:///tmp/file.opus", "http://127.0.0.1/track", "http://[::1]/track",
                            "https://anywhere.local/track", "https://user@example.com/track"):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    connector.manual_fallback_url(invalid)
            with patch.object(connector, "request", side_effect=[metadata, queued]) as request:
                connector.queue_fallback(MagicMock(), "https://ytptube.invalid", source, "beetlist-opus")
                self.assertEqual(request.call_args_list[0].kwargs["params"]["url"], source)
                self.assertEqual(request.call_args.kwargs["json"]["url"], source)
                self.assertEqual(request.call_args.kwargs["json"]["cli"], "--no-playlist")
            metadata.json.return_value = {"_type": "playlist", "entries": [{"id": "123"}]}
            with patch.object(connector, "request", return_value=metadata) as request:
                with self.assertRaises(connector.YTPTubeValidationError):
                    connector.queue_fallback(MagicMock(), "https://ytptube.invalid", source, "beetlist-opus")
                request.assert_called_once()

    def test_nonallowlisted_url_never_uses_the_discovery_connector(self):
        connector = importlib.import_module("ytptube_fallback")
        key = self.playlist_dir.parent / "manual.key"
        key.write_text("test-key")
        source = "https://audio.example.net/track"
        environment = {
            "BEETLIST_YTPTUBE_ALLOW_WEB_URLS": "1",
            "BEETLIST_YTPTUBE_URL": "http://shared-ytptube:8081",
            "BEETLIST_YTPTUBE_WEB_API_KEY_FILE": str(key),
            "BEETLIST_YTPTUBE_WEB_PRESET": "manual-opus",
        }
        with patch.dict(os.environ, {**environment, "BEETLIST_YTPTUBE_WEB_URL": ""}):
            with self.assertRaisesRegex(ValueError, "BEETLIST_YTPTUBE_WEB_URL"):
                connector.download_from_source({}, source)
        with patch.dict(os.environ, {**environment, "BEETLIST_YTPTUBE_WEB_URL": "http://shared-ytptube:8081/"}):
            with self.assertRaisesRegex(ValueError, "separate YTPTube endpoint"):
                connector.download_from_source({}, source)
        with (
            patch.dict(os.environ, {**environment, "BEETLIST_YTPTUBE_WEB_URL": "http://isolated-ytptube:8081"}),
            patch.object(connector, "matching_jobs", side_effect=RuntimeError("stop after routing")) as matching,
        ):
            with self.assertRaisesRegex(RuntimeError, "stop after routing"):
                connector.download_from_source({}, source)
            session, base_url, kind, preset, sent = matching.call_args.args
            self.assertEqual((base_url, kind, preset, sent), ("http://isolated-ytptube:8081", "done", "manual-opus", source))
            self.assertEqual(session.headers["Authorization"], "Bearer test-key")

    def test_ytptube_search_duration_window(self):
        connector = importlib.import_module("ytptube_fallback")
        for expected, received, accepted in (
            (180, 175, True), (180, 185, True), (180, 186, False),
            (600, 594, True), (600, 606, True), (600, 607, False),
        ):
            with self.subTest(expected=expected, received=received):
                candidate = {"id": "abcdefghijk", "title": "Artist - Title", "duration": received}
                self.assertEqual(connector.first_search_match([candidate], "title", expected, set()),
                                 candidate["id"] if accepted else None)

    def test_disagreeing_ytptube_searches_do_not_queue_a_video(self):
        connector = importlib.import_module("ytptube_fallback")
        outcomes = []
        first, second = MagicMock(), MagicMock()
        for response, video in ((first, "abcdefghijk"), (second, "bcdefghijkl")):
            response.__enter__.return_value = response
            response.json.return_value = {"entries": [{"id": video, "title": "Artist - Title", "duration": 120}]}
        with (
            patch.dict(os.environ, {"BEETLIST_YTPTUBE_URL": "http://ytptube.invalid",
                                    "BEETLIST_YTPTUBE_API_KEY_FILE": "unused"}),
            patch.object(connector, "connection_settings", return_value=("http://ytptube.invalid", "key")),
            patch.object(connector, "discover_bandcamp_source", return_value=None),
            patch.object(connector, "discover_soundcloud_source", return_value=None),
            patch.object(connector, "request", side_effect=[first, second]),
            patch.object(connector, "download_from_source") as download,
        ):
            self.assertIsNone(connector.download_discovered_fallback(
                {**TRACK, "duration_ms": 120000}, outcomes, excluded=set(),
            ))
            download.assert_not_called()
        self.assertEqual(outcomes, [
            {"provider": "ytptube:bandcamp", "outcome": "no_search_match"},
            {"provider": "ytptube:soundcloud", "outcome": "no_search_match"},
            {"provider": "ytptube", "outcome": "no_search_match"},
        ])

    def test_bandcamp_discovery_requires_a_unique_artist_title_match(self):
        connector = importlib.import_module("ytptube_fallback")
        main = "https://artist.bandcamp.com/track/title"
        other = "https://artist.bandcamp.com/track/title-single"
        response = MagicMock()
        response.__enter__.return_value = response
        response.json.return_value = {"auto": {"results": [
            {"type": "t", "name": "Title", "band_name": "Artist", "album_name": "Album", "item_url_path": main},
            {"type": "t", "name": "Title", "band_name": "Artist", "album_name": "Single", "item_url_path": other},
            {"type": "t", "name": "Title", "band_name": "Different artist", "item_url_path": "https://x.bandcamp.com/track/title"},
        ]}}
        track = {**TRACK, "duration_ms": 180000}
        with patch.object(connector, "request", return_value=response):
            self.assertEqual(connector.discover_bandcamp_source(track, set()), main)
            self.assertIsNone(connector.discover_bandcamp_source({**track, "album": ""}, set()))
            self.assertEqual(connector.discover_bandcamp_source(track, {main}), other)

    def test_soundcloud_search_uses_public_track_urls_and_requires_a_confident_match(self):
        connector = importlib.import_module("ytptube_fallback")
        source = "https://soundcloud.com/artist/title"
        match = {"title": "Artist - Title", "duration": 184, "uploader": "Artist",
                 "url": "https://api.soundcloud.com/tracks/123", "webpage_url": source + "?si=tracking"}
        response = MagicMock()
        response.__enter__.return_value = response
        response.json.return_value = {"entries": [
            {**match, "duration": 90, "webpage_url": "https://soundcloud.com/artist/title-preview"},
            {**match, "uploader": "Other", "webpage_url": "https://soundcloud.com/other/title"},
            {**match, "title": "Artist - Title (remix)", "webpage_url": "https://soundcloud.com/artist/title-remix"},
            match,
        ]}
        track = {**TRACK, "duration_ms": 180000}
        with (
            patch.object(connector, "connection_settings", return_value=("http://ytptube.invalid", "key")),
            patch.object(connector, "request", return_value=response) as request,
        ):
            self.assertEqual(connector.discover_soundcloud_source(track, set()), source)
            self.assertEqual(request.call_args.kwargs["params"]["url"], "scsearch8:Artist Title")
            self.assertIsNone(connector.discover_soundcloud_source(track, {source}))
            response.json.return_value["entries"].append({**match, "webpage_url": source + "-single"})
            self.assertIsNone(connector.discover_soundcloud_source(track, set()))

    def test_fallback_download_order_prefers_bandcamp_then_soundcloud_then_youtube(self):
        connector = importlib.import_module("ytptube_fallback")
        bandcamp = "https://artist.bandcamp.com/track/title"
        soundcloud = "https://soundcloud.com/artist/title"
        youtube = "https://www.youtube.com/watch?v=abcdefghijk"
        audio = Path("candidate.opus")
        with (
            patch.dict(os.environ, {"BEETLIST_YTPTUBE_URL": "http://ytptube.invalid",
                                    "BEETLIST_YTPTUBE_API_KEY_FILE": "unused"}),
            patch.object(connector, "discover_bandcamp_source", return_value=bandcamp),
            patch.object(connector, "discover_soundcloud_source", return_value=soundcloud) as soundcloud_search,
            patch.object(connector, "discover_source", return_value=youtube) as youtube_search,
            patch.object(connector, "download_from_source", return_value=audio) as download,
        ):
            outcomes = []
            self.assertEqual(connector.download_discovered_fallback(TRACK, outcomes, excluded=set()), (audio, bandcamp))
            soundcloud_search.assert_not_called()
            youtube_search.assert_not_called()
            self.assertEqual(outcomes, [{"provider": "ytptube:bandcamp", "outcome": "downloaded"}])

            download.side_effect = [connector.DurationMismatch(180, 90), audio]
            outcomes.clear()
            self.assertEqual(connector.download_discovered_fallback(TRACK, outcomes, excluded=set()), (audio, soundcloud))
            youtube_search.assert_not_called()
            self.assertEqual([attempt["provider"] for attempt in outcomes], ["ytptube:bandcamp", "ytptube:soundcloud"])

            download.side_effect = [connector.DurationMismatch(180, 90), connector.YTPTubeHTTPError(503), audio]
            outcomes.clear()
            self.assertEqual(connector.download_discovered_fallback(TRACK, outcomes, excluded=set()), (audio, youtube))
            self.assertEqual([attempt["provider"] for attempt in outcomes], [
                "ytptube:bandcamp", "ytptube:soundcloud", "ytptube",
            ])
            self.assertEqual([attempt["outcome"] for attempt in outcomes], [
                "duration_mismatch", "http_error", "downloaded",
            ])

    def test_completed_ytptube_download_can_fail_duration_validation(self):
        connector = importlib.import_module("ytptube_fallback")
        downloader = importlib.import_module("spotiflac_download")
        outcomes = []
        with patch.object(connector, "download_approved_fallback", side_effect=downloader.DurationMismatch(180, 162)):
            with self.assertRaises(downloader.DurationMismatch):
                connector.download_fallback({"spotify_track_id": "trackid"}, outcomes)
        self.assertEqual(outcomes, [{
            "provider": "ytptube", "outcome": "duration_mismatch", "expected_seconds": 180, "received_seconds": 162,
        }])

    def test_library_only_writes_playlist_and_missing_state_without_library_mutation(self):
        with patch.object(self.sync, "clear_download_dir") as clear:
            result = self.run_sync("--library-only")

        self.lyrics.assert_not_called()
        clear.assert_not_called()
        self.download.assert_not_called()
        self.import_downloads.assert_not_called()
        self.assertEqual(result["missing"][0]["spotify_track_id"], "track-id")
        self.assertEqual(result["failures"], {})
        self.assertIsNone(result["last_reconciled_snapshot_id"])
        playlist = self.playlist_dir / "playlist.m3u8"
        self.assertEqual(playlist.read_text(encoding="utf-8").splitlines(), [
            "#EXTM3U",
            "# Generated by BeetList",
            "# Source playlist ID: playlist-id",
            "# Source playlist URL: https://open.spotify.com/playlist/playlist-id",
        ])

    def test_configured_library_only_is_honored_by_the_single_playlist_command(self):
        config = {"playlist_id": "playlist-id", "m3u_name": "playlist.m3u8", "library_only": True}
        with patch.object(self.sync, "get_configured_playlist", return_value=config):
            result = self.run_sync()

        self.lyrics.assert_not_called()
        self.download.assert_not_called()
        self.import_downloads.assert_not_called()
        self.assertTrue(result["library_only"])
        self.assertEqual(result["missing"][0]["spotify_track_id"], "track-id")
        self.assertIsNone(result["last_reconciled_snapshot_id"])

    def test_dry_run_does_not_confirm_snapshot_even_if_all_tracks_resolve(self):
        self.add_library_track()

        result = self.run_sync("--dry-run")

        self.assertEqual(result["snapshot_id"], "current")
        self.assertIsNone(result["last_reconciled_snapshot_id"])
        self.assertEqual(result["missing"], [])

    def test_playlist_write_failure_keeps_previous_state(self):
        previous = {"snapshot_id": "previous", "last_reconciled_snapshot_id": "previous"}
        self.state.save_playlist_state("playlist-id", previous)
        self.add_library_track()
        self.playlist_dir.mkdir()
        export = self.playlist_dir / "playlist.m3u8"
        export.write_text("#EXTM3U\nprevious.flac\n")

        replace = Path.replace

        def fail_export(source, destination):
            if destination == export:
                raise OSError("fake export write failure")
            return replace(source, destination)

        with patch.object(Path, "replace", autospec=True, side_effect=fail_export):
            with self.assertRaisesRegex(OSError, "fake export write failure"):
                self.run_sync()

        self.assertEqual(self.state.load_playlist_state("playlist-id"), previous)
        self.assertEqual(export.read_text(), "#EXTM3U\nprevious.flac\n")
        self.assertEqual(list(self.playlist_dir.iterdir()), [export])
