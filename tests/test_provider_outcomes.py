import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"


class FileReasonTests(unittest.TestCase):
    def test_only_fixed_reasons_and_counts_are_kept(self):
        with patch.object(sys, "path", [str(APP_DIR), *sys.path]):
            outcomes = importlib.import_module("provider_outcomes")
        row = {"provider": "slskd", "outcome": "no_search_match"}
        reasons = {"vinyl": 2, "Music\\peer\\Track.flac": 1, "hires": True, "not FLAC": -1, "different title": "5"}
        self.assertEqual(outcomes.validated_outcomes([{**row, "file_reasons": reasons}]), [{**row, "file_reasons": {"vinyl": 2}}])
        self.assertEqual(outcomes.validated_outcomes([{**row, "file_reasons": "vinyl"}, row]), [row, row])
        downloaded = {"provider": "slskd", "outcome": "downloaded"}
        self.assertEqual(outcomes.validated_outcomes([{**downloaded, "file_reasons": {"vinyl": 1}}]), [downloaded])

    def test_a_blocked_artist_is_only_named_for_searches_without_a_file(self):
        with patch.object(sys, "path", [str(APP_DIR), *sys.path]):
            outcomes = importlib.import_module("provider_outcomes")
        row = {"provider": "slskd", "outcome": "no_search_match"}
        self.assertEqual(outcomes.validated_outcomes([{**row, "artist_blocked": True}]), [{**row, "artist_blocked": True}])
        self.assertEqual(outcomes.validated_outcomes([{**row, "artist_blocked": "Artist"}]), [row])
        self.assertEqual(outcomes.validated_outcomes([{**row, "outcome": "failed", "artist_blocked": True}]), [{**row, "outcome": "failed"}])

    def test_only_a_fixed_reason_explains_a_file_that_is_no_better(self):
        with patch.object(sys, "path", [str(APP_DIR), *sys.path]):
            outcomes = importlib.import_module("provider_outcomes")
        row = {"provider": "slskd", "outcome": "not_better"}
        for reason in ("same", "transcode", "vinyl", "no_gain", "refused_before"):
            self.assertEqual(outcomes.validated_outcomes([{**row, "reason": reason}]), [{**row, "reason": reason}])
        for reason in ("Music\\peer", 1, ["same"], None):
            self.assertEqual(outcomes.validated_outcomes([{**row, "reason": reason}]), [row])
        self.assertEqual(outcomes.validated_outcomes([{**row, "outcome": "failed", "reason": "same"}]), [{**row, "outcome": "failed"}])

    def test_only_a_fixed_reason_explains_an_unusable_or_unfinished_file(self):
        with patch.object(sys, "path", [str(APP_DIR), *sys.path]):
            outcomes = importlib.import_module("provider_outcomes")
        known = {"rejected_result": ("rejected_audio", "damaged", "wrong_quality", "wrong_file", "not_flac", "could_not_compare"),
                 "failed": ("not_finished", "search")}
        for outcome, reasons in known.items():
            row = {"provider": "slskd", "outcome": outcome}
            for reason in reasons:
                self.assertEqual(outcomes.validated_outcomes([{**row, "reason": reason}]), [{**row, "reason": reason}])
            for reason in ("Music\\peer", "same", 1, None):
                self.assertEqual(outcomes.validated_outcomes([{**row, "reason": reason}]), [row])


if __name__ == "__main__":
    unittest.main()
