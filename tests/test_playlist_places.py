from pathlib import Path
import random
import sys
import unittest
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
with patch.object(sys, "path", [str(APP_DIR), *sys.path]):
    from playlist_places import arranged, settle


def songs(*identifiers):
    return [{"spotify_track_id": identifier, "title": f"Title {identifier}", "artists": ["Artist"], "album": "Album"} for identifier in identifiers]


def chosen(name, after, source, *, change=1, occurrence=None, **more):
    """What the dashboard saves for a song after that one."""
    if after == "end":
        return {"id": name, "beets_id": 1, "after": None, "occurrence": 1, "change": change, **more}
    if after == "start":
        return {"id": name, "beets_id": 1, "after": "", "occurrence": 1, "position": 0, "change": change, **more}
    identifiers = [song["spotify_track_id"] for song in source]
    positions = [number for number, identifier in enumerate(identifiers, 1) if identifier == after]
    occurrence = occurrence or 1
    return {"id": name, "beets_id": 1, "after": after, "occurrence": occurrence, "position": positions[occurrence - 1], "change": change, **more}


def version(source, places):
    """BeetList's version of the playlist as text, with the operator's songs in capitals."""
    return "".join(place["id"] if position is None else source[position - 1]["spotify_track_id"] for position, place in arranged(source, places))


