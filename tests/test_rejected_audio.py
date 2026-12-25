import json
import os
import shutil
import sys
import unittest
from base64 import b64decode
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC, Picture
from mutagen.oggopus import OggOpus

from stub_downloader import SILENCE_FLAC, SILENCE_OPUS


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import audio_jobs
import audio_queue
import lossless_upgrades
import rejected_audio
import state_store
import track_replacements
import upgrade_review


TRACK_ID = "1" * 22
COVER = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRaoAAAAASUVORK5CYII=")


class RejectedAudioTests(unittest.TestCase):
    def setUp(self):
        self.base = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = self.base / "state"
        media, self.downloads, self.requests = (self.base / name for name in ("media", "downloads", "requests"))
        for folder in (media, self.downloads, self.requests):
            folder.mkdir()
        self.original = media / "track.opus"
        self.original.write_bytes(SILENCE_OPUS)
        tags = OggOpus(self.original)
        tags.update({"spotify_track_id": [TRACK_ID], "BEETLIST_DOWNLOAD_SOURCE": ["ytptube"], "BEETLIST_UPGRADE_NEEDED": ["1"]})
        tags.save()
        self.original_bytes = self.original.read_bytes()
        self.config = self.base / "playlists.yaml"
        self.config.write_text("playlists:\n  - {name: Example, playlist_id: example}\n")
        self.enterContext(patch.object(state_store, "STATE_DIR", self.state / "playlists"))
        for module in (lossless_upgrades, track_replacements):
            self.enterContext(patch.multiple(module, STATE_ROOT=self.state, MEDIA_DIR=media))
        self.enterContext(patch.multiple(lossless_upgrades, DOWNLOAD_DIR=self.downloads, indexed_lossy_paths=lambda **_: set()))
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests), "BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader"}))
        self.download = self.enterContext(patch.object(lossless_upgrades, "download_track", side_effect=self.fake_download))
        self.fallback = self.enterContext(patch.object(lossless_upgrades, "download_fallback", return_value=None))
        state_store.save_playlist_state("example", {"resolved": [{
            "spotify_track_id": TRACK_ID, "title": "Track", "artists": ["Artist"], "album": "Album",
            "duration_ms": 60, "path": str(self.original),
        }]})
        self.now = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.folder = self.state / "lossless-upgrades" / TRACK_ID
        self.candidate = self.folder / "candidate.flac"
        self.copy_id = track_replacements.library_copy_id(self.original)

    def fake_download(self, *_args, **_kwargs):
        ready = self.downloads / "attempt-fixture-ready"
        ready.mkdir()
        (ready / "track.flac").write_bytes(SILENCE_FLAC)
        return [ready / "track.flac"]

    def record(self):
        return json.loads((self.folder / "retry.json").read_text())

    def job(self):
        return json.loads((self.requests / f"replacement-{self.copy_id}.json").read_text())

    def run_jobs(self):
        audio_jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=False)

    def test_digest_survives_new_tags_and_artwork(self):
        flac = self.base / "digest.flac"
        flac.write_bytes(SILENCE_FLAC)
        before = rejected_audio.content_digest(flac)
        tags = FLAC(flac)
        tags["title"] = ["New"]
        cover = Picture()
        cover.data, cover.mime, cover.type = COVER, "image/png", 3
        tags.add_picture(cover)
        tags.save()
        self.assertTrue(before.startswith("flac:"))
        self.assertEqual(rejected_audio.content_digest(flac), before)
        if shutil.which("ffmpeg") is None:
            self.skipTest("FFmpeg is not installed")
        before = rejected_audio.content_digest(self.original)
        tags = OggOpus(self.original)
        tags["title"] = ["New" * 5000]
        tags.save()
        self.assertTrue(before.startswith("packets:"))
        self.assertEqual(rejected_audio.content_digest(self.original), before)

    def test_remembers_the_newest_fifty_files(self):
        with patch.object(rejected_audio, "content_digest", side_effect=[f"flac:{n}" for n in range(52)] + ["flac:51", "flac:0"]):
            for _ in range(52):
                rejected_audio.remember(TRACK_ID, self.original)
            self.assertTrue(rejected_audio.is_rejected(TRACK_ID, self.original))
            self.assertFalse(rejected_audio.is_rejected(TRACK_ID, self.original))

    def test_rejected_upgrade_keeps_the_library_copy_and_is_not_staged_again(self):
        self.assertIsNotNone(lossless_upgrades.stage_due_upgrade(self.config, now=self.now))
        due = self.record()["next_attempt_at"]
        self.assertTrue(upgrade_review.reject_lossless_upgrade(self.config, TRACK_ID))
        self.assertEqual(list(upgrade_review.staged_lossless_reviews(self.config)), [])
        self.assertFalse(upgrade_review.reject_lossless_upgrade(self.config, TRACK_ID))
        self.assertFalse(upgrade_review.approve_lossless_upgrade(self.config, TRACK_ID))
        self.assertTrue(self.candidate.is_file())
        self.run_jobs()
        self.assertFalse(self.candidate.exists())
        self.assertEqual(list(self.requests.glob("reject-*")), [])
        self.assertEqual((self.record()["status"], self.record()["next_attempt_at"]), ("rejected", due))
        self.assertEqual(self.original.read_bytes(), self.original_bytes)
        [row] = audio_queue.audio_queue_response(self.config)[1]["tracks"]
        self.assertNotEqual(row["status"], "staged")

        later = datetime.fromisoformat(due) + timedelta(seconds=1)
        with self.assertLogs(lossless_upgrades.LOG, "WARNING"):
            self.assertIsNone(lossless_upgrades.stage_due_upgrade(self.config, now=later))
        self.assertFalse(self.candidate.exists())
        self.assertEqual(self.record()["status"], "failed")
        history = json.loads((state_store.STATE_DIR / ".download-history.json").read_text())
        self.assertEqual(history["attempts"][0]["failure_reason"], "rejected_audio")

    def test_restart_after_remembering_finishes_the_rejection(self):
        lossless_upgrades.stage_due_upgrade(self.config, now=self.now)
        upgrade_review.reject_lossless_upgrade(self.config, TRACK_ID)
        with patch.object(lossless_upgrades, "_write_json", side_effect=OSError("interrupted")), self.assertLogs(
            lossless_upgrades.LOG, "ERROR"
        ):
            self.run_jobs()
        self.assertTrue(self.candidate.is_file())
        self.assertTrue(rejected_audio.is_rejected(TRACK_ID, self.candidate))
        self.run_jobs()
        self.assertFalse(self.candidate.exists())
        self.assertEqual(self.record()["status"], "rejected")
        self.assertEqual(list(self.requests.glob("reject-*")), [])

    def test_rejection_does_not_remove_a_newer_candidate(self):
        lossless_upgrades.stage_due_upgrade(self.config, now=self.now)
        upgrade_review.reject_lossless_upgrade(self.config, TRACK_ID)
        self.candidate.write_bytes(SILENCE_FLAC + b"newer")
        self.assertEqual(len(list(upgrade_review.staged_lossless_reviews(self.config))), 1)
        self.run_jobs()
        self.assertTrue(self.candidate.is_file())
        self.assertEqual(self.record()["status"], "staged")
        self.assertEqual(list(self.requests.glob("reject-*")), [])

    def test_approved_upgrade_cannot_be_rejected(self):
        self.assertFalse(upgrade_review.reject_lossless_upgrade(self.config, TRACK_ID))
        lossless_upgrades.stage_due_upgrade(self.config, now=self.now)
        self.assertTrue(upgrade_review.approve_lossless_upgrade(self.config, TRACK_ID))
        self.assertFalse(upgrade_review.reject_lossless_upgrade(self.config, TRACK_ID))
        self.assertEqual(list(self.requests.glob("reject-*")), [])

    def queue_and_stage_replacement(self):
        self.assertEqual(track_replacements.queue_replacement(self.config, TRACK_ID, self.copy_id, None), "queued")
        self.run_jobs()

    def test_rejected_replacement_stays_reported_and_blocks_upgrades(self):
        self.queue_and_stage_replacement()
        staged = self.state / self.job()["review_file"]
        self.assertTrue(staged.is_file())
        self.assertEqual(track_replacements.reject_replacement(self.config, TRACK_ID, self.copy_id), "rejected")
        self.assertEqual(track_replacements.reject_replacement(self.config, TRACK_ID, self.copy_id), "stale")
        self.assertEqual(track_replacements.approve_replacement(self.config, TRACK_ID, self.copy_id, None), "stale")
        self.assertEqual(track_replacements.queue_replacement(self.config, TRACK_ID, self.copy_id, None), "rejected")

        def assert_reported():
            self.assertEqual(track_replacements.reported_library_copies(), {TRACK_ID: {self.copy_id}})
            self.assertTrue(track_replacements.has_pending_replacement(self.original))
            self.assertIsNone(lossless_upgrades.stage_due_upgrade(self.config, now=self.now))

        assert_reported()
        self.run_jobs()
        self.assertFalse(staged.exists())
        self.assertEqual((self.job()["status"], self.job()["rejected"]), ("failed", True))
        self.assertEqual(self.original.read_bytes(), self.original_bytes)
        assert_reported()

        # The same audio comes back, so the report must stay open and keep blocking upgrades.
        with self.assertLogs(track_replacements.LOG, "ERROR"):
            self.queue_and_stage_replacement()
        self.fallback.assert_called_once()
        self.assertEqual(self.job()["status"], "failed")
        assert_reported()

    def test_replacement_fallback_returning_rejected_audio_is_not_staged(self):
        source = self.downloads / "ytptube-fixture" / "track.opus"
        source.parent.mkdir()
        source.write_bytes(self.original_bytes)
        self.download.side_effect = RuntimeError("Unavailable")
        self.fallback.return_value = source
        with patch.object(rejected_audio, "content_digest", return_value="packets:same"):
            rejected_audio.remember(TRACK_ID, source)
            with self.assertLogs(track_replacements.LOG, "ERROR"):
                self.queue_and_stage_replacement()
        self.assertEqual(self.job()["status"], "failed")
        self.assertFalse(source.exists())

    def test_report_through_another_track_keeps_the_rejected_mark(self):
        other = "2" * 22
        saved = state_store.load_playlist_state("example")
        saved["resolved"].append({**saved["resolved"][0], "spotify_track_id": other})
        state_store.save_playlist_state("example", saved)
        request = self.requests / f"replacement-{self.copy_id}.json"
        request.write_text(json.dumps({"track_id": TRACK_ID, "status": "failed", "rejected": True, "source_url": "old"}))
        self.assertEqual(track_replacements.queue_replacement(self.config, other, self.copy_id, None), "queued")
        self.assertEqual((self.job()["track_id"], self.job().get("rejected")), (other, True))
        self.assertNotIn("source_url", self.job())

    def provider_downloads(self, *providers, audio=None):
        """Return each provider's audio in turn, as Mornye does when earlier ones are left out."""
        def download(_track_id, *, provider_outcomes, excluded_providers=(), **_kwargs):
            self.excluded.append(set(excluded_providers))
            provider = next((name for name in providers if name not in excluded_providers), None)
            if provider is None:
                raise RuntimeError("No other provider is configured")
            provider_outcomes.append({"provider": provider, "outcome": "downloaded"})
            [path] = self.fake_download()
            if audio and provider in audio:
                checksum = FLAC(path).info.md5_signature.to_bytes(16, "big")
                path.write_bytes(path.read_bytes().replace(checksum, audio[provider].to_bytes(16, "big")))
            return [path]
        self.excluded = []
        self.download.side_effect = download

    def test_rejected_audio_moves_on_to_the_next_provider(self):
        rejected = self.base / "rejected.flac"
        rejected.write_bytes(SILENCE_FLAC)
        rejected_audio.remember(TRACK_ID, rejected)
        self.provider_downloads("ext:tidal-web", "ext:qobuz-web", audio={"ext:qobuz-web": 12345})
        self.assertIsNotNone(lossless_upgrades.stage_due_upgrade(self.config, now=self.now))
        self.assertEqual(self.excluded, [set(), {"ext:tidal-web"}])
        self.assertEqual([row["provider"] for row in self.record()["providers"]], ["ext:tidal-web", "ext:qobuz-web"])

    def test_rejected_audio_from_every_provider_ends_the_attempt(self):
        rejected = self.base / "rejected.flac"
        rejected.write_bytes(SILENCE_FLAC)
        rejected_audio.remember(TRACK_ID, rejected)
        self.provider_downloads("ext:tidal-web", "ext:qobuz-web")
        with self.assertLogs(lossless_upgrades.LOG, "WARNING"):
            self.assertIsNone(lossless_upgrades.stage_due_upgrade(self.config, now=self.now))
        self.assertEqual(self.excluded, [set(), {"ext:tidal-web"}, {"ext:tidal-web", "ext:qobuz-web"}])
        history = json.loads((state_store.STATE_DIR / ".download-history.json").read_text())
        self.assertEqual(history["attempts"][0]["failure_reason"], "rejected_audio")

    def test_downloader_that_ignores_exclusions_is_asked_only_twice(self):
        rejected = self.base / "rejected.flac"
        rejected.write_bytes(SILENCE_FLAC)
        rejected_audio.remember(TRACK_ID, rejected)
        calls = []

        def download(_track_id, *, provider_outcomes, excluded_providers=(), **_kwargs):
            calls.append(set(excluded_providers))
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "downloaded"})
            return self.fake_download()

        self.download.side_effect = download
        with self.assertLogs(lossless_upgrades.LOG, "WARNING"):
            self.assertIsNone(lossless_upgrades.stage_due_upgrade(self.config, now=self.now))
        self.assertEqual(len(calls), 2)
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_rejected_replacement_source_is_skipped_and_the_failure_is_explained(self):
        source = self.downloads / "ytptube-fixture" / "track.opus"

        def fallback(*_args, **_kwargs):
            source.parent.mkdir()
            source.write_bytes(self.original_bytes)
            tags = OggOpus(source)
            tags["BEETLIST_SOURCE_URL"] = ["https://www.youtube.com/watch?v=abcdefghijk"]
            tags.save()
            return source

        self.download.side_effect = RuntimeError("Unavailable")
        self.fallback.side_effect = fallback
        with patch.object(rejected_audio, "content_digest", return_value="packets:same"):
            self.queue_and_stage_replacement()
            self.assertEqual(track_replacements.reject_replacement(self.config, TRACK_ID, self.copy_id), "rejected")
            self.run_jobs()
            self.assertEqual(rejected_audio.rejected_sources(TRACK_ID), {"abcdefghijk"})
            with self.assertLogs(track_replacements.LOG, "ERROR"):
                self.queue_and_stage_replacement()
        self.assertEqual(self.job()["attempts"][0]["failure_reason"], "rejected_audio")


if __name__ == "__main__":
    unittest.main()
