"""Upgrades and replacements use only the sources that are turned on, and only when they should."""

import importlib
import json
import os
import shutil
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from better_copy_case import LOSSY_ID, NOW, TRACK_ID, BetterCopyCase, ffmpeg
from music_service_case import MADE_UP, with_made_up_service


class UpgradeSourceCase(BetterCopyCase):
    """The library has a marked FLAC and an Opus file, and nothing was looked for yet."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        ffmpeg("-i", cls.audio / "genuine.flac", "-b:a", "96k", cls.audio / "lossy.opus")

    def setUp(self):
        super().setUp()
        load = importlib.import_module
        self.jobs, self.requests, self.replacements = load("audio_jobs"), load("snapshot_requests"), load("track_replacements")
        self.sources, self.cooldowns, self.audio_queue = load("download_sources"), load("provider_cooldowns"), load("audio_queue")
        self.soulseek("genuine")
        self.queue.save({**self.queue.load(), "queue": []})
        self.lossy = self.media / "lossy.opus"
        shutil.copyfile(self.audio / "lossy.opus", self.lossy)
        self.save_tracks(self.track(), self.track(LOSSY_ID, self.lossy))
        self.enterContext(patch.object(self.upgrades, "indexed_lossy_paths", return_value={self.lossy}))
        self.requests_folder = self.root / "requests"
        self.requests_folder.mkdir()
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests_folder), "BEETLIST_YTPTUBE_URL": "http://ytptube.invalid",
            "BEETLIST_YTPTUBE_API_KEY_FILE": "/run/key"}))
        self.enterContext(patch.multiple(self.replacements, STATE_ROOT=self.state_root, MEDIA_DIR=self.media))
        self.download = self.enterContext(patch.object(self.upgrades, "download_track", side_effect=RuntimeError("Not found")))
        self.enterContext(patch.object(self.upgrades.LOG, "disabled", True))
        self.enterContext(patch.object(self.audio_queue, "now_utc", side_effect=lambda: self.now))
        self.mark()

    def choose(self, mode="automatic", *, upgrade=("lossless", "soulseek"), incorrect=("lossless", "web")):
        """Save the upgrade mode and what is turned on."""
        chosen = {"upgrade": upgrade, "incorrect": incorrect}
        steps = {}
        for kind, known in self.sources.SOURCES.items():
            enabled = chosen.get(kind, known)
            order = known if kind in self.sources.FIXED_ORDER else (*enabled, *(source for source in known if source not in enabled))
            steps[kind] = [{"source": source, "enabled": source in enabled} for source in order]
        self.sources.save_settings(self.config, {"steps": steps, "upgrades": mode, "import_web": False})

    def audio_pass(self, *, automatic=True):
        self.now += timedelta(minutes=5)
        self.jobs.run_audio_jobs(self.config, automatic=automatic, stage_upgrades=True)

    def asked(self):
        return [call.args[0] for call in self.download.call_args_list]

    def waiting(self):
        return [entry["track_id"] for entry in self.queue.load()["queue"]]

    def report(self):
        return {row["track_id"]: row["status"] for row in self.audio_queue.audio_queue_response(self.config)[1]["tracks"]}

    def request(self, track_id=LOSSY_ID, path=None):
        marker = self.requests.upgrade_retry_file(track_id, self.replacements.library_copy_id(path or self.lossy))
        marker.touch()
        return marker

    def pause_providers(self):
        paused = self.cooldowns.all_paused_until
        self.cooldowns.record_outcomes(
            [{"provider": "ext:tidal-web", "outcome": "verification_paused", "cooldown_seconds": 600}], {}, self.now)
        for module in (self.jobs, self.audio_queue):
            self.enterContext(patch.object(module, "all_paused_until", side_effect=lambda *_: paused(self.now)))


class OtherServiceUpgradeTests(UpgradeSourceCase):
    """The Opus file belongs to a song of a service that the lossless providers don't know."""

    def setUp(self):
        super().setUp()
        with_made_up_service(self)
        self.other = MADE_UP.saved_id("XZXLFaGcy-Y")
        self.save_tracks(self.track(), self.track(self.other, self.lossy))
        self.choose()

    def test_its_songs_go_straight_to_soulseek_beside_the_others(self):
        self.audio_pass()
        self.assertEqual((self.waiting()[:1], self.asked()), ([self.other], [TRACK_ID]))

    def test_a_request_does_not_wait_for_paused_providers(self):
        self.pause_providers()
        marker = self.request(self.other)
        self.audio_pass(automatic=False)
        self.assertEqual((self.waiting(), self.asked(), marker.exists()), ([self.other], [], False))

    def test_a_request_for_the_playlist_tries_what_the_providers_know(self):
        self.requests.audio_request_file("upgrade", "example").touch()
        self.audio_pass(automatic=False)
        self.assertEqual(self.asked(), [TRACK_ID])
        # Without such a song, Soulseek gets the next one.
        self.save_tracks(self.track(self.other, self.lossy))
        self.queue.save({**self.queue.load(), "queue": []})
        self.requests.audio_request_file("upgrade", "example").touch()
        self.audio_pass(automatic=False)
        self.assertEqual((self.asked(), self.waiting()), ([TRACK_ID], [self.other]))

    def test_without_soulseek_nothing_looks_for_it(self):
        self.choose(upgrade=("lossless",))
        self.audio_pass()
        self.assertEqual((self.asked(), self.waiting()), ([TRACK_ID], []))
        self.assertNotIn(self.other, self.report())
        rows = {str(self.lossy): {}}
        importlib.import_module("status_api").add_upgrade_retries(self.config, rows, set())
        self.assertEqual(rows, {str(self.lossy): {}})

    def test_its_work_does_not_wait_for_paused_providers_in_the_dashboard(self):
        self.audio_pass()
        self.pause_providers()
        rows = {row["track_id"]: row.get("waits_for_providers") for row in self.audio_queue.audio_queue_response(self.config)[1]["tracks"]}
        self.assertIsNone(rows[self.other])


