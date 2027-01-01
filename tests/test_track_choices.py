"""The Tracks page: one choice for every file, narrower filters, more sorting, and what a playlist takes up."""

import unittest
from unittest.mock import patch

from track_manager_case import TrackManagerCase, track_id

import better_copies
import download_sources
import file_choices
import library_checks
import own_music_library
import possible_transcodes
import replacement_apply
import status_api
import state_store
import track_manager
from snapshot_requests import upgrade_retry_file
from track_replacements import library_copy_id


class ChoiceCase(TrackManagerCase):
    def setUp(self):
        super().setUp()
        for module in (file_choices, own_music_library, replacement_apply):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.songs = {}

    def song(self, number, file, **extra):
        self.songs[number] = {"path": str(self.media / file), "title": file, "artist": "", "album": "", "added": number, **extra}
        state_store.save_library_songs(self.songs)

    def one(self, name="Song A", **params):
        return self.rows(**params)[name]

    def act(self, action, *letters, code=200, **options):
        status, result = track_manager.manager_action(self.config, action, [f"track:{track_id(letter)}" for letter in letters], **options)
        self.assertEqual(status, code, result)
        return result

    def mode(self, name):
        values = download_sources.load_settings(self.config).public()
        download_sources.save_settings(self.config, {**values, "upgrades": name})

    def retry(self, letter, file):
        return upgrade_retry_file(track_id(letter), library_copy_id(self.media / file))


