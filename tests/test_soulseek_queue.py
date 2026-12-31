import importlib
import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
ONE, TWO, THREE = "1" * 22, "2" * 22, "3" * 22
COPY = "a" * 64
WEEK = timedelta(days=7)


class SoulseekQueueTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.queue = importlib.import_module("soulseek_queue")
        self.backoff = importlib.import_module("failure_backoff")
        state_store = importlib.import_module("state_store")
        self.state = Path(self.enterContext(TemporaryDirectory())) / "playlists"
        self.enterContext(patch.object(state_store, "STATE_DIR", self.state))
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_SLSKD_URL": "http://slskd:5030", "BEETLIST_SLSKD_API_KEY_FILE": "/key", "BEETLIST_SLSKD_DOWNLOAD_DIR": "/soulseek"}))
        self.at(NOW)

    def at(self, now):
        self.now = now
        self.enterContext(patch.object(self.backoff, "now_utc", return_value=now))
        self.enterContext(patch.object(self.queue, "now_utc", return_value=now))

    def queued(self):
        return [entry["track_id"][0] for entry in self.queue.load()["queue"]]

    def test_nothing_is_queued_when_slskd_is_not_configured(self):
        with patch.dict(os.environ, {"BEETLIST_SLSKD_URL": ""}):
            self.assertFalse(self.queue.add(ONE, COPY, WEEK))
        self.assertFalse(self.state.exists())

    def test_a_track_is_queued_once(self):
        self.assertTrue(self.queue.add(ONE, COPY, WEEK))
        self.assertFalse(self.queue.add(ONE, COPY, WEEK))
        state = self.queue.load()
        state.update(queue=[], job={"track_id": ONE, "copy_id": COPY})
        self.queue.save(state)
        self.assertFalse(self.queue.add(ONE, COPY, WEEK, requested_at=NOW))
        self.assertEqual(self.queued(), [])

    def test_a_request_made_during_the_search_gets_another_one(self):
        self.queue.add(TWO, COPY, WEEK)
        state = self.queue.load()
        state["job"] = {"track_id": ONE, "copy_id": COPY, "started_at": NOW.isoformat()}
        self.queue.save(state)
        self.assertFalse(self.queue.add(ONE, COPY, WEEK))
        self.assertFalse(self.queue.add(ONE, COPY, WEEK, requested_at=NOW - timedelta(seconds=1)))
        self.assertEqual(self.queued(), ["2"])
        self.assertTrue(self.queue.add(ONE, COPY, WEEK, requested_at=NOW + timedelta(seconds=1)))
        self.assertFalse(self.queue.add(ONE, COPY, WEEK, requested_at=NOW + timedelta(seconds=1)))
        self.assertEqual(self.queued(), ["1", "2"])

    def test_a_failed_attempt_waits_longer_each_time_up_to_the_limit(self):
        limit = timedelta(hours=1, minutes=30)
        for wait in (timedelta(minutes=30), timedelta(hours=1), limit, limit):
            self.queue.finish_attempt(ONE, limit, None)
            finished = self.now
            self.at(finished + wait - timedelta(seconds=1))
            self.assertFalse(self.queue.add(ONE, COPY, limit))
            self.at(finished + wait)
        self.assertTrue(self.queue.add(ONE, COPY, limit))

    def test_a_newer_manual_request_skips_the_wait_once(self):
        self.queue.add(TWO, COPY, WEEK)
        self.queue.finish_attempt(ONE, WEEK, None)
        self.assertFalse(self.queue.add(ONE, COPY, WEEK, requested_at=NOW - timedelta(seconds=1)))
        self.assertTrue(self.queue.add(ONE, COPY, WEEK, requested_at=NOW + timedelta(seconds=1)))
        self.assertEqual(self.queued(), ["1", "2"])

    def test_a_manual_request_moves_a_waiting_track_forward(self):
        for track in (ONE, TWO, THREE):
            self.queue.add(track, COPY, WEEK)
        self.assertTrue(self.queue.add(THREE, COPY, WEEK, requested_at=NOW))
        self.assertFalse(self.queue.add(THREE, COPY, WEEK, requested_at=NOW))
        self.assertEqual(self.queued(), ["3", "1", "2"])

    def test_missing_tracks_wait_behind_requests_and_before_upgrades(self):
        four, five = "4" * 22, "5" * 22
        self.queue.add(ONE, COPY, WEEK)
        self.assertTrue(self.queue.add(TWO, None, WEEK))
        self.assertTrue(self.queue.add(THREE, None, WEEK))
        self.assertFalse(self.queue.add(THREE, None, WEEK))
        self.queue.add(four, COPY, WEEK)
        self.queue.add(five, COPY, WEEK, requested_at=NOW)
        self.assertEqual(self.queued(), ["5", "2", "3", "1", "4"])
        self.assertTrue(self.queue.add(THREE, None, WEEK, requested_at=NOW))
        self.assertEqual(self.queued(), ["3", "5", "2", "1", "4"])
        self.assertTrue(self.queue.waits(TWO))
        self.assertFalse(self.queue.waits(ONE))
        # A version that doesn't know missing tracks drops entries without a copy.
        self.assertEqual([entry["track_id"][0] for entry in self.queue.load()["queue"] if "copy_id" in entry], ["5", "1", "4"])
        self.assertEqual(self.queue.public_progress(self.queue.load())[TWO, None], {"phase": "queued", "percent": None})

    def test_a_missing_track_keeps_the_wait_of_its_upgrades(self):
        self.queue.finish_attempt(ONE, WEEK, None)
        self.assertFalse(self.queue.add(ONE, None, WEEK))
        self.at(NOW + timedelta(minutes=30))
        self.assertTrue(self.queue.add(ONE, None, WEEK))

    def test_a_new_turn_for_soulseek_takes_the_lossy_one_back(self):
        self.queue.give_next_turn(ONE)
        self.queue.give_next_turn(ONE)
        self.queue.give_next_turn(TWO)
        self.assertEqual(self.queue.load()["lossy"], {ONE: None, TWO: None})
        saved = self.queue.state_path().stat().st_mtime_ns
        self.queue.end_next_turns({THREE})
        self.assertEqual(self.queue.state_path().stat().st_mtime_ns, saved)
        self.queue.add(ONE, None, WEEK, requested_at=NOW)
        self.assertEqual(self.queue.next_turns(), {TWO})
        self.queue.end_next_turns({TWO})
        self.assertEqual(self.queue.next_turns(), set())
        self.assertEqual(self.queued(), ["1"])

    def test_searches_are_spaced_and_limited(self):
        state = self.queue.load()
        self.assertTrue(self.queue.search_allowed(state, NOW))
        self.queue.record_search_start(state, NOW)
        self.queue.save(state)
        state = self.queue.load()
        self.assertFalse(self.queue.search_allowed(state, NOW + timedelta(seconds=9)))
        self.assertTrue(self.queue.search_allowed(state, NOW + timedelta(seconds=10)))
        for number in range(1, 30):
            self.queue.record_search_start(state, NOW + timedelta(minutes=number))
        self.assertFalse(self.queue.search_allowed(state, NOW + timedelta(minutes=59)))
        self.assertTrue(self.queue.search_allowed(state, NOW + timedelta(minutes=60)))
        self.queue.record_search_start(state, NOW + timedelta(minutes=60))
        self.assertEqual(len(state["searches"]), 30)

    def test_a_clock_that_moved_back_does_not_block_searches(self):
        state = self.queue.load()
        self.queue.record_search_start(state, NOW + timedelta(days=400))
        self.assertTrue(self.queue.search_allowed(state, NOW))

    def test_a_damaged_queue_file_starts_empty(self):
        self.state.mkdir(parents=True)
        for text in ("{", "[]", '{"queue": 3, "job": [], "searches": {}, "cleanup": null}', '{"queue": [{"track_id": 1}, null]}'):
            with self.subTest(text=text):
                (self.state / ".soulseek.json").write_text(text)
                self.assertEqual(self.queue.load(), {"queue": [], "job": None, "searches": [], "cleanup": [], "lossy": {}, "asked": {}, "blocked": {}})

    def test_blocked_artists_are_remembered_for_a_month(self):
        self.state.mkdir(parents=True)
        saved = {"new": (NOW - timedelta(days=29)).isoformat(), "old": (NOW - timedelta(days=31)).isoformat(), "damaged": 3}
        (self.state / ".soulseek.json").write_text(json.dumps({"blocked": saved}))
        self.assertEqual(self.queue.load()["blocked"], {"new": saved["new"]})
        (self.state / ".soulseek.json").write_text('{"blocked": ["new"]}')
        self.assertEqual(self.queue.load()["blocked"], {})


if __name__ == "__main__":
    unittest.main()
