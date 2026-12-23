import importlib
import sys
import unittest
from pathlib import Path
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
TRACK = {"title": "Omega Rhythm", "artists": ["UPLIFT SPICE"], "album": "Omega", "duration_ms": 240000}
PATH = "UPLIFT SPICE\\Omega Rhythm.flac"


def flac(path, **changes):
    return {"filename": path, "size": 30_000_000, "length": 240, "sampleRate": 44100, "bitDepth": 16, **changes}


def peer(username, *files, free=False, queue=0, speed=1000):
    return {"username": username, "hasFreeUploadSlot": free, "queueLength": queue, "uploadSpeed": speed, "files": list(files)}


class SoulseekMatchTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.match = importlib.import_module("soulseek_match")

    def judge(self, path, title=TRACK["title"], **changes):
        return self.match.judge(flac(path, **changes), {**TRACK, "title": title})

    def names(self, responses, refused=frozenset()):
        picks, only_hires = self.match.choose(responses, TRACK, set(refused))
        return [pick["username"] for pick in picks], only_hires

    def test_names_match_without_spaces_punctuation_or_latin_accents(self):
        for title, name in (("Omega Rhythm", "01 - Omegarhythm"), ("Omegarhythm", "Omega Rhythm"), ("Déjà Vu", "Deja Vu"),
                            ("Don't Stop", "Dont Stop"), ("Song (feat. B)", "Song"), ("Song - 2011 Remaster", "03. Song")):
            with self.subTest(title=title):
                self.assertEqual(self.judge(f"UPLIFT SPICE\\{name}.flac", title), "cd")

    def test_marks_that_change_a_letter_are_kept(self):
        self.assertEqual(self.judge("UPLIFT SPICE\\か.flac", "が"), "different title")
        self.assertEqual(self.judge("UPLIFT SPICE\\が.flac", "が"), "cd")

    def test_a_title_inside_a_longer_word_does_not_match(self):
        self.assertEqual(self.judge("UPLIFT SPICE\\Heart.flac", "Art"), "different title")

    def test_unsuitable_files_say_why(self):
        for path, changes, reason in (
            ("UPLIFT SPICE\\Omega Rhythm.mp3", {}, "not FLAC"),
            ("Someone\\Omega Rhythm.flac", {}, "different artist"),
            ("UPLIFT SPICE\\Omega Rhythm (Live).flac", {}, "different version"),
            ("UPLIFT SPICE [Vinyl]\\Omega Rhythm.flac", {}, "vinyl"),
            ("UPLIFT SPICE\\A1 Omega Rhythm.flac", {}, "vinyl"),
            (PATH, {"length": 250}, "different length"),
            (PATH, {"length": None}, "different length"),
            (PATH, {"bitDepth": None}, "unknown quality"),
            (PATH, {"size": 900_000_000}, "unusual size"),
            (PATH, {"size": 0}, "unusual size"),
            (PATH, {"bitDepth": 24, "sampleRate": 96000, "size": 90_000_000}, "hires"),
            (PATH, {"bitDepth": 24, "sampleRate": 88200}, "hires"),
            (PATH, {"bitDepth": 16, "sampleRate": 48000}, "high"),
            (PATH, {"bitDepth": 24, "sampleRate": 44100}, "high"),
            (PATH, {"bitDepth": 24, "sampleRate": 48000, "size": 70_000_000}, "high"),
        ):
            with self.subTest(path=path, changes=changes):
                self.assertEqual(self.judge(path, **changes), reason)

    def test_version_and_vinyl_words_in_the_real_title_are_allowed(self):
        for title in ("Live Forever", "Vinyl", "Omega Rhythm - Remix", "B1"):
            with self.subTest(title=title):
                self.assertEqual(self.judge(f"UPLIFT SPICE\\{title}.flac", title), "cd")

    def test_words_are_only_excused_where_the_real_name_has_them(self):
        def judge(path, title, artist="Oasis", album="X"):
            return self.match.judge(flac(path), {**TRACK, "title": title, "artists": [artist], "album": album})

        for path, args in (("Oasis\\Live Forever (Live).flac", ("Live Forever",)),
                           ("Oasis\\Live Forever (Live at Knebworth).flac", ("Live Forever",)),
                           ("Oasis\\Song (Demo).flac", ("Song", "Oasis", "Demo Days")),
                           ("Oasis\\2009 Live at Wembley\\03 Wonderwall.flac", ("Wonderwall",)),
                           ("Oasis\\Live at Wembley\\CD 1\\03 Wonderwall.flac", ("Wonderwall",))):
            with self.subTest(path=path):
                self.assertEqual(judge(path, *args), "different version")
        for path, args in (("Live\\Live - Lightning Crashes.flac", ("Lightning Crashes", "Live")),
                           ("Oasis\\Demo Days\\Oasis - Demo Days - 02 - Song.flac", ("Song", "Oasis", "Demo Days")),
                           ("Oasis\\Live at Wembley\\03 Wonderwall.flac", ("Wonderwall", "Oasis", "Live at Wembley")),
                           ("Bad Company\\Bad Company - Bad Company.flac", ("Bad Company", "Bad Company", "Bad Company"))):
            with self.subTest(path=path):
                self.assertEqual(judge(path, *args), "cd")

    def test_a_one_word_title_must_be_the_whole_name(self):
        def judge(path, title, artist, album="X"):
            return self.match.judge(flac(path), {**TRACK, "title": title, "artists": artist, "album": album})

        self.assertEqual(judge("U2\\The Joshua Tree\\09 One Tree Hill.flac", "One", ["U2"]), "different title")
        self.assertEqual(judge("One Republic\\One Republic.flac", "One", ["One Republic"]), "different title")
        for path, title, artist in (("U2\\Achtung Baby\\03 - U2 - One (2011 Remastered).flac", "One", ["U2"]),
                                    ("Rihanna\\Stay (feat. Mikky Ekko).flac", "Stay", ["Rihanna", "Mikky Ekko"]),
                                    ("Aimer\\オメガリズム (Omega Rhythm).flac", "オメガリズム", ["Aimer"])):
            with self.subTest(path=path):
                self.assertEqual(judge(path, title, artist), "cd")

    def test_an_exact_name_comes_before_a_longer_one(self):
        longer, exact = flac("UPLIFT SPICE\\Omega Rhythm Part Two.flac"), flac("UPLIFT SPICE\\03 Omega Rhythm.flac")
        high = flac("UPLIFT SPICE\\04 Omega Rhythm.flac", bitDepth=24)
        self.assertEqual(self.names([peer("longer", longer, free=True), peer("high", high), peer("exact", exact, queue=9)]),
                         (["exact", "high", "longer"], False))

    def test_a_name_without_letters_is_never_searched_or_matched(self):
        self.assertEqual(self.match.search_text({**TRACK, "title": "???"}), "")
        self.assertEqual(self.match.search_text({**TRACK, "artists": []}), "")
        self.assertEqual(self.judge("UPLIFT SPICE\\01.flac", "???"), "different title")

    def test_the_search_uses_the_first_artist_and_the_plain_title(self):
        track = {**TRACK, "title": "Déjà Vu (feat. B)", "artists": ["AC/DC", "B"]}
        self.assertEqual(self.match.search_text(track), "ac dc deja vu")

    def test_picks_prefer_a_free_slot_then_a_short_queue_then_speed(self):
        responses = [peer("fast", flac(PATH), queue=5, speed=9000), peer("free", flac(PATH), flac("UPLIFT SPICE\\2\\Omega Rhythm.flac"), free=True),
                     peer("short", flac(PATH), queue=1), peer("long", flac(PATH), queue=9)]
        self.assertEqual(self.names(responses), (["free", "short", "fast"], False))

    def test_cd_quality_comes_first_even_from_a_slower_peer(self):
        high = peer("high", flac(PATH, bitDepth=24, sampleRate=48000), free=True)
        self.assertEqual(self.names([high, peer("cd", flac(PATH), queue=50)]), (["cd", "high"], False))
        [pick], _ = self.match.choose([high], TRACK, set())
        self.assertEqual((pick["username"], pick["quality"], pick["filename"], pick["size"]), ("high", "high", PATH, 30_000_000))

    def test_refused_files_are_left_out_and_hires_only_is_reported(self):
        key = self.match.source_key("cd", PATH)
        self.assertRegex(key, r"^slskd:[a-f0-9]{64}$")
        self.assertEqual(self.names([peer("cd", flac(PATH))], {key}), ([], False))
        self.assertEqual(self.names([peer("hires", flac(PATH, bitDepth=24, sampleRate=96000))]), ([], True))
        self.assertEqual(self.names([]), ([], False))

    def test_the_original_name_is_the_last_folder_and_the_file(self):
        for filename, shown in (("@@abc\\music\\Aquarium\\Радио Африка\\Track.flac", "Радио Африка / Track.flac"),
                                ("@@abc\\Track.flac", "Track.flac"), ("Track.flac", "Track.flac"),
                                ("Album/01\u202e\n Track.flac", "Album / 01 Track.flac")):
            with self.subTest(filename=filename):
                self.assertEqual(self.match.original_name(filename), shown)
        self.assertEqual(self.match.original_name("Peer_One\\Track.flac", "peer_one"), "Track.flac")
        self.assertEqual(self.match.original_name("Album\\Track [ripped by Peer_One].flac", "peer_one"), "Album")
        self.assertEqual(len(self.match.original_name("a" * 900 + ".flac")), 300)

    def test_malformed_results_are_ignored(self):
        broken = [None, {}, {"username": "a", "files": None}, {"username": "b", "files": [None, {"filename": 3}]},
                  peer("c", flac(PATH, length="x")), peer("", flac(PATH))]
        self.assertEqual(self.names([*broken, peer("ok", flac(PATH))]), (["ok"], False))


if __name__ == "__main__":
    unittest.main()
