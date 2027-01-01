import os
import unittest
from contextlib import redirect_stdout
from datetime import timedelta
from io import StringIO
from itertools import permutations
from unittest.mock import patch

from stub_downloader import SILENCE_FLAC
from test_soulseek_missing import LOSSY, OTHER_ID, TRACK_ID, MissingTrackTests


SOURCES = ("lossless", "soulseek", "web")
ORDERS = [order for count in (1, 2, 3) for order in permutations(SOURCES, count)]


class DownloadRoundTests(MissingTrackTests):
    """One round asks every chosen source for a missing track once, in the chosen order."""

    def setUp(self):
        super().setUp()
        self.asked = []
        self.has_file = None
        self.fake.responses = []
        self.lossless.side_effect = self.answer("lossless", self.flac_file, self.not_found)
        self.lossy.side_effect = self.answer("web", self.lossy_file, self.nothing_lossy)
        search = self.upgrades.start_search

        def start_search(search_id, text):
            # A search by title alone goes on with the same turn.
            if text != "track":
                self.asked.append("soulseek")
            search(search_id, text)

        self.enterContext(patch.object(self.upgrades, "start_search", side_effect=start_search))

    def fresh(self):
        self.doCleanups()
        self.setUp()

    def answer(self, source, found, nothing):
        def ask(*args, **options):
            self.asked.append(source)
            return (found if self.has_file == source else nothing)(*args, **options)
        return ask

    def flac_file(self, track_id, *, provider_outcomes, **_options):
        self.downloads.mkdir(exist_ok=True)
        audio = self.downloads / f"{track_id}.flac"
        audio.write_bytes(SILENCE_FLAC)
        provider_outcomes.append({"provider": "ext:qobuz-web", "outcome": "downloaded"})
        return [audio]

    def order(self, sources, **choices):
        self.choose(" ".join([*sources, *(f"-{source}" for source in SOURCES if source not in sources)]), **choices)

    def soulseek(self, steps=6):
        for _ in range(steps):
            self.now += timedelta(seconds=1)
            if self.has_file == "soulseek" and (self.queue.load()["job"] or {}).get("phase") == "downloading":
                self.fake.deliver(SILENCE_FLAC)
            self.upgrades.step(self.config, automatic_upgrades=False)
            self.now += timedelta(seconds=14)

    def play_round(self):
        self.audio_pass(automatic=True)
        for _ in range(2):
            self.soulseek()
            self.audio_pass()

    def failure(self):
        return self.saved()["failures"].get(TRACK_ID)

    def staged(self):
        return [review.get("provider") or review["source"] for review in self.fallback_reviews.list_reviews(self.config)]

    def test_every_order_asks_each_source_once(self):
        for order in ORDERS:
            with self.subTest(order):
                self.fresh()
                self.order(order)
                self.play_round()
                self.assertEqual(self.asked, list(order))
                self.assertEqual(self.failure()["count"], 1)
                self.assertEqual((self.queue.next_turns(), self.queue.waits(TRACK_ID)), (set(), False))
                self.assertEqual(self.saved()["missing"], [self.track])

    def test_the_first_file_ends_the_round(self):
        for order in ORDERS:
            for source in order:
                with self.subTest(order, found=source):
                    self.fresh()
                    self.has_file = source
                    self.fake.responses = []
                    if source == "soulseek":
                        self.offer("one")
                    self.order(order)
                    self.play_round()
                    self.assertEqual(self.asked, list(order[:order.index(source) + 1]))
                    self.assertEqual(self.queue.next_turns(), set())
                    if source == "lossless":
                        self.assertEqual([name for name, _ in self.imported], [f"{TRACK_ID}.flac"])
                    else:
                        self.assertEqual((self.imported, self.staged()), ([], ["slskd" if source == "soulseek" else LOSSY]))

    def test_without_a_source_nothing_happens(self):
        environments = {"off": {}, "not connected": {"BEETLIST_DOWNLOADER_EXECUTABLE": "", "BEETLIST_SLSKD_URL": "", "BEETLIST_YTPTUBE_URL": ""}}
        for reason, environment in environments.items():
            with self.subTest(reason), patch.dict(os.environ, environment):
                self.fresh()
                self.order(() if reason == "off" else SOURCES)
                self.save("one", self.track, new_missing_downloads=[TRACK_ID])
                with patch.dict(os.environ, environment), patch.object(self.audio_jobs, "sync_playlist") as sync:
                    self.audio_pass(automatic=True)
                    self.audio_pass()
                    sync.assert_not_called()
                    marker = self.snapshot_requests.audio_request_file("download", "one")
                    marker.touch()
                    self.audio_pass()
                    self.assertFalse(marker.exists())
                self.assertEqual((self.asked, self.attempts(), self.saved().get("failures")), ([], [], None))
                # The track is still first in line when a source is turned on.
                self.assertEqual(self.saved()["new_missing_downloads"], [TRACK_ID])

    def test_a_waiting_approval_is_imported_without_a_source(self):
        self.stage()
        self.order(())
        self.decide("approve")
        self.audio_pass()
        self.assertEqual([name for name, _ in self.imported], [f"{TRACK_ID}.flac"])

    def test_a_track_that_only_waits_for_soulseek_is_left_alone(self):
        self.order(("soulseek", "web"))
        self.audio_pass(automatic=True)
        self.assertTrue(self.queue.waits(TRACK_ID))
        self.assertIsNone(self.failure())
        self.assertEqual(self.attempts(), [])
        with patch.object(self.audio_jobs, "sync_playlist") as sync:
            self.audio_pass(automatic=True)
            sync.assert_not_called()

    def test_soulseek_alone_is_asked_again_at_its_own_pace(self):
        self.order(("soulseek",))
        self.play_round()
        self.assertEqual(self.asked, ["soulseek"])
        self.now += timedelta(minutes=20)
        self.play_round()
        self.assertEqual(self.asked, ["soulseek"])
        self.now += timedelta(minutes=20)
        self.play_round()
        self.assertEqual(self.asked, ["soulseek"] * 2)

    def test_a_restart_during_the_turn_continues_the_round(self):
        for order in permutations(SOURCES):
            with self.subTest(order):
                self.fresh()
                self.order(order)
                self.audio_pass(automatic=True)
                self.soulseek(1)
                # The saved files are all that a new process knows.
                with patch.object(self.upgrades, "_outage", False):
                    self.soulseek()
                self.audio_pass()
                self.assertEqual(self.asked, list(order))

    def test_turning_soulseek_off_during_its_turn_moves_on(self):
        for steps, sent in ((0, []), (1, ["soulseek"])):
            with self.subTest(steps=steps):
                self.fresh()
                self.order(SOURCES)
                self.audio_pass(automatic=True)
                self.soulseek(steps)
                self.choose("lossless -soulseek web")
                self.soulseek(3)
                self.assertFalse(self.queue.waits(TRACK_ID))
                self.audio_pass()
                self.assertEqual(self.asked, ["lossless", *sent, "web"])
                self.assertEqual((self.fake.searches, self.queue.load()["cleanup"]), ({}, []))

    def test_turning_the_next_source_off_ends_the_round(self):
        self.order(SOURCES)
        self.audio_pass(automatic=True)
        self.soulseek()
        self.order(("lossless", "soulseek"))
        self.audio_pass()
        self.assertEqual((self.asked, self.queue.next_turns()), (["lossless", "soulseek"], set()))

    def test_a_pause_only_delays_a_track_that_nobody_else_has(self):
        for order in permutations(SOURCES):
            with self.subTest(order):
                self.fresh()
                self.lossless.side_effect = self.answer("lossless", self.paused, self.paused)
                self.order(order)
                self.play_round()
                self.assertEqual(self.asked, list(order))
                self.assertTrue(self.failure()["waiting_for_provider"])

    def test_a_quick_copy_is_upgraded_early(self):
        for upgrades, queued in (("automatic", True), ("ask", False), ("never", False)):
            with self.subTest(upgrades):
                self.fresh()
                retry = self.root / "state" / "lossless-upgrades" / TRACK_ID / "retry.json"
                self.has_file = "web"
                self.order(("web", "lossless", "soulseek"), upgrades=upgrades, import_web=True)
                self.audio_pass(automatic=True)
                self.assertEqual([name for name, _ in self.imported], [f"{TRACK_ID}.opus"])
                self.assertEqual(self.asked, ["web"])
                self.assertEqual(retry.exists(), queued)

    def test_a_lossy_copy_waits_its_turn_when_the_others_had_theirs(self):
        self.has_file = "web"
        self.order(SOURCES, upgrades="automatic")
        self.play_round()
        self.assertFalse(self.fallback_reviews.review_record(TRACK_ID)["queue_upgrade"])

    def test_a_quick_copy_in_review_still_leaves_the_lossless_providers(self):
        self.has_file = "web"
        self.order(("web", "soulseek", "lossless"))
        self.audio_pass(automatic=True)
        self.assertEqual(self.staged(), [LOSSY])
        self.audio_pass(automatic=True)
        self.assertEqual(self.asked, ["web", "lossless"])
        self.order(("web", "soulseek"))
        with patch.object(self.audio_jobs, "sync_playlist") as sync:
            self.audio_pass(automatic=True)
            sync.assert_not_called()

    def test_a_wait_for_soulseek_does_not_repeat_the_quick_search(self):
        for order in (("web", "soulseek"), ("web", "soulseek", "lossless"), ("web", "lossless", "soulseek")):
            with self.subTest(order):
                self.fresh()
                self.order(order)
                self.audio_pass(automatic=True)
                before = self.failure()["count"]
                for _ in range(2):
                    self.now += timedelta(minutes=30)
                    self.audio_pass(automatic=True)
                self.assertEqual(self.asked.count("web"), 1)
                if order[1] == "soulseek":
                    self.assertEqual(self.failure()["count"], before)

    def test_a_rejected_quick_copy_leads_to_soulseek(self):
        for order in (("web", "lossless", "soulseek"), ("web", "soulseek"), ("web", "soulseek", "lossless")):
            with self.subTest(order):
                self.fresh()
                self.has_file = "web"
                self.order(order)
                for _ in range(4):
                    self.audio_pass(automatic=True)
                    self.now += timedelta(minutes=30)
                self.assertEqual(self.staged(), [LOSSY])
                self.asked.clear()
                self.decide("reject")
                self.audio_pass()
                self.assertTrue(self.queue.waits(TRACK_ID))
                self.has_file = None
                self.soulseek()
                self.audio_pass()
                self.assertEqual(self.asked, ["soulseek", *order[order.index("soulseek") + 1:]])

    def test_a_rejected_lossy_copy_after_soulseek_changes_nothing(self):
        self.has_file = "web"
        self.order(SOURCES)
        self.play_round()
        self.assertEqual(self.staged(), [LOSSY])
        self.now += timedelta(days=8)
        self.decide("reject")
        self.audio_pass()
        self.assertFalse(self.queue.waits(TRACK_ID))

    def test_a_manual_retry_searches_again_when_soulseek_is_the_only_source(self):
        self.order(("soulseek",))
        self.play_round()
        marker = self.snapshot_requests.audio_request_file("download", "one")
        marker.touch()
        self.now += timedelta(minutes=1)
        self.audio_pass()
        self.assertFalse(marker.exists())
        self.soulseek()
        self.assertEqual(self.asked, ["soulseek"] * 2)

    def test_an_unexpected_error_still_counts_as_a_failure(self):
        self.lossless.side_effect = ValueError("unexpected")
        self.order(("lossless", "web"))
        self.audio_pass(automatic=True)
        self.assertEqual((self.asked, self.failure()["count"]), (["web"], 1))
        self.assertIn("unexpected", self.failure()["last_error"])

    def test_a_search_that_breaks_does_not_stop_the_round(self):
        def broken(*_args, **_options):
            self.asked.append("web")
            raise RuntimeError("no answer")

        self.lossy.side_effect = broken
        self.order(("web", "lossless"))
        self.audio_pass(automatic=True)
        self.assertEqual(self.asked, ["web", "lossless"])
        self.assertIn("YTPTube fallback failed: no answer", self.failure()["last_error"])

    def test_a_downloader_that_cannot_start_does_not_stop_the_round(self):
        self.lossless.side_effect = FileNotFoundError("/downloader")
        self.has_file = "web"
        self.order(("lossless", "web"))
        self.audio_pass(automatic=True)
        self.assertEqual(self.staged(), [LOSSY])

    def test_a_url_added_during_the_round_goes_next(self):
        def add_url(*args, **options):
            self.fallback_reviews.queue_missing_source(self.config, "one", TRACK_ID, LOSSY)
            return self.nothing_lossy(*args, **options)

        self.lossy.side_effect = add_url
        self.order(("web", "lossless"))
        self.audio_pass(automatic=True)
        self.assertEqual(self.asked, [])
        with patch.object(self.fallback_reviews, "download_from_source", side_effect=lambda track, *_args, **_options: self.lossy_file(track, [])[0]):
            self.audio_pass()
        # A lossless file is still worth looking for while the other one waits for review.
        self.assertEqual((self.asked, self.staged()), (["lossless"], [LOSSY]))

    def test_an_outage_after_the_soulseek_turn_is_not_another_failure(self):
        def timed_out(*_args, provider_outcomes, **_options):
            self.asked.append("lossless")
            provider_outcomes.append({"provider": "ext:qobuz-web", "outcome": "timed_out"})
            raise RuntimeError("No answer")

        self.lossless.side_effect = timed_out
        self.order(("web", "soulseek", "lossless"))
        self.play_round()
        self.assertEqual(self.asked, ["web", "soulseek", "lossless"])
        failure = self.failure()
        # The providers didn't answer, so the track is tried again soon and nothing counts against it.
        self.assertEqual((failure["count"], failure["provider_failures"]), (0, 1))
        self.assertGreater(failure["next_retry_after"], self.now.isoformat())

    def test_a_short_pause_does_not_repeat_the_quick_search(self):
        self.lossless.side_effect = self.answer("lossless", self.paused, self.paused)
        self.order(("web", "lossless"))
        self.audio_pass(automatic=True)
        failure = self.failure()
        self.save("one", self.track, failures={TRACK_ID: {**failure, "next_retry_after": self.now.isoformat()}})
        self.now += timedelta(minutes=5)
        self.audio_pass(automatic=True)
        self.assertEqual(self.asked, ["web", "lossless", "lossless"])

    def test_a_command_line_sync_uses_the_order_without_soulseek(self):
        self.order(("web", "soulseek", "lossless"))
        with patch.object(self.spotify_playlists, "get_playlist", return_value={"id": "one", "name": "One", "snapshot_id": "current"}), \
                redirect_stdout(StringIO()):
            self.sync.sync_playlist("one", "One.m3u8", config_file=self.config)
        self.assertEqual(self.asked, ["web", "lossless"])

    def test_two_tracks_have_their_own_rounds(self):
        self.save("one", self.track, {**self.track, "spotify_track_id": OTHER_ID})
        self.order(("soulseek", "web"))
        self.play_round()
        self.soulseek(12)
        self.audio_pass()
        self.assertEqual(sorted(self.asked), ["soulseek", "soulseek", "web", "web"])

    def test_a_search_request_waits_for_nothing_when_soulseek_is_off(self):
        self.order(("lossless", "web"))
        request = self.snapshot_requests.missing_search_file(TRACK_ID)
        request.touch()
        self.audio_pass()
        self.assertEqual((request.exists(), self.queue.waits(TRACK_ID)), (False, False))


del MissingTrackTests


if __name__ == "__main__":
    unittest.main()
