import importlib
import json
import shutil
import sqlite3
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC

import better_copy_case
import test_soulseek_missing
from better_copy_case import NOISE, ffmpeg
from test_shared_replacement import COLUMNS
from test_soulseek_missing import TRACK_ID


FULL = {"title": "Track", "artist": "Artist", "album": "Album", "isrc": "USABC0100001"}


def with_tags(source: Path, target: Path, **tags: str) -> bytes:
    shutil.copyfile(source, target)
    audio = FLAC(target)
    audio.update({name: [value] for name, value in tags.items() if value})
    audio.save()
    return target.read_bytes()


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class MissingWithoutReviewTests(test_soulseek_missing.MissingTrackTests):
    """Files from Soulseek for missing tracks, while their review is turned off."""

    @classmethod
    def setUpClass(cls):
        cls.audio = Path(cls.enterClassContext(TemporaryDirectory()))
        ffmpeg("-f", "lavfi", "-i", NOISE.format(7), cls.audio / "genuine.flac")
        ffmpeg("-i", cls.audio / "genuine.flac", "-b:a", "128k", cls.audio / "fake.mp3")
        ffmpeg("-i", cls.audio / "fake.mp3", "-sample_fmt", "s16", cls.audio / "fake.flac")

    def setUp(self):
        super().setUp()
        self.automatic = importlib.import_module("automatic_reviews")
        self.track = {**self.track, "duration_ms": 15000, "isrc": "USABC0100001"}
        self.save("one", self.track)
        self.review(False)

    def review(self, missing, upgrades=True):
        steps = {kind: [{"source": source, "enabled": True} for source in sources]
                 for kind, sources in self.download_sources.SOURCES.items()}
        self.download_sources.save_settings(self.config, {
            "steps": steps, "upgrades": "ask", "import_web": False, "review_soulseek": missing, "review_soulseek_upgrades": upgrades})

    def share(self, name="genuine", file="Track.flac", **tags):
        data = with_tags(self.audio / f"{name}.flac", self.root / "shared.flac", **{**FULL, **tags})
        self.offer("one", data=data, length=15, filename=f"Music\\Artist\\Album\\{file}")
        return data

    def fetch(self):
        """Let the lossless providers fail and the file arrive."""
        self.audio_pass(automatic=True)
        for _ in range(4):
            self.now += timedelta(seconds=15)
            if any("Completed" not in row["state"] for row in self.fake.transfers()):
                self.fake.deliver(self.data)
            self.upgrades.step(self.config, automatic_upgrades=False)

    def arrive(self, *args, **tags):
        self.data = self.share(*args, **tags)
        self.fetch()

    def waiting(self):
        return [row for row in self.status_api.review_queue_response(self.config)[1]["tracks"]]

    def successes(self):
        return self.download_history.successful_audio_response(self.config)[1]["entries"]

    def test_a_file_without_doubts_is_imported(self):
        self.arrive()
        self.assertEqual(self.waiting(), [])
        self.audio_pass()
        self.assertEqual([name for name, _ in self.imported], [f"{TRACK_ID}.flac"])
        [entry] = self.successes()
        self.assertEqual((entry["providers"], entry.get("without_review"), entry.get("reviewed")), (["slskd"], True, None))
        staged = next(row for row in self.attempts() if row["status"] == "staged")
        self.assertTrue(staged["applied_at"] and staged["without_review"])
        self.assertFalse(self.review_folder().exists())

    def test_each_doubt_keeps_the_file_for_review(self):
        for name, args, tags, text in (
            ("isrc", (), {"isrc": "USXYZ9900009"}, "recording code"),
            ("album", (), {"album": "Greatest Hits"}, "album"),
            ("transcode", ("fake",), {}, "transcode"),
            ("vinyl", (), {"comment": "Vinyl rip"}, "vinyl"),
        ):
            with self.subTest(name):
                self.save("one", self.track)
                self.arrive(*args, **tags)
                [row] = self.waiting()
                self.assertIn(text, row["waits_because"])
                self.audio_pass()
                self.assertEqual(self.imported, [])
                self.fallback_reviews.remove_review(TRACK_ID)
                self.attempt_file().unlink()
                self.fake.batches.clear()

    def attempt_file(self):
        return self.queue.attempt_path(TRACK_ID)

    def test_an_unusual_file_name_keeps_the_file_for_review(self):
        self.track = {**self.track, "title": "Long Track"}
        self.save("one", self.track)
        self.arrive("genuine", "Long Track (Club Dub).flac", title="Long Track")
        [row] = self.waiting()
        self.assertIn("name", row["waits_because"])

    def test_checks_that_fail_or_measure_nothing_keep_the_file_for_review(self):
        measure = self.automatic.measure
        for name, stand_in in (("failed", {"side_effect": ValueError("no report")}),
                               ("too short", {"side_effect": lambda *a, **k: {**measure(*a, **k), "bands": None}})):
            with self.subTest(name), patch.object(self.automatic, "measure", **stand_in):
                reason = self.automatic.needs_review(self.track, self.audio / "genuine.flac", plain_name=True, found_as=None)
                self.assertIn("check", reason)

    def test_an_added_name_keeps_the_file_for_review(self):
        reason = self.automatic.needs_review(self.track, self.audio / "genuine.flac", plain_name=True, found_as="Other · Artist")
        self.assertIn("name that you added", reason)

    def test_with_review_every_file_waits_without_a_doubt(self):
        self.review(True)
        self.arrive()
        [row] = self.waiting()
        self.assertNotIn("waits_because", row)
        # Turning review off is about new files.
        self.review(False)
        self.audio_pass()
        self.assertEqual((self.imported, len(self.waiting())), ([], 1))

    def test_a_restart_before_the_approval_is_made_up_for(self):
        with patch.object(self.automatic, "settle", return_value=False):
            self.arrive()
        self.assertEqual(self.fallback_reviews.decision_for(TRACK_ID), {})
        self.audio_pass()
        self.assertEqual(len(self.imported), 1)

    def test_review_turned_on_before_the_import_keeps_the_file(self):
        self.arrive()
        self.assertEqual(self.fallback_reviews.decision_for(TRACK_ID)["decision"], "approve")
        self.review(True)
        self.audio_pass()
        self.assertEqual((self.imported, len(self.waiting())), ([], 1))
        # It waits now, so turning review off again doesn't import it.
        self.review(False)
        self.audio_pass()
        self.assertEqual((self.imported, len(self.waiting())), ([], 1))
        self.decide("approve")
        self.audio_pass()
        [entry] = self.successes()
        self.assertEqual((entry.get("reviewed"), entry.get("without_review")), (True, None))

    def test_the_operators_own_approval_is_not_withdrawn(self):
        self.review(True)
        self.arrive()
        self.decide("approve")
        self.automatic.settle(self.config)
        self.assertEqual(self.fallback_reviews.decision_for(TRACK_ID)["decision"], "approve")

    def test_a_failed_import_leaves_an_ordinary_review(self):
        self.arrive()
        with patch.object(self.sync, "import_downloads", side_effect=RuntimeError("beets failed")), \
                self.assertLogs(self.audio_jobs.LOG, "ERROR"):
            self.audio_pass()
        self.audio_pass()
        [row] = self.waiting()
        self.assertIn("didn't work", row["waits_because"])
        self.assertEqual((self.imported, self.fallback_reviews.decision_for(TRACK_ID)), ([], {}))
        self.decide("reject")
        self.audio_pass()
        self.assertNotIn("slskd", [row.get("provider") for row in self.waiting()])

    def test_a_failed_import_that_the_operator_approved_is_repeated(self):
        self.review(True)
        self.arrive()
        self.decide("approve")
        with patch.object(self.sync, "import_downloads", side_effect=RuntimeError("beets failed")), \
                self.assertLogs(self.audio_jobs.LOG, "ERROR"):
            self.audio_pass()
        self.review(False)
        self.automatic.settle(self.config)
        self.assertEqual(self.fallback_reviews.decision_for(TRACK_ID)["decision"], "approve")

    def test_other_versions_wait(self):
        for title, file, tags in (
            ("残酷な天使のテーゼ", "残酷な天使のテーゼ (off vocal)", {}),
            ("Søvn", "Søvn (Club Dub)", {}),
            ("Track", "Track 2", {}),
            ("Long Track", "Long Track", {"title": "Long Track (Live)"}),
            ("Long Track", "Long Track", {"title": "Another Song"}),
            ("Long Track", "Long Track", {"artist": "Somebody Else"}),
        ):
            with self.subTest(file=file, **tags):
                self.track = {**self.track, "title": title}
                self.save("one", self.track)
                self.arrive("genuine", f"{file}.flac", **{"title": title, "isrc": "", **tags})
                self.audio_pass()
                self.assertEqual((self.imported, len(self.waiting())), ([], 1))
                self.fallback_reviews.remove_review(TRACK_ID)
                self.attempt_file().unlink()
                self.fake.batches.clear()

    def test_a_sync_asks_for_the_current_choice_itself(self):
        self.arrive()
        self.review(True)
        with patch.object(self.automatic, "settle", side_effect=self.state_store.ReconciliationBusy("busy")):
            self.audio_pass()
        self.assertEqual(self.imported, [])

    def test_the_operators_approval_takes_over_an_automatic_one(self):
        self.arrive()
        self.decide("approve")
        self.review(True)
        self.audio_pass()
        self.assertEqual(len(self.imported), 1)
        [entry] = self.successes()
        self.assertEqual((entry.get("reviewed"), entry.get("without_review")), (True, None))