class PlaylistPlacesTests(unittest.TestCase):
    def after_change(self, entries, before, after):
        before, after = songs(*before), songs(*after)
        places = settle(entries, [], before, before)
        return version(after, settle(entries, places, before, after))

    def test_a_song_follows_the_song_before_it(self):
        before = "abcdef"
        entry = [chosen("X", "d", songs(*before))]
        for name, after, expected in (
            ("nothing changed", "abcdef", "abcdXef"),
            ("earlier songs removed", "cdef", "cdXef"),
            ("earlier songs added", "zyabcdef", "zyabcdXef"),
            ("the song before it removed", "abcef", "abcXef"),
            ("more songs before it removed", "aef", "aXef"),
            ("the song before it moved to the end", "abcefd", "abcefdX"),
            ("the song before it moved to the start", "dabcef", "dXabcef"),
            ("a new song right after it", "abcdzef", "abcdXzef"),
            ("every earlier song removed", "ef", "Xef"),
            ("everything removed", "", "X"),
            ("everything replaced", "uvw", "Xuvw"),
        ):
            with self.subTest(name):
                self.assertEqual(self.after_change(entry, before, after), expected)

    def test_a_song_stays_with_the_copy_that_was_chosen(self):
        first = [chosen("X", "a", songs(*"abcad"), occurrence=1)]
        second = [chosen("X", "a", songs(*"abcad"), occurrence=2)]
        self.assertEqual(self.after_change(second, "abcad", "bcad"), "bcaXd")
        self.assertEqual(self.after_change(first, "abcad", "abcd"), "aXbcd")
        self.assertEqual(self.after_change(second, "abcad", "abcd"), "abcXd")

    def test_songs_at_the_start_and_the_end_stay_there(self):
        source = songs(*"abc")
        entries = [chosen("X", "start", source), chosen("Y", "end", source, change=2)]
        self.assertEqual(self.after_change(entries, "abc", "zabcy"), "XzabcyY")
        self.assertEqual(self.after_change(entries, "abc", ""), "XY")

    def test_a_song_after_the_last_one_is_not_at_the_end(self):
        self.assertEqual(self.after_change([chosen("X", "c", songs(*"abc"))], "abc", "abcd"), "abcXd")

    def test_a_song_that_lost_the_one_before_it_does_not_jump_back(self):
        entries = [chosen("X", "b", songs(*"abc"))]
        lists = [songs(*names) for names in ("abc", "ac", "acb", "zacb")]
        places = settle(entries, [], lists[0], lists[0])
        for before, after in zip(lists, lists[1:]):
            places = settle(entries, places, before, after)
        self.assertEqual(version(lists[-1], places), "zaXcb")

    def test_several_songs_in_one_place_keep_their_order(self):
        source = songs(*"abc")
        entries = [chosen("X", "b", source), chosen("Y", "b", source, change=2, after_entry="X"), chosen("Z", "b", source, change=3, after_entry="X")]
        self.assertEqual(self.after_change(entries, "abc", "abc"), "abXZYc")
        self.assertEqual(self.after_change(entries, "abc", "ac"), "aXZYc")

    def test_songs_that_come_together_keep_their_order(self):
        source = songs(*"abcd")
        entries = [chosen("X", "c", source), chosen("Y", "b", source, change=2)]
        self.assertEqual(self.after_change(entries, "abcd", "ad"), "aYXd")

    def test_a_new_song_goes_directly_after_the_chosen_one(self):
        source = songs(*"abc")
        entries = [chosen("X", "b", source), chosen("Y", "b", source, change=2), chosen("Z", "start", source, change=3),
                   chosen("U", "start", source, change=4), chosen("V", "end", source, change=5), chosen("W", "end", source, change=6)]
        self.assertEqual(self.after_change(entries, "abc", "abc"), "UZabYXcVW")

    def test_a_new_choice_replaces_the_saved_place(self):
        source = songs(*"abcd")
        first, other = chosen("X", "a", source), chosen("Y", "c", source, change=2)
        places = settle([first, other], [], source, source)
        moved = settle([chosen("X", "c", source, change=3, after_entry="Y"), other], places, source, source)
        self.assertEqual(version(source, moved), "abcYXd")
        self.assertEqual(settle([other], moved, source, source), [{"id": "Y", "change": 2, "position": 3}])

    def test_a_choice_made_before_a_change_moves_with_it(self):
        before, after = songs(*"abcd"), songs(*"ad")
        self.assertEqual(version(after, settle([chosen("X", "c", before)], [], before, after)), "aXd")

    def test_entries_from_before_the_dashboard_keep_working(self):
        source = songs(*"abca")
        entries = [{"id": "X", "beets_id": 1, "after": "a", "occurrence": 2}, {"id": "Y", "beets_id": 1, "after": "a", "occurrence": 2},
                   {"id": "S", "beets_id": 1, "after": "", "occurrence": 1}, {"id": "E", "beets_id": 1, "after": None, "occurrence": 1},
                   {"id": "G", "beets_id": 1, "after": "gone", "occurrence": 1}]
        places = settle(entries, [], source, source)
        self.assertEqual(version(source, places), "SabcaXYEG")
        self.assertEqual(settle(entries, places, source, source), places)

    def test_a_lost_place_is_found_again_from_the_choice(self):
        source = songs(*"abcd")
        entry = chosen("X", "c", source)
        for name, after, expected in (("moved", "zzabcd", "zzabcXd"), ("gone", "zzabd", "zzaXbd"), ("shorter", "z", "zX")):
            with self.subTest(name):
                after = songs(*after)
                self.assertEqual(version(after, settle([entry], [], after, after)), expected)

    def test_a_damaged_place_is_chosen_again(self):
        source = songs(*"abc")
        entry = chosen("X", "b", source)
        for saved in ([{"id": "X", "change": 1, "position": 9}], [{"id": "X", "change": 1, "position": "2"}], [{"id": "X"}], ["X"], "X", None,
                      [{"id": "X", "change": 1, "position": True}], [{"id": "X", "change": 1, "position": 1}] * 2):
            with self.subTest(saved=saved):
                self.assertIn(version(source, settle([entry], saved, source, source)), ("abXc", "aXbc"))

    def test_a_song_without_an_id_can_be_the_one_before(self):
        source = songs("a", None, "b")
        entry = {"id": "X", "beets_id": 1, "after": None, "occurrence": 1, "position": 2, "change": 1}
        self.assertEqual([place["position"] for place in settle([entry], [], source, songs("z", "a", None, "b"))], [3])

    def test_no_song_is_ever_lost_or_doubled(self):
        chance = random.Random(17)
        for _ in range(400):
            before = [chance.choice("abcdefgh") for _ in range(chance.randrange(12))]
            entries, source = [], songs(*before)
            for number in range(chance.randrange(6)):
                after = chance.choice(["start", "end", *before])
                more = {"after_entry": chance.choice(entries)["id"]} if entries and chance.random() < 0.3 else {}
                occurrence = chance.randrange(before.count(after)) + 1 if after in before else None
                entries.append(chosen(f"{number}", after, source, change=number + 1, occurrence=occurrence, **more))
            places = settle(entries, [], source, source)
            for _ in range(5):
                after = [name for name in before if chance.random() < 0.8]
                for _ in range(chance.randrange(3)):
                    after.insert(chance.randrange(len(after) + 1), chance.choice("abcdefghij"))
                if chance.random() < 0.3:
                    chance.shuffle(after)
                places = settle(entries, places, songs(*before), songs(*after))
                shown = version(songs(*after), places)
                self.assertEqual("".join(name for name in shown if name.isalpha()), "".join(after))
                self.assertEqual(sorted(name for name in shown if name.isdigit()), sorted(entry["id"] for entry in entries))
                before = after

    def test_a_long_playlist_is_quick(self):
        import time

        before = [f"song-{number}" for number in range(5000)]
        after = before[400:3000] + ["new"] * 50 + before[3100:] + before[:200]
        source = songs(*before)
        entries = [chosen(f"X{number}", f"song-{number * 40}", source, change=number + 1) for number in range(100)]
        started = time.perf_counter()
        places = settle(entries, settle(entries, [], source, source), source, songs(*after))
        self.assertLess(time.perf_counter() - started, 3)
        self.assertEqual(len(places), 100)


if __name__ == "__main__":
    unittest.main()
