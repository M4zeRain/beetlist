import json
import os
import socket
import stat
import subprocess
import sys
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fake_mornye import write_package
from stub_downloader import SILENCE_FLAC
from test_mornye_download import COVER, MORNYE_FIXTURE, ROOT, TRACK_ID


class MornyeWorkerTests(unittest.TestCase):
    def setUp(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import mornye_version
            import provider_cooldowns
            import spotiflac_download
            import state_store

        self.cooldowns = provider_cooldowns
        self.downloader = spotiflac_download
        self.version = mornye_version
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(state_store, "STATE_DIR", self.root / "state" / "playlists"))
        self.staging = self.root / "staging"
        self.staging.mkdir()
        self.socket = self.root / "download.sock"
        self.worker = ROOT / "app" / "mornye_worker.py"

        fixture = self.root / "mornye"
        fixture.write_text(
            "#!/usr/bin/env python3\n" + MORNYE_FIXTURE.format(audio_bytes=SILENCE_FLAC, cover_bytes=COVER),
            encoding="utf-8",
        )
        fixture.chmod(0o755)
        self.enterContext(patch.object(self.downloader, "HOST_DOWNLOAD_DIR", self.staging))
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_DOWNLOADER_EXECUTABLE": str(self.worker),
            "BEETLIST_DOWNLOAD_EXCHANGE_DIR": str(self.root),
            "BEETLIST_MORNYE_EXECUTABLE": str(fixture),
            "PYTHONPATH": str(write_package(self.root / "site")),
        }))

    def start_worker(self, scenario):
        process = subprocess.Popen(
            [sys.executable, str(self.worker), "--serve"],
            env={**os.environ, "MORNYE_FIXTURE_SCENARIO": scenario},
        )

        def stop_worker():
            process.terminate()
            process.wait(timeout=5)

        self.addCleanup(stop_worker)
        deadline = time.monotonic() + 5
        while not self.socket.is_socket():
            if process.poll() is not None or time.monotonic() >= deadline:
                self.fail("Mornye worker did not open its socket")
            time.sleep(0.01)

    def test_worker_stages_verified_audio_and_rejects_non_attempt_paths(self):
        self.start_worker("separate-cover")
        with socket.socket(socket.AF_UNIX) as connection:
            connection.settimeout(5)
            connection.connect(str(self.socket))
            request = {"url": f"https://open.spotify.com/track/{TRACK_ID}", "attempt": "../outside"}
            connection.sendall(json.dumps(request).encode() + b"\n")
            with connection.makefile("rb") as response:
                self.assertEqual(json.loads(response.readline())["error"], "Invalid download attempt name")

        outcomes = []
        [audio] = self.downloader.download_track(TRACK_ID, duration_ms=50, provider_outcomes=outcomes)
        self.assertEqual(self.downloader.embedded_artwork(audio), "front")
        self.assertTrue(outcomes[0]["cover_file_embedded"])
        self.assertEqual(self.downloader.list_run_files(), {audio, audio.with_suffix(".lrc")})

    def test_transfer_progress_reaches_running_status_before_the_worker_finishes(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import state_store
            from state_store import load_run_status, reconciliation_lock, set_run_download, start_run_status

        self.start_worker("progress")
        with (
            patch.object(state_store, "STATE_DIR", self.root / "state" / "playlists"),
            patch.object(state_store, "DOWNLOAD_DIR", self.staging),
            reconciliation_lock(),
            ThreadPoolExecutor(max_workers=1) as work,
        ):
            status = start_run_status("playlist", dry_run=False, library_only=False)

            def on_attempt(attempt):
                set_run_download(status, {"attempt": attempt.name, "spotify_track_id": TRACK_ID})

            pending = work.submit(self.downloader.download_track, TRACK_ID, duration_ms=50, on_attempt=on_attempt)
            deadline = time.monotonic() + 4
            while time.monotonic() < deadline:
                active = load_run_status("playlist")["download"]
                if active and active.get("progress"):
                    break
                self.assertFalse(pending.done())
                time.sleep(0.01)
            else:
                self.fail("Worker progress was not visible in the running status")

            self.assertFalse(pending.done())
            progress = active["progress"]
            self.assertEqual(progress["bytes_downloaded"], 1_000_000)
            self.assertEqual(progress["total_bytes"], 4_000_000)
            self.assertGreater(progress["bytes_per_second"], 0)
            self.assertLess(abs(time.time() - progress["sampled_at"]), 10)
            (self.staging / active["attempt"] / ".fixture-release").touch()
            [audio] = pending.result(timeout=3)
            self.assertEqual(audio.read_bytes(), SILENCE_FLAC)
            self.assertNotIn("progress", load_run_status("playlist")["download"])

    def test_provider_error_reaches_beetlist_and_leaves_no_importable_file(self):
        self.start_worker("provider-failed")

        with self.assertRaisesRegex(RuntimeError, "HTTP 404 Not Found"):
            self.downloader.download_track(TRACK_ID)

        self.assertEqual(list(self.staging.iterdir()), [])

    def test_the_worker_checks_its_mornye_and_keeps_running_without_it(self):
        self.start_worker("other-version")
        self.assertEqual(self.version.load(), {"version": "2.3.0", "problem": "options"})
        opened = self.socket.stat()
        self.assertEqual(json.loads((self.root / "mornye.json").read_text())["socket"], [opened.st_ino, opened.st_mtime_ns])
        self.assertEqual(stat.S_IMODE(opened.st_mode), 0o600)
        healthy = subprocess.run([sys.executable, str(self.worker), "--healthy"], timeout=10)
        self.assertEqual(healthy.returncode, 0)
        with self.assertRaisesRegex(RuntimeError, "This Mornye version doesn't work with BeetList"):
            self.downloader.download_track(TRACK_ID)
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_excluded_providers_are_left_out_of_the_request(self):
        with patch.dict(os.environ, {"BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web"}):
            self.start_worker("separate-cover")
            outcomes = []
            self.downloader.download_track(TRACK_ID, provider_outcomes=outcomes, excluded_providers={"ext:tidal-web"})
            self.assertEqual([row["provider"] for row in outcomes], ["ext:qobuz-web"])
            with self.assertRaisesRegex(RuntimeError, "No other provider"):
                self.downloader.download_track(TRACK_ID, excluded_providers={"ext:tidal-web", "ext:qobuz-web"})

    def pause(self, **minutes):
        now = datetime.now(timezone.utc)
        self.cooldowns.record_outcomes([
            {"provider": f"ext:{name.replace('_', '-')}", "outcome": "verification_paused", "cooldown_seconds": amount * 60}
            for name, amount in minutes.items()
        ], {}, now)
        return now

    def test_paused_providers_are_left_out_and_reported(self):
        with patch.dict(os.environ, {
            "BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web ext:deezer ext:amazon",
        }):
            self.pause(tidal_web=20)
            self.start_worker("three-providers")
            outcomes = []
            self.downloader.download_track(TRACK_ID, provider_outcomes=outcomes)

        self.assertEqual([(row["provider"], row["outcome"]) for row in outcomes],
                         [("ext:tidal-web", "provider_cooldown"), ("ext:qobuz-web", "downloaded")])
        self.assertAlmostEqual(outcomes[0]["cooldown_seconds"], 1200, delta=10)
        self.assertEqual(list(self.cooldowns.load_cooldowns()), ["ext:tidal-web"])

    def test_all_paused_does_not_start_mornye(self):
        log = self.root / "mornye.log"
        with patch.dict(os.environ, {
            "BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web", "MORNYE_FIXTURE_LOG": str(log),
        }):
            now = self.pause(tidal_web=20, qobuz_web=5)
            self.start_worker("three-providers")
            outcomes = []
            with self.assertRaises(self.cooldowns.ProvidersPaused) as raised:
                self.downloader.download_track(TRACK_ID, provider_outcomes=outcomes)

        self.assertEqual(raised.exception.until, now + timedelta(minutes=5))
        self.assertEqual({row["outcome"] for row in outcomes}, {"provider_cooldown"})
        self.assertEqual(self.cooldowns.all_paused_until(), now + timedelta(minutes=5))
        self.assertFalse(log.exists())
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_an_excluded_provider_is_not_a_pause(self):
        with patch.dict(os.environ, {"BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web"}):
            self.pause(tidal_web=20)
            self.start_worker("three-providers")
            with self.assertRaises(RuntimeError) as raised:
                self.downloader.download_track(TRACK_ID, excluded_providers={"ext:qobuz-web"})
        self.assertNotIsInstance(raised.exception, self.cooldowns.ProvidersPaused)

    def test_reports_a_cooled_provider_even_when_mornye_skips_its_result_row(self):
        with patch.dict(os.environ, {
            "BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web ext:deezer ext:amazon",
        }):
            self.start_worker("fallback-cooldown")
            outcomes = []
            with self.assertRaises(RuntimeError):
                self.downloader.download_track(TRACK_ID, provider_outcomes=outcomes)

        self.assertEqual(outcomes, [
            {"provider": "ext:tidal-web", "outcome": "provider_cooldown", "cooldown_seconds": 240},
            {"provider": "ext:qobuz-web", "outcome": "failed"},
            {"provider": "ext:amazon", "outcome": "verification_paused", "cooldown_seconds": 300},
        ])
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_records_safe_outcomes_for_all_reported_providers_on_failure(self):
        with patch.dict(os.environ, {
            "BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web ext:deezer ext:amazon",
        }):
            self.start_worker("fallback-all-failed")
            outcomes = []
            with self.assertRaises(RuntimeError):
                self.downloader.download_track(TRACK_ID, provider_outcomes=outcomes)

        self.assertEqual(outcomes, [
            {"provider": "ext:tidal-web", "outcome": "not_found"},
            {"provider": "ext:qobuz-web", "outcome": "unavailable"},
            {"provider": "ext:deezer", "outcome": "http_error", "http_status": 503},
            {"provider": "ext:amazon", "outcome": "verification_paused", "cooldown_seconds": 300},
        ])
        self.assertEqual(list(self.staging.iterdir()), [])