class LossyChoiceTests(ChoiceCase):
    def setUp(self):
        super().setUp()
        self.save("one", self.track("A", "a.mp3"), self.track("B", "b.mp3"))
        for number, file in ((1, "a.mp3"), (2, "b.mp3")):
            self.lossy(file)
            self.song(number, file)
        self.mode("automatic")

    def test_a_fine_lossy_file_moves_to_its_own_filter(self):
        self.assertLessEqual({"look", "fine", "search"}, set(self.one()["actions"]))
        self.assertEqual(self.act("fine", "A")["done"], 1)
        row = self.one()
        self.assertEqual((row["flags"], {"look", "fine", "stop", "search", "undo"} & set(row["actions"])), (["fine"], {"undo"}))
        counts = self.ask()["counts"]
        self.assertEqual((counts["status"]["undecided"], counts["status"]["fine"], counts["status"]["looking"]), (1, 1, 0))
        self.assertTrue(row["files"][0]["lossy"])
        self.act("undo", "A")
        self.assertEqual(self.one()["flags"], ["lossy"])

    def test_the_choice_that_the_monitor_saved_counts_too(self):
        self.song(1, "a.mp3", choice="fine")
        self.song(2, "b.mp3", choice="something")
        self.assertEqual((self.one()["flags"], self.one("Song B")["flags"]), (["fine"], ["lossy"]))

    def test_looking_starts_a_search_for_one_file_and_only_marks_several(self):
        self.act("look", "A")
        self.assertTrue(self.retry("A", "a.mp3").exists())
        self.assertEqual(self.one()["flags"], ["lossy", "looking"])
        self.act("usual", "A")
        self.retry("A", "a.mp3").unlink()
        self.act("look", "A", "B")
        self.assertFalse(self.retry("A", "a.mp3").exists() or self.retry("B", "b.mp3").exists())
        self.assertEqual(self.one("Song B")["flags"], ["lossy", "looking"])

    def test_marking_as_fine_takes_a_waiting_search_back(self):
        self.act("look", "A")
        self.act("fine", "A")
        self.assertFalse(self.retry("A", "a.mp3").exists())

    def test_the_end_of_a_choice_is_named_after_what_the_settings_do_then(self):
        self.act("look", "A")
        self.assertEqual({"stop", "usual", "fine", "undo"} & set(self.one()["actions"]), {"usual", "fine"})
        self.mode("ask")
        self.assertEqual({"stop", "usual", "fine", "undo"} & set(self.one()["actions"]), {"stop", "fine"})
        self.act("stop", "A")
        self.assertEqual((self.one()["flags"], self.retry("A", "a.mp3").exists()), (["lossy"], False))

    def test_never_only_offers_to_keep_the_file_and_says_what_waits(self):
        self.act("look", "A")
        self.mode("never")
        row = self.one()
        self.assertEqual((row["reason"], {"look", "search", "stop", "fine"} & set(row["actions"])), ("no_source", {"stop", "fine"}))
        self.assertEqual({"look", "fine"} & set(self.one("Song B")["actions"]), {"fine"})

    def test_an_own_file_has_the_same_choices(self):
        self.song(1, "a.mp3", own={"upgrades": False})
        self.song(2, "b.mp3", own={"upgrades": True})
        row = self.one()
        self.assertEqual((row["own"], {"look", "fine", "allow_upgrades", "keep_file"} & set(row["actions"])), ({"upgrades": False}, {"look", "fine"}))
        self.act("look", "A", "B")
        self.assertEqual([("own" in self.one(name), "stop" in self.one(name)["actions"]) for name in ("Song A", "Song B")], [(False, True), (False, False)])

    def test_a_lossy_file_outside_the_playlists_can_be_kept(self):
        self.lossy("c.mp3")
        self.song(3, "c.mp3")
        row = self.one("c.mp3")
        self.assertEqual({"look", "fine"} & set(row["actions"]), {"fine"})
        track_manager.manager_action(self.config, "fine", [row["id"]])
        self.assertIn("fine", self.one("c.mp3")["flags"])

    def test_a_shared_file_names_its_other_songs_first(self):
        self.save("two", self.track("C", "a.mp3"))
        answer = self.act("fine", "A", code=409)
        self.assertEqual([song["title"] for song in answer["shared"][0]["shared_with"]], ["Song C"])
        self.act("fine", "A", shared=True)
        self.assertEqual(self.one("Song C")["flags"], ["fine"])

    def test_a_song_the_user_added_names_the_others_too(self):
        row = track_manager.own_row({"entry_id": "e", "title": "Mine", "artists": [], "album": "", "number": 1,
                                     "path": str(self.media / "a.mp3"), "file_missing": False}, {"id": "two", "name": "Two"})
        track_manager.Library(self.config).judge(row)
        self.assertIn("fine", row["actions"])
        self.assertEqual([song["title"] for song in row["shared_with"]], ["Song A"])

    def test_nothing_is_offered_while_the_metadata_changes(self):
        request = {"path": str(self.media / "a.mp3")}
        for saved, offered in ((request, set()), ({**request, "failed": "error"}, {"look", "fine"})):
            with patch.object(track_manager.song_edits, "saved_requests", return_value={1: saved}):
                self.assertEqual({"look", "fine"} & set(self.one()["actions"]), offered)

    def test_a_chosen_file_that_left_its_playlist_can_only_be_stopped(self):
        self.act("look", "A")
        self.save("one", self.track("B", "b.mp3"))
        self.save("paused", self.track("A", "a.mp3"))
        row = self.one()
        self.assertEqual((row["reason"], {"stop", "usual"} & set(row["actions"])), ("no_playlist", {"stop"}))

    def test_the_older_list_has_no_search_for_a_fine_file(self):
        self.act("fine", "A")
        rows = status_api.lossy_tracks_response(self.config, include_reviews=True)[1]["tracks"]
        self.assertEqual({row["title"]: "upgrade_retry_url" in row for row in rows}, {"a": False, "b": True})

    def test_two_songs_of_one_file_are_both_marked(self):
        self.save("two", self.track("C", "a.mp3"))
        self.assertEqual(self.act("look", "A", "C", shared=True)["done"], 2)

    def test_a_file_in_review_is_decided_there(self):
        with patch.object(track_manager, "staged_lossless_reviews", return_value=[(track_id("A"), self.media / "a.mp3", None)]):
            self.assertFalse({"look", "fine", "stop", "undo"} & set(self.one()["actions"]))

    def test_nothing_is_offered_without_a_monitor_to_ask(self):
        with patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": ""}):
            self.assertFalse({"look", "fine"} & set(self.one()["actions"]))

    def test_playlist_cards_leave_out_what_is_fine(self):
        self.act("fine", "A")
        status = status_api.playlist_status(self.config)
        self.assertEqual((status["lossy_tracks"], [row["lossy_tracks"] for row in status["playlists"]][:1]), (1, [1]))


