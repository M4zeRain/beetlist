import importlib
import json
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
YTPTUBE = {"BEETLIST_YTPTUBE_URL": "http://ytptube.example", "BEETLIST_YTPTUBE_API_KEY_FILE": "/run/key"}
SLSKD = {"BEETLIST_SLSKD_URL": "http://slskd.example", "BEETLIST_SLSKD_API_KEY_FILE": "/run/key", "BEETLIST_SLSKD_DOWNLOAD_DIR": "/downloads"}
DOWNLOADER = {"BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader"}
NOTHING = {"lossless": False, "soulseek": False, "web": False}


class DownloadOrderTests(unittest.TestCase):
    """The monitor reports what it can use, and the dashboard shows it."""

    def setUp(self):
        self.state = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.order, self.sources = importlib.import_module("download_order"), importlib.import_module("download_sources")
        self.enterContext(patch.object(importlib.import_module("state_store"), "STATE_DIR", self.state))
        self.file = self.state / ".download-sources.json"
        self.config = self.state / "settings.sqlite3"
        yaml = self.state / "playlists.yaml"
        yaml.write_text("playlists: [{name: Example, playlist_id: example, m3u_name: Example.m3u8}]")
        importlib.import_module("playlist_config").import_playlist_settings(yaml, self.config)

    def choose(self, mode="automatic", **enabled):
        steps = {kind: [{"source": source, "enabled": source in enabled.get(kind, sources)} for source in sources]
                 for kind, sources in self.sources.SOURCES.items()}
        self.sources.save_settings(self.config, {"steps": steps, "upgrades": mode, "import_web": False})

    def usable(self):
        return {kind: self.sources.usable(self.config, kind) for kind in self.sources.SOURCES}

    def test_sources_that_are_not_connected_are_left_out(self):
        self.choose()
        everything = {"missing": ("lossless", "soulseek", "web"), "upgrade": ("lossless", "soulseek"), "incorrect": ("lossless", "soulseek", "web")}
        self.assertEqual(self.usable(), everything)  # The monitor didn't report yet.
        self.order.remember(lossless=False, soulseek=True, web=True)
        self.assertEqual(self.usable(), {kind: sources[1:] for kind, sources in everything.items()})
        self.order.remember(**NOTHING)
        self.assertEqual(self.usable(), {kind: () for kind in everything})

    def test_the_reason_for_a_refused_search_is_named(self):
        self.choose()
        self.assertIsNone(self.sources.refusal(self.config, "upgrade"))
        self.choose("never")
        self.assertIn("turned off", self.sources.refusal(self.config, "upgrade"))
        self.assertIsNone(self.sources.refusal(self.config, "missing"))
        self.choose(missing=())
        self.assertIn("for missing tracks", self.sources.refusal(self.config, "missing"))
        with patch.dict(os.environ, {"BEETLIST_LIBRARY_ONLY": "1"}):
            for kind in self.sources.SOURCES:
                self.assertIn("doesn't download", self.sources.refusal(self.config, kind))

    def test_upgrades_default_to_what_the_monitor_reported(self):
        for reported, mode in ((None, "automatic"), (False, "ask"), (True, "automatic")):
            if reported is not None:
                self.order.remember(automatic_upgrades=reported)
            self.assertEqual(self.sources.reported_settings(self.config).upgrades, mode)
        self.choose("never")
        self.assertEqual(self.sources.reported_settings(self.config).upgrades, "never")

    def test_nothing_is_claimed_before_the_monitor_reported(self):
        for content in (None, "damaged", "[]", '{"soulseek": "yes", "web": 1, "providers": "ext:deezer"}'):
            with self.subTest(content):
                if content is not None:
                    self.file.write_text(content)
                shown = self.sources.public_settings(self.sources.reported_settings(self.config))
                self.assertEqual((shown["connected"], shown["providers"]), (dict.fromkeys(NOTHING), []))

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
        clean = {key: value for key, value in os.environ.items() if not key.startswith("BEETLIST_")}
        for environment, name in (({}, None), (YTPTUBE, "web"), (SLSKD, "soulseek"), (DOWNLOADER, "lossless")):
            with self.subTest(name), patch.dict(os.environ, {**clean, **environment}, clear=True):
                jobs.report_connections(automatic_upgrades=False)
                expected = {**NOTHING, **({name: True} if name else {}), "automatic_upgrades": False}
                self.assertEqual(json.loads(self.file.read_text()), expected)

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
