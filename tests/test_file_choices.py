"""One choice for every lossy file: look for a better copy, keep this one, or leave it to the settings."""

import importlib
import os
import shutil
import sqlite3
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from better_copy_case import LOSSY_ID, TRACK_ID
from test_upgrade_sources import UpgradeSourceCase


class FileChoiceCase(UpgradeSourceCase):
    """The marked FLAC is song 1, and the Opus file is song 2."""

    def setUp(self):
        super().setUp()
        load = importlib.import_module
        self.choices, self.library = load("file_choices"), load("own_music_library")
        self.published = load("local_playlist_tracks")
        self.database = self.root / "library.db"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, album TEXT, format TEXT, bitdepth INTEGER, samplerate INTEGER, added REAL)")
            db.execute("CREATE TABLE item_attributes (id INTEGER PRIMARY KEY, entity_id INTEGER, key TEXT, value TEXT)")
            for number, path, kind in ((1, self.current, "FLAC"), (2, self.lossy, "Opus")):
                db.execute("INSERT INTO items (id, path, title, format) VALUES (?, ?, 'Track', ?)", (number, os.fsencode(path), kind))
        for module in (self.choices, self.library, self.published):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))

    def decide(self, choice, number=2, path=None):
        self.choices.request_choice(number, str(path or self.lossy), choice)
        return self.choices.process_requests()

    def own(self, *, upgrades=False):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (2, 'own_music', 'k')")
            if upgrades:
                db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (2, 'own_music_upgrade', '1')")