class FineFilterTests(ChoiceCase):
    def test_fine_files_can_be_narrowed_to_their_kind(self):
        self.save("one", self.track("A", "a.mp3"), self.track("B", "b.flac"), self.track("C", "c.flac"), self.track("D", "d.flac"))
        self.lossy("a.mp3")
        self.song(1, "a.mp3", choice="fine")
        self.flag("b.flac")
        self.flag("c.flac", cutoff=None, vinyl="Vinyl rip")
        self.flag("d.flac")
        for name in "bc":
            better_copies.accept(self.config, self.media / f"{name}.flac", f"flac:{name}.flac")
        report = self.ask(status="fine")
        self.assertEqual((report["total"], report["counts"]["quality"]), (3, {"lossless": 2, "transcode": 1, "vinyl": 1, "lossy": 1}))
        for kind, title in (("lossy", "Song A"), ("transcode", "Song B"), ("vinyl", "Song C")):
            self.assertEqual(self.titles(status="fine", quality=kind), [title])
        self.assertEqual(self.titles(status="fine", sort="quality"), ["Song A", "Song B", "Song C"])
        self.assertEqual(track_manager.manager_response(self.config, {"status": "fine", "reason": "orphan"})[0], 400)

    def test_only_the_file_that_is_fine_decides_the_kind(self):
        self.save("one", self.track("A", "a.mp3"))
        self.save("two", self.track("A", "a.flac"))
        self.lossy("a.mp3")
        self.song(1, "a.mp3")
        self.flag("a.flac")
        better_copies.accept(self.config, self.media / "a.flac", "flac:a.flac")
        self.assertEqual(self.ask(status="fine")["counts"]["quality"], {"lossless": 1, "transcode": 1, "vinyl": 0, "lossy": 0})

    def test_lossy_files_can_be_fine_without_a_library_check(self):
        self.save("one", self.track("A", "a.mp3"))
        self.lossy("a.mp3")
        self.song(1, "a.mp3", choice="fine")
        self.assertEqual(self.ask()["counts"]["status"]["fine"], 1)


class FileCase(ChoiceCase):
    def setUp(self):
        super().setUp()
        self.save("one", *(self.track(letter, f"{letter}.flac") for letter in "ABCD"))
        full = {"title": "T", "artist": "A", "album": "L", "year": 2000}
        self.describe("A", 100, 300, ["lrc"], lyrics=None, artwork="front", tags=full)
        self.describe("B", 300, 100, [], lyrics="plain", artwork="thumbnail", tags={**full, "album": None, "year": None})
        self.describe("C", 200, 200, [], lyrics=None, artwork="none", tags={"title": "T"})
        self.files[str(self.media / "D.flac")] = {"format": "FLAC", "lyrics": [], "library_path": "D.flac", "size_bytes": 50}
        state_store.save_track_file_report(self.files)

    def describe(self, letter, size, seconds, sidecars, *, tags, **metadata):
        self.files[str(self.media / f"{letter}.flac")] = {
            "format": "FLAC", "lyrics": sidecars, "library_path": f"{letter}.flac", "size_bytes": size,
            "metadata": {"codec": "FLAC", "duration_seconds": seconds, "tags": {name: value for name, value in tags.items() if value}, **metadata}}

    def letters(self, **params):
        return "".join(title[-1] for title in self.titles(**params))


class FileFilterTests(FileCase):
    def test_lyrics_count_beside_and_inside_the_file(self):
        self.assertEqual((self.letters(lyrics="yes"), self.letters(lyrics="no")), ("AB", "C"))

    def test_covers_and_metadata(self):
        self.assertEqual((self.letters(cover="missing"), self.letters(cover="thumbnail")), ("C", "B"))
        self.assertEqual([self.letters(lacks=field) for field in ("title,artist,album", "title", "artist", "album", "year")], ["BC", "", "C", "BC", "BC"])

    def test_filters_combine_and_count(self):
        self.assertEqual(self.letters(lyrics="no", lacks="album", q="song", playlist="one"), "C")
        report = self.ask(lyrics="no")
        self.assertEqual((report["total"], report["unread"]), (1, 1))
        self.assertNotIn("unread", self.ask())

    def test_only_tracks_of_the_view_count_as_unread(self):
        self.assertEqual([self.ask(lyrics="no", **view)["unread"] for view in ({}, {"status": "missing"}, {"quality": "lossy"})], [1, 0, 0])

    def test_unknown_values_are_refused(self):
        for params in ({"lyrics": "maybe"}, {"cover": "x"}, {"lacks": "path"}):
            self.assertEqual(track_manager.manager_response(self.config, params)[0], 400, params)

    def test_the_trash_has_no_such_details(self):
        self.assertEqual(track_manager.manager_response(self.config, {"show": "trash", "lyrics": "no"})[0], 400)

    def test_sorting_by_size_and_length_puts_unknown_ones_last(self):
        self.assertEqual([self.letters(sort=name) for name in ("largest", "smallest", "longest", "shortest")], ["BCAD", "DACB", "ACBD", "BCAD"])
        [row] = [row for row in self.ask(sort="longest")["tracks"] if row["title"] == "Song A"]
        self.assertEqual((row["files"][0]["size_bytes"], row["files"][0]["seconds"]), (100, 300))


