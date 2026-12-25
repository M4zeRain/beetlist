import importlib
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
NOW = datetime(2026, 12, 25, 14, 0, tzinfo=timezone.utc)


class ServiceProblemTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.problems = importlib.import_module("service_problems")
        state_store = importlib.import_module("state_store")
        self.enterContext(patch.object(state_store, "STATE_DIR", root / "playlists"))
        self.file = root / "playlists" / ".service-problems.json"
        self.now = NOW
        self.enterContext(patch.object(self.problems, "now_utc", side_effect=lambda: self.now))

    def current(self, **later):
        return self.problems.current(NOW + timedelta(**later))

    def test_a_refused_sign_in_counts_at_once(self):
        self.problems.failed("spotify_sign_in")
        self.assertEqual(self.current(), {"spotify_sign_in": {
            "since": NOW.isoformat(), "last_at": NOW.isoformat(), "count": 1}})

    def test_an_unreachable_service_counts_after_half_an_hour(self):
        self.fail_until(minutes=29)
        self.assertEqual(self.current(minutes=29), {})
        self.fail_until(minutes=30)
        self.assertEqual(set(self.current(minutes=30)), {"slskd", "library"})

    def fail_until(self, *, minutes):
        while self.now <= NOW + timedelta(minutes=minutes):
            for name in ("slskd", "library"):
                self.problems.failed(name)
            self.now += timedelta(minutes=1)

    def test_one_failure_is_no_outage_however_long_the_next_try_takes(self):
        self.problems.failed("slskd")
        self.assertEqual(self.current(hours=5), {})
        # The machine was off, and the service starts later than BeetList.
        self.now += timedelta(hours=1)
        self.problems.failed("slskd")
        self.assertEqual(self.current(hours=1), {})
        self.assertEqual(self.problems.load()["slskd"]["since"], self.now.isoformat())

    def test_a_known_outage_goes_on_after_a_long_pause(self):
        self.fail_until(minutes=30)
        self.now += timedelta(hours=3)
        self.problems.failed("slskd")
        self.assertEqual(self.current(hours=4)["slskd"]["since"], NOW.isoformat())

    def test_the_downloader_counts_after_three_failures_in_a_row(self):
        self.problems.failed("downloader")
        self.problems.failed("downloader")
        self.assertEqual(self.current(days=1), {})
        self.problems.failed("downloader")
        self.assertEqual(self.current()["downloader"]["count"], 3)

    def test_an_old_downloader_problem_ends_when_nothing_is_downloaded_any_more(self):
        for _ in range(3):
            self.problems.failed("downloader")
        self.assertIn("downloader", self.current(days=8))
        self.assertEqual(self.current(days=8, seconds=1), {})
        self.now += timedelta(days=9)
        self.problems.failed("downloader")
        self.assertEqual(self.current(days=9), {})
        self.assertEqual(self.problems.load()["downloader"], {
            "since": self.now.isoformat(), "last_at": self.now.isoformat(), "count": 1})

    def test_ytptube_counts_after_failures_of_three_tracks(self):
        for track in ("one", "two", "one", "two"):
            self.problems.failed("ytptube", about=track)
        self.now += timedelta(days=1)
        self.assertEqual(self.current(days=1), {})
        self.problems.failed("ytptube", about="three")
        self.assertEqual(self.current(days=8)["ytptube"], {
            "since": NOW.isoformat(), "last_at": self.now.isoformat(), "count": 3, "about": ["one", "two", "three"]})
        self.problems.failed("ytptube", about="four")
        self.assertEqual(self.problems.load()["ytptube"]["count"], 4)
        self.assertEqual(self.current(days=9, seconds=1), {})
        self.problems.worked("ytptube")
        self.assertEqual(self.problems.load(), {})

    def test_a_short_ytptube_restart_is_no_problem_however_many_tracks_fail(self):
        for track in range(20):
            self.problems.failed("ytptube", about=str(track))
        self.assertEqual(self.current(minutes=1), {})
        self.now += timedelta(minutes=29)
        self.problems.failed("ytptube", about="0")
        self.assertEqual(self.current(minutes=29), {})
        self.now += timedelta(minutes=1)
        self.problems.failed("ytptube", about="0")
        self.assertEqual(set(self.current(minutes=30)), {"ytptube"})

    def test_a_delivered_track_does_not_count_any_more(self):
        for track in ("one", "two"):
            self.problems.failed("ytptube", about=track)
        self.problems.worked("ytptube", about="other")
        self.problems.worked("ytptube", about="one")
        saved = self.problems.load()["ytptube"]
        self.assertEqual((saved["count"], saved["about"]), (1, ["two"]))
        self.problems.worked("ytptube", about="two")
        self.assertEqual(self.problems.load(), {})

    def test_repeats_keep_the_start(self):
        self.problems.failed("slskd")
        for _ in range(2):
            self.now += timedelta(minutes=20)
            self.problems.failed("slskd")
        self.assertEqual(self.current(minutes=40)["slskd"], {
            "since": NOW.isoformat(), "last_at": self.now.isoformat(), "count": 3})

    def test_a_working_service_ends_only_its_own_problem(self):
        self.problems.failed("slskd")
        self.problems.failed("spotify_sign_in")
        self.problems.worked("slskd")
        self.assertEqual(set(json.loads(self.file.read_text())), {"spotify_sign_in"})
        saved = self.file.stat()
        self.problems.worked("slskd")
        self.assertEqual(self.file.stat().st_ino, saved.st_ino)

    def test_nothing_is_saved_while_everything_works(self):
        self.problems.worked("slskd")
        self.assertFalse(self.file.parent.exists())

    def test_a_damaged_file_starts_over_but_is_not_taken_for_no_problems(self):
        self.problems.failed("slskd")
        for damaged in ("{", "[]"):
            with self.subTest(damaged=damaged):
                self.file.write_text(damaged)
                self.problems.worked("slskd")
                with self.assertRaises(ValueError):
                    self.current(hours=1)
                self.problems.failed("spotify_sign_in")
                self.assertEqual(set(self.current(hours=1)), {"spotify_sign_in"})

    def test_damaged_and_unknown_entries_are_left_out(self):
        self.problems.failed("spotify_sign_in")
        saved = json.loads(self.file.read_text())
        self.file.write_text(json.dumps({
            **saved, "slskd": {"since": "yesterday", "last_at": NOW.isoformat(), "count": 1}, "library": 5,
            "downloader": {"since": NOW.isoformat(), "last_at": NOW.isoformat(), "count": "many"},
            "other": saved["spotify_sign_in"]}))
        self.assertEqual(set(self.current(days=1)), {"spotify_sign_in"})
        self.problems.failed("library")
        self.assertEqual(self.problems.load()["library"]["count"], 1)

    def test_storage_errors_do_not_interrupt_the_work(self):
        self.file.parent.parent.mkdir(exist_ok=True)
        self.file.parent.write_text("not a folder")
        self.problems.failed("slskd")
        self.problems.worked("slskd")


if __name__ == "__main__":
    unittest.main()
