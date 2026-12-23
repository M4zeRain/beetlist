import importlib
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
TIDAL, QOBUZ = "ext:tidal-web", "ext:qobuz-web"


def paused(provider, seconds, outcome="verification_paused"):
    return {"provider": provider, "outcome": outcome, "cooldown_seconds": seconds}


class ProviderCooldownTests(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            self.cooldowns = importlib.import_module("provider_cooldowns")
            state_store = importlib.import_module("state_store")
        self.state = Path(self.enterContext(TemporaryDirectory())) / "playlists"
        self.enterContext(patch.object(state_store, "STATE_DIR", self.state))
        self.file = self.state / ".provider-cooldowns.json"

    def test_a_reported_pause_is_kept_until_it_ends(self):
        self.cooldowns.record_outcomes([paused(TIDAL, 2400)], {}, NOW)
        self.assertEqual(self.cooldowns.load_cooldowns(NOW), {TIDAL: NOW + timedelta(minutes=40)})
        self.assertEqual(self.cooldowns.load_cooldowns(NOW + timedelta(minutes=40)), {})

    def test_a_shorter_report_does_not_shorten_a_pause(self):
        self.cooldowns.record_outcomes([paused(TIDAL, 2400)], {}, NOW)
        self.cooldowns.record_outcomes([paused(TIDAL, 60)], {}, NOW)
        self.assertEqual(self.cooldowns.load_cooldowns(NOW), {TIDAL: NOW + timedelta(minutes=40)})

    def test_a_failed_verification_counts_as_a_pause_only_with_an_end(self):
        failed = {"provider": TIDAL, "outcome": "verification_failed"}
        for row, expected in ((failed, None), ({**failed, "cooldown_seconds": 300}, NOW + timedelta(minutes=5))):
            with self.subTest(row):
                self.assertEqual(self.cooldowns.every_provider_paused([row]), expected is not None)
                self.cooldowns.record_outcomes([row], {}, NOW)
                self.assertEqual(self.cooldowns.all_paused_until(NOW), expected)

    def test_an_answer_ends_a_pause(self):
        for outcome, ended in (("not_found", True), ("downloaded", True), ("skipped", False), ("timed_out", False)):
            with self.subTest(outcome):
                self.cooldowns.record_outcomes([paused(TIDAL, 2400), paused(QOBUZ, 2400)], {}, NOW)
                self.cooldowns.record_outcomes([{"provider": TIDAL, "outcome": outcome}], {}, NOW)
                self.assertEqual(TIDAL not in self.cooldowns.load_cooldowns(NOW), ended)
                self.assertIn(QOBUZ, self.cooldowns.load_cooldowns(NOW))

    def test_own_skip_does_not_extend_a_pause(self):
        self.cooldowns.record_outcomes([paused(TIDAL, 600)], {}, NOW)
        sent = self.cooldowns.load_cooldowns(NOW)
        later = NOW + timedelta(minutes=5)
        self.cooldowns.record_outcomes([paused(TIDAL, 600, "provider_cooldown")], sent, later)
        self.assertEqual(self.cooldowns.load_cooldowns(later), sent)

    def test_damaged_or_far_future_pauses_are_ignored(self):
        self.state.mkdir()
        far = (NOW + timedelta(days=30)).isoformat()
        for text in ("{", "[]", '{"providers": []}', '{"providers": {"ext:tidal-web": 4}}',
                     '{"providers": {"ext:tidal-web": {"until": 5}}, "all_paused_until": 5}',
                     '{"providers": {"ext:tidal-web": {"until": "2026-12-23T21:00:00"}}}',
                     json.dumps({"providers": {TIDAL: {"until": far}}, "all_paused_until": far})):
            with self.subTest(text):
                self.file.write_text(text, encoding="utf-8")
                self.assertEqual(self.cooldowns.load_cooldowns(NOW), {})
                self.assertIsNone(self.cooldowns.all_paused_until(NOW))
                self.cooldowns.record_outcomes([paused(QOBUZ, 60)], {}, NOW)
                self.assertEqual(self.cooldowns.load_cooldowns(NOW), {QOBUZ: NOW + timedelta(minutes=1)})

    def test_all_paused_lasts_until_the_first_provider_returns(self):
        self.cooldowns.record_outcomes([paused(TIDAL, 600), paused(QOBUZ, 60)], {}, NOW)
        self.assertEqual(self.cooldowns.all_paused_until(NOW), NOW + timedelta(minutes=1))
        self.assertIsNone(self.cooldowns.all_paused_until(NOW + timedelta(minutes=1)))
        self.cooldowns.record_outcomes([paused(TIDAL, 600), {"provider": QOBUZ, "outcome": "not_found"}], {}, NOW)
        self.assertIsNone(self.cooldowns.all_paused_until(NOW))

    def test_a_pause_without_an_end_is_not_guessed(self):
        self.cooldowns.record_outcomes([{"provider": TIDAL, "outcome": "verification_paused"}], {}, NOW)
        self.assertEqual(self.cooldowns.load_cooldowns(NOW), {})
        self.assertIsNone(self.cooldowns.all_paused_until(NOW))

    def test_nothing_is_written_without_a_pause(self):
        self.cooldowns.record_outcomes([{"provider": TIDAL, "outcome": "not_found"}], {}, NOW)
        self.assertFalse(self.file.exists())

    def test_a_failed_save_does_not_raise(self):
        self.state.parent.joinpath("playlists").write_text("a file, not a folder")
        with self.assertLogs(self.cooldowns.LOG, "WARNING"):
            self.cooldowns.record_outcomes([paused(TIDAL, 60)], {}, NOW)


if __name__ == "__main__":
    unittest.main()