class UpgradeSourceTests(UpgradeSourceCase):
    def test_automatic_upgrades_try_lossy_files_first(self):
        self.choose()
        for _ in range(3):
            self.audio_pass()
        self.assertEqual(self.asked(), [LOSSY_ID, TRACK_ID])
        self.assertEqual(self.waiting(), [LOSSY_ID, TRACK_ID])

    def test_only_marked_files_are_looked_for_when_asked(self):
        self.choose("ask")
        self.upgrades.queue_upgrade(LOSSY_ID)  # Automatic upgrades were on until now.
        for _ in range(3):
            self.audio_pass()
        self.assertEqual(self.asked(), [TRACK_ID])
        self.assertEqual(self.report(), {LOSSY_ID: "manual_only", TRACK_ID: "retry_wait"})
        self.request()
        self.audio_pass(automatic=False)
        self.assertEqual(self.asked(), [TRACK_ID, LOSSY_ID])

    def test_the_mode_can_change_between_two_passes(self):
        self.choose("ask")
        self.audio_pass()
        self.choose("never")
        self.audio_pass()
        self.assertEqual((self.asked(), self.report()), ([TRACK_ID], {}))
        self.choose("automatic")
        self.audio_pass()
        self.assertEqual(self.asked(), [TRACK_ID, LOSSY_ID])

    def test_never_drops_the_waiting_work_but_keeps_a_review(self):
        self.choose()
        self.audio_pass()
        self.assertEqual(self.waiting(), [LOSSY_ID])
        folder = self.state_root / "lossless-upgrades" / LOSSY_ID
        shutil.copyfile(self.audio / "genuine.flac", folder / "candidate.flac")
        saved = json.loads((folder / "retry.json").read_text())
        (folder / "retry.json").write_text(json.dumps({**saved, "status": "staged", "candidate": "candidate.flac"}))
        self.choose("never")
        markers = [self.request(TRACK_ID, self.current), self.requests.audio_request_file("upgrade", "example")]
        markers[1].touch()
        self.audio_pass()
        self.step()
        self.assertEqual((self.asked(), self.waiting()), ([LOSSY_ID], []))
        self.assertFalse(any(self.requests.request_pending(marker) for marker in markers))
        self.assertEqual(self.report(), {LOSSY_ID: "staged"})
        self.assertTrue((folder / "candidate.flac").is_file())

    def test_a_running_soulseek_upgrade_ends_with_never(self):
        self.choose()
        self.audio_pass()
        self.step()
        self.step()
        self.assertEqual(self.queue.load()["job"]["phase"], "downloading")
        self.choose("never")
        self.step()
        self.assertIsNone(self.queue.load()["job"])

    def test_without_lossless_providers_upgrades_go_straight_to_soulseek(self):
        for without in ("turned off", "not connected"):
            with self.subTest(without):
                self.queue.save({**self.queue.load(), "queue": []})
                self.choose(upgrade=("soulseek",) if without == "turned off" else ("lossless", "soulseek"))
                changes = {} if without == "turned off" else {"BEETLIST_DOWNLOADER_EXECUTABLE": ""}
                with patch.dict(os.environ, changes):
                    self.pause_providers()  # Whatever the providers did earlier doesn't matter now.
                    self.audio_pass()
                    self.audio_pass()
                self.assertEqual((self.asked(), self.attempts()), ([], []))
                self.assertEqual(self.waiting(), [LOSSY_ID, TRACK_ID])
                self.assertFalse((self.state_root / "lossless-upgrades" / LOSSY_ID / "retry.json").exists())

    def test_a_request_without_lossless_providers_goes_first_at_soulseek(self):
        self.choose("ask", upgrade=("soulseek",))
        self.audio_pass()
        self.pause_providers()
        marker = self.request()
        self.audio_pass(automatic=False)
        self.assertEqual(self.waiting(), [LOSSY_ID, TRACK_ID])
        self.assertFalse(self.requests.request_pending(marker))

    def test_playlist_requests_reach_every_track_at_soulseek(self):
        self.choose("ask", upgrade=("soulseek",))
        self.better.unmark(self.config, TRACK_ID)
        other = self.media / "other.opus"
        shutil.copyfile(self.lossy, other)
        self.save_tracks(self.track(LOSSY_ID, self.lossy), self.track("3" * 22, other))
        marker, found = self.requests.audio_request_file("upgrade", "example"), []
        with patch.object(self.upgrades, "indexed_lossy_paths", return_value={self.lossy, other}):
            for _ in range(3):
                marker.touch()
                self.audio_pass(automatic=False)
                [track_id] = self.waiting()
                found.append(track_id)
                self.queue.save({**self.queue.load(), "queue": []})
                self.queue.finish_attempt(track_id, timedelta(days=7), self.now.isoformat())
        self.assertEqual(found, [LOSSY_ID, "3" * 22, LOSSY_ID])

    def test_a_soulseek_only_upgrade_shows_when_it_is_tried_again(self):
        self.choose(upgrade=("soulseek",))
        self.queue.finish_attempt(LOSSY_ID, timedelta(days=7), NOW.isoformat())
        self.audio_pass()
        self.assertEqual(self.waiting(), [TRACK_ID])
        self.assertEqual(self.report(), {LOSSY_ID: "retry_wait", TRACK_ID: "next_pass"})

    def test_an_early_upgrade_does_not_hold_up_the_others_at_soulseek(self):
        self.choose(upgrade=("soulseek",))
        self.upgrades.queue_upgrade(LOSSY_ID)
        self.queue.finish_attempt(LOSSY_ID, timedelta(days=7), NOW.isoformat())
        self.audio_pass()
        self.assertEqual(self.waiting(), [TRACK_ID])

    def test_only_requested_work_stays_at_soulseek_when_asked(self):
        """The queue has an automatic entry, then one for a marked file, then a request."""
        copy = self.replacements.library_copy_id
        self.choose()
        self.queue.add(LOSSY_ID, copy(self.lossy), timedelta(days=7))
        self.queue.add(TRACK_ID, copy(self.current), timedelta(days=7))
        self.choose("ask")
        self.step()
        self.assertNotIn(LOSSY_ID, self.waiting())
        self.assertEqual((self.queue.load()["job"] or {}).get("track_id"), TRACK_ID)
        self.queue.add(LOSSY_ID, copy(self.lossy), timedelta(days=7), requested_at=self.now)
        self.step()
        self.assertEqual(self.waiting(), [LOSSY_ID])

    def test_a_running_automatic_search_ends_when_only_requests_count(self):
        for requested in (False, True):
            with self.subTest(requested=requested):
                self.queue.save({**self.queue.load(), "queue": [], "job": None, "searches": []})
                self.choose()
                self.queue.add(LOSSY_ID, self.replacements.library_copy_id(self.lossy), timedelta(days=7),
                               requested_at=self.now if requested else None)
                self.step()
                self.assertEqual(self.queue.load()["job"]["track_id"], LOSSY_ID)
                self.choose("ask")
                self.step()
                self.assertEqual(self.queue.load()["job"] is not None, requested)

    def test_a_failed_lossless_attempt_does_not_hold_up_soulseek_alone(self):
        self.choose(upgrade=("lossless",))
        self.audio_pass()
        self.assertEqual(self.asked(), [LOSSY_ID])
        self.choose(upgrade=("soulseek",))
        self.audio_pass()
        self.assertEqual(self.waiting()[:1], [LOSSY_ID])

    def test_the_dashboard_only_waits_for_providers_that_are_used(self):
        status = importlib.import_module("status_api")
        self.pause_providers()
        self.enterContext(patch.object(status, "public_pauses", return_value={"providers": [], "all_paused_until": "2026-12-25T12:00:00+00:00"}))
        shown = lambda: status.status_response(self.config)[1].get("provider_cooldowns")
        self.choose()
        self.assertTrue(shown()["upgrades_wait"])
        self.choose(upgrade=("soulseek",))
        self.assertFalse(shown()["upgrades_wait"])
        steps = self.sources.load_settings(self.config).public()["steps"]
        for rows in steps.values():
            rows[:] = [{**row, "enabled": row["enabled"] and row["source"] != "lossless"} for row in rows]
        self.sources.save_settings(self.config, {"steps": steps, "upgrades": "automatic", "import_web": False})
        self.assertIsNone(shown())

    def test_soulseek_is_left_out_when_it_is_turned_off(self):
        self.choose(upgrade=("lossless",))
        self.audio_pass()
        self.pause_providers()
        self.request()
        self.audio_pass()
        self.assertEqual((self.asked(), self.waiting()), ([LOSSY_ID], []))


