import hashlib
import json
import os
import socket
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fake_mornye import MANAGER, OPTIONS, write_command, write_package


APP = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP))

import audio_jobs
import download_order
import download_sources
import mornye_version
import service_problems
import state_store


class MornyeVersionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.site = self.root / "site"
        self.command = write_command(self.root / "mornye")
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_MORNYE_EXECUTABLE": str(self.command), "PYTHONPATH": os.pathsep.join((str(APP), str(self.site)))}))

    def check(self, **package):
        write_package(self.site, **package)
        return mornye_version.check()

    def test_a_fitting_version_is_named(self):
        self.assertEqual(self.check(version="2.3.7"), {"version": "2.3.7", "problem": None})

    def test_a_missing_option_is_found(self):
        for missing in OPTIONS:
            with self.subTest(missing=missing):
                write_command(self.command, options=[f"{name}-all" if name == missing else name for name in OPTIONS])
                self.assertEqual(self.check()["problem"], "options")

    def test_another_report_format_is_found(self):
        self.assertEqual(self.check(version="3.0.0", schema=2), {"version": "3.0.0", "problem": "report"})

    def test_changed_extensions_are_found(self):
        for manager in ("", MANAGER.replace("auto_install_downloads", "installs"), MANAGER.replace("install_from_file", "add")):
            with self.subTest(manager=manager[:40]):
                self.assertEqual(self.check(manager=manager)["problem"], "extensions")

    def test_what_cannot_be_checked_is_no_problem(self):
        self.assertIsNone(self.check(schema=None)["problem"])
        write_command(self.command, options=(), code=1)
        self.assertIsNone(self.check()["problem"])
        self.command.unlink()
        self.assertIsNone(self.check()["problem"])

    # The monitor's side

    def monitor(self, saved, executable="/app/app/mornye_worker.py"):
        exchange = self.root / "exchange"
        exchange.mkdir(exist_ok=True)
        (exchange / "mornye.json").write_text(saved)
        with (
            patch.dict(os.environ, {"BEETLIST_DOWNLOAD_EXCHANGE_DIR": str(exchange), "BEETLIST_DOWNLOADER_EXECUTABLE": executable}),
            patch.object(state_store, "STATE_DIR", self.root / "playlists"),
        ):
            audio_jobs.report_connections(automatic_upgrades=True)
            return download_sources.connected(), download_order.load(), service_problems.current(service_problems.now_utc())

    def test_a_version_that_does_not_fit_leaves_the_other_sources(self):
        connected, reported, problems = self.monitor('{"version": "3.0.0", "problem": "options"}')
        self.assertNotIn("lossless", connected)
        self.assertEqual((reported["lossless"], reported["mornye"]), (False, {"version": "3.0.0", "problem": "options"}))
        self.assertEqual(set(problems), {"mornye_version"})
        connected, reported, problems = self.monitor('{"version": "2.3.7", "problem": null}')
        self.assertIn("lossless", connected)
        self.assertEqual((reported["mornye"], problems), ({"version": "2.3.7", "problem": None}, {}))

    def test_the_same_answer_is_saved_once(self):
        self.monitor("{}", "/usr/local/bin/other")
        saved = (self.root / "playlists" / ".download-sources.json").stat()
        self.monitor("{}", "/usr/local/bin/other")
        self.assertEqual((self.root / "playlists" / ".download-sources.json").stat().st_ino, saved.st_ino)

    def test_a_missing_or_damaged_answer_stops_nothing(self):
        for saved in ("{", "[]", '{"version": 5, "problem": ["x"]}', "{}"):
            with self.subTest(saved=saved):
                connected, reported, problems = self.monitor(saved)
                self.assertIn("lossless", connected)
                self.assertEqual((reported.get("mornye"), problems), (None, {}))

    def test_an_answer_from_an_earlier_worker_does_not_count(self):
        exchange = self.root / "exchange"
        exchange.mkdir()
        with patch.dict(os.environ, {"BEETLIST_DOWNLOAD_EXCHANGE_DIR": str(exchange)}):
            def start_worker():
                (exchange / "download.sock").unlink(missing_ok=True)
                self.enterContext(socket.socket(socket.AF_UNIX)).bind(str(exchange / "download.sock"))
            start_worker()
            mornye_version.save({"version": "3.0.0", "problem": "options"})
            saved = (exchange / "mornye.json").read_text()
            self.assertNotIn("lossless", self.monitor(saved)[0])
            # A stopped worker leaves its answer, because no other one has taken over.
            (exchange / "download.sock").rename(exchange / "stopped.sock")
            self.assertNotIn("lossless", self.monitor(saved)[0])
            # An older downloader image opens the socket without saving an answer.
            start_worker()
            connected, reported, problems = self.monitor(saved)
        self.assertIn("lossless", connected)
        self.assertEqual((reported.get("mornye"), problems), (None, {}))

    def test_another_downloader_has_no_mornye_version(self):
        self.monitor('{"version": "3.0.0", "problem": "options"}')
        connected, reported, problems = self.monitor('{"version": "3.0.0", "problem": "options"}', "/usr/local/bin/other")
        self.assertIn("lossless", connected)
        self.assertEqual((reported.get("mornye"), problems), (None, {}))


class BundleTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.bundles, self.installed = self.root / "bundles", self.root / "installed"
        self.bundles.mkdir()
        for name in ("utilities.sflx", "deezer.sflx"):
            (self.bundles / name).write_text(f"newer {name}")

    def install(self, sums=None, **package):
        if sums is not None:
            (self.bundles / "bundles.sha256").write_text(sums)
        result = subprocess.run(
            [sys.executable, "-c", f"from pathlib import Path; from mornye_bundles import install_bundles; install_bundles(Path({str(self.bundles)!r}))"],
            env={**os.environ, "PYTHONPATH": os.pathsep.join((str(APP), str(write_package(self.root / "site", **package)))),
                 "BEETLIST_MORNYE_PROVIDERS": "ext:deezer", "MORNYE_FIXTURE_INSTALLED": str(self.installed)},
            capture_output=True, text=True, timeout=30)
        installed = self.installed.read_text().split() if self.installed.exists() else []
        self.installed.unlink(missing_ok=True)
        return result, installed

    def sums(self, **changes):
        rows = {name: hashlib.sha256((self.bundles / name).read_bytes()).hexdigest() for name in ("utilities.sflx", "deezer.sflx")}
        return "".join(f"{digest}  {name}\n" for name, digest in {**rows, **changes}.items())

    def test_the_checksum_file_replaces_the_built_in_checksums(self):
        result, installed = self.install()
        self.assertIn("checksum mismatch: utilities.sflx", result.stderr)
        self.assertEqual(installed, [])
        result, installed = self.install("# mine\n\n" + self.sums().replace("  deezer", " *deezer"))
        self.assertEqual((result.returncode, installed), (0, ["utilities.sflx", "deezer.sflx"]), result.stderr)

    def test_files_that_do_not_match_the_checksum_file_are_refused(self):
        for sums, message in ((self.sums(**{"deezer.sflx": "0" * 64}), "checksum mismatch: deezer.sflx"),
                              (self.sums().splitlines()[0], "no checksum for deezer.sflx"),
                              ("not a checksum\n", "bundles.sha256"), ("", "no checksum for utilities.sflx")):
            with self.subTest(message=message):
                result, installed = self.install(sums)
                self.assertNotEqual(result.returncode, 0)
                self.assertIn(message, result.stderr)
                self.assertEqual(installed, [])

    def test_a_version_with_other_extensions_does_not_stop_the_worker(self):
        result, installed = self.install(self.sums(), manager="")
        self.assertEqual((result.returncode, installed), (0, []), result.stderr)
        self.assertIn("doesn't work with BeetList", result.stdout)


if __name__ == "__main__":
    unittest.main()
