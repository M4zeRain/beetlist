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
        picks, _ = self.match.choose(responses, TRACK, set(refused))
        return [pick["username"] for pick in picks]

    def test_names_match_without_spaces_punctuation_or_latin_accents(self):
        for title, name in (("Omega Rhythm", "01 - Omegarhythm"), ("Omegarhythm", "Omega Rhythm"), ("Déjà Vu", "Deja Vu"),
                            ("Don't Stop", "Dont Stop"), ("Song (feat. B)", "Song"), ("Song - 2011 Remaster", "03. Song")):
            with self.subTest(title=title):
                self.assertEqual(self.judge(f"UPLIFT SPICE\\{name}.flac", title), "cd")

    def test_a_version_that_the_title_leaves_out_is_still_required(self):
        for version, title, name, result in (
            ("remix", "Nazvanie Song", "Nazvanie Song (Remix)", "cd"), ("remix", "Nazvanie Song", "Nazvanie Song", "different version"),
            ("remix", "Nazvanie", "Nazvanie Drugoe (Remix)", "different title"),
            ("remix", "Nazvanie", "Nazvanie (Remix)", "cd"), ("remix", "Nazvanie", "Nazvanie", "different version"),
            ("live", "Song Titel", "Song Titel (Live at Wembley)", "cd"), ("live", "Song Titel", "Song Titel (Live Remix)", "different version"),
        ):
            with self.subTest(name=name, version=version):
                track = {**TRACK, "title": title, "versions": [version]}
                self.assertEqual(self.match.judge(flac(f"UPLIFT SPICE\\{name}.flac"), track), result)
        live = {**TRACK, "title": "Song Titel", "versions": ["live"]}
        self.assertEqual(self.match.judge(flac("UPLIFT SPICE\\Live 1999\\Song Titel (Live).flac"), live), "cd")

    def test_words_that_start_with_and_are_not_taken_for_and(self):
        for artist, folder in (("Tom & Andy", "Tom & Andy"), ("Tom & Andy", "Tom Andy"), ("Tom & Andy", "TomAndy"),
                               ("Tom Andy", "Tom and Andy"), ("Now And", "Now And")):
            with self.subTest(artist=artist, folder=folder):
                track = {**TRACK, "artists": [artist], "title": "Song"}
                self.assertEqual(self.match.judge(flac(f"{folder}\\Song.flac"), track), "cd")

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

    def test_a_one_word_title_can_come_from_another_album(self):
        def judge(path, title="Arrow", artist="Band"):
            return self.match.judge(flac(path), {**TRACK, "title": title, "artists": [artist], "album": "First Album"})

        for path in ("Band\\Greatest Hits (2005) [FLAC]\\Band - Greatest Hits - 03 - Arrow.flac",
                     "Band - 2005 - Greatest Hits\\CD1\\Greatest Hits - Arrow.flac", "Band\\Arrow EP\\Arrow EP - 01 Arrow.flac",
                     "Band\\Other Album\\03 Arrow.flac"):
            with self.subTest(path=path):
                self.assertEqual(judge(path), "cd")
        for path in ("Band\\Broken Arrow\\01 Broken Arrow.flac", "Band\\Broken Arrow\\Band - Broken Arrow - 02 - Other.flac",
                     "Band\\Greatest Hits\\03 Broken Arrow.flac"):
            with self.subTest(path=path):
                self.assertEqual(judge(path), "different title")
        self.assertEqual(judge("Band\\The Remix EP\\Band - The Remix EP - Arrow.flac"), "different version")

    def test_an_album_in_the_name_is_found_in_folders_with_an_edition_or_format(self):
        track = {**TRACK, "title": "Arrow", "artists": ["Band"], "album": "First Album"}
        for folder in ("Greatest Hits (2005) [16bit-44.1kHz]", "Greatest Hits (Deluxe Edition)", "2005 - Greatest Hits [WEB FLAC]",
                       "Band - Greatest Hits [EAC-FLAC]", "Greatest Hits (Remastered 2010) (Japan)"):
            with self.subTest(folder):
                self.assertEqual(self.match.judge(flac(f"Band\\{folder}\\Band - Greatest Hits - 03 - Arrow.flac"), track), "cd")

    def test_an_edition_after_the_right_album_is_no_reason_to_prefer_another_one(self):
        track = {**TRACK, "title": "Some Song", "artists": ["Band"], "album": "Right"}
        deluxe = flac("Band\\Right\\Band - Right (Deluxe Edition) - 01 - Some Song.flac")
        picks, _ = self.match.choose([peer("other", flac("Band\\Hits\\Some Song.flac"), free=True), peer("right", deluxe, queue=9)], track, set())
        self.assertEqual([pick["username"] for pick in picks], ["right", "other"])

    def test_other_lengths_are_only_for_reviewed_files_and_come_last(self):
        near, far = peer("near", flac(PATH, length=245), free=True), peer("far", flac(PATH, length=247), free=True)
        exact = peer("exact", flac("UPLIFT SPICE\\Hits\\Omega Rhythm.flac"), queue=9)
        self.assertEqual(self.names([near, far, exact]), ["exact"])
        picks, reasons = self.match.choose([near, far, exact], TRACK, set(), other_lengths=True)
        self.assertEqual([pick["username"] for pick in picks], ["exact", "near"])
        self.assertEqual(reasons, {"different length": 1})

    def test_the_folder_does_not_supply_the_rest_of_another_title(self):
        for path, title in (("Band\\Broken\\03 Broken Heart.flac", "Heart"), ("Band\\Broken (2005)\\Band - Broken Heart.flac", "Heart"),
                            ("Band\\Unplugged\\Layla (Unplugged).flac", "Layla"),
                            ("Band\\BBC Sessions\\Layla - BBC Sessions.flac", "Layla")):
            with self.subTest(path):
                track = {**TRACK, "title": title, "artists": ["Band"], "album": "First Album"}
                self.assertEqual(self.match.judge(flac(path), track), "different title")
        track = {**TRACK, "title": "All Apologies", "artists": ["Band"], "album": "First Album"}
        plain, unplugged = flac("Band\\All Apologies.flac"), flac("Band\\Unplugged\\All Apologies (Unplugged).flac")
        picks, _ = self.match.choose([peer("unplugged", unplugged, free=True), peer("plain", plain, queue=9)], track, set())
        self.assertEqual([pick["username"] for pick in picks], ["plain", "unplugged"])

    def test_the_right_album_is_told_apart_from_the_artist_and_the_track_number(self):
        def right(path, artist, album, title="Some Song"):
            track = {**TRACK, "title": title, "artists": [artist], "album": album}
            return self.match.is_right_album(path, path.rsplit("/", 1)[-1], track)

        for path, artist, album in (("Weezer/Weezer/04 Some Song", "Weezer", "Weezer"), ("Weezer - Weezer/04 Some Song", "Weezer", "Weezer"),
                                    ("Weezer/1994 - Weezer/04 Some Song", "Weezer", "Weezer"), ("Ten Years After/1969 - Ten/1 Some Song", "Ten Years After", "Ten"),
                                    ("Rock/Weezer - Weezer - Some Song", "Weezer", "Weezer (Blue Album)"),
                                    ("Adele/21/11 Some Song", "Adele", "21"), ("Adele/21/CD1/11 Some Song", "Adele", "21"),
                                    ("Adele - 21 (2011)/11 Some Song", "Adele", "21"), ("Music/Boston - Boston Live/01 Some Song", "Boston", "Boston Live"),
                                    ("Boston/1976 - Boston Live/01 Some Song", "Boston", "Boston Live")):
            with self.subTest(path):
                self.assertTrue(right(path, artist, album))
        for path, artist, album in (("Weezer/04 Some Song", "Weezer", "Weezer"), ("Weezer - Greatest Hits/04 Some Song", "Weezer", "Weezer"),
                                    ("Weezer/Weezer - Greatest Hits/Weezer - Some Song", "Weezer", "Weezer"),
                                    ("Weezer/1994 - Blue Album/04 Some Song", "Weezer", "Weezer (Blue Album)"),
                                    ("Adele/Greatest Hits/21 - Some Song", "Adele", "21"), ("Ten Years After/Hits/01 Some Song", "Ten Years After", "Ten")):
            with self.subTest(path):
                self.assertFalse(right(path, artist, album))

    def test_the_right_album_comes_first_and_another_one_still_counts(self):
        other, right = flac("UPLIFT SPICE\\Best Of\\03 Omega Rhythm.flac"), flac("UPLIFT SPICE\\2010 - Omega\\03 Omega Rhythm.flac")
        named = flac("Music\\UPLIFT SPICE - Omega - Omega Rhythm.flac", bitDepth=24)
        self.assertEqual(self.names([peer("other", other, free=True), peer("named", named), peer("right", right, queue=9)]),
                         ["right", "named", "other"])
        self.assertEqual(self.names([peer("other", other)]), ["other"])

    def test_an_exact_name_comes_before_a_longer_one(self):
        longer, exact = flac("UPLIFT SPICE\\Omega Rhythm Part Two.flac"), flac("UPLIFT SPICE\\03 Omega Rhythm.flac")
        high = flac("UPLIFT SPICE\\04 Omega Rhythm.flac", bitDepth=24)
        self.assertEqual(self.names([peer("longer", longer, free=True), peer("high", high), peer("exact", exact, queue=9)]),
                         ["exact", "high", "longer"])

    def test_a_name_without_letters_is_never_searched_or_matched(self):
        self.assertEqual(self.match.search_text({**TRACK, "title": "???"}), "")
        self.assertEqual(self.match.search_text({**TRACK, "artists": []}), "")
        self.assertEqual(self.judge("UPLIFT SPICE\\01.flac", "???"), "different title")

    def test_the_search_uses_the_first_artist_and_the_plain_title(self):
        track = {**TRACK, "title": "Déjà Vu (feat. B)", "artists": ["AC/DC", "B"]}
        self.assertEqual(self.match.search_text(track), "ac dc deja vu")

    def test_a_search_can_leave_out_the_artist(self):
        track = {**TRACK, "title": "Hello", "artists": ["Adele"]}
        for by, album, text in (("title", "25", "hello"), ("album", "25", "hello 25"), ("album", "808s & Heartbreak (Deluxe)", "hello 808s heartbreak"),
                                ("album", "Hello", "hello"), ("album", "Adele 25", "hello"), ("album", None, "hello")):
            with self.subTest(by=by, album=album):
                self.assertEqual(self.match.search_text({**track, "album": album, "by": by}), text)
        self.assertEqual(self.match.search_text({**track, "artists": [], "by": "title"}), "")

    def test_people_who_name_the_artist_are_counted_once(self):
        named = flac("Music\\Uplift Spice\\01.flac")
        responses = [peer("a", named, named), peer("b", flac("Music\\Uplifting\\01.flac")), peer("c", {"filename": None}), None, {"files": 3}]
        self.assertEqual(self.match.naming_artist(responses, TRACK), 1)

    def test_only_files_that_the_artist_search_would_find_count(self):
        for artist, folder, counts in (("AC/DC", "ACDC", 0), ("AC/DC", "AC-DC", 1), ("OneRepublic", "One Republic", 0), ("Destiny's Child", "Destiny's Child", 0),
                                       ("Destiny's Child", "Destinys Child", 1), ("Simon & Garfunkel", "Simon and Garfunkel", 1), ("Beyoncé", "Beyonce", 1)):
            with self.subTest(artist=artist, folder=folder):
                self.assertEqual(self.match.naming_artist([peer("a", flac(f"Music\\{folder}\\01.flac"))], {**TRACK, "artists": [artist]}), counts)

    def test_a_title_of_one_letter_has_no_search_of_its_own(self):
        self.assertEqual(self.match.search_text({**TRACK, "title": "7", "artists": ["Prince"], "by": "title"}), "")

    def test_picks_prefer_a_free_slot_then_a_short_queue_then_speed(self):
        responses = [peer("fast", flac(PATH), queue=5, speed=9000), peer("free", flac(PATH), flac("UPLIFT SPICE\\2\\Omega Rhythm.flac"), free=True),
                     peer("short", flac(PATH), queue=1), peer("long", flac(PATH), queue=9)]
        self.assertEqual(self.names(responses), ["free", "short", "fast"])

    def test_cd_quality_comes_first_even_from_a_slower_peer(self):
        high = peer("high", flac(PATH, bitDepth=24, sampleRate=48000), free=True)
        self.assertEqual(self.names([high, peer("cd", flac(PATH), queue=50)]), ["cd", "high"])
        [pick], _ = self.match.choose([high], TRACK, set())
        self.assertEqual((pick["username"], pick["quality"], pick["filename"], pick["size"]), ("high", "high", PATH, 30_000_000))

    def test_refused_files_are_left_out_and_reasons_are_counted(self):
        key = self.match.source_key("cd", PATH)
        self.assertRegex(key, r"^slskd:[a-f0-9]{64}$")
        self.assertEqual(self.match.choose([peer("cd", flac(PATH))], TRACK, {key}), ([], {"refused before": 1}))
        self.assertEqual(self.match.choose([], TRACK, set()), ([], {}))
        responses = [peer("one", flac(PATH, length=250), flac(PATH, length=100), flac("UPLIFT SPICE\\Omega Rhythm.mp3")),
                     peer("two", flac("UPLIFT SPICE [Vinyl]\\Omega Rhythm.flac"), flac(PATH, bitDepth=24, sampleRate=96000)),
                     None, {"files": [flac(PATH)]}, peer("three", None, {"filename": 5})]
        self.assertEqual(self.match.choose(responses, TRACK, set()),
                         ([], {"different length": 2, "not FLAC": 1, "vinyl": 1, "hires": 1}))

    def test_files_that_are_not_audio_are_not_counted(self):
        folder = [flac(f"UPLIFT SPICE\\Omega Rhythm{ending}") for ending in (".txt", ".lrc", ".jpg", ".zip", ".frag", "")]
        self.assertEqual(self.match.choose([peer("one", *folder)], TRACK, set()), ([], {}))
        lossy = [flac(f"UPLIFT SPICE\\Omega Rhythm{ending}") for ending in (".MP3", ".m4a", ".wav", ".wma")]
        self.assertEqual(self.match.choose([peer("one", *lossy)], TRACK, set()), ([], {"not FLAC": 4}))

    def test_and_is_optional_inside_a_name(self):
        for title, name in (("Wait & See", "01 Wait and See"), ("Wait and See", "Wait & See"), ("Wait & See", "Wait See"),
                            ("Wait ＆ See", "Wait and See"), ("And One", "And One"), ("Sand & Sea", "UPLIFT SPICE - Sand and Sea")):
            with self.subTest(title=title, name=name):
                self.assertEqual(self.judge(f"UPLIFT SPICE\\{name}.flac", title), "cd")
        self.assertEqual(self.judge("UPLIFT SPICE\\One.flac", "And One"), "different title")
        self.assertEqual(self.judge("UPLIFT SPICE\\Wait and Then See.flac", "Wait & See"), "different title")
        duo = {**TRACK, "artists": ["Simon & Garfunkel"]}
        self.assertEqual(self.match.judge(flac("Simon and Garfunkel\\Omega Rhythm.flac"), duo), "cd")

    def test_the_search_leaves_out_and(self):
        for artist, title, text in (("Simon & Garfunkel", "Wait and See", "simon garfunkel wait see"), ("X", "Wait & See", "x wait see"),
                                    ("And One", "And", "and one and")):
            with self.subTest(title=title):
                self.assertEqual(self.match.search_text({**TRACK, "artists": [artist], "title": title}), text)

    def test_the_original_name_is_the_last_folder_and_the_file(self):
        for filename, shown in (("@@abc\\music\\Aquarium\\Радио Африка\\Track.flac", "Радио Африка / Track.flac"),
                                ("@@abc\\Track.flac", "Track.flac"), ("Track.flac", "Track.flac"),
                                ("Album/01\u202e\n Track.flac", "Album / 01 Track.flac")):
            with self.subTest(filename=filename):
                self.assertEqual(self.match.original_name(filename), shown)
        self.assertEqual(self.match.original_name("Peer_One\\Track.flac", "peer_one"), "Track.flac")
        self.assertEqual(self.match.original_name("Album\\Track [ripped by Peer_One].flac", "peer_one"), "Album")
        self.assertEqual(len(self.match.original_name("a" * 900 + ".flac")), 300)

    def test_only_the_tracks_own_words_make_a_plain_name(self):
        track = {"title": "Track", "artists": ["The Artist", "Guest"], "album": "The Album", "duration_ms": 240000}
        for title, name, plain in (
            ("Track", "Track", True), ("Track", "01 - Track", True), ("Track", "The Artist - The Album - 03 - Track", True),
            ("Track", "CD1 04 Artist - Track", True), ("Track", "Track (feat. Guest)", True), ("Track", "Track (2011 Remaster)", True),
            ("Track", "Track - The Artist", True), ("22", "05 22", True), ("7 rings", "7 rings", True), ("Track 2", "03 Track 2", True),
            ("Track (Live)", "Track (Live)", True), ("Track - 2011 Remaster", "Track", True),
            ("Track", "Track 2", False), ("Track", "03 Track 2 - The Artist", False), ("Track", "Track (2)", False),
            ("Track", "Track (Off Vocal)", False), ("Track", "Track (Single Version)", False), ("Track", "Other", False),
            ("Live Forever", "Live Forever (Live)", False), ("Track", "Track (Live Remaster)", False),
            ("夜に駆ける", "夜に駆ける", True), ("夜に駆ける", "01 夜に駆ける - The Artist", True), ("夜に駆ける", "夜に駆ける (Inst.)", False),
        ):
            with self.subTest(title=title, name=name):
                self.assertIs(self.match.is_plain(name, {**track, "title": title}), plain)
        self.assertTrue(self.match.has_plain_name("Artist\\Other Album (1999)\\The Artist - Other Album - 03 - Track.flac", track))

    def test_a_track_without_a_length_gets_the_one_that_most_files_have(self):
        unknown = {**TRACK, "duration_ms": None}
        responses = [peer("long", flac(PATH, length=600), free=True), peer("one", flac(PATH)), peer("two", flac(PATH, length=242)),
                     peer("live", flac("UPLIFT SPICE\\Omega Rhythm (Live).flac", length=600)), peer("bad", flac(PATH, length=None))]
        picks, reasons = self.match.choose(responses, unknown, set())
        self.assertEqual(([pick["username"] for pick in picks], reasons), (["one", "two"], {"different length": 2, "different version": 1}))
        self.assertEqual([pick["username"] for pick in self.match.choose(responses[:1], unknown, set())[0]], ["long"])
        self.assertEqual(self.match.choose([], unknown, set()), ([], {}))
        self.assertIsNone(self.match.shared_length([]))

    def test_malformed_results_are_ignored(self):
        broken = [None, {}, {"username": "a", "files": None}, {"username": "b", "files": [None, {"filename": 3}]},
                  peer("c", flac(PATH, length="x")), peer("", flac(PATH))]
        self.assertEqual(self.names([*broken, peer("ok", flac(PATH))]), ["ok"])


if __name__ == "__main__":
    unittest.main()
