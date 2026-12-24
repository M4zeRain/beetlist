import importlib
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
YTPTUBE = {"BEETLIST_YTPTUBE_URL": "http://ytptube.example", "BEETLIST_YTPTUBE_API_KEY_FILE": "/run/key"}
SLSKD = {"BEETLIST_SLSKD_URL": "http://slskd.example", "BEETLIST_SLSKD_API_KEY_FILE": "/run/key", "BEETLIST_SLSKD_DOWNLOAD_DIR": "/downloads"}


class DownloadOrderTests(unittest.TestCase):
    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.order = importlib.import_module("download_order")
        self.enterContext(patch.object(importlib.import_module("state_store"), "STATE_DIR", self.state))
        self.file = self.state / ".download-sources.json"

    def states(self, *, search=True, replacement_search=True):
        settings = SimpleNamespace(search_enabled=search, replacement_search_enabled=replacement_search)
        return {row["kind"]: {step["source"]: step["state"] for step in row["steps"]} for row in self.order.download_order(settings)}

    def test_each_kind_of_download_has_its_own_order(self):
        self.order.remember(soulseek=True, web=True, providers=["ext:qobuz-web", "ext:deezer"])
        settings = SimpleNamespace(search_enabled=True, replacement_search_enabled=True)
        self.assertEqual([(row["kind"], [step["source"] for step in row["steps"]]) for row in self.order.download_order(settings)], [
            ("missing", ["lossless", "soulseek", "web"]), ("upgrade", ["lossless", "soulseek"]), ("incorrect", ["lossless", "web"])])
        for row in self.order.download_order(settings):
            self.assertEqual(row["steps"][0], {"source": "lossless", "state": "on", "providers": ["ext:qobuz-web", "ext:deezer"]})
            self.assertEqual({step["state"] for step in row["steps"]}, {"on"})

    def test_steps_say_what_is_off_or_not_connected(self):
        self.order.remember(soulseek=False, web=True)
        self.assertEqual(self.states(search=False), {
            "missing": {"lossless": "on", "soulseek": "not_connected", "web": "link"},
            "upgrade": {"lossless": "on", "soulseek": "not_connected"}, "incorrect": {"lossless": "on", "web": "on"}})
        self.assertEqual(self.states(replacement_search=False)["incorrect"]["web"], "link")
        self.order.remember(web=False)
        self.assertEqual(self.states(search=False)["missing"]["web"], "not_connected")

    def test_automatic_upgrades_that_are_off_are_mentioned(self):
        settings = SimpleNamespace(search_enabled=True, replacement_search_enabled=True)
        for value in (None, True, False):
            if value is not None:
                self.order.remember(automatic_upgrades=value)
            self.assertEqual([row.get("only_requested") for row in self.order.download_order(settings)], [None, value is False, None])

    def test_nothing_is_claimed_before_the_monitor_reported(self):
        for content in (None, "damaged", "[]", '{"soulseek": "yes", "web": 1, "providers": "ext:deezer"}'):
            with self.subTest(content):
                if content is not None:
                    self.file.write_text(content)
                self.assertEqual(self.states()["missing"], {"lossless": "on", "soulseek": "unknown", "web": "unknown"})
                [first, *_] = self.order.download_order(SimpleNamespace(search_enabled=True, replacement_search_enabled=True))
                self.assertEqual(first["steps"][0]["providers"], [])

    def test_the_file_is_written_only_when_something_changed(self):
        self.order.remember(soulseek=True, web=True)
        self.order.remember(providers=["ext:deezer"])
        self.assertEqual(json.loads(self.file.read_text()), {"soulseek": True, "web": True, "providers": ["ext:deezer"]})
        with patch.object(self.order, "_write_json") as write:
            self.order.remember(soulseek=True, web=True)
            self.order.remember(providers=["ext:deezer"])
            write.assert_not_called()
        with patch.object(self.order, "_write_json", side_effect=OSError), self.assertLogs(self.order.LOG, "WARNING"):
            self.order.remember(soulseek=False)

    def test_the_monitor_reports_its_connections(self):
        jobs = importlib.import_module("audio_jobs")
        for environment, expected in (({}, (False, False)), (YTPTUBE, (False, True)), (SLSKD, (True, False))):
            clean = {key: value for key, value in os.environ.items() if not key.startswith(("BEETLIST_YTPTUBE_", "BEETLIST_SLSKD_"))}
            with self.subTest(expected), patch.dict(os.environ, {**clean, **environment}, clear=True):
                jobs.report_connections(automatic_upgrades=False)
                saved = json.loads(self.file.read_text())
                self.assertEqual((saved["soulseek"], saved["web"], saved["automatic_upgrades"]), (*expected, False))

    def test_providers_from_a_downloader_are_validated(self):
        outcomes = importlib.import_module("provider_outcomes")
        attempt = self.state / "attempt"
        attempt.mkdir()
        path = attempt / outcomes.PROVIDERS_FILENAME
        self.assertEqual(outcomes.read_providers(attempt), [])
        for content, expected in (('["ext:deezer", "ext:amazon"]', ["ext:deezer", "ext:amazon"]), ('["<b>", "ext:deezer"]', []),
                                  ('{"a": 1}', []), ("damaged", []), ("[1]", [])):
            path.write_text(content)
            self.assertEqual(outcomes.read_providers(attempt), expected)


if __name__ == "__main__":
    unittest.main()