class ReplacementSourceCase(UpgradeSourceCase):
    """The Opus file was reported as incorrect."""

    LINK = "https://artist.bandcamp.com/track/title"

    def setUp(self):
        super().setUp()
        self.yaml.write_text("playlists: [{name: Example, playlist_id: example, m3u_name: Example.m3u8}]")
        self.config.unlink()
        importlib.import_module("playlist_config").import_playlist_settings(self.yaml, self.config)
        self.order, self.found = [], None
        self.download.side_effect = self.lossless
        self.web = self.enterContext(patch.object(self.upgrades, "download_fallback", side_effect=self.fallback))
        self.enterContext(patch.object(self.replacements.LOG, "disabled", True))
        self.enterContext(patch.object(self.replacements, "now_utc", side_effect=lambda: self.now))
        self.copy = self.replacements.library_copy_id(self.lossy)

    def lossless(self, *_args, provider_outcomes, **_options):
        self.order.append("lossless")
        if self.found == "paused":
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "provider_cooldown", "cooldown_seconds": 600})
            raise self.cooldowns.ProvidersPaused(self.now + timedelta(minutes=10))
        if self.found != "lossless":
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "not_found"})
            raise RuntimeError("Not found")
        provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "downloaded"})
        return [self.arrived("attempt-one-ready", "genuine.flac", "track.flac")]

    def fallback(self, _track, outcomes, *, source_url, search_replacement, original):
        self.order.append("link" if source_url else "web" if search_replacement else "mapped")
        if self.order[-1] not in (self.found, "link"):
            outcomes.append({"provider": "ytptube", "outcome": "no_search_match" if search_replacement else "no_approved_source"})
            return None
        outcomes.append({"provider": "ytptube", "outcome": "downloaded"})
        return self.arrived("ytptube-one", "lossy.opus", "track.opus")

    def arrived(self, folder, source, name):
        ready = self.downloads / folder
        ready.mkdir(parents=True)
        return Path(shutil.copyfile(self.audio / source, ready / name))

    def replace(self, found=None, *, link=None):
        self.order.clear()
        self.found = found
        shutil.rmtree(self.state_root / "track-replacements", ignore_errors=True)
        (self.requests_folder / f"replacement-{self.copy}.json").unlink(missing_ok=True)
        self.replacements.queue_replacement(self.config, LOSSY_ID, self.copy, None, source_url=link)
        return self.again()

    def again(self):
        self.replacements.stage_queued_replacement(self.config)
        return json.loads((self.requests_folder / f"replacement-{self.copy}.json").read_text())


