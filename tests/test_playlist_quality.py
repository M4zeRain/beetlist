"""Each playlist has a goal: lossless files, or lossy ones that stay as they are."""

import importlib
import json
import shutil
import sys
import unittest
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC, Picture
from mutagen.oggopus import OggOpus

from better_copy_case import LOSSY_ID, TRACK_ID, ffmpeg
from stub_downloader import SILENCE_FLAC, SILENCE_OPUS
from test_file_choices import FileChoiceCase
from test_shared_replacement import REPORTED, SharedReplacementTests
from test_track_choices import ChoiceCase
from track_manager_case import track_id
import replacement_apply
import state_store
import status_api
import track_manager
import track_replacements
from test_soulseek_incorrect import IncorrectTrackTests
from test_soulseek_missing import OTHER_ID, MissingTrackTests


OPUS = "OggS"


def set_goal(config, playlist, quality="lossy", downloads=None):
    changes = {"quality": quality, **({"lossless_downloads": downloads} if downloads else {})}
    importlib.import_module("playlist_config").save_playlist_settings(config, playlist, changes)


class SettingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.settings = importlib.import_module("playlist_config")
        self.yaml, self.config = self.root / "playlists.yaml", self.root / "settings.sqlite3"

    def load(self, extra=""):
        self.yaml.write_text(f"playlists:\n  - {{name: One, playlist_id: one, m3u_name: One.m3u8{extra}}}\n")
        self.settings.import_playlist_settings(self.yaml, self.config)
        return self.settings.load_playlists(self.config)[0]

    def test_a_playlist_is_lossless_until_someone_changes_it(self):
        playlist = self.load()
        self.assertEqual(self.settings.playlist_quality(playlist), "lossless")
        self.assertIsNone(self.settings.lossless_downloads(playlist))

    def test_a_lossy_playlist_converts_unless_someone_chose_otherwise(self):
        self.load()
        for choice, handling in ((None, "convert"), ("keep", "keep"), ("skip", "skip"), ("convert", "convert")):
            set_goal(self.config, "one", downloads=choice)
            playlist = self.settings.load_playlists(self.config)[0]
            self.assertEqual((self.settings.playlist_quality(playlist), self.settings.lossless_downloads(playlist)), ("lossy", handling))
        set_goal(self.config, "one", "lossless")
        self.assertIsNone(self.settings.lossless_downloads(self.settings.load_playlists(self.config)[0]))

    def test_the_yaml_file_can_name_the_goal(self):
        playlist = self.load(", quality: lossy, lossless_downloads: keep")
        self.assertEqual(self.settings.lossless_downloads(playlist), "keep")

    def test_unknown_values_are_refused(self):
        self.load()
        for changes in ({"quality": "best"}, {"quality": None}, {"lossless_downloads": "later"}, {"lossless_downloads": 1}):
            with self.subTest(changes), self.assertRaises(ValueError):
                self.settings.save_playlist_settings(self.config, "one", changes)
        self.config.unlink()
        with self.assertRaises(ValueError):
            self.load(", quality: best")

    def test_a_new_playlist_can_be_lossy_and_synced_from_the_start(self):
        self.load()
        source = "0N7PZuc9c9b0ScwAFUoJEK"
        added = self.settings.register_playlist(self.config, {
            "source": source, "library_only": False, "quality": "lossy", "lossless_downloads": "skip"}, self.root)
        playlist = self.settings.load_playlists(self.config)[-1]
        self.assertEqual((added, playlist["library_only"], self.settings.lossless_downloads(playlist)), (source, False, "skip"))

    def test_a_new_playlist_with_unknown_choices_is_refused(self):
        self.load()
        for choice in ({"library_only": "no"}, {"library_only": None}, {"quality": "best"}, {"quality": []},
                       {"lossless_downloads": "later"}, {"enabled": False}):
            with self.subTest(choice), self.assertRaises(ValueError):
                self.settings.register_playlist(self.config, {"source": "0N7PZuc9c9b0ScwAFUoJEK", **choice}, self.root)
        self.assertEqual(len(self.settings.load_playlists(self.config)), 1)


