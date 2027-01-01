"""The filters of the Tracks page, where several choices can be combined."""

import unittest
from unittest.mock import patch

import better_copies
import playlist_additions
import quality_goals
import state_store
import track_filters
import track_manager
import track_replacements
from playlist_config import save_playlist_settings
from track_manager_case import TrackManagerCase, track_id


class TrackFilterCase(TrackManagerCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(quality_goals, "MEDIA_DIR", self.media))

    def library(self):
        """A is a FLAC in One. B is lossy in both. C could be a transcode in Two, and E a vinyl rip. D is a loose transcode. M is missing in One."""
        self.save("one", self.track("A", "A.flac"), self.track("B", "B.mp3"), missing=[self.track("M")])
        self.save("two", self.track("B", "B.mp3"), self.track("C", "C.flac"), self.track("E", "E.flac"))
        for letter in "ACDE":
            self.details(f"{letter}.flac")
        self.details("B.mp3", "MP3", 128000)
        self.lossy("B.mp3")
        self.flag("C.flac", 19000)
        self.flag("D.flac", 16000)
        self.flag("E.flac", None, "vinyl rip")

    def letters(self, **params):
        return "".join(sorted(title[-1] for title in self.titles(**params)))

    def refused(self, **params):
        return track_manager.manager_response(self.config, params)[0]


class FilterGroupTest(TrackFilterCase):
    def test_choices_in_one_group_widen_the_list_and_other_groups_narrow_it(self):
        self.library()
        self.assertEqual(self.letters(), "ABCDEM")
        self.assertEqual(self.letters(quality="lossy"), "B")
        self.assertEqual(self.letters(quality="lossy,transcode"), "BCD")
        self.assertEqual(self.letters(quality="lossy,transcode", library="unused"), "D")
        self.assertEqual(self.letters(quality="lossy,transcode", playlist="two"), "BC")
        self.assertEqual(self.letters(status="missing"), "M")
        self.assertEqual(self.letters(status="missing,undecided"), "BCDEM")
        self.assertEqual(self.letters(status="missing", quality="lossless"), "")

    def test_lossless_includes_the_files_that_only_might_be_transcodes_or_vinyl(self):
        self.library()
        self.assertEqual(self.letters(quality="lossless"), "ACDE")
        self.assertEqual(self.letters(quality="lossless,transcode"), "ACDE")
        self.assertEqual(self.letters(quality="vinyl"), "E")

    def test_a_format_that_beetlist_does_not_know_is_neither_lossless_nor_lossy(self):
        self.save("one", *(self.track(letter, f"{letter}.{kind}") for letter, kind in (("A", "m4a"), ("B", "wma"), ("C", "m4a"), ("D", "wav"), ("E", "ape"))))
        for file, kind in (("A.m4a", "ALAC"), ("B.wma", "Windows Media"), ("C.m4a", "AAC"), ("D.wav", "WAVE"), ("E.ape", "APE")):
            self.details(file, kind)
        self.assertEqual((self.letters(quality="lossless"), self.letters(quality="lossy"), self.letters()), ("ADE", "C", "ABCDE"))

    def test_the_quality_stays_after_a_file_is_marked_as_fine(self):
        self.library()
        better_copies.accept(self.config, self.media / "C.flac", "flac:C.flac")
        self.assertEqual((self.letters(quality="transcode"), self.letters(status="fine"), self.letters(status="undecided")), ("CD", "C", "BDE"))
        self.assertEqual(self.letters(quality="transcode", status="undecided"), "D")
        self.assertEqual(self.letters(quality="transcode", status="fine,undecided"), "CD")

    def test_a_file_that_is_looked_for_needs_no_decision(self):
        self.library()
        better_copies.mark(self.config, track_id("C"), self.media / "C.flac", "flac:C.flac")
        self.assertEqual((self.letters(status="looking"), self.letters(status="undecided")), ("C", "BDE"))

    def test_a_lossy_playlist_decides_for_its_files_without_marking_them(self):
        self.save("one", self.track("A", "A.mp3"))
        self.save("two", self.track("B", "B.mp3"))
        for letter in "AB":
            self.details(f"{letter}.mp3", "MP3")
            self.lossy(f"{letter}.mp3")
        self.assertNotIn("by_playlist", self.ask()["counts"]["status"])
        save_playlist_settings(self.config, "one", {"quality": "lossy"})
        self.assertEqual((self.letters(status="by_playlist"), self.letters(status="fine"), self.letters(status="undecided")), ("A", "", "B"))
        self.assertEqual(self.letters(quality="lossy"), "AB")
        self.assertEqual(self.ask()["counts"]["status"]["by_playlist"], 1)

    def test_file_formats_come_from_the_library(self):
        self.library()
        self.assertEqual(self.ask()["counts"]["format"], {"FLAC": 4, "MP3": 1})
        self.assertEqual(self.letters(format="mp3"), "B")
        self.assertEqual(self.letters(format=".FLAC,mp3"), "ABCDE")
        # A bookmark can name a format that is gone.
        report = self.ask(format="ogg")
        self.assertEqual((report["total"], report["counts"]["format"]), (0, {"FLAC": 4, "MP3": 1, "OGG": 0}))
        # A format stays in the list when the other choices leave nothing of it.
        self.assertEqual(self.ask(quality="lossy")["counts"]["format"], {"MP3": 1, "FLAC": 0})

    def test_everything_about_a_file_must_be_true_for_the_same_file(self):
        self.save("one", self.track("A", "A.flac"))
        self.save("two", self.track("A", "A.mp3"))
        self.details("A.flac")
        self.details("A.mp3", "MP3")
        self.lossy("A.mp3")
        self.flag("A.flac")
        better_copies.accept(self.config, self.media / "A.flac", "flac:A.flac")
        self.assertEqual(len(self.ask()["tracks"][0]["files"]), 2)
        self.assertEqual(self.letters(quality="transcode", status="fine"), "A")
        self.assertEqual(self.letters(quality="lossy", status="undecided"), "A")
        self.assertEqual(self.letters(quality="lossy", status="fine"), "")
        self.assertEqual(self.letters(quality="lossy", format="flac"), "")
        self.assertEqual(self.ask(quality="lossy")["counts"]["status"]["fine"], 0)
        # Each playlist has only one of the two files.
        self.assertEqual((self.letters(quality="lossy", playlist="one"), self.letters(quality="lossy", playlist="two")), ("", "A"))
        self.assertEqual(self.ask(quality="lossy")["counts"]["playlist"], {"one": 0, "two": 1, "paused": 0})

    def test_unknown_choices_are_refused(self):
        for params in ({"status": "bad"}, {"status": "missing,bad"}, {"quality": "missing"}, {"library": "lossy"}, {"lacks": "any"}, {"show": "lossy"},
                       {"show": "trash", "status": "missing"}, {"show": "trash", "playlist": "one"}, {"reason": "orphan"}, {"format": "x" * 17},
                       {"format": ",".join("abcdefghijklmnopqrstuvwxyzabcdefghij")}, {"playlist": "one,../two"}):
            with self.subTest(params=params):
                self.assertEqual(self.refused(**params), 400)
        self.assertEqual(self.refused(playlist="one,gone"), 404)
        self.assertEqual(self.refused(status="", quality=",", playlist=""), 200)


