import importlib
import json
import os
import shutil
import subprocess
import sys
import unittest
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stub_downloader import SILENCE_FLAC


APP_DIR = Path(__file__).resolve().parents[1] / "app"


class SpotiFLACDownloadTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.staging = Path(stack.enter_context(TemporaryDirectory()))
        with patch.object(sys, "path", [str(APP_DIR), *sys.path]):
            self.downloader = importlib.import_module("spotiflac_download")
        stack.enter_context(patch.object(self.downloader, "HOST_DOWNLOAD_DIR", self.staging))
        stack.enter_context(patch.dict(os.environ, {"BEETLIST_DOWNLOADER_EXECUTABLE": "fixture"}))
        self.run = stack.enter_context(patch.object(self.downloader.subprocess, "run"))

    def test_existing_audio_and_new_sidecars_or_empty_audio_do_not_count(self):
        existing = self.staging / "existing.flac"
        existing.write_bytes(SILENCE_FLAC)

        def create_incomplete_output(command, **kwargs):
            attempt = Path(command[-1])
            (attempt / "new.flac").touch()
            (attempt / "new.lrc").write_text("lyrics", encoding="utf-8")

        self.run.side_effect = create_incomplete_output

        with self.assertRaisesRegex(RuntimeError, "no new non-empty audio files"):
            self.downloader.download_track("fake-track")

        self.assertEqual(list(self.staging.iterdir()), [existing])

    def logged_attempt(self, outcomes, *, output="", failure=None, audio=False):
        providers = importlib.import_module("provider_outcomes")

        def run(command, **_kwargs):
            attempt = Path(command[-1])
            (attempt / providers.OUTCOMES_FILENAME).write_text(json.dumps(outcomes))
            (attempt / providers.OUTPUT_FILENAME).write_text(output)
            if audio:
                (attempt / "track.flac").write_bytes(SILENCE_FLAC)
            if failure:
                raise failure
        self.run.side_effect = run
        with self.assertLogs(self.downloader.LOG, "INFO") as logged:
            try:
                self.downloader.download_track("7JvJgOihD7NlCslxjqE4Cb")
            except (RuntimeError, subprocess.CalledProcessError):
                pass
        return logged.records

    def test_an_attempt_is_one_entry_with_every_provider_and_the_raw_output(self):
        record, = self.logged_attempt(
            [{"provider": "ext:tidal-web", "outcome": "provider_cooldown", "cooldown_seconds": 240},
             {"provider": "ext:qobuz-web", "outcome": "http_error", "http_status": 503},
             {"provider": "ext:deezer", "outcome": "downloaded"}],
            output="20:00:01 [ext:qobuz-web] Trying: A\n", audio=True)
        self.assertEqual(record.getMessage(), "7JvJgOihD7NlCslxjqE4Cb · TIDAL: on pause · Qobuz: HTTP error 503 · Deezer: downloaded")
        self.assertEqual(record.levelname, "INFO")
        self.assertEqual(record.details, "20:00:01 [ext:qobuz-web] Trying: A")

    def test_a_downloader_that_names_no_provider_is_a_warning(self):
        record, = self.logged_attempt([], failure=subprocess.CalledProcessError(1, "fixture"))
        self.assertEqual((record.levelname, record.getMessage()),
                         ("WARNING", "7JvJgOihD7NlCslxjqE4Cb · The downloader gave no result"))

    def test_another_downloader_that_works_is_no_warning(self):
        record, = self.logged_attempt([], audio=True)
        self.assertEqual((record.levelname, record.getMessage()), ("INFO", "7JvJgOihD7NlCslxjqE4Cb · The downloader finished"))

    def test_a_linked_or_huge_output_file_is_harmless(self):
        providers = importlib.import_module("provider_outcomes")
        attempt = self.staging / "attempt"
        attempt.mkdir()
        self.assertEqual(providers.read_output(attempt), "")
        output = attempt / providers.OUTPUT_FILENAME
        output.write_bytes(b"\xff" + b"x" * 1_000_000)
        self.assertLessEqual(len(providers.read_output(attempt)), providers.MAX_OUTPUT)
        output.unlink()
        output.symlink_to(__file__)
        self.assertEqual(providers.read_output(attempt), "")

    def test_valid_audio_and_lyrics_are_kept_and_other_files_discarded(self):
        def create_output(command, **kwargs):
            album = Path(command[-1]) / "album"
            album.mkdir()
            (album / "track.FLAC").write_bytes(SILENCE_FLAC)
            (album / "track.lrc").write_text("lyrics", encoding="utf-8")
            (album / "unrelated.aiff").write_bytes(b"other media")

        self.run.side_effect = create_output

        [audio] = self.downloader.download_track("fake-track", duration_ms=50)

        self.assertEqual(audio.read_bytes(), SILENCE_FLAC)
        lyrics = audio.with_suffix(".lrc")
        self.assertTrue(lyrics.is_file())
        self.assertEqual(self.downloader.list_run_files(), {audio, lyrics})

    def test_history_distinguishes_artwork_received_from_artwork_after_import(self):
        from mediafile import Image, ImageType, MediaFile

        providers = importlib.import_module("provider_outcomes")
        history = importlib.import_module("download_history")

        def create_coverless_provider_output(command, **_kwargs):
            attempt = Path(command[-1])
            (attempt / "track.flac").write_bytes(SILENCE_FLAC)
            (attempt / providers.OUTCOMES_FILENAME).write_text(
                json.dumps([{"provider": "ext:tidal-web", "outcome": "downloaded"}]),
            )

        self.run.side_effect = create_coverless_provider_output
        outcomes = []
        [download] = self.downloader.download_track("fixture", provider_outcomes=outcomes)
        [source] = providers.validated_outcomes(outcomes)
        self.assertEqual(source["embedded_artwork"], "none")
        imported = MediaFile(download)
        imported.images = [Image(bytes.fromhex("47494638396101000100800000000000ffffff21f90401000000002c000000000100010000020144003b"),
                                 type=ImageType.front)]
        imported.save()
        row = history.success_entry("missing", "fixture", {}, "2026-01-01T10:00:00+00:00",
                                    outcomes, library_path=download)
        self.assertEqual(row["embedded_artwork"], "front")
        self.assertNotIn("artwork_source", row)
        for saved_source, expected in (("beets-album", "beets-album"), ("unsupported-source", None)):
            imported.mgfile["BEETLIST_ARTWORK_SOURCE"] = [saved_source]
            imported.save()
            row = history.success_entry("missing", "fixture", {}, "2026-01-01T10:00:00+00:00",
                                        outcomes, library_path=download)
            self.assertEqual(row["embedded_artwork"], "front")
            self.assertEqual(row.get("artwork_source"), expected)
        self.assertEqual(outcomes[0]["embedded_artwork"], "none")

    def test_batch_cleanup_removes_only_marked_staging_directories(self):
        staging = importlib.import_module("download_staging")
        unmarked = self.staging / "attempt-unmarked-ready"
        unmarked.mkdir()
        outside = unmarked / "saved.flac"
        outside.write_bytes(SILENCE_FLAC)
        user_file = self.staging / "manual.flac"
        user_file.write_bytes(SILENCE_FLAC)
        redirected = self.staging / "ytptube-redirected"
        redirected.symlink_to(unmarked, target_is_directory=True)
        (unmarked / staging.STAGING_MARKER).symlink_to(user_file)
        for prefix in ("attempt-", "ytptube-", "reviewed-fallback-"):
            directory = staging.new_staging_directory(self.staging, prefix)
            (directory / "partial.flac").touch()

        self.run.side_effect = lambda command, **kwargs: (Path(command[-1]) / "track.flac").write_bytes(SILENCE_FLAC)
        [download] = self.downloader.download_track("fake-track")
        self.assertTrue((download.parent / staging.STAGING_MARKER).is_file())
        self.downloader.clear_download_dir()

        self.assertEqual(set(self.staging.iterdir()), {unmarked, user_file, redirected})
        self.assertEqual(outside.read_bytes(), SILENCE_FLAC)
        self.assertEqual(user_file.read_bytes(), SILENCE_FLAC)
        self.assertTrue(redirected.is_symlink())

    def test_wrong_duration_does_not_leave_audio_for_import(self):
        def create_output(command, **kwargs):
            (Path(command[-1]) / "track.flac").write_bytes(SILENCE_FLAC)

        self.run.side_effect = create_output

        with self.assertRaisesRegex(RuntimeError, "Download duration mismatch"):
            self.downloader.download_track("fake-track", duration_ms=180_000)

        self.assertEqual(list(self.staging.iterdir()), [])

    def test_unreadable_audio_does_not_leave_files_for_import(self):
        def create_output(command, **kwargs):
            (Path(command[-1]) / "track.flac").write_bytes(b"not audio")

        self.run.side_effect = create_output

        with self.assertRaisesRegex(RuntimeError, "unreadable audio"):
            self.downloader.download_track("fake-track")

        self.assertEqual(list(self.staging.iterdir()), [])

    def test_failed_process_does_not_leave_partial_audio_for_import(self):
        def fail_after_writing(command, **kwargs):
            (Path(command[-1]) / "partial.flac").write_bytes(SILENCE_FLAC)
            raise subprocess.CalledProcessError(1, command)

        self.run.side_effect = fail_after_writing

        with self.assertRaises(subprocess.CalledProcessError):
            self.downloader.download_track("fake-track")

        self.assertEqual(list(self.staging.iterdir()), [])

    def test_a_downloader_that_never_reaches_a_provider_is_a_problem(self):
        problems = importlib.import_module("service_problems")
        providers = importlib.import_module("provider_outcomes")
        state_store = importlib.import_module("state_store")
        self.enterContext(patch.object(state_store, "STATE_DIR", self.staging.parent / f"{self.staging.name}-state"))
        self.addCleanup(shutil.rmtree, state_store.STATE_DIR, ignore_errors=True)
        self.enterContext(patch.dict(os.environ, {"BEETLIST_DOWNLOADER_EXECUTABLE": "/app/app/mornye_worker.py"}))
        rows = []

        def run(command, **_kwargs):
            if rows:
                (Path(command[-1]) / providers.OUTCOMES_FILENAME).write_text(json.dumps(rows))
            raise subprocess.CalledProcessError(1, command)

        def count(**options):
            with self.assertRaises((OSError, subprocess.CalledProcessError)):
                self.downloader.download_track("fake-track", **options)
            saved = state_store._read_json(state_store.STATE_DIR / ".service-problems.json") or {}
            return saved.get("downloader", {}).get("count", 0)

        self.run.side_effect = run
        self.assertEqual((count(), count()), (1, 2))
        # A search without the known providers may have nobody left to ask, and that says nothing about the downloader.
        self.assertEqual(count(excluded_providers={"ext:tidal-web"}), 2)
        self.run.side_effect = FileNotFoundError("no such program")
        self.assertEqual(count(), 3)
        self.assertIn("downloader", problems.current(datetime.now(timezone.utc)))
        self.run.side_effect = run
        rows.append({"provider": "ext:tidal-web", "outcome": "not_found"})
        self.assertEqual(count(), 0)
        rows.clear()
        self.assertEqual(count(), 1)
        self.run.side_effect = lambda command, **_kwargs: (Path(command[-1]) / "track.flac").write_bytes(SILENCE_FLAC)
        self.downloader.download_track("fake-track")
        self.run.side_effect = run
        self.assertEqual(count(), 1)
        # BeetList paused a provider itself, so its row says nothing about the downloader.
        cooldowns = importlib.import_module("provider_cooldowns")
        until = datetime.now(timezone.utc) + timedelta(hours=1)
        rows.append({"provider": "ext:tidal-web", "outcome": "provider_cooldown", "cooldown_seconds": 3600})
        configured = ["ext:tidal-web", "ext:deezer"]
        with patch.object(self.downloader, "load_cooldowns", return_value={"ext:tidal-web": until}), \
                patch.object(self.downloader, "read_providers", side_effect=lambda _attempt: configured), \
                patch.object(self.downloader.download_order, "remember"):
            with self.assertRaises(cooldowns.ProvidersPaused):
                self.downloader.download_track("fake-track")
            self.assertEqual(problems.load()["downloader"]["count"], 2)
            # With all of them paused, there was nobody to ask.
            configured.pop()
            with self.assertRaises(cooldowns.ProvidersPaused):
                self.downloader.download_track("fake-track")
            self.assertEqual(problems.load()["downloader"]["count"], 2)
        rows.clear()
        self.run.side_effect = lambda command, **_kwargs: (Path(command[-1]) / "track.flac").write_bytes(SILENCE_FLAC)
        self.downloader.download_track("fake-track")
        self.run.side_effect = run
        self.assertEqual(count(), 1)
        # Only Mornye names its providers. For another downloader, a track that wasn't found looks the same.
        with patch.dict(os.environ, {"BEETLIST_DOWNLOADER_EXECUTABLE": "/usr/local/bin/own-downloader"}):
            self.assertEqual(count(), 1)

    def test_without_a_downloader_nothing_is_started(self):
        for executable in ("", " "):
            with patch.dict(os.environ, {"BEETLIST_DOWNLOADER_EXECUTABLE": executable}), \
                    self.assertRaisesRegex(RuntimeError, "No lossless downloader is connected"):
                self.downloader.download_track("fake-track")
        self.run.assert_not_called()
        self.assertEqual(list(self.staging.iterdir()), [])