class UpgradeWithoutReviewTests(better_copy_case.BetterCopyCase):
    """Files from Soulseek for upgrades, while their review is turned off."""

    def setUp(self):
        super().setUp()
        self.automatic = importlib.import_module("automatic_reviews")
        self.requests = self.root / "requests"
        self.requests.mkdir()
        self.enterContext(patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests),
                                                    "BEETLIST_STAGE_LOSSLESS_UPGRADES": "1"}))
        for name in ("status_api", "upgrade_review"):
            self.enterContext(patch.object(importlib.import_module(name), "MEDIA_DIR", self.media))
        self.status_api = importlib.import_module("status_api")
        self.review_upgrades(False)

    def review_upgrades(self, enabled):
        sources = importlib.import_module("download_sources")
        steps = {kind: [{"source": source, "enabled": True} for source in names] for kind, names in sources.SOURCES.items()}
        sources.save_settings(self.config, {"steps": steps, "upgrades": "automatic", "import_web": False,
                                            "review_soulseek": True, "review_soulseek_upgrades": enabled})

    def lossy(self, name="genuine"):
        self.current = self.media / "track.mp3"
        ffmpeg("-i", self.audio / f"{name}.flac", "-b:a", "192k", self.current)
        with closing(sqlite3.connect(self.root / "library.db")) as db, db:
            db.execute(f"CREATE TABLE items ({COLUMNS})")
            db.execute("INSERT INTO items (id, path, title, artist, album, format, bitrate) VALUES (1, ?, 'Track', 'Artist', 'Album', 'MP3', 192000)",
                       (b"track.mp3",))
        self.save_tracks(self.track())

    def fetch(self, name="genuine"):
        self.soulseek(name)
        for _ in range(5):
            self.step()
            if any("Completed" not in row["state"] for row in self.fake.transfers()):
                self.fake.deliver(self.files[0])

    def request(self):
        path = self.requests / f"approve-upgrade-{TRACK_ID}.json"
        return json.loads(path.read_text()) if path.exists() else None

    def waits_because(self):
        [row] = self.status_api.review_queue_response(self.config)[1]["tracks"]
        return row["waits_because"]

    def test_a_file_that_sounds_like_the_lossy_copy_is_approved(self):
        self.lossy()
        self.fetch()
        self.assertTrue(self.request()["automatic"])

    def test_a_better_copy_is_approved_without_writing_to_the_settings(self):
        self.mark()
        playlists = importlib.import_module("playlist_config")
        saved = self.config.read_bytes()
        self.config.chmod(0o444)
        self.fetch()
        self.assertTrue(self.request()["automatic"])
        self.assertEqual(self.config.read_bytes(), saved)
        self.assertTrue(playlists.is_settings_database(self.config))

    def test_other_audio_waits(self):
        self.lossy("unlike")
        self.fetch()
        self.assertIsNone(self.request())
        self.assertIn("sound like", self.waits_because())

    def test_a_copy_that_cannot_be_compared_waits(self):
        self.lossy()
        with patch.object(self.automatic, "similarity", return_value=None):
            self.fetch()
        self.assertIsNone(self.request())
        self.assertIn("compare", self.waits_because())

    def applied_entry(self):
        target = self.media / "track.flac"
        target.touch()

        def apply(_candidate, original, archive, *_args):
            shutil.copyfile(original, archive)
            return target
        with patch.object(importlib.import_module("replacement_apply"), "apply_candidate", side_effect=apply):
            self.assertTrue(self.upgrades.apply_queued_upgrade(self.config))
        self.upgrades.clean_applied_upgrades(self.config)
        entry, *_ = self.history.successful_audio_response(self.config)[1]["entries"]
        self.assertEqual(entry["kind"], "upgrade")
        return entry

    def test_the_history_says_that_nobody_reviewed_it(self):
        self.lossy()
        self.fetch()
        self.assertIs(self.applied_entry().get("without_review"), True)

    def test_the_history_keeps_the_operators_own_approval_apart(self):
        self.lossy()
        self.review_upgrades(True)
        self.fetch()
        self.assertIsNone(self.request())
        self.assertTrue(importlib.import_module("upgrade_review").approve_lossless_upgrade(self.config, TRACK_ID))
        self.assertNotIn("without_review", self.applied_entry())

    def test_review_turned_on_again_withdraws_the_approval(self):
        self.lossy()
        self.fetch()
        self.review_upgrades(True)
        self.automatic.settle(self.config)
        self.assertIsNone(self.request())
        self.review_upgrades(False)
        self.automatic.settle(self.config)
        self.assertIsNone(self.request())

    def test_an_upgrade_that_already_started_is_finished(self):
        self.lossy()
        self.fetch()
        archive = self.upgrades.upgrade_archive_path(self.current, self.request()["approval_id"])
        archive.write_bytes(self.current.read_bytes())
        self.review_upgrades(True)
        self.automatic.settle(self.config)
        self.assertIsNotNone(self.request())

    def fail_to_apply(self):
        with patch.object(importlib.import_module("replacement_apply"), "apply_candidate", side_effect=ValueError("Not possible")), \
                self.assertLogs(self.upgrades.LOG, "ERROR"):
            self.upgrades.apply_queued_upgrade(self.config)

    def test_a_failed_upgrade_leaves_an_ordinary_review(self):
        self.lossy()
        self.fetch()
        self.fail_to_apply()
        self.automatic.settle(self.config)
        self.assertIsNone(self.request())
        self.assertIn("didn't work", self.waits_because())
        self.automatic.settle(self.config)
        self.assertIsNone(self.request())
        self.assertTrue(importlib.import_module("upgrade_review").reject_lossless_upgrade(self.config, TRACK_ID))

    def test_a_failed_upgrade_that_already_started_is_repeated(self):
        self.lossy()
        self.fetch()
        self.fail_to_apply()
        archive = self.upgrades.upgrade_archive_path(self.current, self.request()["approval_id"])
        archive.write_bytes(self.current.read_bytes())
        self.automatic.settle(self.config)
        self.assertIsNotNone(self.request())

    def test_a_copy_that_was_marked_as_fine_in_the_meantime_is_kept(self):
        """The mark can arrive while the new file is being prepared."""
        self.lossy()
        self.fetch()
        with (patch.object(self.upgrades, "lossy_choices", return_value={self.current: "fine"}),
              patch.object(importlib.import_module("replacement_apply"), "apply_candidate") as apply):
            self.assertFalse(self.upgrades.apply_queued_upgrade(self.config))
            self.automatic.settle(self.config)
        apply.assert_not_called()
        self.assertIsNone(self.request())
        self.automatic.settle(self.config)
        self.assertIsNone(self.request())
        self.assertEqual(len(self.status_api.review_queue_response(self.config)[1]["tracks"]), 1)

    def test_a_copy_that_another_track_uses_too_waits(self):
        self.lossy()
        self.save_tracks(self.track(), self.track(better_copy_case.LOSSY_ID))
        self.fetch()
        self.assertIsNone(self.request())
        self.assertIn("another track", self.waits_because())

    def test_applying_asks_for_the_current_choice_itself(self):
        self.lossy()
        self.fetch()
        self.review_upgrades(True)
        with patch.object(importlib.import_module("replacement_apply"), "apply_candidate") as apply:
            self.assertFalse(self.upgrades.apply_queued_upgrade(self.config))
        apply.assert_not_called()

    def test_the_operators_approval_takes_over_an_automatic_one(self):
        self.lossy()
        self.fetch()
        approval = self.request()["approval_id"]
        self.assertTrue(importlib.import_module("upgrade_review").approve_lossless_upgrade(self.config, TRACK_ID))
        self.assertEqual((self.request()["approval_id"], self.request().get("automatic")), (approval, None))
        self.review_upgrades(True)
        self.automatic.settle(self.config)
        self.assertIsNotNone(self.request())
        self.assertNotIn("without_review", self.applied_entry())

    def test_a_copy_that_changed_before_the_staging_is_compared_again(self):
        self.lossy()
        busy = self.state.ReconciliationBusy
        with patch.object(importlib.import_module("soulseek_upgrades"), "stage_arrived_upgrade", side_effect=busy("busy")):
            self.fetch()
        ffmpeg("-i", self.audio / "unlike.flac", "-b:a", "192k", self.current)
        self.step()
        self.assertIsNone(self.request())
        self.assertIn("sound like", self.waits_because())

    def test_a_file_from_a_provider_still_waits(self):
        self.lossy()
        with self.providers("genuine"):
            self.assertIsNotNone(self.attempt())
        self.automatic.settle(self.config)
        self.assertIsNone(self.request())


if __name__ == "__main__":
    unittest.main()