class FilterNumberTest(TrackFilterCase):
    def test_a_number_says_how_many_tracks_this_choice_has_with_the_other_groups(self):
        self.library()
        counts = self.ask(quality="lossy")["counts"]
        # The own group doesn't count, so the other choices of it can still be compared.
        self.assertEqual(counts["quality"], {"lossless": 4, "transcode": 2, "vinyl": 1, "lossy": 1})
        self.assertEqual(counts["status"], {"missing": 0, "incorrect": 0, "undecided": 1, "looking": 0, "review": 0, "fine": 0})
        self.assertEqual(counts["library"], {"added": 0, "unused": 0})
        self.assertEqual(counts["playlist"], {"one": 1, "two": 1, "paused": 0})

    def test_every_number_equals_what_the_choice_then_lists(self):
        self.library()
        state_store.save_library_songs({1: {"path": str(self.media / "A.flac"), "title": "Song A", "artist": "", "album": "", "added": 1}})
        better_copies.mark(self.config, track_id("C"), self.media / "C.flac", "flac:C.flac")
        better_copies.accept(self.config, self.media / "D.flac", "flac:D.flac")
        chosen = ({}, {"quality": "lossless"}, {"status": "missing,undecided"}, {"playlist": "one"}, {"playlist": "one,two"},
                  {"playlist": "two", "quality": "transcode,lossy", "q": "song"}, {"format": "flac", "library": "unused"}, {"lyrics": "yes", "status": "fine"})
        for scope in chosen:
            counts = self.ask(**scope)["counts"]
            for group in ("status", "quality", "library", "playlist", "format", "lyrics", "cover", "lacks"):
                for value, count in counts[group].items():
                    with self.subTest(scope=scope, group=group, value=value):
                        self.assertEqual(self.ask(**{**scope, group: value})["total"], count)

    def test_a_row_with_two_fitting_files_counts_once(self):
        self.save("one", self.track("A", "A.mp3"))
        self.save("two", self.track("A", "B.mp3"))
        for file in ("A.mp3", "B.mp3"):
            self.details(file, "MP3")
            self.lossy(file)
        counts = self.ask()["counts"]
        self.assertEqual((counts["quality"]["lossy"], counts["format"]), (1, {"MP3": 1}))

    def test_unavailable_reports_take_only_their_own_numbers_away(self):
        self.save("one", self.track("A", "A.flac"), missing=[self.track("M")])
        counts = self.ask()["counts"]
        self.assertEqual((counts["status"]["missing"], counts["quality"]["lossy"], counts["quality"]["lossless"], counts["quality"]["transcode"]), (1, None, None, None))
        self.assertIsNone(counts["status"]["undecided"])
        self.details("A.flac")
        counts = self.ask()["counts"]
        self.assertEqual((counts["quality"]["lossy"], counts["quality"]["lossless"], counts["quality"]["transcode"], counts["status"]["undecided"]), (0, 1, None, 0))

    def test_files_that_were_not_read_yet_are_counted_apart(self):
        self.library()
        report = self.ask(cover="missing")
        self.assertEqual((report["total"], report["unread"]), (0, 5))
        # A track that another choice leaves out anyway isn't unread.
        self.assertEqual(self.ask(cover="missing", quality="lossy")["unread"], 1)
        self.assertEqual(self.ask(cover="missing", status="missing")["unread"], 0)
        self.assertNotIn("unread", self.ask())


