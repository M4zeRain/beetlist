import importlib
import json
import os
import shutil
from unittest.mock import patch

from mediafile import UnreadableFileError
from mutagen.flac import FLAC

from better_copy_case import LOSSY_ID, TRACK_ID, BetterCopyCase


class LeftoverTests(BetterCopyCase):
    def decide_myself(self, enabled=True):
        self.better.save_review_refused(self.config, enabled)

    def offer(self):
        return self.upgrades.offer_leftovers(self.config)

    def leftovers(self):
        return sorted(path.name for path in self.review.glob("leftover*"))

    def staged(self):
        return json.loads((self.review / "retry.json").read_text())

    def test_a_refused_file_is_only_kept_on_request(self):
        self.assertFalse(self.better.review_refused(self.config))
        self.assertFalse(self.better.review_refused(self.yaml))
        self.mark()
        with self.providers("unlike"), self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.attempt()
        self.assertEqual(self.leftovers(), [])
        self.assertFalse(self.offer())
        self.assertFalse((self.review / "candidate.flac").exists())

    def test_the_best_refused_file_waits_for_review(self):
        self.mark()
        self.decide_myself()
        for names in (("other-fake", "unlike"), ("unlike", "other-fake")):
            with self.subTest(names):
                with self.providers(*names), self.assertLogs(self.upgrades.LOG, "WARNING"):
                    self.assertIsNone(self.attempt(bypass_retry=True))
                self.assertTrue(self.offer())
                candidate = self.review / "candidate.flac"
                self.assertEqual(self.rejected.content_digest(candidate), self.rejected.content_digest(self.audio / "unlike.flac"))
                self.assertEqual((self.staged()["status"], self.staged()["offered_because"]), ("staged", "different"))
                self.assertEqual([row["provider"] for row in self.staged()["providers"]], [f"p{names.index('unlike')}"])
                self.assertEqual(self.attempts()[0]["status"], "staged")
                # The operator hasn't turned anything down yet.
                self.assertEqual(self.rejected.rejected_digests(TRACK_ID), [])
                self.assertEqual(self.leftovers(), [])
                candidate.unlink()

    def test_a_better_file_leaves_nothing_to_decide(self):
        self.mark()
        self.decide_myself()
        with self.providers("other-fake", "genuine"):
            self.assertIsNotNone(self.attempt())
        self.assertFalse(self.offer())
        self.assertEqual(self.leftovers(), [])
        self.assertNotIn("offered_because", self.staged())

    def test_a_worse_file_is_never_offered(self):
        shutil.copyfile(self.audio / "other-fake.flac", self.current)
        self.mark()
        self.decide_myself()
        with self.providers("fake", "other-fake"), self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.attempt()
        self.assertEqual(self.leftovers(), [])
        self.assertEqual(len(self.rejected.rejected_digests(TRACK_ID)), 2)

    def test_a_kept_file_goes_when_it_is_no_longer_wanted(self):
        def stop():
            self.better.unmark(self.config, TRACK_ID)

        def replace():
            shutil.copyfile(self.audio / "genuine.flac", self.current)

        def turn_off():
            self.decide_myself(False)

        def damage():
            (self.review / "leftover.json").unlink()

        def swap():
            shutil.copyfile(self.audio / "genuine.flac", self.review / "leftover.flac")

        for change in (stop, turn_off, damage, swap, replace):
            with self.subTest(change.__name__):
                self.mark()
                self.decide_myself()
                with self.providers("unlike"), self.assertLogs(self.upgrades.LOG, "WARNING"):
                    self.attempt(bypass_retry=True)
                self.assertEqual(self.leftovers(), ["leftover.flac", "leftover.json"])
                change()
                self.assertFalse(self.offer())
                self.assertEqual(self.leftovers(), [])
                self.assertFalse((self.review / "candidate.flac").exists())

    def test_a_busy_library_keeps_the_file_for_later(self):
        self.mark()
        self.decide_myself()
        with self.providers("unlike"), self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.attempt()
        with patch.object(self.upgrades, "reconciliation_lock", side_effect=self.state.ReconciliationBusy):
            self.assertFalse(self.offer())
        self.assertTrue(self.offer())

    def test_soulseek_goes_first_and_can_have_a_better_leftover(self):
        self.mark()
        self.decide_myself()
        self.soulseek("unlike")
        with self.providers("other-fake"), self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.attempt(self.now)
        self.assertFalse(self.offer())
        self.assertEqual(self.leftovers(), ["leftover.flac", "leftover.json"])
        self.step()
        self.assertFalse(self.offer())
        self.step()
        self.fake.deliver(self.files[0])
        self.step()
        staged = self.staged()
        self.assertEqual((staged["status"], staged["offered_because"]), ("staged", "different"))
        self.assertEqual((staged["providers"][-1]["provider"], len(staged["sources"]), staged["original_file"].endswith("Track.flac")),
                         ("slskd", 1, True))
        self.assertNotIn("peer-0", staged["original_file"])
        self.assertEqual([row["status"] for row in self.attempts()], ["staged", "failed", "failed"])
        self.assertEqual(self.rejected.rejected_sources(TRACK_ID), set())

        # Turning it down is remembered, so the next attempt offers something else.
        candidate, requests = self.review / "candidate.flac", self.root / "requests"
        requests.mkdir()
        digest = importlib.import_module("replacement_apply").audio_digest(candidate)
        (requests / f"reject-upgrade-{TRACK_ID}.json").write_text(json.dumps({"sha256": digest}))
        with patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}), self.state.reconciliation_lock():
            self.assertTrue(self.upgrades.apply_rejected_upgrades())
        self.assertEqual((len(self.rejected.rejected_sources(TRACK_ID)), len(self.rejected.rejected_digests(TRACK_ID))), (1, 1))

    def offered_from_soulseek(self, *names):
        """Let the peers deliver these files one after the other, then say which one waits for review."""
        self.mark()
        self.decide_myself()
        self.soulseek(*names)
        self.step()
        self.step()
        for data in self.files:
            self.fake.deliver(data)
            self.step()
        self.step()
        return self.staged()["status"], self.staged().get("offered_because")

    def test_audio_that_was_turned_down_does_not_push_out_another_soulseek_file(self):
        # Another peer can have the same audio, so its source isn't known yet.
        self.rejected.remember(TRACK_ID, self.audio / "unlike.flac")
        self.assertEqual(self.offered_from_soulseek("unlike", "other-fake"), ("staged", "transcode"))
        self.assertEqual([row.get("reason") for row in self.attempts()[-1]["providers"]], ["refused_before", "transcode"])
        self.assertEqual(len(self.rejected.rejected_sources(TRACK_ID)), 1)

    def test_other_audio_with_another_recording_code_is_the_last_choice(self):
        foreign = self.audio / "foreign.flac"
        shutil.copyfile(self.audio / "unlike.flac", foreign)
        tags = FLAC(foreign)
        tags["isrc"] = ["GBXYZ0000001"]
        tags.save()
        self.assertEqual(self.offered_from_soulseek("foreign", "other-fake"), ("staged", "transcode"))

    def test_other_audio_with_another_recording_code_is_offered_when_nothing_else_is_found(self):
        foreign = self.audio / "foreign.flac"
        shutil.copyfile(self.audio / "unlike.flac", foreign)
        tags = FLAC(foreign)
        tags["isrc"] = ["GBXYZ0000001"]
        tags.save()
        self.assertEqual(self.offered_from_soulseek("foreign"), ("staged", "different"))
        details = importlib.import_module("release_details").load(self.state_root / "lossless-upgrades" / TRACK_ID / "candidate.flac")
        self.assertEqual(details["isrc"]["received"], "GBXYZ0000001")

    def test_a_file_that_cannot_be_staged_is_given_up(self):
        self.mark()
        self.decide_myself()
        with self.providers("unlike"), self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.attempt()
        # A full disk can fail like this while the cover is saved.
        with (patch.object(self.upgrades, "publish_candidate", side_effect=UnreadableFileError("track.flac", "full")),
              self.assertLogs(self.upgrades.LOG, "WARNING")):
            self.assertFalse(self.offer())
        self.assertEqual(self.leftovers(), [])

    def test_stopping_during_a_search_ends_it_without_a_review(self):
        self.decide_myself()
        for names in (("genuine",), ("unlike", "genuine")):
            with self.subTest(names):
                self.mark()
                with self.providers(*names) as download:
                    answer = download.side_effect

                    def stop(*args, **options):
                        self.better.unmark(self.config, TRACK_ID)
                        return answer(*args, **options)

                    download.side_effect = stop
                    self.assertIsNone(self.attempt(bypass_retry=True))
                self.assertEqual(self.asked, [names[0]])
                self.assertEqual((self.attempts()[0]["status"], self.attempts()[0]["failure_reason"]), ("failed", "stopped"))
                self.assertFalse(self.offer())
                self.assertEqual((self.leftovers(), (self.review / "candidate.flac").exists()), ([], False))
                # A new mark starts from the beginning.
                self.assertFalse((self.review / "retry.json").exists())

    def test_stopping_while_a_file_is_measured_ends_the_search(self):
        self.mark()
        compare = self.better.compare_copy

        def stop(*args, **options):
            self.better.unmark(self.config, TRACK_ID)
            return compare(*args, **options)

        with self.providers("genuine"), patch.object(self.better, "compare_copy", side_effect=stop):
            self.assertIsNone(self.attempt())
        self.assertFalse((self.review / "candidate.flac").exists())

    def test_one_pass_forgets_searches_and_offers(self):
        jobs, tracks = importlib.import_module("audio_jobs"), importlib.import_module("track_replacements")
        requests = self.root / "requests"
        requests.mkdir()
        self.rejected.remember(TRACK_ID, self.audio / "unlike.flac")
        self.mark()
        self.decide_myself()
        (requests / f"forget-refused-{TRACK_ID}").touch()
        (requests / f"retry-lossless-{TRACK_ID}-{tracks.library_copy_id(self.current)}").touch()
        with (patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}), self.providers("unlike"),
              self.assertLogs(self.upgrades.LOG, "WARNING")):
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=True)
        self.assertEqual(self.staged()["offered_because"], "different")
        self.assertEqual([path.name for path in requests.iterdir() if path.name.startswith(("forget", "retry"))], [])

    def test_a_failed_offer_does_not_stop_the_monitor(self):
        jobs = importlib.import_module("audio_jobs")
        with patch.object(jobs, "offer_leftovers", side_effect=UnreadableFileError("track.flac", "full")), self.assertLogs(jobs.LOG, "ERROR"):
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=True)

    def test_refused_files_can_be_allowed_again(self):
        requests = self.root / "requests"
        requests.mkdir()
        self.rejected.remember_values(TRACK_ID, "sources", ["one"])
        self.rejected.remember_values(LOSSY_ID, "sources", ["two"])
        with patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}):
            (requests / f"forget-refused-{TRACK_ID}").touch()
            (requests / "forget-refused-..").touch()
            self.rejected.forget_requested()
            self.rejected.forget_requested()
        self.assertEqual((self.rejected.rejected_sources(TRACK_ID), self.rejected.rejected_sources(LOSSY_ID)), (set(), {"two"}))
        self.assertFalse((requests / f"forget-refused-{TRACK_ID}").exists())
