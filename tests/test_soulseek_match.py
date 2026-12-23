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

    def test_malformed_results_are_ignored(self):
        broken = [None, {}, {"username": "a", "files": None}, {"username": "b", "files": [None, {"filename": 3}]},
                  peer("c", flac(PATH, length="x")), peer("", flac(PATH))]
        self.assertEqual(self.names([*broken, peer("ok", flac(PATH))]), (["ok"], False))


if __name__ == "__main__":
    unittest.main()