class GoalTests(FileChoiceCase):
    """The marked FLAC is song 1, and the Opus file is song 2. Both are in the playlist one."""

    def setUp(self):
        super().setUp()
        self.goals = importlib.import_module("quality_goals")
        self.enterContext(patch.object(self.goals, "MEDIA_DIR", self.media))

    def track(self, track_id=TRACK_ID, path=None):
        return {**super().track(track_id, path), "isrc": f"ISRC {track_id}"}

    def add_playlist(self, number, **settings):
        """Add another playlist that holds the lossy song."""
        config, name = importlib.import_module("playlist_config"), f"other{number}"
        with config.open_settings(self.config, mode="rw") as db, db:
            db.execute("INSERT INTO playlists (spotify_id, config) VALUES (?, ?)", (name, json.dumps(
                {"playlist_id": name, "name": name, "m3u_name": f"{name}.m3u8", **settings})))
        track = self.track(LOSSY_ID, self.lossy)
        self.state.save_playlist_state(name, {"playlist_id": name, "name": name.title(), "tracks": [track], "resolved": [track], "missing": []})

    def lossy_files(self):
        return set(self.goals.load_goals(self.config).lossy_files)

    def only_playlist(self):
        [playlist] = importlib.import_module("playlist_config").load_playlists(self.config)
        return importlib.import_module("playlist_config").configured_playlist_id(playlist)

    def test_a_file_is_lossy_only_if_every_playlist_is(self):
        self.assertEqual(self.lossy_files(), set())
        first = self.only_playlist()
        set_goal(self.config, first)
        self.assertEqual(self.lossy_files(), {self.current, self.lossy})
        self.add_playlist(1, quality="lossy")
        self.assertEqual(self.lossy_files(), {self.current, self.lossy})
        self.add_playlist(2)
        self.assertEqual(self.lossy_files(), {self.current})

    def test_the_same_recording_under_another_id_counts_for_a_lossless_playlist(self):
        one = self.only_playlist()
        self.add_playlist(1)
        lossy, twin = ({**self.track(track_id, self.lossy), "isrc": isrc} for track_id, isrc in ((LOSSY_ID, "seab123"), (TRACK_ID, "SEAB123")))
        set_goal(self.config, one)
        self.state.save_playlist_state("other1", {"playlist_id": "other1", "tracks": [twin], "missing": [twin]})
        for found in ({"missing": [lossy]}, {"resolved": [lossy]}):
            with self.subTest(found):
                self.state.save_playlist_state(one, {"playlist_id": one, "tracks": [lossy], **found})
                goals = self.goals.load_goals(self.config)
                self.assertEqual((goals.for_track(LOSSY_ID), goals.lossy_files), (None, {}))
        set_goal(self.config, "other1")
        self.assertEqual(self.goals.load_goals(self.config).for_track(LOSSY_ID), "convert")

    def test_a_saved_playlist_is_read_again_only_after_a_change(self):
        one = self.only_playlist()
        self.add_playlist(1)
        set_goal(self.config, one)
        self.assertEqual(self.lossy_files(), {self.current})
        with patch.object(self.goals, "load_playlist_state", side_effect=AssertionError("read again")):
            self.assertEqual(self.lossy_files(), {self.current})
        self.state.save_playlist_state("other1", {"playlist_id": "other1", "tracks": []})
        self.assertEqual(self.lossy_files(), {self.current, self.lossy})

    def test_disabled_playlists_dont_count_and_library_only_ones_do(self):
        set_goal(self.config, self.only_playlist())
        self.add_playlist(1, enabled=False)
        self.assertIn(self.lossy, self.lossy_files())
        self.add_playlist(2, library_only=True)
        self.assertNotIn(self.lossy, self.lossy_files())

    def test_a_song_that_a_lossless_playlist_just_got_counts_before_it_is_matched(self):
        set_goal(self.config, self.only_playlist())
        self.add_playlist(1)
        self.state.save_playlist_state("other1", {"playlist_id": "other1", "name": "Other", "tracks": [self.track(LOSSY_ID, self.lossy)], "resolved": [], "missing": []})
        self.assertNotIn(self.lossy, self.lossy_files())

    def test_an_own_song_of_a_lossless_playlist_counts(self):
        set_goal(self.config, self.only_playlist())
        self.add_playlist(1)
        self.state.save_playlist_state("other1", {"playlist_id": "other1", "name": "Other", "tracks": [], "resolved": [], "missing": [],
                                                  "local_tracks": [{"id": "a", "path": str(self.lossy)}]})
        self.assertNotIn(self.lossy, self.lossy_files())

    def test_a_damaged_lossless_playlist_leaves_every_file_lossless(self):
        set_goal(self.config, self.only_playlist())
        self.add_playlist(1)
        self.state.state_file_for_playlist("other1").write_text("{")
        self.assertEqual(self.lossy_files(), set())

    def test_two_lossy_playlists_agree_on_what_happens_to_lossless_files(self):
        first = self.only_playlist()
        for one, other, expected in (("skip", "convert", "convert"), ("convert", "keep", "keep"), ("skip", "keep", "keep"), ("skip", "skip", "skip")):
            with self.subTest(one=one, other=other):
                set_goal(self.config, first, downloads=one)
                if one == "skip" and other == "convert":
                    self.add_playlist(1, quality="lossy")
                set_goal(self.config, "other1", downloads=other)
                goals = self.goals.load_goals(self.config)
                self.assertEqual((goals.for_track(LOSSY_ID), goals.for_file(self.lossy)), (expected, expected))
        self.assertIsNone(goals.for_track("1" + "9" * 21))

    def test_automatic_upgrades_leave_the_file_alone(self):
        self.choose()
        self.assertIn(LOSSY_ID, self.candidates())
        set_goal(self.config, self.only_playlist())
        self.assertNotIn(LOSSY_ID, self.candidates())
        for _ in range(3):
            self.audio_pass()
        self.assertNotIn(LOSSY_ID, self.asked())
        self.assertNotIn(LOSSY_ID, self.report())

    def test_a_marked_flac_is_still_looked_for(self):
        self.choose()
        set_goal(self.config, self.only_playlist())
        self.assertEqual(self.candidates(), [TRACK_ID])

    def test_a_request_for_one_file_still_counts(self):
        self.choose()
        set_goal(self.config, self.only_playlist())
        self.request()
        self.audio_pass()
        self.assertIn(LOSSY_ID, self.asked())

    def test_a_choice_for_one_file_goes_before_the_goal(self):
        self.choose()
        set_goal(self.config, self.only_playlist())
        self.decide("look")
        self.assertIn(LOSSY_ID, self.candidates())
        self.decide(None)
        self.assertNotIn(LOSSY_ID, self.candidates())

    def test_a_waiting_automatic_soulseek_search_ends_with_the_goal(self):
        steps = importlib.import_module("soulseek_upgrades")
        self.choose()
        copy = importlib.import_module("track_replacements").library_copy_id(self.lossy)
        week = importlib.import_module("datetime").timedelta(days=7)
        self.queue.add(LOSSY_ID, copy, week)
        state = self.queue.load()
        steps.end_unwanted(self.config, state)
        self.assertEqual(len(state["queue"]), 1)
        set_goal(self.config, self.only_playlist())
        steps.end_unwanted(self.config, state)
        self.assertEqual(state["queue"], [])
        self.queue.add(LOSSY_ID, copy, week, requested_at=self.now)
        state = self.queue.load()
        steps.end_unwanted(self.config, state)
        self.assertEqual(len(state["queue"]), 1)

    def test_a_new_file_that_would_replace_it_waits_for_review(self):
        self.assertFalse(self.upgrades.is_kept(self.config, self.lossy))
        set_goal(self.config, self.only_playlist())
        self.assertTrue(self.upgrades.is_kept(self.config, self.lossy))


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class ConversionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "app"), *sys.path]))
        self.lossy_copy = importlib.import_module("lossy_copy")
        self.audio = self.root / "song.flac"
        ffmpeg("-f", "lavfi", "-i", "sine=frequency=440:duration=4", "-ar", "96000", "-sample_fmt", "s32", self.audio)
        flac = FLAC(self.audio)
        flac.update({"TITLE": ["Söng"], "ARTIST": ["One", "Two"], "SPOTIFY_TRACK_ID": [TRACK_ID], "ISRC": ["X"], "LYRICS": ["[00:01.00]Words"],
                     "BEETLIST_SOURCE": ["Qobuz"], "BEETLIST_SOURCE_DATE": ["2026-12-31T10:00:00+00:00"]})
        cover = Picture()
        cover.type, cover.mime, cover.data = 3, "image/png", b"\x89PNG" + bytes(200_000)
        flac.add_picture(cover)
        flac.save()

    def test_the_copy_keeps_tags_cover_and_lyrics(self):
        copy = self.lossy_copy.replace_with_lossy(self.audio)
        self.assertEqual((copy, self.audio.exists()), (self.root / "song.opus", False))
        opus = OggOpus(copy)
        self.assertEqual([opus[name] for name in ("title", "artist", "spotify_track_id", "isrc", "lyrics")],
                         [["Söng"], ["One", "Two"], [TRACK_ID], ["X"], ["[00:01.00]Words"]])
        self.assertAlmostEqual(opus.info.length, 4, delta=0.1)
        media = importlib.import_module("mediafile").MediaFile(copy)
        self.assertEqual([len(image.data) for image in media.images], [200_004])
        self.assertEqual(importlib.import_module("song_source").read_source(copy),
                         {"name": "Qobuz (converted)", "date": "2026-12-31T10:00:00+00:00"})

    def test_a_failed_conversion_keeps_the_lossless_file(self):
        before = self.audio.read_bytes()
        error = importlib.import_module("subprocess").CalledProcessError(1, "ffmpeg")
        with patch.object(self.lossy_copy.subprocess, "run", side_effect=error), self.assertLogs("lossy_copy", "WARNING"):
            self.assertEqual(self.lossy_copy.replace_with_lossy(self.audio), self.audio)
        self.assertEqual((self.audio.read_bytes(), [path.name for path in self.root.iterdir()]), (before, ["song.flac"]))

    def test_a_copy_that_is_too_short_is_not_used(self):
        run = self.lossy_copy.subprocess.run

        def cut(command, **options):
            run([*command[:-1], "-t", "1", command[-1]], **options)
        with patch.object(self.lossy_copy.subprocess, "run", side_effect=cut), self.assertLogs("lossy_copy", "WARNING"):
            self.assertEqual(self.lossy_copy.replace_with_lossy(self.audio), self.audio)
        self.assertEqual([path.name for path in self.root.iterdir()], ["song.flac"])

    def test_other_files_stay_as_they_are(self):
        opus = self.root / "own.opus"
        opus.write_bytes(SILENCE_OPUS)
        self.assertEqual(self.lossy_copy.replace_with_lossy(opus), opus)
        self.assertEqual(opus.read_bytes(), SILENCE_OPUS)


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class MissingTrackGoalTests(MissingTrackTests):
    def setUp(self):
        super().setUp()
        self.asked = []
        self.lossless.side_effect = self.answer("lossless", self.flac_file)
        self.lossy.side_effect = self.answer("web", self.nothing_lossy)

    def answer(self, source, found):
        def ask(*args, **options):
            self.asked.append(source)
            return found(*args, **options)
        return ask

    def flac_file(self, track_id, *, provider_outcomes, **_options):
        self.downloads.mkdir(exist_ok=True)
        audio = self.downloads / f"{track_id}.flac"
        audio.write_bytes(SILENCE_FLAC)
        provider_outcomes.append({"provider": "ext:qobuz-web", "outcome": "downloaded"})
        return [audio]

    def files(self):
        return [(name, data[:4].decode()) for name, data in self.imported]

    def test_a_lossless_download_is_converted(self):
        set_goal(self.config, "one")
        self.audio_pass(automatic=True)
        self.assertEqual((self.asked, self.files()), (["lossless"], [(f"{TRACK_ID}.opus", OPUS)]))

    def test_a_lossless_playlist_gets_the_flac(self):
        self.audio_pass(automatic=True)
        self.assertEqual(self.files(), [(f"{TRACK_ID}.flac", "fLaC")])

    def test_a_track_that_a_lossless_playlist_also_has_stays_lossless(self):
        set_goal(self.config, "one")
        self.save("two", self.track)
        self.audio_pass(automatic=True)
        self.assertEqual(self.files(), [(f"{TRACK_ID}.flac", "fLaC")])

    def test_soulseek_comes_last_because_a_lossy_file_is_enough(self):
        self.lossless.side_effect = self.answer("lossless", self.not_found)
        for order in ("lossless soulseek web", "soulseek lossless web", "soulseek web lossless"):
            with self.subTest(order):
                self.asked.clear()
                self.queue.save({**self.queue.load(), "queue": []})
                self.save("one", self.track)
                self.choose(order)
                set_goal(self.config, "one")
                self.audio_pass(automatic=True)
                self.assertEqual(self.asked, [source for source in order.split() if source != "soulseek"])
                self.assertEqual(self.queue.waiting_tracks(), {TRACK_ID})

    def test_paused_providers_dont_hold_up_a_lossy_playlist(self):
        self.lossless.side_effect = self.answer("lossless", self.paused)
        self.lossy.side_effect = self.answer("web", self.lossy_file)
        self.choose("lossless soulseek web", import_web=True)
        for goal, asked, files in (("lossless", ["lossless"], []), ("lossy", ["lossless", "web"], [f"{TRACK_ID}.opus"])):
            with self.subTest(goal):
                self.asked.clear()
                self.queue.save({**self.queue.load(), "queue": []})
                self.save("one", self.track)
                set_goal(self.config, "one", goal)
                self.audio_pass(automatic=True)
                self.assertEqual((self.asked, [name for name, _ in self.imported]), (asked, files))
                self.assertEqual(self.queue.waiting_tracks(), set() if files else {TRACK_ID})

    def test_a_song_that_already_waits_for_soulseek_is_asked_for_again_after_the_switch(self):
        self.lossless.side_effect = self.answer("lossless", self.paused)
        self.lossy.side_effect = self.answer("web", self.lossy_file)
        self.choose("lossless soulseek web", import_web=True)
        self.audio_pass(automatic=True)
        self.assertEqual((self.asked, self.queue.waiting_tracks()), (["lossless"], {TRACK_ID}))
        set_goal(self.config, "one")
        self.snapshot_requests.request_snapshot(self.snapshot_requests.audio_request_file("download", "one"))
        self.audio_pass()
        self.assertEqual((self.asked, [name for name, _ in self.imported]), (["lossless", "lossless", "web"], [f"{TRACK_ID}.opus"]))
        self.upgrades.step(self.config, automatic_upgrades=False)
        self.assertEqual((self.queue.waiting_tracks(), self.queue.load()["job"]), (set(), None))

    def finish_soulseek(self):
        for _ in range(12):
            self.upgrades.step(self.config, automatic_upgrades=False)
            state = self.queue.load()
            if not state["job"] and not state["queue"]:
                return
            self.now += timedelta(seconds=30)
        self.fail("Soulseek didn't finish.")

    def wait_for_soulseek(self, order="lossless soulseek web"):
        """A song without a file joins Soulseek's queue while its playlist is lossless. It failed twice before."""
        self.lossless.side_effect = self.answer("lossless", self.not_found)
        self.lossy.side_effect = self.answer("web", self.lossy_file)
        self.offer()
        self.choose(order, import_web=True)
        self.save("one", self.track, failures={TRACK_ID: {"count": 2}})
        self.audio_pass(automatic=True)
        self.assertEqual(self.queue.waiting_tracks(), {TRACK_ID})
        self.asked.clear()

    def test_ytptube_isnt_skipped_if_the_goal_changes_during_the_soulseek_turn(self):
        self.wait_for_soulseek()
        set_goal(self.config, "one")
        self.finish_soulseek()
        self.audio_pass()
        self.assertEqual((self.asked, [name for name, _ in self.imported]), (["web"], [f"{TRACK_ID}.opus"]))
        self.assertEqual(self.queue.next_turns(), set())

    def test_ytptube_has_its_turn_after_a_rejected_soulseek_file_if_the_goal_changed(self):
        self.wait_for_soulseek()
        self.offer("one")
        for _ in range(3):
            self.now += timedelta(seconds=15)
            self.upgrades.step(self.config, automatic_upgrades=False)
        self.fake.deliver(SILENCE_FLAC)
        self.finish_soulseek()
        self.assertIsNotNone(self.fallback_reviews.review_candidate(TRACK_ID))
        set_goal(self.config, "one")
        self.decide("reject")
        self.audio_pass()
        self.assertEqual((self.asked, [name for name, _ in self.imported]), (["web"], [f"{TRACK_ID}.opus"]))

    def test_ytptube_isnt_skipped_for_songs_that_an_older_version_queued(self):
        self.wait_for_soulseek()
        set_goal(self.config, "one")
        state = self.queue.load()
        for entry in state["queue"]:
            del entry["asked"]
        self.queue.save(state)
        self.finish_soulseek()
        self.audio_pass()
        self.assertEqual((self.asked, [name for name, _ in self.imported]), (["web"], [f"{TRACK_ID}.opus"]))

    def test_a_search_by_another_name_remembers_who_was_asked(self):
        for order, asked in (("lossless soulseek web", ["lossless"]), ("web soulseek lossless", ["web"])):
            with self.subTest(order):
                self.queue.save({**self.queue.load(), "queue": []})
                self.choose(order)
                self.save("one", self.track)
                self.snapshot_requests.missing_search_file(TRACK_ID).touch()
                self.audio_jobs.queue_missing_searches(self.config)
                [entry] = self.queue.load()["queue"]
                self.assertEqual(entry["asked"], asked)
                # Another name doesn't change who had a turn in this round.
                self.choose("soulseek lossless web")
                self.snapshot_requests.missing_search_file(TRACK_ID).touch()
                self.now += timedelta(minutes=1)
                self.audio_jobs.queue_missing_searches(self.config)
                self.assertEqual([entry["asked"] for entry in self.queue.load()["queue"]], [asked])

    def test_a_waiting_song_is_asked_for_at_once_without_a_lossless_provider(self):
        for found in (True, False):
            with self.subTest(found=found):
                self.imported.clear()
                self.library["by_spotify_track_id"].clear()
                self.queue.save({**self.queue.load(), "queue": []})
                self.wait_for_soulseek("soulseek web -lossless")
                if not found:
                    self.lossy.side_effect = self.answer("web", self.nothing_lossy)
                set_goal(self.config, "one")
                self.snapshot_requests.request_snapshot(self.snapshot_requests.audio_request_file("download", "one"))
                self.audio_pass()
                self.assertEqual((self.asked, bool(self.imported)), (["web"], found))
                # YTPTube had its turn now, so the wait for Soulseek doesn't repeat it.
                self.now += timedelta(hours=1)
                self.audio_pass(automatic=True)
                self.assertEqual(self.asked, ["web"])
                set_goal(self.config, "one", "lossless")

    def test_keep_asks_ytptube_first_and_then_takes_the_flac(self):
        set_goal(self.config, "one", downloads="keep")
        self.choose("lossless web -soulseek")
        self.audio_pass(automatic=True)
        self.assertEqual((self.asked, self.files()), (["web", "lossless"], [(f"{TRACK_ID}.flac", "fLaC")]))

    def test_skip_only_asks_ytptube(self):
        set_goal(self.config, "one", downloads="skip")
        self.audio_pass(automatic=True)
        self.assertEqual((self.asked, self.files(), self.queue.load()["queue"]), (["web"], [], []))
        self.assertEqual(self.saved()["failures"][TRACK_ID]["count"], 1)

    def test_skip_without_ytptube_has_no_source(self):
        set_goal(self.config, "one", downloads="skip")
        self.choose("lossless soulseek -web")
        self.audio_pass(automatic=True)
        self.assertEqual((self.asked, self.queue.load()["queue"]), ([], []))
        [row] = self.audio_queue.audio_queue_response(self.config)[1]["tracks"]
        self.assertEqual(row["status"], "no_source")
        self.assertTrue(self.status_api.missing_tracks_response(self.config, "one")[1]["no_source"])

    def test_one_check_can_hold_tracks_with_both_goals(self):
        other = {**self.track, "spotify_track_id": OTHER_ID, "title": "Other"}
        set_goal(self.config, "one")
        self.save("one", self.track, other)
        self.save("two", other)
        self.audio_pass(automatic=True)
        self.assertEqual(sorted(self.files()), [(f"{TRACK_ID}.opus", OPUS), (f"{OTHER_ID}.flac", "fLaC")])

    def change_during_the_first_download(self, *goal):
        other = {**self.track, "spotify_track_id": OTHER_ID, "title": "Other"}
        set_goal(self.config, "one")
        self.save("one", self.track, other)
        answer = self.lossless.side_effect

        def change(*args, **options):
            set_goal(self.config, "one", *goal)
            return answer(*args, **options)
        self.lossless.side_effect = change
        self.choose("lossless web -soulseek")
        self.audio_pass(automatic=True)

    def test_a_goal_that_changes_during_a_long_round_counts_at_once(self):
        self.change_during_the_first_download("lossless")
        self.assertEqual(sorted(self.files()), [(f"{TRACK_ID}.flac", "fLaC"), (f"{OTHER_ID}.flac", "fLaC")])

    def test_the_next_track_follows_the_new_order_of_sources(self):
        self.change_during_the_first_download("lossy", "keep")
        self.assertEqual(self.asked, ["lossless", "web", "lossless"])
        self.assertEqual({name for name, _ in self.files()}, {f"{TRACK_ID}.flac", f"{OTHER_ID}.flac"})

    def test_an_earlier_upgrade_doesnt_keep_the_converted_file_lossy_forever(self):
        upgrades = importlib.import_module("lossless_upgrades")
        folder = upgrades.STATE_ROOT / "lossless-upgrades" / TRACK_ID
        for goal, kept in (("lossless", True), ("lossy", False)):
            with self.subTest(goal):
                state_store._write_json(folder / "retry.json", {"spotify_track_id": TRACK_ID, "status": "applied", "archived_path": "a.mp3"})
                set_goal(self.config, "one", goal)
                self.save("one", self.track)
                self.library["by_spotify_track_id"].clear()
                self.audio_pass(automatic=True)
                self.assertEqual((folder / "retry.json").exists(), kept)
        self.assertEqual(len(list(folder.glob("applied-*.json"))), 1)

    def test_an_approved_soulseek_file_is_converted(self):
        set_goal(self.config, "one")
        self.stage()
        [review] = self.status_api.review_queue_response(self.config)[1]["tracks"]
        self.assertTrue(review["converts"])
        self.decide("approve")
        self.audio_pass()
        self.assertEqual(self.files(), [(f"{TRACK_ID}.opus", OPUS)])

    def test_soulseek_searches_end_when_lossless_files_arent_used(self):
        self.choose("soulseek web -lossless")
        self.audio_pass(automatic=True)
        self.assertEqual(self.queue.waiting_tracks(), {TRACK_ID})
        set_goal(self.config, "one", downloads="skip")
        self.upgrades.step(self.config, automatic_upgrades=False)
        self.assertEqual(self.queue.waiting_tracks(), set())

    def test_a_lossy_file_in_review_isnt_overtaken_by_a_flac(self):
        self.lossy.side_effect = self.lossy_file
        self.choose("lossless web -soulseek")
        for downloads, expected in (("keep", ["web"]), ("convert", ["lossless"])):
            with self.subTest(downloads):
                self.asked.clear()
                self.imported.clear()
                set_goal(self.config, "one", downloads=downloads)
                self.audio_pass(automatic=True)
                self.lossy.side_effect = self.answer("web", self.lossy_file)
                self.audio_pass(automatic=True)
                self.assertNotIn("lossless", self.asked if downloads == "keep" else [])
                self.assertEqual(bool(self.imported), downloads == "convert")

    def test_a_lossy_file_isnt_queued_for_an_upgrade(self):
        self.lossless.side_effect = self.paused
        self.lossy.side_effect = self.lossy_file
        self.choose("lossless web -soulseek", upgrades="automatic", import_web=True)
        for goal, queued in (("lossy", False), ("lossless", True)):
            with self.subTest(goal), patch.object(importlib.import_module("sync_playlist"), "queue_upgrade") as queue_upgrade:
                set_goal(self.config, "one", goal)
                self.save("one", self.track)
                self.library["by_spotify_track_id"].clear()
                self.audio_pass(automatic=True)
                self.assertEqual(queue_upgrade.called, queued)


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class IncorrectTrackGoalTests(IncorrectTrackTests):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(importlib.import_module("quality_goals"), "MEDIA_DIR", self.media))
        [playlist] = importlib.import_module("playlist_config").load_playlists(self.config)
        self.playlist = importlib.import_module("playlist_config").configured_playlist_id(playlist)

    def test_soulseek_comes_last_for_a_reported_file_too(self):
        sources = importlib.import_module("download_sources")
        for handling, expected in ((None, ("lossless", "soulseek", "web")), ("convert", ("lossless", "web", "soulseek")),
                                   ("keep", ("web", "lossless", "soulseek")), ("skip", ("web",))):
            with self.subTest(handling):
                self.assertEqual(sources.in_order(("lossless", "soulseek", "web"), handling), expected)
        self.assertEqual(sources.in_order(("soulseek", "lossless", "web"), "keep"), ("web", "lossless", "soulseek"))

    def test_a_rejected_ytptube_file_leads_to_soulseek(self):
        for goal, sources in ((("lossy", "convert"), ("lossless", "soulseek", "web")), (("lossless",), ("web", "soulseek"))):
            with self.subTest(goal):
                self.rejected.record_path(LOSSY_ID).unlink(missing_ok=True)
                self.use(*sources)
                set_goal(self.config, self.playlist, *goal)
                self.now += timedelta(days=8)
                self.assertEqual(self.replace("web")["status"], "staged")
                self.assertEqual(self.queue.load()["queue"], [])
                self.replacements.reject_replacement(self.config, LOSSY_ID, self.copy)
                self.replacements.apply_rejected_replacements()
                asked = list(self.order)
                self.assertEqual(self.again()["status"], "queued")
                self.assertEqual([entry["kind"] for entry in self.queue.load()["queue"]], ["incorrect"])
                self.found = None
                self.assertEqual((self.finish()["status"], self.order), ("failed", asked))

    def test_a_rejected_ytptube_file_keeps_the_provider_pause_and_drops_the_early_upgrade(self):
        self.use("web", "lossless", "soulseek")
        self.replace("web")
        path = self.requests_folder / f"replacement-{self.copy}.json"
        path.write_text(json.dumps({**self.job(), "queue_upgrade": True}))
        self.replacements.reject_replacement(self.config, LOSSY_ID, self.copy)
        self.replacements.apply_rejected_replacements()
        self.assertEqual((self.job()["status"], "queue_upgrade" in self.job()), ("queued", False))

        self.rejected.record_path(LOSSY_ID).unlink(missing_ok=True)
        self.use("lossless", "soulseek", "web")
        set_goal(self.config, self.playlist)
        until = self.now + timedelta(hours=1)
        for paused, expected in ((until, until.isoformat()), (None, None)):
            with self.subTest(paused=bool(paused)), patch.object(self.replacements, "all_paused_until", return_value=paused), \
                    patch.object(self.replacements, "lossless_answered", return_value=not paused):
                self.rejected.record_path(LOSSY_ID).unlink(missing_ok=True)
                self.now += timedelta(days=8)
                self.assertEqual(self.replace("web")["next_turn"]["paused_until"], expected)

    def test_the_order_follows_the_goal(self):
        for downloads, expected in (("convert", ["lossless", "web"]), ("keep", ["web", "lossless"]), ("skip", ["web"])):
            with self.subTest(downloads):
                self.use("lossless", "web")
                set_goal(self.config, self.playlist, downloads=downloads)
                self.now += importlib.import_module("datetime").timedelta(days=7)
                self.replace()
                self.assertEqual(self.finish()["status"], "failed")
                self.assertEqual([name for name in self.order if name != "mapped"], expected)