class SeveralPlaylistsTest(TrackFilterCase):
    def test_an_own_song_in_two_chosen_playlists_is_listed_once(self):
        self.library()
        state_store.save_library_songs({1: {"path": str(self.media / "O.flac"), "title": "Own O", "artist": "Me", "album": "", "added": 1}})
        for playlist in ("one", "two"):
            code, answer = playlist_additions.change_additions(self.config, playlist, {"action": "add", "songs": [1], "place": "end"})
            self.assertEqual(code, 200, answer)
        report = self.ask(playlist="one,two", library="added")
        self.assertEqual([(row["title"], [playlist["id"] for playlist in row["playlists"]]) for row in report["tracks"]], [("Own O", ["one", "two"])])
        self.assertEqual({"move", "remove"} & set(report["tracks"][0]["actions"]), set())
        self.assertIn("move", self.ask(playlist="one", library="added")["tracks"][0]["actions"])
        self.assertEqual(self.ask(library="added")["counts"]["playlist"], {"one": 1, "two": 1, "paused": 0})

    def test_tracks_of_several_playlists_are_listed_once(self):
        self.library()
        self.save("paused", self.track("P", "P.flac"))
        self.assertEqual(self.letters(playlist="one,two"), "ABCEM")
        report = self.ask(playlist="one,two")
        rows = {row["title"]: row for row in report["tracks"]}
        self.assertEqual([playlist["id"] for playlist in rows["Song B"]["playlists"]], ["one", "two"])
        self.assertEqual(rows["Song B"]["position"], None)
        # The order of one playlist makes no sense for two.
        self.assertEqual(self.titles(playlist="one,two", sort="playlist"), self.titles(playlist="one,two"))
        self.assertEqual(self.titles(playlist="one,one", sort="playlist"), ["Song A", "Song B", "Song M"])

    def test_a_second_playlist_keeps_own_songs_without_a_file(self):
        self.library()
        songs = {number: {"path": str(self.media / f"{letter}.flac"), "title": f"Own {letter}", "artist": "Me", "album": "", "added": 1} for number, letter in ((1, "O"), (2, "P"))}
        state_store.save_library_songs(songs)
        for playlist in ("one", "two"):
            code, answer = playlist_additions.change_additions(self.config, playlist, {"action": "add", "songs": [1, 2], "place": "end"})
            self.assertEqual(code, 200, answer)
        # P left the library, but both playlists keep its place.
        state_store.save_library_songs({1: songs[1]})
        self.assertEqual(self.letters(playlist="one", library="added"), "OP")
        report = self.ask(playlist="one,two", library="added")
        self.assertEqual([(row["title"], [playlist["id"] for playlist in row["playlists"]]) for row in report["tracks"]], [("Own O", ["one", "two"]), ("Own P", ["one", "two"])])
        # A place belongs to one playlist, so nothing can be moved or removed here.
        self.assertFalse(any({"move", "remove"} & set(row["actions"]) or "entry_id" in row for row in report["tracks"]))
        alone = self.rows(playlist="one", library="added")["Own P"]
        self.assertEqual([report["tracks"][1][name] for name in ("file_missing", "files", "status")], [alone[name] for name in ("file_missing", "files", "status")])

    def test_a_report_of_an_incorrect_track_only_offers_the_files_of_the_chosen_playlists(self):
        self.enterContext(patch.object(track_replacements, "MEDIA_DIR", self.media))
        for playlist, file in (("one", "A.flac"), ("two", "B.flac")):
            self.save(playlist, self.track("A", file))
        files = lambda playlists: sorted(path.name for _, path, _ in track_replacements.replacement_copies(self.config, track_id("A"), playlists, include_disabled=True).values())
        self.assertEqual((files("one,paused"), files("one,two"), files("two"), files(None)), (["A.flac"], ["A.flac", "B.flac"], ["B.flac"], ["A.flac", "B.flac"]))

    def test_a_removed_playlist_is_named(self):
        self.assertEqual(track_manager.manager_response(self.config, {"playlist": "one,gone"}), (404, {"error": "Playlist not found", "gone": ["gone"]}))

    def test_rows_only_have_the_files_of_the_chosen_playlists(self):
        self.save("one", self.track("A", "A.flac"))
        self.save("two", self.track("A", "B.flac"))
        self.save("paused", self.track("A", "C.flac"))
        for letter in "ABC":
            self.details(f"{letter}.flac")
            self.flag(f"{letter}.flac")
        files = lambda playlist: [file["library_path"] for file in self.ask(playlist=playlist)["tracks"][0]["files"]]
        self.assertEqual((files("one,two"), files("two"), files("")), (["A.flac", "B.flac"], ["B.flac"], ["A.flac", "B.flac", "C.flac"]))

    def test_an_action_only_changes_the_files_of_the_chosen_playlists(self):
        self.save("one", self.track("A", "A.flac"))
        self.save("two", self.track("A", "B.flac"))
        self.save("paused", self.track("A", "C.flac"))
        for letter in "ABC":
            self.flag(f"{letter}.flac")
        code, report = track_manager.manager_action(self.config, "fine", [f"track:{track_id('A')}"], "one,two")
        self.assertEqual((code, report["done"]), (200, 1))
        self.assertEqual((self.letters(playlist="one", status="fine"), self.letters(playlist="two", status="fine"), self.letters(playlist="paused", status="fine")), ("A", "A", ""))
        for playlist in ("one,../x", "one two", ["one"]):
            self.assertEqual(track_manager.manager_action(self.config, "fine", [f"track:{track_id('A')}"], playlist)[0], 400)

    def test_two_playlists_offer_nothing_that_neither_of_them_offers(self):
        self.library()
        state_store.save_library_songs({number: {"path": str(self.media / f"{letter}.flac"), "title": f"Song {letter}", "artist": "", "album": "", "added": 1}
                                        for number, letter in enumerate("ACDE", 1)})
        single = {}
        for playlist in ("one", "two"):
            for row in self.ask(playlist=playlist)["tracks"]:
                single.setdefault(row["id"], set()).update(row["actions"])
        for row in self.ask(playlist="one,two")["tracks"]:
            self.assertLessEqual(set(row["actions"]), single[row["id"]])


class FilterRuleTest(unittest.TestCase):
    def test_only_known_values_are_read(self):
        self.assertEqual(track_filters.read_choices({"status": "missing,looking,missing", "format": ".flac, Mp3"}), {"status": {"missing", "looking"}, "format": {"FLAC", "MP3"}})
        self.assertEqual(track_filters.read_choices({"status": "", "q": "x"}), {})
        self.assertIsNone(track_filters.read_choices({"status": "other"}))


if __name__ == "__main__":
    unittest.main()