class SavedChoiceTests(FileChoiceCase):
    def test_the_monitor_saves_a_choice_with_the_song(self):
        self.assertEqual(self.decide("fine"), 1)
        self.assertEqual(self.choices.file_choices(), {self.lossy: "fine"})
        self.decide("look")
        self.assertEqual(self.choices.file_choices(), {self.lossy: "look"})
        self.decide(None)
        self.assertEqual((self.choices.file_choices(), list(self.requests_folder.iterdir())), ({}, []))

    def test_a_choice_counts_before_the_monitor_saved_it(self):
        self.decide("look")
        self.choices.request_choice(2, str(self.lossy), "fine")
        self.assertEqual(self.choices.file_choices(), {self.lossy: "fine"})
        self.choices.request_choice(2, str(self.lossy), None)
        self.assertEqual(self.choices.file_choices(), {})

    def test_the_dashboard_sees_a_saved_choice_at_once(self):
        self.published.publish_library_songs()
        self.decide("fine")
        self.assertEqual(self.state.load_library_songs()[2]["choice"], "fine")
        self.published.publish_library_songs()
        self.assertEqual(self.state.load_library_songs()[2]["choice"], "fine")
        self.decide(None)
        self.assertNotIn("choice", self.state.load_library_songs()[2])

    def test_a_choice_for_another_file_is_dropped(self):
        """beets can give the number of a deleted song to a new one."""
        self.assertEqual(self.decide("fine", path=self.media / "earlier.opus"), 0)
        self.assertEqual((self.choices.file_choices(), list(self.requests_folder.iterdir())), ({}, []))

    def test_damaged_requests_and_values_do_no_harm(self):
        (self.requests_folder / "file-choice-2.json").write_text("{")
        (self.requests_folder / "file-choice-x.json").write_text("{}")
        self.assertEqual((self.choices.file_choices(), self.choices.process_requests()), ({}, 0))
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (2, 'beetlist_choice', 'other')")
        self.assertEqual(self.choices.file_choices(), {})
        with self.assertRaises(ValueError):
            self.choices.request_choice(2, str(self.lossy), "other")

    def test_many_choices_are_read_a_few_times_each(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.executemany("INSERT INTO items (id, path, title, format) VALUES (?, ?, 'Track', 'Opus')",
                           [(number, os.fsencode(self.media / f"{number}.opus")) for number in range(10, 60)])
        for number in range(10, 60):
            self.choices.request_choice(number, str(self.media / f"{number}.opus"), "fine")
        with patch.object(self.choices, "_read_json", side_effect=self.choices._read_json) as read:
            self.assertEqual(self.choices.process_requests(), 50)
        self.assertLessEqual(read.call_count, 100)
        self.assertEqual(list(self.requests_folder.iterdir()), [])

    def test_a_waiting_choice_follows_a_renamed_file(self):
        self.choices.request_choice(2, str(self.lossy), "fine")
        new = self.media / "renamed.opus"
        self.choices.follow_file(self.lossy, new)
        self.assertEqual(self.choices.requested(), {2: (new, "fine")})

    def test_another_file_in_its_place_ends_the_choice(self):
        apply = importlib.import_module("replacement_apply")
        self.decide("fine")
        with closing(sqlite3.connect(self.database)) as db, db:
            apply.start_over(db, 2)
        self.assertEqual(self.choices.file_choices(), {})


class ChosenSearchTests(FileChoiceCase):
    def test_a_fine_file_is_never_looked_for(self):
        self.choose()
        self.decide("fine")
        self.request()
        for _ in range(3):
            self.audio_pass()
        self.assertEqual((self.asked(), self.waiting(), self.report()), ([TRACK_ID], [TRACK_ID], {TRACK_ID: "retry_wait"}))
        self.decide(None)
        self.audio_pass()
        self.assertEqual(self.asked(), [TRACK_ID, LOSSY_ID])

    def test_a_chosen_lossy_file_goes_before_the_others(self):
        third = "3" * 22
        other = self.media / "other.opus"
        shutil.copyfile(self.lossy, other)
        self.save_tracks(self.track(third, other), self.track(), self.track(LOSSY_ID, self.lossy))
        self.choose()
        self.decide("look")
        with patch.object(self.upgrades, "indexed_lossy_paths", return_value={self.lossy, other}):
            self.assertEqual(self.candidates(), [LOSSY_ID, third, TRACK_ID])

    def test_a_chosen_lossy_file_goes_before_a_queued_fallback_copy(self):
        third = "3" * 22
        other = self.media / "other.opus"
        shutil.copyfile(self.lossy, other)
        self.save_tracks(self.track(third, other), self.track(), self.track(LOSSY_ID, self.lossy))
        self.choose()
        self.decide("look")
        with patch.object(self.upgrades, "indexed_lossy_paths", return_value={self.lossy, other}):
            self.upgrades.queue_upgrade(third)
            self.assertEqual([track["spotify_track_id"] for track, _, _ in self.upgrades.due_upgrades(self.config, None, self.now)],
                             [LOSSY_ID, third, TRACK_ID])

    def test_only_when_asked_keeps_looking_for_a_chosen_file(self):
        self.choose("ask")
        self.decide("look")
        self.audio_pass()
        self.assertEqual((self.asked(), self.report()), ([LOSSY_ID], {LOSSY_ID: "retry_wait", TRACK_ID: "next_pass"}))
        self.now += timedelta(days=60)
        self.audio_pass()
        self.audio_pass()
        self.assertEqual(self.asked().count(LOSSY_ID), 2)

    def test_never_keeps_the_choice_for_later(self):
        self.choose("never")
        self.decide("look")
        self.audio_pass()
        self.assertEqual((self.asked(), self.choices.file_choices()), ([], {self.lossy: "look"}))

    def test_an_own_file_is_looked_for_once_it_is_chosen(self):
        self.choose()
        self.own()
        self.assertEqual(self.candidates(), [TRACK_ID])
        self.decide("look")
        self.assertEqual(self.candidates(), [LOSSY_ID, TRACK_ID])
        self.upgrades.publish_upgrade_queue(self.config, True)
        self.assertEqual(self.report()[LOSSY_ID], "next_pass")

    def test_a_fine_own_file_is_left_alone_even_if_the_import_allowed_upgrades(self):
        self.choose()
        self.own(upgrades=True)
        self.assertIn(LOSSY_ID, self.candidates())
        self.decide("fine")
        self.assertEqual(self.candidates(), [TRACK_ID])

    def test_marking_as_fine_during_a_download_stops_it(self):
        self.choose()

        def download(*_args, **_kwargs):
            self.choices.request_choice(2, str(self.lossy), "fine")
            ready = self.downloads / "attempt-1-ready"
            ready.mkdir(parents=True)
            return [Path(shutil.copyfile(self.audio / "genuine.flac", ready / "track.flac"))]
        self.download.side_effect = download
        self.assertIsNone(self.attempt(self.now))
        self.assertEqual((self.attempts()[0]["failure_reason"], (self.state_root / "lossless-upgrades" / LOSSY_ID / "candidate.flac").exists()),
                         ("stopped", False))

    def test_a_choice_that_ends_during_an_attempt_asks_no_other_source(self):
        self.own()

        def download(*_args, **_kwargs):
            self.choices.request_choice(2, str(self.lossy), None)
            raise RuntimeError("Not found")
        self.download.side_effect = download
        for mode in ("automatic", "ask"):
            with self.subTest(mode=mode):
                self.queue.save({**self.queue.load(), "queue": [], "job": None, "searches": []})
                self.choose(mode)
                self.decide("look")
                self.request()
                self.audio_pass(automatic=False)
                self.choices.process_requests()
                self.assertEqual((self.asked()[-1], self.waiting()), (LOSSY_ID, []))
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute("DELETE FROM item_attributes")

    def test_a_file_that_waits_for_review_stays_there(self):
        self.choose()
        folder = self.state_root / "lossless-upgrades" / LOSSY_ID
        folder.mkdir(parents=True)
        shutil.copyfile(self.audio / "genuine.flac", folder / "candidate.flac")
        self.state._write_json(folder / "retry.json", {"status": "staged", "candidate": "candidate.flac", "current_path": str(self.lossy)})
        self.decide("fine")
        self.upgrades.publish_upgrade_queue(self.config, True)
        self.assertEqual(self.report()[LOSSY_ID], "staged")


class ChosenSoulseekTests(FileChoiceCase):
    def start(self, mode, **options):
        self.choose(mode, upgrade=("soulseek",))
        self.better.unmark(self.config, TRACK_ID)
        self.audio_pass(**options)
        self.step()
        return self.queue.load()["job"]

    def test_soulseek_goes_on_with_a_chosen_file_until_it_is_stopped(self):
        for requested in (False, True):
            with self.subTest(requested=requested):
                self.decide("look")
                self.queue.save({**self.queue.load(), "queue": [], "job": None, "searches": []})
                self.queue.attempt_path(LOSSY_ID).unlink(missing_ok=True)
                if requested:
                    self.request()
                self.assertEqual(self.start("ask")["track_id"], LOSSY_ID)
                self.step()
                self.assertIsNotNone(self.queue.load()["job"])
                self.decide(None)
                self.step()
                self.assertIsNone(self.queue.load()["job"])

    def test_with_automatic_upgrades_a_search_goes_on_without_the_choice(self):
        self.decide("look")
        self.start("automatic")
        self.decide(None)
        self.step()
        self.assertEqual(self.queue.load()["job"]["track_id"], LOSSY_ID)
        self.decide("fine")
        self.step()
        self.assertIsNone(self.queue.load()["job"])

    def test_a_single_request_needs_no_choice(self):
        self.request()
        self.assertEqual(self.start("ask")["track_id"], LOSSY_ID)
        self.step()
        self.assertIsNotNone(self.queue.load()["job"])

    def test_an_own_file_stops_with_its_choice(self):
        self.own()
        self.decide("look")
        self.assertEqual(self.start("automatic")["track_id"], LOSSY_ID)
        self.decide(None)
        self.step()
        self.assertIsNone(self.queue.load()["job"])
