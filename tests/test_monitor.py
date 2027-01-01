import importlib
import json
import os
import sys
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from requests import HTTPError, Response

from music_service_case import with_made_up_service


APP_DIR = Path(__file__).resolve().parents[1] / "app"
CONFIRMED = {
    "snapshot_id": "current",
    "last_reconciled_snapshot_id": "current",
    "missing": [],
}


def rate_limit(seconds: str) -> HTTPError:
    response = Response()
    response.status_code = 429
    response.headers["Retry-After"] = seconds
    return HTTPError("Rate limited", response=response)


class MonitorTests(unittest.TestCase):
    def test_audio_checks_run_beside_the_monitor_but_not_a_single_check(self):
        with (
            patch.object(self.monitor, "poll_once", side_effect=[True, KeyboardInterrupt]),
            patch.object(self.monitor, "refresh_reports"),
        ):
            self.assertEqual(self.monitor.main(["--once", "--config", str(self.config)]), 0)
            self.start_checks.assert_not_called()
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)
        self.start_checks.assert_called_once_with(self.config)
        self.start_own_music.assert_called_once_with(self.config)

    def test_imported_music_goes_on_between_two_playlist_checks(self):
        requests = self.config.parent / "requests"
        requests.mkdir()
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(self.monitor, "import_next", side_effect=[self.state.ReconciliationBusy("busy"), KeyboardInterrupt]) as step,
            patch.object(self.monitor, "poll_once", return_value=True), patch.object(self.monitor, "refresh_reports"),
            patch.object(self.monitor.time, "sleep"), patch.object(self.monitor, "MANUAL_REQUEST_CHECK_INTERVAL", 0),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)
        self.assertEqual(step.call_args_list, [call(self.config)] * 2)

    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch.object(sys, "path", [str(APP_DIR), *sys.path]))

        stack.enter_context(patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(root / "library.db")}))

        self.monitor = importlib.import_module("monitor")
        self.state = importlib.import_module("state_store")
        self.services = importlib.import_module("playlist_services")
        self.start_checks = stack.enter_context(patch.object(self.monitor, "start_audio_checks"))
        self.start_own_music = stack.enter_context(patch.object(self.monitor, "start_own_music"))
        self.start_song_search = stack.enter_context(patch.object(self.monitor, "start_song_search"))
        self.lyrics = importlib.import_module("lyrics_worker")
        self.start_lyrics = stack.enter_context(patch.object(self.lyrics, "start"))
        self.lyrics_now = stack.enter_context(patch.object(self.lyrics, "run_once"))
        stack.enter_context(patch.object(self.lyrics, "found", {}))
        self.now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        stack.enter_context(patch.object(self.state, "STATE_DIR", root / "state"))
        self.clock = stack.enter_context(patch.object(self.monitor, "now_utc", return_value=self.now))
        with patch.dict(os.environ, {
            "SPOTIFY_CLIENT_ID": "fake-client-id",
            "SPOTIFY_CLIENT_SECRET": "fake-client-secret",
        }, clear=True):
            settings = importlib.import_module("spotify_settings")
            with patch.object(settings, "SPOTIFY_ENV_FILE", root / "spotify.env"):
                self.spotify = importlib.import_module("spotify_api")
                sync = importlib.import_module("sync_playlist")

        self.config = root / "playlists.yaml"
        self.config.write_text(
            """playlists:
  - name: First
    playlist_id: first
    m3u_name: first.m3u8
  - name: Disabled
    playlist_id: disabled
    m3u_name: disabled.m3u8
    enabled: false
  - name: Last
    spotify_url: https://open.spotify.com/playlist/last
    m3u_name: last.m3u8
""",
            encoding="utf-8",
        )
        self.get_playlist_check = self.spotify.get_playlist_check
        self.lookup_snapshot = stack.enter_context(patch.object(
            self.spotify, "get_playlist_check", return_value={"snapshot_id": "current"},
        ))
        self.read_state = stack.enter_context(patch.object(
            self.monitor, "load_playlist_state", return_value=CONFIRMED,
        ))
        self.sync = stack.enter_context(patch.object(sync, "sync_playlist"))

    def test_default_interval_updates_without_restarting_monitor(self):
        from playlist_config import import_playlist_settings, save_default_interval

        database = self.config.with_suffix(".sqlite3")
        import_playlist_settings(self.config, database)
        intervals = []

        def update_interval(_):
            intervals.append(self.state.load_playlist_poll_default())
            if len(intervals) == 2:
                raise KeyboardInterrupt
            save_default_interval(database, 3600)

        with (
            patch.object(self.monitor, "scheduled_playlists", return_value=([], 0)) as scheduled,
            patch.object(self.monitor.time, "sleep", side_effect=update_interval),
        ):
            self.assertEqual(self.monitor.main(["--config", str(database)]), 0)

        self.assertEqual([entry.args[1] for entry in scheduled.call_args_list], [1800, 3600])
        self.assertEqual(intervals, [1800, 3600])

    def test_bulk_full_refresh_includes_manual_only_and_keeps_rate_limited_work_queued(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.config.write_text(
            "playlists: [{name: First, playlist_id: first, m3u_name: first.m3u8, poll_interval_seconds: 0}, "
            "{name: Off, playlist_id: off, enabled: false}, "
            "{name: Last, playlist_id: last, m3u_name: last.m3u8, library_only: true}]"
        )
        (directory / "refresh-spotify").touch()
        self.sync.side_effect = [None, rate_limit("3600")]
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(directory)}),
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)

        self.lookup_snapshot.assert_not_called()
        self.assertEqual(self.sync.call_args_list, [
            call("first", "first.m3u8", refresh=True, snapshot_only=True, library_only=True,
                 configured_library_only=False),
            call("last", "last.m3u8", refresh=True, snapshot_only=True, library_only=True,
                 configured_library_only=True),
        ])
        self.assertEqual([entry.name for entry in directory.glob("refresh-spotify*")], ["refresh-spotify-last"])
        self.assertEqual(self.state.load_spotify_check_outcomes()["last"]["outcome"], "rate_limited")
        self.assertEqual(self.state.load_spotify_backoff()["retry_until"],
                         (self.now + timedelta(hours=1)).isoformat())

    def test_metadata_requests_resume_and_preserve_a_second_request(self):
        requests = importlib.import_module("snapshot_requests")
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.config.write_text("playlists: [{name: First, playlist_id: first, m3u_name: first.m3u8, poll_interval_seconds: 0}]")
        args = ["--config", str(self.config)]
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(directory)}),
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt),
        ):
            for marker, work in (
                (requests.snapshot_request_file("first"), self.lookup_snapshot),
                (requests.full_refresh_request_file("first"), self.sync),
            ):
                with self.subTest(marker=marker.name):
                    self.state.save_playlist_checks({})
                    marker.touch()
                    claimed = requests.claimed_request_file(marker)
                    work.side_effect = KeyboardInterrupt
                    self.assertEqual(self.monitor.main(args), 0)
                    self.assertTrue(claimed.is_file())
                    self.assertFalse(marker.exists())

                    def request_again(*args, **kwargs):
                        self.assertTrue(claimed.is_file())
                        requests.request_snapshot(marker)
                        return {"snapshot_id": "current"}

                    work.side_effect = request_again
                    self.assertEqual(self.monitor.main(args), 0)
                    self.assertFalse(claimed.exists())
                    self.assertTrue(marker.is_file())
                    marker.unlink()
                    work.side_effect = None

    def test_disabled_playlist_is_skipped_during_an_already_scheduled_batch(self):
        from playlist_config import import_playlist_settings, load_enabled_playlists, save_playlist_settings

        database = self.config.with_suffix(".sqlite3")
        import_playlist_settings(self.config, database)
        due = load_enabled_playlists(database)

        def disable_last(_):
            save_playlist_settings(database, "last", {"enabled": False})
            return {"snapshot_id": "current"}

        self.lookup_snapshot.side_effect = disable_last
        self.assertTrue(self.monitor.poll_once(database, playlists=due, full_refresh_ids={"last"}))
        self.lookup_snapshot.assert_called_once_with("first")
        self.sync.assert_not_called()

    def test_requests_snapshot_and_cover_in_one_call(self):
        with patch.object(self.spotify, "spotify_get", return_value={"snapshot_id": "current"}) as get:
            from_request = self.get_playlist_check("first")
        self.assertEqual(from_request, {"snapshot_id": "current"})
        get.assert_called_once_with(
            f"{self.spotify.API_BASE}/playlists/first", params={"fields": "snapshot_id,images"},
        )

    def test_unchanged_snapshot_renews_and_clears_cover_without_reconciliation(self):
        expired = {"url": "https://i.scdn.co/image/old", "expires_at": self.now.isoformat()}
        saved = {**CONFIRMED, "spotify_artwork": expired, "tracks": [{"title": "Saved track"}]}
        self.state.save_playlist_state("first", saved)
        self.read_state.side_effect = self.state.load_playlist_state
        playlist = [{"name": "First", "playlist_id": "first", "m3u_name": "first.m3u8"}]

        url = "https://mosaic.scdn.co/640/new"
        self.lookup_snapshot.return_value = {"snapshot_id": "current", "images": [{"url": url}]}
        with patch.object(self.monitor, "refresh_spotify_cover") as refresh_cover:
            self.assertTrue(self.monitor.poll_once(self.config, playlists=playlist, snapshot_only=True))
        refresh_cover.assert_called_once_with("first", "first.m3u8", {
            "url": url, "expires_at": (self.now + timedelta(hours=12)).isoformat(),
        })
        self.assertEqual(self.state.load_playlist_state("first"), {
            **saved, "spotify_artwork": {
                "url": url, "expires_at": (self.now + timedelta(hours=12)).isoformat(),
            },
        })

        self.lookup_snapshot.return_value = {"snapshot_id": "current", "images": []}
        self.assertTrue(self.monitor.poll_once(self.config, playlists=playlist, snapshot_only=True))
        self.assertEqual(self.state.load_playlist_state("first"), {**CONFIRMED, "tracks": saved["tracks"]})
        self.sync.assert_not_called()

    def test_poll_skips_disabled_and_reconciles_only_changed_playlist(self):
        self.lookup_snapshot.side_effect = [{"snapshot_id": "current"}, {"snapshot_id": "updated"}]

        self.assertTrue(self.monitor.poll_once(self.config))

        self.lookup_snapshot.assert_has_calls([call("first"), call("last")])
        self.assertEqual(self.lookup_snapshot.call_count, 2)
        self.sync.assert_called_once_with("last", "last.m3u8", library_only=False, configured_library_only=False)

    def sign_in_problem(self):
        return "spotify_sign_in" in self.problems.current(datetime.now(timezone.utc))

    def test_a_refused_sign_in_is_a_problem_until_spotify_answers(self):
        first = [{"name": "First", "playlist_id": "first", "m3u_name": "first.m3u8"}]
        self.problems = importlib.import_module("service_problems")
        self.lookup_snapshot.side_effect = self.spotify.SignInNeeded("Sign in again.")
        self.assertFalse(self.monitor.poll_once(self.config, playlists=first, snapshot_only=True))
        self.assertTrue(self.sign_in_problem())
        self.lookup_snapshot.side_effect = OSError("no network")
        self.assertFalse(self.monitor.poll_once(self.config, playlists=first, snapshot_only=True))
        self.assertTrue(self.sign_in_problem())
        self.lookup_snapshot.side_effect = None
        self.assertTrue(self.monitor.poll_once(self.config, playlists=first, snapshot_only=True))
        self.assertFalse(self.sign_in_problem())

        self.sync.side_effect = self.spotify.SignInNeeded("Sign in again.")
        self.assertFalse(self.monitor.poll_once(self.config, playlists=first, full_refresh_ids={"first"}))
        self.assertTrue(self.sign_in_problem())
        self.sync.side_effect = rate_limit("3600")
        with self.assertRaises(HTTPError):
            self.monitor.poll_once(self.config, playlists=first, full_refresh_ids={"first"})
        self.assertFalse(self.sign_in_problem())

    def add_made_up_service(self):
        """Put a playlist of another service between those of Spotify."""
        self.tunes = Mock(return_value={"snapshot_id": "current"})
        self.reader = with_made_up_service(self, {"load_settings": lambda: None, "check": self.tunes})
        self.config.write_text(
            "playlists: [{name: First, playlist_id: first, m3u_name: first.m3u8}, "
            "{name: Tunes, playlist_id: tunes, m3u_name: tunes.m3u8, service: tunes}, "
            "{name: Last, playlist_id: last, m3u_name: last.m3u8}]"
        )

    def test_a_pause_of_spotify_leaves_other_services_alone(self):
        self.add_made_up_service()
        self.lookup_snapshot.side_effect = rate_limit("7200")
        with (
            patch.object(self.monitor.time, "monotonic", return_value=0),
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt) as sleep, self.assertLogs(self.monitor.LOG, "WARNING"),
        ):
            self.assertEqual(self.monitor.main(["--interval", "1800", "--config", str(self.config)]), 0)
        self.lookup_snapshot.assert_called_once_with("first")
        self.tunes.assert_called_once_with("tunes")
        # The next check is the one of the other service.
        sleep.assert_called_once_with(1800)
        self.assertEqual({key: row["outcome"] for key, row in self.state.load_spotify_check_outcomes().items()}, {"first": "rate_limited", "tunes": "succeeded"})
        self.assertIsNone(self.state.load_spotify_backoff("tunes"))

    def test_a_pause_of_another_service_leaves_spotify_alone(self):
        self.add_made_up_service()
        requests = self.config.parent / "requests"
        requests.mkdir()
        (requests / "check-spotify").touch()
        self.tunes.side_effect = self.services.AskLater(7200, "TOO_MANY")
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt), self.assertLogs(self.monitor.LOG, "WARNING") as logs,
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)
        self.assertIn("Made-up Tunes asked for a pause (reason=TOO_MANY). Wait at least 7200 seconds", logs.output[0])
        self.assertEqual(self.lookup_snapshot.call_args_list, [call("first"), call("last")])
        self.assertEqual(self.state.load_spotify_backoff("tunes"), {"retry_until": (self.now + timedelta(hours=2)).isoformat(), "reason": "TOO_MANY"})
        self.assertIsNone(self.state.load_spotify_backoff())
        self.assertEqual([path.name for path in requests.glob("check-spotify*")], ["check-spotify-tunes"])

        # The pause outlives a restart, and nobody asks before it ends.
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt),
        ):
            self.state.save_playlist_checks({})
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)
        self.assertEqual(self.tunes.call_count, 1)
        self.assertEqual(self.lookup_snapshot.call_count, 4)
        self.assertTrue((requests / "check-spotify-tunes").exists())

    def test_a_single_check_skips_only_the_paused_service(self):
        self.add_made_up_service()
        self.state.save_spotify_backoff(self.now + timedelta(hours=1), "unspecified")
        self.assertEqual(self.monitor.main(["--once", "--config", str(self.config)]), 1)
        self.lookup_snapshot.assert_not_called()
        self.tunes.assert_called_once_with("tunes")

    def test_each_service_has_its_own_sign_in(self):
        problems = importlib.import_module("service_problems")
        self.add_made_up_service()
        self.tunes.side_effect = self.services.SignInNeeded("Sign in again.")
        self.assertFalse(self.monitor.poll_once(self.config))
        self.assertEqual(set(problems.current(datetime.now(timezone.utc))), {"tunes_sign_in"})
        self.assertEqual(self.lookup_snapshot.call_count, 2)
        self.tunes.side_effect = None
        self.assertTrue(self.monitor.poll_once(self.config))
        self.assertEqual(problems.current(datetime.now(timezone.utc)), {})

    def test_a_service_that_is_not_set_up_fails_alone(self):
        self.add_made_up_service()
        self.reader.load_settings = Mock(side_effect=ValueError("The sign-in file is missing."))
        outcomes, checked = {}, []
        with self.assertLogs(self.monitor.LOG, "ERROR") as logs:
            self.assertFalse(self.monitor.poll_once(self.config, check_outcome=outcomes.__setitem__, checked=checked.append))
        self.assertIn("The sign-in file is missing.", "".join(logs.output))
        self.assertEqual((outcomes, checked), ({"first": "succeeded", "tunes": "failed", "last": "succeeded"}, ["first", "tunes", "last"]))
        self.tunes.assert_not_called()

    def test_nothing_runs_when_no_service_is_set_up(self):
        self.config.write_text("playlists: [{name: First, playlist_id: first, m3u_name: first.m3u8}]")
        with patch.object(self.services.reader(self.services.Service(key="spotify", name="Spotify")), "load_settings", side_effect=ValueError("No settings")):
            with self.assertRaisesRegex(ValueError, "No settings"):
                self.monitor.poll_once(self.config)
        self.lookup_snapshot.assert_not_called()

    def test_the_sync_learns_the_service_of_a_playlist(self):
        self.add_made_up_service()
        self.tunes.return_value = {"snapshot_id": "changed"}
        self.assertTrue(self.monitor.poll_once(self.config))
        self.sync.assert_called_once_with("tunes", "tunes.m3u8", library_only=False, configured_library_only=False, service="tunes")

    def test_a_playlist_of_an_unknown_service_fails_alone(self):
        self.config.write_text("playlists: [{name: Other, playlist_id: other, m3u_name: other.m3u8, service: other}, {name: Last, playlist_id: last, m3u_name: last.m3u8}]")
        with self.assertLogs(self.monitor.LOG, "ERROR"):
            self.assertFalse(self.monitor.poll_once(self.config))
        self.lookup_snapshot.assert_called_once_with("last")

    def test_problems_of_downloads_end_when_the_monitor_no_longer_downloads(self):
        problems = importlib.import_module("service_problems")
        for name in ("slskd", "library", "downloader", "spotify_sign_in"):
            problems.failed(name)
        with patch.object(self.monitor, "poll_once", side_effect=KeyboardInterrupt), patch.object(self.monitor, "refresh_reports"):
            self.monitor.main(["--config", str(self.config)])
            self.assertEqual(len(self.state._read_json(self.state.STATE_DIR / ".service-problems.json")), 4)
            self.monitor.main(["--library-only", "--config", str(self.config)])
        self.assertEqual(set(self.state._read_json(self.state.STATE_DIR / ".service-problems.json")), {"spotify_sign_in"})

    def test_library_only_pass_reconciles_every_enabled_playlist(self):
        self.assertEqual(self.monitor.main([
            "--once", "--library-only", "--config", str(self.config),
        ]), 0)

        self.lookup_snapshot.assert_not_called()
        self.assertEqual(self.sync.call_args_list, [
            call("first", "first.m3u8", library_only=True, configured_library_only=False),
            call("last", "last.m3u8", library_only=True, configured_library_only=False),
        ])

    def test_continuous_library_only_checks_snapshots_without_running_audio_jobs(self):
        self.read_state.side_effect = [
            {**CONFIRMED, "library_only": True},
            CONFIRMED,
        ]
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": "", "BEETLIST_STAGE_LOSSLESS_UPGRADES": "1"}),
            patch.object(self.monitor, "run_audio_jobs") as audio,
            patch.object(self.monitor.time, "monotonic", return_value=0),
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt) as sleep,
        ):
            self.assertEqual(self.monitor.main(["--library-only", "--config", str(self.config)]), 0)

        self.assertEqual(self.lookup_snapshot.call_args_list, [call("first"), call("last")])
        self.sync.assert_called_once_with("last", "last.m3u8", library_only=True, configured_library_only=True)
        audio.assert_not_called()
        sleep.assert_called_once_with(1800)

    def test_unchanged_configured_library_only_playlist_skips_missing_until_snapshot_changes(self):
        self.config.write_text(self.config.read_text().replace(
            "    m3u_name: first.m3u8", "    m3u_name: first.m3u8\n    library_only: true",
        ))
        partial = {
            "snapshot_id": "current",
            "last_reconciled_snapshot_id": None,
            "library_only": True,
            "missing": [{"spotify_track_id": "pending"}],
        }
        self.read_state.side_effect = [partial, CONFIRMED, partial, CONFIRMED]
        self.lookup_snapshot.side_effect = [{"snapshot_id": value} for value in ("current", "current", "updated", "current")]

        self.assertTrue(self.monitor.poll_once(self.config))
        self.sync.assert_not_called()
        self.assertTrue(self.monitor.poll_once(self.config))
        self.sync.assert_called_once_with(
            "first", "first.m3u8", library_only=False, configured_library_only=True,
        )

    def test_mode_change_is_due_even_when_snapshot_is_unchanged(self):
        self.assertTrue(self.monitor.needs_reconciliation("current", CONFIRMED, library_only=True))
        self.assertTrue(self.monitor.needs_reconciliation("current", {**CONFIRMED, "library_only": True}))

    def test_unconfirmed_or_missing_state_needs_reconciliation(self):
        for state in (None, {"snapshot_id": "current"}, {**CONFIRMED, "last_reconciled_snapshot_id": None}):
            with self.subTest(state=state):
                self.assertTrue(self.monitor.needs_reconciliation("current", state))

    def test_unchanged_playlist_is_reconciled_when_missing_track_is_due(self):
        clock = importlib.import_module("failure_backoff")
        now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        retry_after = now + timedelta(days=7)
        state = {
            **CONFIRMED,
            "missing": [{"spotify_track_id": "pending"}],
            "failures": {"pending": {"next_retry_after": retry_after.isoformat()}},
        }
        self.read_state.side_effect = [state, CONFIRMED, state, CONFIRMED]

        with patch.object(clock, "now_utc", return_value=now) as time:
            self.assertTrue(self.monitor.poll_once(self.config))
            self.sync.assert_not_called()
            time.return_value = retry_after
            self.assertTrue(self.monitor.poll_once(self.config))

        self.sync.assert_called_once_with("first", "first.m3u8", library_only=False, configured_library_only=False)

    def test_busy_reconciliation_is_deferred_and_the_poll_continues(self):
        self.lookup_snapshot.return_value = {"snapshot_id": "updated"}
        self.sync.side_effect = [self.monitor.ReconciliationBusy(), None]

        with self.assertLogs(self.monitor.LOG, "DEBUG") as log:
            self.assertFalse(self.monitor.poll_once(self.config))

        self.assertEqual(self.sync.call_count, 2)
        self.assertIn("Playlist First deferred", "\n".join(log.output))

    def test_busy_reconciliation_retries_without_advancing_the_playlist_schedule(self):
        for manual in (False, True):
            with self.subTest(manual=manual):
                elapsed = 0
                checks = []
                marker = self.config.parent / "check-spotify-first"
                claimed = marker.with_name(marker.name + ".running")
                self.state.save_playlist_checks({})
                self.state.save_spotify_check_outcomes({})
                if manual:
                    self.config.write_text(self.config.read_text().replace(
                        "    m3u_name: first.m3u8",
                        "    m3u_name: first.m3u8\n    poll_interval_seconds: 0",
                    ))
                    marker.touch()

                def lookup(playlist_id):
                    checks.append((elapsed, playlist_id))
                    return {"snapshot_id": "updated" if playlist_id == "first" else "current"}

                def advance(seconds):
                    nonlocal elapsed
                    if elapsed:
                        raise KeyboardInterrupt
                    self.assertEqual(self.state.load_playlist_checks(), {"last": self.now.timestamp()})
                    self.assertEqual(set(self.state.load_spotify_check_outcomes()), {"last"})
                    self.assertEqual(claimed.is_file(), manual)
                    self.assertEqual(seconds, self.monitor.MANUAL_REQUEST_CHECK_INTERVAL)
                    elapsed += seconds

                self.lookup_snapshot.side_effect = lookup
                self.sync.side_effect = [self.monitor.ReconciliationBusy(), None]
                with (
                    patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.config.parent)}),
                    patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
                    patch.object(self.monitor.time, "sleep", side_effect=advance),
                ):
                    self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)

                self.assertEqual(checks, [(0, "first"), (0, "last"), (elapsed, "first")])
                self.assertEqual(self.state.load_spotify_check_outcomes()["first"]["outcome"], "succeeded")
                self.assertFalse(marker.exists() or claimed.exists())

    def test_playlist_files_are_rebuilt_while_spotify_is_paused(self):
        requests = self.config.parent / "requests"
        requests.mkdir()
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(self.monitor, "startup_backoff", return_value=3600),
            patch.object(self.monitor, "refresh_reports"),
            patch.object(self.monitor, "process_export_requests", side_effect=[self.state.ReconciliationBusy("busy"), None]) as process,
            patch.object(self.monitor.time, "monotonic", side_effect=iter(range(0, 100000, 20))),
            patch.object(self.monitor.time, "sleep", side_effect=[None, KeyboardInterrupt]),
        ):
            self.assertEqual(self.monitor.main(["--library-only", "--config", str(self.config)]), 0)
        self.assertEqual(process.call_args_list, [call(self.config)] * 2)

    def test_the_monitor_writes_the_dashboards_log(self):
        self.lookup_snapshot.side_effect = [HTTPError("fake error"), {"snapshot_id": "current"}]
        with patch("sys.stderr"):
            self.assertEqual(self.monitor.main(["--once", "--config", str(self.config)]), 1)
        entries = [json.loads(line) for line in (self.state.STATE_DIR / ".service-log.jsonl").read_text().splitlines()]
        self.assertEqual((entries[0]["text"], entries[0]["level"]), ("The monitor started", "info"))
        [problem] = [entry for entry in entries if entry["level"] == "error"]
        self.assertEqual(problem["text"], "Playlist First failed")
        self.assertIn("fake error", problem["details"])
        # Nothing to do is a routine line, so the usual view stays short.
        self.assertEqual([entry["level"] for entry in entries if "Playlist Last" in entry["text"]], ["routine"])

    def test_failed_playlist_keeps_checking_other_playlists(self):
        self.lookup_snapshot.side_effect = [HTTPError("fake error"), {"snapshot_id": "updated"}]

        with self.assertLogs(self.monitor.LOG, "ERROR"):
            self.assertFalse(self.monitor.poll_once(self.config))

        self.sync.assert_called_once_with("last", "last.m3u8", library_only=False, configured_library_only=False)

    def test_http_429_logs_reason_and_waits_at_least_retry_after(self):
        error = rate_limit("600")
        with patch.object(error.response, "json", return_value={"error": {"reason": "QUOTA_EXCEEDED"}}):
            self.lookup_snapshot.side_effect = error

            with (
                patch.object(self.monitor.time, "monotonic", return_value=0),
                patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt) as sleep,
                self.assertLogs(self.monitor.LOG, "WARNING") as logs,
            ):
                self.assertEqual(self.monitor.main(["--interval", "10", "--config", str(self.config)]), 0)

        self.lookup_snapshot.assert_called_once_with("first")
        sleep.assert_called_once_with(600)
        self.assertIn("reason=QUOTA_EXCEEDED", logs.output[0])
        self.assertIn("Wait at least 600 seconds", logs.output[0])

    def test_http_429_with_unusable_reason_still_logs_wait(self):
        for body in (b"<html>not JSON</html>", b"[]", b'{"error":{"message":"private response"}}',
                     json.dumps({"error": {"reason": "INVALID\nprivate response"}}).encode()):
            with self.subTest(body=body):
                self.state.save_spotify_backoff(self.now, "expired")
                error = rate_limit("600")
                response = error.response
                response._content = body
                self.lookup_snapshot.side_effect = error

                with self.assertLogs(self.monitor.LOG, "WARNING") as logs:
                    self.assertEqual(self.monitor.main(["--once", "--interval", "10", "--config", str(self.config)]), 1)

                self.assertIn("reason=unspecified", logs.output[0])
                self.assertIn("Wait at least 600 seconds", logs.output[0])
                self.assertNotIn("private response", logs.output[0])

    def test_refreshes_orphan_report_during_rate_limit_without_retrying_early(self):
        elapsed = 0
        requests_at = []
        reports_at = []

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def lookup(_playlist_id):
            requests_at.append(elapsed)
            if len(requests_at) == 1:
                raise rate_limit("25")
            raise KeyboardInterrupt

        self.lookup_snapshot.side_effect = lookup
        with (
            patch.dict(os.environ, {"BEETLIST_PUBLISH_ORPHAN_REPORT": "1"}),
            patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(self.monitor.time, "sleep", side_effect=advance),
            patch.object(self.monitor, "publish_report", side_effect=lambda **_: reports_at.append(elapsed)),
            self.assertLogs(self.monitor.LOG, "WARNING"),
        ):
            self.assertEqual(self.monitor.main(["--interval", "10", "--config", str(self.config)]), 0)

        self.assertEqual(reports_at, [0, 10, 20])
        self.assertEqual(requests_at, [0, 25])
        self.sync.assert_not_called()

    def test_default_poll_is_thirty_minutes_but_local_reports_refresh_every_five(self):
        elapsed = 0
        requests_at = []
        reports_at = []

        def advance(seconds):
            nonlocal elapsed
            elapsed += seconds

        def poll(*_args, playlists, checked, **_kwargs):
            for playlist in playlists:
                checked(self.monitor.configured_playlist_id(playlist))
            requests_at.append(elapsed)
            if elapsed:
                raise KeyboardInterrupt
            return True

        with (
            patch.dict(os.environ, {"BEETLIST_PUBLISH_ORPHAN_REPORT": "1"}),
            patch.object(self.monitor, "poll_once", side_effect=poll),
            patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(self.monitor.time, "sleep", side_effect=advance),
            patch.object(self.monitor, "publish_report", side_effect=lambda **_: reports_at.append(elapsed)),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)

        self.assertEqual(requests_at, [0, 1800])
        self.assertEqual(reports_at, [0, 300, 600, 900, 1200, 1500])

    def test_new_monitor_honors_saved_quota_deadline_before_making_requests(self):
        args = ["--once", "--config", str(self.config)]
        error = rate_limit("46921")
        error.response._content = b'{"error":{"reason":"QUOTA_EXCEEDED"}}'
        self.lookup_snapshot.side_effect = error
        with self.assertLogs(self.monitor.LOG, "WARNING"):
            self.assertEqual(self.monitor.main(args), 1)
        deadline = self.now + timedelta(seconds=46921)
        self.assertEqual(self.state.load_spotify_backoff(), {
            "retry_until": deadline.isoformat(),
            "reason": "QUOTA_EXCEEDED",
        })
        self.lookup_snapshot.reset_mock(side_effect=True)
        self.lookup_snapshot.return_value = {"snapshot_id": "current"}
        self.clock.return_value = deadline - timedelta(seconds=1)
        self.assertEqual(self.monitor.main(args), 1)
        self.lookup_snapshot.assert_not_called()
        self.clock.return_value = deadline
        self.assertEqual(self.monitor.main(args), 0)
        self.lookup_snapshot.assert_has_calls([call("first"), call("last")])

    def test_coalesced_manual_request_advances_poll_but_respects_minimum_interval(self):
        requests = importlib.import_module("snapshot_requests")
        elapsed = 0
        polls = []
        folder = self.config.parent
        marker = folder / "check-spotify"

        def advance(seconds):
            nonlocal elapsed
            if elapsed == 0:
                requests.request_snapshot(marker)
                requests.request_snapshot(marker)
            elapsed += seconds

        def poll(*_args, playlists, checked, **_kwargs):
            for playlist in playlists:
                checked(self.monitor.configured_playlist_id(playlist))
            self.assertFalse(marker.exists())
            polls.append(elapsed)
            if elapsed:
                raise KeyboardInterrupt
            return True

        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(folder)}),
            patch.object(self.monitor, "poll_once", side_effect=poll),
            patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(self.monitor.time, "sleep", side_effect=advance),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)

        self.assertEqual(polls, [0, 300])
        self.assertFalse(marker.exists())

    def test_manual_only_and_daily_playlists_are_checked_independently(self):
        self.config.write_text(self.config.read_text().replace(
            "    m3u_name: first.m3u8", "    m3u_name: first.m3u8\n    poll_interval_seconds: 0",
        ).replace(
            "    m3u_name: last.m3u8", "    m3u_name: last.m3u8\n    poll_interval_seconds: 86400",
        ))
        elapsed = 0
        calls = []
        marker = self.config.parent / "check-spotify-first"

        def advance(seconds):
            nonlocal elapsed
            if elapsed == 0:
                marker.touch()
            # Most of the day passes in larger steps, so that the test doesn't take long.
            elapsed += 600 if 600 <= elapsed < 85200 else seconds

        def lookup(playlist_id):
            calls.append((elapsed, playlist_id))
            if elapsed >= 86400:
                raise KeyboardInterrupt
            return {"snapshot_id": "current"}

        self.lookup_snapshot.side_effect = lookup
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.config.parent)}),
            patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(self.monitor.time, "sleep", side_effect=advance),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)

        self.assertEqual(calls, [(0, "last"), (15, "first"), (86400, "last")])
        self.assertFalse(marker.exists())

    def test_restart_skips_playlists_checked_recently(self):
        self.state.save_playlist_checks({"first": self.now.timestamp(), "last": self.now.timestamp()})
        with (
            patch.object(self.monitor.time, "monotonic", return_value=0),
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt) as sleep,
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)

        self.lookup_snapshot.assert_not_called()
        sleep.assert_called_once_with(1800)

    def test_a_wait_that_a_search_was_told_holds_the_next_playlist_check(self):
        elapsed, checks = 0, []

        def advance(seconds):
            nonlocal elapsed
            if elapsed >= 7200:
                raise KeyboardInterrupt
            elapsed += seconds
            self.clock.return_value = self.now + timedelta(seconds=elapsed)
            if elapsed == 1800 and len(checks) == 2:
                # A song search asked Spotify just before the next check was due.
                self.state.save_spotify_backoff(self.clock.return_value + timedelta(seconds=3000), "unspecified")

        self.lookup_snapshot.side_effect = lambda _: checks.append(elapsed) or {"snapshot_id": "current"}
        with (
            patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(self.monitor.time, "sleep", side_effect=advance),
        ):
            self.assertEqual(self.monitor.main(["--library-only", "--config", str(self.config)]), 0)
        self.assertEqual(checks[:4], [0, 0, 4800, 4800])

    def test_slow_work_before_a_check_doesnt_shorten_a_wait(self):
        elapsed, checks = 0, []

        def later(seconds):
            nonlocal elapsed
            if elapsed >= 7200:
                raise KeyboardInterrupt
            elapsed += seconds
            self.clock.return_value = self.now + timedelta(seconds=elapsed)

        def slow_import(_config):
            if len(checks) == 2 and elapsed >= 1800 and self.state.load_spotify_backoff() is None:
                later(1200)
                self.state.save_spotify_backoff(self.clock.return_value + timedelta(seconds=1800), "unspecified")
            return 0

        self.lookup_snapshot.side_effect = lambda _: checks.append(elapsed) or {"snapshot_id": "current"}
        requests = Path(self.enterContext(TemporaryDirectory()))
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(self.monitor, "import_next", side_effect=slow_import),
            patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(self.monitor.time, "sleep", side_effect=later),
        ):
            self.assertEqual(self.monitor.main(["--library-only", "--config", str(self.config)]), 0)
        self.assertEqual(checks[:3], [0, 0, 4800])

    def test_a_wait_during_a_check_holds_the_other_playlists(self):
        elapsed, checks = 0, []

        def later(seconds):
            nonlocal elapsed
            if elapsed >= 9000:
                raise KeyboardInterrupt
            elapsed += seconds
            self.clock.return_value = self.now + timedelta(seconds=elapsed)

        def look(playlist_id):
            checks.append((elapsed, playlist_id))
            if len(checks) == 1:
                self.state.save_spotify_backoff(self.now + timedelta(seconds=5000), "unspecified")
            return {"snapshot_id": "current"}

        self.lookup_snapshot.side_effect = look
        with (
            patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(self.monitor.time, "sleep", side_effect=later),
        ):
            self.assertEqual(self.monitor.main(["--library-only", "--config", str(self.config)]), 0)
        self.assertEqual(sorted(checks[:3]), [(0, "first"), (5000, "first"), (5000, "last")])

    def test_a_rate_limit_never_shortens_a_longer_wait(self):
        def limited(_playlist_id):
            # A search was told to wait longer while this check was on its way.
            self.state.save_spotify_backoff(self.now + timedelta(seconds=9000), "QUOTA_EXCEEDED")
            raise rate_limit("30")

        self.lookup_snapshot.side_effect = limited
        with (
            patch.object(self.monitor.time, "monotonic", return_value=0),
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt) as sleep,
            self.assertLogs(self.monitor.LOG, "WARNING"),
        ):
            self.assertEqual(self.monitor.main(["--library-only", "--config", str(self.config)]), 0)
        self.assertEqual(self.state.load_spotify_backoff(), {
            "retry_until": (self.now + timedelta(seconds=9000)).isoformat(), "reason": "QUOTA_EXCEEDED"})
        sleep.assert_called_once_with(9000)

    def test_song_searches_start_with_the_monitor(self):
        with patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)
        self.start_song_search.assert_called_once_with()
        self.assertEqual(self.monitor.main(["--once", "--config", str(self.config)]), 0)
        self.start_song_search.assert_called_once_with()

    def test_lyrics_are_looked_up_beside_the_monitor(self):
        with patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt):
            self.assertEqual(self.monitor.main(["--library-only", "--config", str(self.config)]), 0)
            self.start_lyrics.assert_not_called()
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)
        self.start_lyrics.assert_called_once_with(self.config)
        self.lyrics_now.assert_not_called()

    def test_a_single_check_ends_with_the_lyrics(self):
        with patch.object(self.monitor, "poll_once", return_value=True), patch.object(self.monitor, "refresh_reports"):
            self.assertEqual(self.monitor.main(["--once", "--library-only", "--config", str(self.config)]), 0)
            self.lyrics_now.assert_not_called()
            self.lyrics_now.side_effect = OSError("no library")
            with self.assertLogs(self.monitor.LOG, "ERROR"):
                self.assertEqual(self.monitor.main(["--once", "--config", str(self.config)]), 0)
        self.lyrics_now.assert_called_once_with(self.config)
        self.start_lyrics.assert_not_called()

    def test_lyrics_that_were_found_are_saved_between_other_work(self):
        self.lyrics.found[1] = {"title": "Song"}
        with (
            patch.object(self.lyrics, "save_found", side_effect=[self.state.ReconciliationBusy("busy"), OSError("full"), KeyboardInterrupt]) as save,
            patch.object(self.monitor, "poll_once", return_value=True), patch.object(self.monitor, "refresh_reports"),
            patch.object(self.monitor.time, "sleep"), patch.object(self.monitor, "MANUAL_REQUEST_CHECK_INTERVAL", 0),
            self.assertLogs(self.monitor.LOG, "ERROR"),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)
        self.assertEqual(save.call_args_list, [call(self.config)] * 3)

    def test_queued_manual_request_does_not_override_active_backoff(self):
        folder = self.config.parent
        marker = folder / "check-spotify"
        marker.touch()
        self.state.save_spotify_backoff(self.now + timedelta(hours=12), "QUOTA_EXCEEDED")
        with patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(folder)}):
            self.assertEqual(self.monitor.main(["--once", "--config", str(self.config)]), 1)
        self.lookup_snapshot.assert_not_called()
        self.assertTrue(marker.is_file())

    def test_saves_unchanged_snapshot_success_and_failed_snapshot_separately(self):
        self.lookup_snapshot.side_effect = [{"snapshot_id": "current"}, HTTPError("fixture")]
        with (
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt),
            self.assertLogs(self.monitor.LOG, "ERROR"),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)

        self.sync.assert_not_called()
        self.assertEqual(self.state.load_spotify_check_outcomes(), {
            "first": {"at": self.now.timestamp(), "outcome": "succeeded"},
            "last": {"at": self.now.timestamp(), "outcome": "failed"},
        })

    def test_saves_failed_outcome_when_changed_snapshot_cannot_be_reconciled(self):
        self.lookup_snapshot.return_value = {"snapshot_id": "new"}
        self.sync.side_effect = [HTTPError("Track page unavailable"), None]
        with (
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt),
            self.assertLogs(self.monitor.LOG, "ERROR"),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)

        self.assertEqual(self.sync.call_count, 2)
        self.assertEqual(self.state.load_spotify_check_outcomes(), {
            "first": {"at": self.now.timestamp(), "outcome": "failed"},
            "last": {"at": self.now.timestamp(), "outcome": "succeeded"},
        })

    def test_saves_rate_limit_as_last_outcome_without_advancing_schedule(self):
        self.lookup_snapshot.side_effect = rate_limit("600")
        with (
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt),
            self.assertLogs(self.monitor.LOG, "WARNING"),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)

        self.lookup_snapshot.assert_called_once_with("first")
        self.assertEqual(self.state.load_playlist_checks(), {})
        self.assertEqual(self.state.load_spotify_check_outcomes(), {
            "first": {"at": self.now.timestamp(), "outcome": "rate_limited"},
        })

    def test_once_returns_failure_without_another_request_or_sleep_after_rate_limit(self):
        self.lookup_snapshot.side_effect = rate_limit("600")

        with patch.object(self.monitor.time, "sleep") as sleep:
            with self.assertLogs(self.monitor.LOG, "WARNING"):
                self.assertEqual(self.monitor.main(["--once", "--config", str(self.config)]), 1)

        self.lookup_snapshot.assert_called_once_with("first")
        sleep.assert_not_called()

    def test_automatic_audio_runs_during_spotify_backoff(self):
        self.state.save_spotify_backoff(self.now + timedelta(hours=12), "QUOTA_EXCEEDED")
        with (
            patch.dict(os.environ, {"BEETLIST_STAGE_LOSSLESS_UPGRADES": "1"}),
            patch.object(self.monitor, "run_audio_jobs") as audio,
            patch.object(self.monitor.time, "sleep", side_effect=KeyboardInterrupt),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)

        self.lookup_snapshot.assert_not_called()
        audio.assert_called_once_with(self.config, automatic=True, stage_upgrades=True)

    def test_a_new_playlist_is_downloaded_right_after_its_first_check(self):
        order = []

        def check(*args, **options):
            order.append("check")
            options["checked"]("new")
            self.read_state.return_value = {"new_missing_downloads": ["track"]}
            return True

        def audio(config, *, automatic, stage_upgrades):
            order.append("scheduled downloads" if automatic else "downloads")
            if not automatic:
                raise KeyboardInterrupt
            self.config.write_text("playlists: [{name: New, playlist_id: new, m3u_name: New.m3u8}]")

        self.config.write_text("playlists: []")
        with (
            patch.object(self.monitor, "poll_once", side_effect=check), patch.object(self.monitor, "refresh_reports"),
            patch.object(self.monitor, "run_audio_jobs", side_effect=audio),
            patch.object(self.monitor.time, "sleep", side_effect=[None, KeyboardInterrupt]) as sleep,
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)
        self.assertEqual(order, ["scheduled downloads", "check", "downloads"])
        self.assertEqual(sleep.call_count, 1)

    def test_audio_schedule_uses_the_saved_interval_during_metadata_backoff(self):
        audio_settings = importlib.import_module("audio_settings")
        config_module = importlib.import_module("playlist_config")
        database = self.config.with_suffix(".sqlite3")
        config_module.import_playlist_settings(self.config, database)
        settings = {"interval_seconds": 60, "download_history_limit": 100, "replacement_history_limit": 10}
        audio_settings.save_audio_settings(database, settings)
        self.state.save_spotify_backoff(self.now + timedelta(hours=12), "QUOTA_EXCEEDED")
        elapsed = 0
        attempts = []

        def run(*args, automatic, **kwargs):
            if automatic:
                attempts.append(elapsed)

        def sleep(seconds):
            nonlocal elapsed
            if elapsed >= 180:
                raise KeyboardInterrupt
            elapsed += seconds
            if elapsed == 60:
                audio_settings.save_audio_settings(database, {**settings, "interval_seconds": 120})

        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": ""}),
            patch.object(self.monitor, "run_audio_jobs", side_effect=run),
            patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(self.monitor.time, "sleep", side_effect=sleep),
        ):
            self.assertEqual(self.monitor.main(["--config", str(database)]), 0)

        self.assertEqual(attempts, [0, 120])
        self.lookup_snapshot.assert_not_called()

    def run_with_soulseek(self, step, *arguments, until=100, requests=""):
        """Run the monitor on a simulated clock during a Spotify wait. Return when Soulseek and audio work ran."""
        self.state.save_spotify_backoff(self.now + timedelta(hours=12), "QUOTA_EXCEEDED")
        elapsed, steps, passes = 0, [], []

        def sleep(seconds):
            nonlocal elapsed
            elapsed += seconds
            if elapsed >= until:
                raise KeyboardInterrupt

        def move(*_args, **_kwargs):
            steps.append(elapsed)
            return step(len(steps))

        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": requests}),
            patch.object(self.monitor, "run_audio_jobs", side_effect=lambda *_args, **_kwargs: passes.append(elapsed)),
            patch.object(self.monitor, "step_soulseek", side_effect=move),
            patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(self.monitor.time, "sleep", side_effect=sleep),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config), *arguments]), 0)
        return steps, passes

    def test_soulseek_steps_every_15_seconds_only_while_there_is_work(self):
        steps, passes = self.run_with_soulseek(lambda count: count < 4, until=4000)
        self.assertEqual(passes, [0, 1800, 3600])
        self.assertEqual(steps, [0, 15, 30, 45, 1800, 3600])

    def test_a_soulseek_error_does_not_stop_the_monitor(self):
        def fail(_count):
            raise ValueError("fixture")

        with self.assertLogs(self.monitor.LOG, "ERROR") as logs:
            steps, passes = self.run_with_soulseek(fail, until=130)
        self.assertEqual((steps, passes), ([0, 60, 120], [0]))
        self.assertEqual(len(logs.output), 3)

    def test_library_only_and_single_checks_never_use_soulseek(self):
        self.assertEqual(self.run_with_soulseek(lambda _count: True, "--library-only")[0], [])
        with patch.object(self.monitor, "step_soulseek") as step, patch.object(self.monitor, "poll_once", return_value=True), \
                patch.object(self.monitor, "refresh_reports"):
            self.monitor.main(["--once", "--config", str(self.config)])
        step.assert_not_called()

    def test_audio_runs_when_the_pause_ends(self):
        cooldowns = importlib.import_module("provider_cooldowns")
        self.state.save_spotify_backoff(self.now + timedelta(hours=12), "QUOTA_EXCEEDED")
        elapsed = 0
        passes = []
        self.clock.side_effect = lambda: self.now + timedelta(seconds=elapsed)

        def run(*_args, automatic, **_kwargs):
            if automatic:
                passes.append(elapsed)
            if not elapsed:
                cooldowns.record_outcomes([
                    {"provider": "ext:tidal-web", "outcome": "verification_paused", "cooldown_seconds": 600},
                ], {}, self.now)

        def sleep(seconds):
            nonlocal elapsed
            if elapsed >= 2400:
                raise KeyboardInterrupt
            elapsed += seconds

        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": ""}),
            patch.object(self.monitor, "run_audio_jobs", side_effect=run),
            patch.object(self.monitor.time, "monotonic", side_effect=lambda: elapsed),
            patch.object(self.monitor.time, "sleep", side_effect=sleep),
        ):
            self.assertEqual(self.monitor.main(["--config", str(self.config)]), 0)
        self.assertEqual(passes, [0, 600, 2400])

    def test_snapshot_only_skips_unchanged_playlist_with_retryable_missing_track(self):
        self.read_state.return_value = {
            **CONFIRMED, "missing": [{"spotify_track_id": "pending"}],
            "last_reconciled_snapshot_id": None,
        }
        self.assertTrue(self.monitor.poll_once(self.config, snapshot_only=True))
        self.sync.assert_not_called()

    def test_publishes_orphan_report_when_enabled(self):
        with patch.dict(os.environ, {"BEETLIST_PUBLISH_ORPHAN_REPORT": "1"}), patch.object(
            self.monitor, "publish_report",
        ) as publish:
            self.assertEqual(self.monitor.main(["--once", "--config", str(self.config)]), 0)
        publish.assert_called_once_with(config_file=self.config)
        self.sync.assert_not_called()

    def test_orphan_report_failure_does_not_fail_the_poll(self):
        with patch.dict(os.environ, {"BEETLIST_PUBLISH_ORPHAN_REPORT": "1"}), patch.object(
            self.monitor, "publish_report", side_effect=OSError("report fixture failed"),
        ), self.assertLogs("monitor", level="ERROR") as logs:
            self.assertEqual(self.monitor.main(["--once", "--config", str(self.config)]), 0)
        self.assertIn("Could not publish the orphan report", "\n".join(logs.output))
