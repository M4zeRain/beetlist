import importlib
import json
import os
import shutil
from unittest.mock import patch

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