class OtherServiceReplacementTests(ReplacementSourceCase):
    """The reported file belongs to a song of a service that the lossless providers don't know."""

    def test_only_the_other_sources_are_asked_also_while_the_providers_are_paused(self):
        with_made_up_service(self)
        other = MADE_UP.saved_id("XZXLFaGcy-Y")
        self.save_tracks(self.track(), self.track(other, self.lossy))
        self.choose(incorrect=("lossless", "web"))
        self.pause_providers()
        self.found = "web"
        self.replacements.queue_replacement(self.config, other, self.copy, None)
        self.assertEqual((self.again()["status"], self.order), ("staged", ["web"]))


class ReplacementSourceTests(ReplacementSourceCase):
    def test_replacements_follow_the_chosen_order(self):
        for sources, found, asked, status in (
            (("lossless", "web"), None, ["lossless", "web"], "failed"),
            (("web", "lossless"), None, ["web", "lossless"], "failed"),
            (("web", "lossless"), "web", ["web"], "staged"),
            (("web", "lossless"), "lossless", ["web", "lossless"], "staged"),
            (("web",), None, ["web"], "failed"),
            # A saved link or mapping still counts while the search is off.
            (("lossless",), None, ["lossless", "mapped"], "failed"),
        ):
            with self.subTest(sources, found=found):
                self.choose(incorrect=sources)
                self.assertEqual((self.replace(found)["status"], self.order), (status, asked))

    def test_a_link_works_without_any_search(self):
        self.choose(incorrect=())
        self.assertEqual((self.replace(link=self.LINK)["status"], self.order), ("staged", ["link"]))

    def test_nothing_to_search_is_named_as_the_reason(self):
        self.choose(incorrect=())
        job = self.replace()
        self.assertEqual((job["status"], job["attempts"][0]["failure_reason"]), ("failed", "no_source"))

    def test_a_copy_from_the_first_source_is_upgraded_early(self):
        for sources, mode, early in ((("web", "lossless"), "automatic", True), (("lossless", "web"), "automatic", None),
                                     (("web", "lossless"), "ask", None), (("web", "lossless"), "never", None)):
            with self.subTest(sources, mode=mode):
                self.choose(mode, incorrect=sources)
                self.assertEqual(self.replace("web").get("queue_upgrade"), early)

    def test_a_pause_does_not_repeat_the_first_search(self):
        self.choose(incorrect=("web", "lossless"))
        self.assertEqual((self.replace("paused")["status"], self.order), ("queued", ["web", "lossless"]))
        self.now += timedelta(minutes=10)
        self.assertEqual((self.again()["status"], self.order), ("queued", ["web", "lossless", "lossless"]))

    def test_a_replacement_stops_waiting_when_the_providers_are_turned_off(self):
        self.choose()
        self.assertEqual(self.replace("paused")["status"], "queued")
        self.choose(incorrect=("web",))
        self.order.clear()
        self.assertEqual((self.again()["status"], self.order), ("failed", ["web"]))

    def test_a_refused_file_does_not_stop_the_next_source(self):
        self.choose(incorrect=("web", "lossless"))
        self.rejected.remember_values(LOSSY_ID, "digests", [self.rejected.content_digest(self.audio / "lossy.opus")])
        self.found = "web"
        with patch.object(self.upgrades, "refuse_rejected", side_effect=self.upgrades.RejectedAudioError):
            job = self.replace("web")
        self.assertEqual((job["attempts"][0]["failure_reason"], self.order), ("rejected_audio", ["web", "lossless"]))
