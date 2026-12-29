"""Soulseek takes its turn for incorrect tracks, between the other chosen sources."""

import importlib
import itertools
import json
import shutil
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import test_upgrade_sources
from better_copy_case import LOSSY_ID, NOISE, TRACK_ID, ffmpeg


WEEK = timedelta(days=7)


class IncorrectTrackTests(test_upgrade_sources.ReplacementSourceCase):
    """The Opus file was reported as incorrect. It has the same audio as genuine.flac."""

    def setUp(self):
        super().setUp()
        self.status = importlib.import_module("status_api")
        self.enterContext(patch.object(self.status, "MEDIA_DIR", self.media))
        self.enterContext(patch.object(self.steps.LOG, "disabled", True))
        self.offer()
        self.use("lossless", "soulseek", "web")

    # Helpers

    def use(self, *sources):
        self.choose("never", incorrect=sources)

    def offer(self, *names):
        self.files = [(self.audio / f"{name}.flac").read_bytes() for name in names]
        self.fake.responses = [{"username": f"peer-{number}", "queueLength": number, "files": [{
            "filename": f"Music\\Artist\\{number}\\Track.flac", "size": len(data), "length": 15,
            "sampleRate": 44100, "bitDepth": 16}]} for number, data in enumerate(self.files)]

    def job(self):
        return json.loads((self.requests_folder / f"replacement-{self.copy}.json").read_text())

    def turn(self, *, steps=12):
        """Let Soulseek finish its turn."""
        for _ in range(steps):
            self.step()
            state = self.queue.load()
            if not state["job"] and not state["queue"]:
                return
            job = state["job"] or {}
            if job.get("phase") == "downloading" and any("Completed" not in row["state"] for row in self.fake.transfers()):
                self.fake.deliver(self.files[len(job["tried"]) - 1])
        self.fail("Soulseek didn't finish")

    def finish(self):
        """Continue the round until it has an outcome."""
        for _ in range(4):
            if self.job()["status"] != "queued":
                return self.job()
            self.turn()
            self.again()
        return self.job()

    def tried(self):
        return [[row["provider"] for row in attempt["providers"]] for attempt in self.job()["attempts"]]

    def review_row(self):
        rows = self.status.review_queue_response(self.config)[1]["tracks"]
        return next(row for row in rows if row["kind"] == "replacement")

    def queue_row(self):
        rows = self.audio_queue.audio_queue_response(self.config)[1]["tracks"]
        return next(row for row in rows if row["kind"] == "replacement")

    def report(self):
        [copy] = self.replacements.replacement_status(self.config, LOSSY_ID, None)
        return copy

    # The round

    def test_the_round_waits_for_soulseek_and_then_goes_on(self):
        self.assertEqual((self.replace()["status"], self.order), ("queued", ["lossless"]))
        self.assertEqual((self.again()["status"], self.order), ("queued", ["lossless"]))
        self.turn()
        self.assertEqual((self.again()["status"], self.order), ("failed", ["lossless", "web"]))
        self.assertEqual(self.tried(), [["ytptube"], ["slskd"], ["ext:tidal-web"]])
        self.assertNotIn("soulseek", self.job())

    def test_every_order_asks_each_source_once(self):
        for size in (1, 2, 3):
            for sources in itertools.permutations(("lossless", "soulseek", "web"), size):
                with self.subTest(sources):
                    self.use(*sources)
                    self.fake.requests.clear()
                    self.now += WEEK
                    self.replace()
                    self.assertEqual(self.finish()["status"], "failed")
                    searches = sum(method == "POST" and path.endswith("/searches") for method, path in self.fake.requests)
                    # Nobody answers, so Soulseek is asked with the artist and then by title.
                    self.assertEqual(searches, 2 * ("soulseek" in sources))
                    self.assertEqual([name for name in self.order if name != "mapped"], [name for name in sources if name != "soulseek"])

    def test_a_found_file_always_waits_for_review(self):
        steps = self.sources.load_settings(self.config).public()
        self.sources.save_settings(self.config, {**steps, "review_soulseek": False, "review_soulseek_upgrades": False})
        self.offer("unlike")
        self.replace()
        job = self.finish()
        self.assertEqual((job["status"], self.order), ("staged", ["lossless"]))
        self.assertEqual(job["title"], "Track")
        self.assertEqual(importlib.import_module("song_source").read_source(self.state_root / job["review_file"])["name"], "Soulseek")
        row = self.review_row()
        self.assertEqual((row["original_file"], row["provider"]), ("0 / Track.flac", "slskd"))
        self.assertEqual(self.tried()[0], ["slskd"])
        importlib.import_module("automatic_reviews").settle(self.config)
        self.assertEqual(self.job()["status"], "staged")
        self.assertTrue(self.lossy.is_file())

    def test_the_wrong_recording_in_another_encoding_is_refused(self):
        self.offer("genuine", "unlike")
        self.replace()
        self.assertEqual(self.finish()["status"], "staged")
        first, second = self.job()["attempts"][0]["providers"]
        self.assertEqual((first["outcome"], first["reason"], second["outcome"]), ("rejected_result", "same_recording", "downloaded"))

    def test_the_right_length_of_a_cut_off_copy_is_offered(self):
        whole = self.root / "whole.flac"
        ffmpeg("-f", "lavfi", "-i", NOISE.format(7).replace("d=15", "d=40"), whole)
        ffmpeg("-i", whole, "-t", "20", "-b:a", "96k", self.lossy)
        self.save_tracks(self.track(), {**self.track(LOSSY_ID, self.lossy), "duration_ms": 40000})
        self.offer("genuine")
        self.files = [whole.read_bytes()]
        self.fake.responses[0]["files"][0].update(size=len(self.files[0]), length=40)
        self.replace()
        self.assertEqual(self.finish()["status"], "staged")

    def with_length(self, seconds, *, listed=15):
        """Give the track another length than the file, which has 15 seconds."""
        self.save_tracks(self.track(), {**self.track(LOSSY_ID, self.lossy), "duration_ms": round(seconds * 1000)})
        self.offer("unlike")
        self.fake.responses[0]["files"][0]["length"] = listed

    def test_a_slightly_different_length_waits_for_review_with_a_warning(self):
        # The list has whole seconds, so a file that looked close enough can be further off.
        for expected, listed in ((11.5, 14), (10.2, 15)):
            with self.subTest(expected):
                self.with_length(expected, listed=listed)
                self.now += WEEK
                self.replace()
                job, warning = self.finish(), {"expected_seconds": expected, "received_seconds": 15.0}
                self.assertEqual((job["status"], job["duration_warning"]), ("staged", warning))
                self.assertEqual((self.review_row()["duration_warning"], self.report()["duration_warning"]), (warning, warning))
                self.assertEqual(self.rejected.rejected_sources(LOSSY_ID), set())
                self.replacements.reject_replacement(self.config, LOSSY_ID, self.copy)
                self.replacements.apply_rejected_replacements()
                self.assertNotIn("duration_warning", self.job())
                self.rejected.record_path(LOSSY_ID).unlink()

    def test_the_length_is_still_known_after_the_staging_had_to_wait(self):
        self.with_length(11.5, listed=14)
        self.replace()
        with patch.object(self.steps, "stage_soulseek_replacement", side_effect=self.state.ReconciliationBusy("busy")), \
                self.assertRaises(AssertionError):
            self.turn()
        self.assertEqual(self.finish()["duration_warning"], {"expected_seconds": 11.5, "received_seconds": 15.0})

    def test_a_file_with_the_right_length_has_no_warning(self):
        self.with_length(15)
        self.replace()
        self.assertNotIn("duration_warning", self.finish())
        self.assertIsNone(self.review_row()["duration_warning"])

    def test_a_much_different_length_is_refused(self):
        self.with_length(8, listed=8)
        self.replace()
        self.assertEqual(self.finish()["status"], "failed")
        self.assertEqual(self.job()["attempts"][1]["providers"], [
            {"provider": "slskd", "outcome": "duration_mismatch", "expected_seconds": 8.0, "received_seconds": 15.0}])

    def test_a_copy_that_changed_before_the_staging_is_compared_again(self):
        self.offer("unlike")
        self.replace()
        with patch.object(self.steps, "stage_soulseek_replacement", side_effect=self.state.ReconciliationBusy("busy")), \
                self.assertRaises(AssertionError):
            self.turn()
        ffmpeg("-i", self.audio / "unlike.flac", "-b:a", "96k", self.lossy)
        self.assertEqual(self.finish()["status"], "failed")
        self.assertEqual(self.job()["attempts"][1]["providers"][0]["reason"], "same_recording")

    def test_a_file_that_cannot_be_compared_is_offered(self):
        self.offer("genuine")
        self.replace()
        with patch.object(self.replacements, "similarity", return_value=None):
            self.assertEqual(self.finish()["status"], "staged")

    def test_audio_that_was_rejected_before_is_refused(self):
        self.rejected.remember_values(LOSSY_ID, "digests", [self.rejected.content_digest(self.audio / "unlike.flac")])
        self.offer("unlike")
        self.replace()
        self.assertEqual(self.finish()["status"], "failed")
        self.assertEqual(self.job()["attempts"][1]["providers"][0]["reason"], "rejected_audio")
        self.assertEqual(self.order, ["lossless", "web"])

    def test_after_a_rejection_the_next_sources_have_their_turn(self):
        self.offer("unlike")
        self.replace()
        self.finish()
        self.assertEqual(self.replacements.reject_replacement(self.config, LOSSY_ID, self.copy), "rejected")
        self.assertTrue(self.replacements.apply_rejected_replacements())
        self.assertTrue(self.replacements.has_pending_replacement(self.lossy))
        self.found = "web"
        self.assertEqual((self.again()["status"], self.order), ("staged", ["lossless", "web"]))
        self.assertNotIn("soulseek_file", self.job())
        self.assertTrue(self.rejected.is_rejected(LOSSY_ID, self.audio / "unlike.flac"))
        self.assertEqual(len(self.rejected.rejected_sources(LOSSY_ID)), 1)

    def test_a_rejection_after_the_last_source_leaves_the_report_open(self):
        self.use("lossless", "soulseek")
        self.offer("unlike")
        self.replace()
        self.finish()
        attempts = self.job()["attempts"]
        self.replacements.reject_replacement(self.config, LOSSY_ID, self.copy)
        self.replacements.apply_rejected_replacements()
        job = self.again()
        self.assertEqual((job["status"], job["rejected"], job["attempts"]), ("failed", True, attempts))

    # What can change while it waits

    def test_soulseek_gives_up_after_two_hours_offline(self):
        self.replace()
        self.fake.unreachable = {"searches"}
        with patch.object(self.steps, "start_search", side_effect=self.steps.SlskdUnavailable("offline")):
            self.step()
            self.assertEqual((self.again()["status"], self.order), ("queued", ["lossless"]))
            self.now += timedelta(hours=2)
            self.step()
        self.assertEqual((self.again()["status"], self.order), ("failed", ["lossless", "web"]))

    def test_a_track_that_left_the_playlists_ends_the_search(self):
        self.offer("unlike")
        self.replace()
        self.step()
        self.step()
        self.assertEqual(self.queue.load()["job"]["phase"], "downloading")
        self.save_tracks(self.track())
        self.step()
        self.assertIsNone(self.queue.load()["job"])
        self.assertEqual((self.again()["status"], self.order), ("stale", ["lossless"]))

    def test_an_unreadable_library_keeps_the_turn(self):
        self.replace()
        hidden = self.root / "hidden"
        self.media.rename(hidden)
        self.media.mkdir()
        self.step()
        self.assertEqual(self.waiting(), [LOSSY_ID])
        self.media.rmdir()
        hidden.rename(self.media)
        self.assertEqual(self.finish()["status"], "failed")

    def test_soulseek_turned_off_ends_the_wait(self):
        self.replace()
        self.use("lossless", "web")
        self.step()
        self.assertEqual(self.waiting(), [])
        self.assertEqual((self.again()["status"], self.order), ("failed", ["lossless", "web"]))

    def test_a_link_added_while_waiting_is_used_at_once(self):
        self.replace()
        self.assertTrue(self.report()["source_editable"])
        self.assertEqual(self.replacements.save_replacement_source(self.config, LOSSY_ID, self.copy, None, self.LINK), "saved")
        self.assertEqual((self.again()["status"], self.order), ("staged", ["lossless", "link"]))
        self.step()
        self.assertEqual(self.waiting(), [])
        self.assertIsNone(self.queue.load()["job"])

    def test_a_link_added_with_a_second_report_counts_too(self):
        self.replace()
        self.replacements.queue_replacement(self.config, LOSSY_ID, self.copy, None, source_url=self.LINK)
        self.assertEqual((self.again()["status"], self.order), ("staged", ["lossless", "link"]))

    def test_a_link_goes_before_soulseek(self):
        with patch.object(self.upgrades, "download_fallback", side_effect=RuntimeError("The link failed")) as link:
            self.assertEqual(self.replace(link=self.LINK)["status"], "queued")
            self.assertEqual(link.call_count, 1)
            self.assertEqual(self.finish()["status"], "failed")
            self.assertEqual(link.call_count, 1)

    def test_two_playlists_with_the_file_share_one_search(self):
        self.state.save_playlist_state("other", {"resolved": [self.track(LOSSY_ID, self.lossy)]})
        self.yaml.write_text("playlists: [{name: Example, playlist_id: example, m3u_name: Example.m3u8}, "
                             "{name: Other, playlist_id: other, m3u_name: Other.m3u8}]")
        self.config.unlink()
        importlib.import_module("playlist_config").import_playlist_settings(self.yaml, self.config)
        self.replace()
        self.again()
        self.assertEqual(self.waiting(), [LOSSY_ID])

    def test_a_replacement_for_another_report_does_not_wait(self):
        other = self.media / "other.opus"
        shutil.copyfile(self.lossy, other)
        self.save_tracks(self.track(), self.track(LOSSY_ID, self.lossy), self.track("3" * 22, other))
        self.replace()
        self.replacements.queue_replacement(self.config, "3" * 22, self.replacements.library_copy_id(other), None)
        self.again()
        self.assertEqual(self.waiting(), [LOSSY_ID, "3" * 22])

    # Paused providers and upgrades

    def test_a_pause_is_remembered_during_the_search(self):
        self.assertEqual(self.replace("paused")["status"], "queued")
        self.assertIsNone(self.report()["provider_retry_at"])
        self.turn()
        job = self.again()
        self.assertEqual((job["status"], self.order), ("queued", ["lossless", "web"]))
        self.assertIn("provider_retry_at", job)
        self.assertNotIn("soulseek", job)
        # Only the providers are asked again soon.
        self.now += timedelta(minutes=10)
        self.assertEqual((self.again()["status"], self.order), ("queued", ["lossless", "web", "lossless"]))
        self.assertEqual(self.waiting(), [])

    def test_an_upgrade_goes_ahead_only_if_the_providers_had_no_chance(self):
        for first, early in ((None, None), ("paused", True)):
            with self.subTest(first=first):
                self.choose("automatic", upgrade=("lossless",), incorrect=("lossless", "soulseek", "web"))
                self.now += WEEK
                self.replace(first)
                self.turn()
                self.found = "web"
                job = self.again()
                self.assertEqual((job["status"], job.get("queue_upgrade")), ("staged", early))

    # The queue

    def test_the_place_in_the_queue(self):
        self.queue.add(TRACK_ID, "copy", WEEK)
        self.replace()
        self.queue.add("4" * 22, None, WEEK)
        self.queue.add("5" * 22, "copy", WEEK, requested_at=self.now)
        self.assertEqual(self.waiting(), ["5" * 22, "4" * 22, LOSSY_ID, TRACK_ID])

    def test_a_new_report_skips_one_saved_wait(self):
        self.queue.finish_attempt(LOSSY_ID, WEEK, self.now.isoformat())
        self.now += timedelta(minutes=1)
        self.replace()
        self.assertEqual(self.waiting(), [LOSSY_ID])
        self.finish()
        self.now += timedelta(seconds=1)
        track = self.track(LOSSY_ID, self.lossy)
        self.assertFalse(self.queue.takes_turn(track, WEEK, replace_id=self.copy, reported_at=self.now - timedelta(hours=1)))

    def test_version_0_7_0_drops_the_entry(self):
        self.replace()
        [entry] = self.queue.load()["queue"]
        # Its rule: a missing track, or an upgrade with a copy.
        self.assertFalse(entry.get("kind") == "missing" or isinstance(entry.get("copy_id"), str))

    def test_the_dashboard_shows_the_search(self):
        self.replace()
        self.assertEqual((self.queue_row()["status"], self.queue_row()["soulseek"]["phase"]), ("queued", "queued"))
        self.step()
        self.assertEqual(self.queue_row()["soulseek"]["phase"], "searching")
        self.assertEqual(self.report()["soulseek"]["phase"], "searching")
        self.turn()
        self.assertNotIn("soulseek", self.queue_row())
        self.assertIsNone(self.report()["soulseek"])

    def test_an_interrupted_staging_is_repeated(self):
        self.offer("unlike")
        self.replace()
        with patch.object(self.replacements, "read_request", side_effect=self.stop_after_staging()):
            with self.assertRaises(KeyboardInterrupt):
                self.finish()
        self.assertEqual(self.job()["status"], "queued")
        self.assertEqual(self.finish()["status"], "staged")
        self.assertEqual(self.review_row()["original_file"], "0 / Track.flac")

    def stop_after_staging(self):
        read = self.replacements.read_request

        def answer(request):
            if any((self.state_root / "track-replacements").rglob("candidate.flac")):
                raise KeyboardInterrupt
            return read(request)
        return answer