class KeepCopyTests(ChoiceCase):
    """What Reject and keep my copy does with the current file."""

    def test_a_lossy_file_and_a_flac_are_marked_as_fine(self):
        self.save("one", self.track("A", "a.mp3"), self.track("B", "b.flac"), self.track("C", "c.flac"))
        self.lossy("a.mp3")
        self.song(1, "a.mp3")
        self.flag("b.flac")
        better_copies.mark(self.config, track_id("B"), self.media / "b.flac", "flac:b.flac")
        keepable = possible_transcodes.KeepableFiles(self.config)
        self.assertEqual([keepable.can_keep(self.media / name) for name in ("a.mp3", "b.flac", "c.flac", "gone.mp3")], [True, True, False, False])
        for name in ("a.mp3", "b.flac"):
            keepable.keep(self.media / name)
        self.assertEqual({title: row["flags"] for title, row in self.rows().items()}, {"Song A": ["fine"], "Song B": ["fine"], "Song C": []})
        self.assertEqual(better_copies.saved_marks(self.config), {})
        with self.assertRaises(ValueError):
            keepable.keep(self.media / "c.flac")


    def test_a_damaged_report_only_takes_the_button_away(self):
        self.save("one", self.track("A", "a.mp3"))
        self.lossy("a.mp3")
        self.song(1, "a.mp3")
        folder = state_store.STATE_DIR.parent / "lossless-upgrades" / track_id("A")
        folder.mkdir(parents=True)
        (folder / "candidate.flac").write_bytes(b"x")
        state_store._write_json(folder / "retry.json", {"status": "staged", "spotify_track_id": track_id("A"), "candidate": "candidate.flac",
                                                        "current_path": str(self.media / "a.mp3")})

        def offered():
            code, reviews = status_api.review_queue_response(self.config)
            return code, [row["can_keep_copy"] for row in reviews["tracks"]]
        self.assertEqual(offered(), (200, [True]))
        state_store._write_json(library_checks.report_path(), {"files": {"x.flac": {"digest": "d"}}})
        self.assertEqual(offered(), (200, [True]))
        state_store.library_songs_file().write_text("{")
        self.assertEqual(offered(), (200, [False]))


class PlaylistTotalTests(FileCase):
    def totals(self, playlist="one"):
        code, totals = status_api.playlist_totals_response(self.config, playlist)
        # What these say about a lossy playlist has its own tests.
        return code, {name: value for name, value in totals.items() if name not in ("lossless", "shared_with_lossless", "convertible", "converting")}

    def test_a_shared_file_takes_its_space_once(self):
        self.save("one", self.track("A", "A.flac"), self.track("B", "B.flac"), self.track("E", "B.flac"), missing=[self.track("M")],
                  local_tracks=[{"path": str(self.media / "C.flac")}])
        self.assertEqual(self.totals(), (200, {"songs": 5, "with_file": 4, "files": 3, "size_bytes": 600, "unmeasured": 0}))

    def test_a_file_that_was_not_measured_is_counted(self):
        self.save("one", self.track("A", "A.flac"), self.track("F", "F.flac"))
        self.assertEqual(self.totals(), (200, {"songs": 2, "with_file": 2, "files": 2, "size_bytes": 100, "unmeasured": 1}))

    def test_unknown_and_unsaved_playlists(self):
        self.assertEqual(self.totals("other")[0], 404)
        self.assertEqual(self.totals("two"), (200, {"songs": None, "with_file": 0, "files": 0, "size_bytes": 0, "unmeasured": 0}))
        (state_store.STATE_DIR / "one.json").write_text("{")
        self.assertEqual(self.totals()[0], 503)


if __name__ == "__main__":
    unittest.main()