class DashboardTests(ChoiceCase):
    """The playlist One is lossy. Song A is an MP3 in it, and B is an MP3 that the lossless playlist Two has too."""

    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(importlib.import_module("quality_goals"), "MEDIA_DIR", self.media))
        self.save("one", self.track("A", "A.mp3"), self.track("B", "B.mp3"), self.track("C", "C.flac"), missing=[self.track("D")], name="First")
        self.save("two", self.track("B", "B.mp3"))
        for file, kind, size in (("A.mp3", "MP3", 5_000_000), ("B.mp3", "MP3", 6_000_000), ("C.flac", "FLAC", 30_000_000)):
            if kind == "MP3":
                self.lossy(file)
            self.details(file, kind)
            self.files[str(self.media / file)]["size_bytes"] = size
        state_store.save_track_file_report(self.files)
        for number, file in enumerate(("A.mp3", "B.mp3", "C.flac"), 1):
            self.song(number, file)
        self.mode("automatic")
        set_goal(self.config, "one")

    def connect(self, **sources):
        importlib.import_module("download_order").remember(automatic_upgrades=True, **{"lossless": True, "soulseek": True, "web": True, **sources})

    def test_a_file_that_stays_lossy_needs_no_decision(self):
        self.assertEqual(self.titles(quality="lossy"), ["Song A", "Song B"])
        self.assertEqual(self.titles(quality="lossy", status="undecided"), ["Song B"])
        rows = self.rows(status="by_playlist")
        self.assertEqual(list(rows), ["Song A"])
        self.assertEqual(rows["Song A"]["stays_lossy"], ["First"])
        self.assertNotIn("stays_lossy", self.rows()["Song C"])
        self.assertEqual(self.titles(status="fine"), [])

    def test_the_user_can_still_look_for_a_better_copy_of_it(self):
        row = self.rows()["Song A"]
        self.assertLessEqual({"look", "search"}, set(row["actions"]))
        self.assertFalse({"fine", "usual", "undo"} & set(row["actions"]))
        code, _ = track_manager.manager_action(self.config, "look", [row["id"]])
        self.assertEqual(code, 200)
        row = self.rows()["Song A"]
        self.assertEqual((row["flags"], "stays_lossy" in row), (["lossy", "looking"], False))
        self.assertLessEqual({"fine", "stop"}, set(row["actions"]))
        self.assertNotIn("usual", row["actions"])

    def test_the_playlists_count_only_what_should_be_lossless(self):
        status = status_api.playlist_status(self.config)
        rows = {row["playlist_id"]: row for row in status["playlists"]}
        self.assertEqual((status["lossy_tracks"], rows["one"]["lossy_tracks"], rows["two"]["lossy_tracks"]), (1, 1, 1))
        self.assertEqual([(row["quality"], row["lossless_downloads"]) for row in (rows["one"], rows["two"])], [("lossy", "convert"), ("lossless", "convert")])
        set_goal(self.config, "one", "lossless", "skip")
        [row] = [row for row in status_api.playlist_status(self.config)["playlists"] if row["playlist_id"] == "one"]
        self.assertEqual((row["quality"], row["lossless_downloads"], row["lossy_tracks"]), ("lossless", "skip", 2))

    def test_the_totals_tell_what_a_lossy_playlist_would_change(self):
        for quality in ("lossy", "lossless"):
            set_goal(self.config, "one", quality)
            code, totals = status_api.playlist_totals_response(self.config, "one")
            self.assertEqual((code, totals["lossless"]), (200, {"files": 1, "size_bytes": 30_000_000}))
            self.assertEqual(totals["shared_with_lossless"], 1)
        shared = lambda: status_api.playlist_totals_response(self.config, "one")[1]["shared_with_lossless"]
        # A FLAC stays as it is anyway.
        self.save("two", self.track("C", "C.flac"))
        self.assertEqual(shared(), 0)
        self.save("two", self.track("B", "B.mp3"))
        importlib.import_module("playlist_config").save_playlist_settings(self.config, "one", {"enabled": False})
        self.assertEqual(shared(), 0)
        importlib.import_module("playlist_config").save_playlist_settings(self.config, "one", {"enabled": True})
        set_goal(self.config, "two")
        self.assertEqual(shared(), 0)

    def test_the_goals_are_read_once_for_all_playlists(self):
        import notices
        self.save("two", missing=[self.track("D")])
        with patch.object(notices, "load_goals", wraps=notices.load_goals) as load:
            notices.Sources(self.config)
        self.assertEqual(load.call_count, 1)
        with patch.object(status_api, "load_goals", wraps=status_api.load_goals) as load:
            rows = [{"missing_in": ["one", "two"], "track_id": track_id("D"), "actions": set()}]
            track_manager.add_missing_details(self.config, rows, track_manager.load_goals(self.config))
        load.assert_not_called()

    def test_a_missing_track_without_a_source_for_its_goal_says_so(self):
        self.connect(web=False)
        set_goal(self.config, "one", downloads="skip")
        self.save("two", missing=[self.track("E")])
        rows = self.rows(status="missing")
        self.assertEqual((rows["Song D"]["missing"]["paused"], rows["Song E"]["missing"]["paused"]), ("no_source", None))
        # Once a lossless playlist has it too, every source counts again.
        self.save("two", missing=[self.track("D")])
        self.assertIsNone(self.rows(status="missing")["Song D"]["missing"]["paused"])
        self.assertNotIn("no_source", status_api.missing_tracks_response(self.config, "one")[1])

    def test_a_review_of_a_reported_file_says_that_it_becomes_opus(self):
        self.enterContext(patch.object(track_replacements, "MEDIA_DIR", self.media))
        self.enterContext(patch.object(track_replacements, "STATE_ROOT", self.root / "state"))
        for downloads, expected in (("convert", True), ("keep", False)):
            with self.subTest(downloads):
                set_goal(self.config, "one", downloads=downloads)
                copy_id = track_replacements.library_copy_id(self.media / "A.mp3")
                candidate = self.root / "state" / "track-replacements" / copy_id / track_id("A") / "candidate.flac"
                candidate.parent.mkdir(parents=True, exist_ok=True)
                candidate.write_bytes(SILENCE_FLAC)
                (self.requests / f"replacement-{copy_id}.json").write_text(json.dumps({
                    "track_id": track_id("A"), "status": "staged", "review_file": candidate.relative_to(self.root / "state").as_posix()}))
                [review] = status_api.review_queue_response(self.config)[1]["tracks"]
                self.assertEqual(review.get("converts", False), expected)


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class ApprovedReplacementTests(SharedReplacementTests):
    """An approved FLAC for a song that is only in lossy playlists."""

    def goal(self, **settings):
        self.config.write_text(json.dumps({"playlists": [
            {"name": "Example", "playlist_id": "example", "quality": "lossy", **settings}, {"name": "Elsewhere", "playlist_id": "elsewhere"}]}))

    def replacement(self):
        return next(path for path in self.media.iterdir() if path != self.original)

    def test_it_becomes_opus_in_the_library(self):
        self.goal()
        self.save_playlist("example", [self.reported])
        self.stage()
        self.assertEqual(self.approve_and_apply()["status"], "applied")
        opus = OggOpus(self.media / "track.opus")
        self.assertEqual((opus["comment"], opus["spotify_track_id"]), (["new audio"], [REPORTED]))
        self.assertFalse(self.original.exists())
        self.assertEqual((self.paths(), self.items()[0][5]), (["track.opus"], "Opus"))
        self.assertEqual([path.suffix for path in (self.state / "track-replacements").rglob("*") if path.is_file()], [])

    def test_it_stays_a_flac_for_a_lossless_playlist_or_if_flacs_are_kept(self):
        for settings, elsewhere in (({"lossless_downloads": "keep"}, []), ({}, [self.reported])):
            with self.subTest(settings):
                self.goal(**settings)
                self.save_playlist("example", [self.reported])
                self.save_playlist("elsewhere", elsewhere)
                self.request.unlink(missing_ok=True)
                shutil.rmtree(self.state / "track-replacements", ignore_errors=True)
                reviewed = self.stage()
                self.assertEqual(self.approve_and_apply()["status"], "applied")
                self.assertEqual(self.original.read_bytes(), reviewed)

    def test_a_song_that_gets_its_own_file_follows_its_own_playlists(self):
        self.goal()
        self.save_playlist("example", [self.reported])
        self.save_playlist("elsewhere", [self.other])
        self.stage()
        self.assertEqual(self.approve_and_apply()["status"], "applied")
        self.assertEqual((self.original.suffix, self.original.exists(), self.replacement().suffix), (".flac", True, ".opus"))

    def test_an_interrupted_change_goes_on_with_the_same_file(self):
        self.goal()
        self.save_playlist("example", [self.reported])
        self.stage()
        with patch.object(replacement_apply, "save_playlists", side_effect=OSError("stopped")), self.assertLogs("track_replacements", "ERROR"):
            self.approve_and_apply()
        converted = self.job()["converted_sha256"]
        self.goal(lossless_downloads="keep")
        self.retry()
        self.assertEqual(self.job()["status"], "applied")
        self.assertEqual(replacement_apply.audio_digest(self.media / "track.opus"), converted)
        self.assertFalse(self.original.exists())

    def test_a_stop_after_the_change_doesnt_leave_it_unfinished(self):
        self.goal()
        self.save_playlist("example", [self.reported])
        self.stage()
        write = track_replacements._write_json

        def stop(path, data, **options):
            if data.get("status") == "applied":
                raise KeyboardInterrupt
            write(path, data, **options)
        with patch.object(track_replacements, "_write_json", stop), self.assertRaises(KeyboardInterrupt):
            self.approve_and_apply()
        self.assertEqual(self.job()["status"], "approved")
        track_replacements.apply_queued_replacement(self.config)
        self.assertEqual(self.job()["status"], "applied")
        self.assertEqual([path.suffix for path in (self.state / "track-replacements").rglob("*") if path.is_file()], [])

    def test_an_occupied_name_leaves_the_flac(self):
        self.goal()
        self.save_playlist("example", [self.reported])
        reviewed = self.stage()
        taken = self.media / "track.opus"
        taken.write_bytes(SILENCE_OPUS)
        self.assertEqual(self.approve_and_apply()["status"], "applied")
        self.assertEqual((self.original.read_bytes(), taken.read_bytes()), (reviewed, SILENCE_OPUS))

    def test_an_earlier_upgrade_is_set_aside(self):
        self.enterContext(patch.object(importlib.import_module("lossless_upgrades"), "STATE_ROOT", self.state))
        folder = self.state / "lossless-upgrades" / REPORTED
        state_store._write_json(folder / "retry.json", {"spotify_track_id": REPORTED, "status": "applied", "archived_path": "a.mp3"})
        self.goal()
        self.save_playlist("example", [self.reported])
        self.stage()
        self.assertEqual(self.approve_and_apply()["status"], "applied")
        self.assertEqual(([path.name.split("-")[0] for path in folder.iterdir()]), ["applied"])

    def test_a_failed_conversion_uses_the_flac(self):
        self.goal()
        self.save_playlist("example", [self.reported])
        reviewed = self.stage()
        with patch.object(importlib.import_module("lossy_copy"), "make_copy", side_effect=OSError), self.assertLogs("track_replacements", "WARNING"):
            self.assertEqual(self.approve_and_apply()["status"], "applied")
        self.assertEqual(self.original.read_bytes(), reviewed)


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class ReportedConversionTests(unittest.TestCase):
    """A wrong FLAC became Opus. After the report, the provider returns the same FLAC again."""

    def test_the_same_recording_is_refused_again(self):
        upgrades, lossy_copy = (importlib.import_module(name) for name in ("lossless_upgrades", "lossy_copy"))
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        wrong, library, folder = root / "wrong.flac", root / "song.flac", root / "stage"
        folder.mkdir()
        ffmpeg("-f", "lavfi", "-i", "anoisesrc=d=30:c=pink:seed=4", "-ac", "2", "-ar", "44100", wrong)
        importlib.import_module("song_source").write_source(wrong, "Qobuz")
        shutil.copyfile(wrong, library)
        opus = lossy_copy.replace_with_lossy(library)
        track = {"spotify_track_id": TRACK_ID, "title": "Song", "artists": ["A"], "album": "B", "duration_ms": 30000}

        def download(*args, provider_outcomes, **options):
            if any(row["outcome"] == "downloaded" for row in provider_outcomes):
                raise RuntimeError("no other provider")
            provider_outcomes.append({"provider": "ext:qobuz-web", "outcome": "downloaded"})
            audio = root / "download.flac"
            shutil.copyfile(wrong, audio)
            return [audio]
        with (patch.object(upgrades, "download_track", side_effect=download), patch.object(upgrades, "is_rejected", return_value=False),
              patch.object(upgrades, "publish_candidate", return_value=folder / "candidate.flac")):
            with self.assertRaises(upgrades.RejectedAudioError):
                upgrades.stage_candidate(track, 30000, folder, artwork_source=opus, was_reported=True)
            # An upgrade of the converted file is the same recording on purpose.
            self.assertEqual(upgrades.stage_candidate(track, 30000, folder, artwork_source=opus), folder / "candidate.flac")


for case in (MissingTrackGoalTests, IncorrectTrackGoalTests, ApprovedReplacementTests):
    # The other tests of these classes run where they are defined.
    for name in dir(case):
        if name.startswith("test_") and name not in vars(case):
            setattr(case, name, None)


if __name__ == "__main__":
    unittest.main()
