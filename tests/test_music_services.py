import re
import sys
import unittest
from pathlib import Path


APP_DIR = Path(__file__).resolve().parents[1] / "app"
sys.path.insert(0, str(APP_DIR))

import music_services
from music_service_case import MADE_UP, with_made_up_service


PLAYLIST, SONG = "37i9dQZF1DXcBWIGoYBM5M", "4uLU6hMCjMI75M1A2tKUQC"


class SpotifyTests(unittest.TestCase):
    def test_links_and_ids_of_playlists_are_recognized(self):
        for source in (PLAYLIST, f" {PLAYLIST} ", f"spotify:playlist:{PLAYLIST}", f"https://open.spotify.com/playlist/{PLAYLIST}?si=abc",
                       f"https://open.spotify.com/intl-de/playlist/{PLAYLIST}/"):
            with self.subTest(source=source):
                service, identifier = music_services.find_playlist(source)
                self.assertEqual((service.key, identifier), ("spotify", PLAYLIST))

    def test_other_links_are_refused_with_what_is_possible(self):
        for source in ("", None, 5, "short", f"https://open.spotify.com/track/{SONG}", f"http://open.spotify.com/playlist/{PLAYLIST}",
                       f"https://example.com/playlist/{PLAYLIST}", "https://[broken", f"https://open.spotify.com/playlist/{PLAYLIST}x"):
            with self.subTest(source=source), self.assertRaisesRegex(ValueError, "^Enter a Spotify playlist link or ID.$"):
                music_services.find_playlist(source)

    def test_ids_keep_their_form_and_lead_to_the_song(self):
        spotify = music_services.SERVICES["spotify"]
        self.assertEqual(spotify.saved_id(SONG), SONG)
        self.assertEqual(music_services.song_link(SONG), f"https://open.spotify.com/track/{SONG}")
        self.assertEqual(music_services.of_song(SONG), spotify)
        self.assertTrue(spotify.lossless)

    def test_a_playlist_without_a_service_is_from_spotify(self):
        self.assertEqual(music_services.of_playlist({"playlist_id": PLAYLIST}).key, "spotify")
        self.assertEqual(music_services.playlist_link("spotify", PLAYLIST), f"https://open.spotify.com/playlist/{PLAYLIST}")

    def test_a_service_that_this_version_does_not_know_stays_apart(self):
        # After a rollback, a playlist can name one. It must not be taken for one from Spotify.
        for name in ("other", "", None, 7, ["spotify"]):
            with self.subTest(name=name):
                service = music_services.of_playlist({"playlist_id": PLAYLIST, "service": name})
                self.assertEqual((service.key, service.lossless, service.playlist_link(PLAYLIST)), (None, False, None))

    def test_songs_of_a_service_that_this_version_does_not_know_stay_apart(self):
        # Spotify's IDs are 128-bit numbers, so none starts with more than 7.
        for saved in ("t" + "0" * 20 + "a", "8" + "0" * 21, "Z" * 22):
            with self.subTest(saved=saved):
                service = music_services.of_song(saved)
                self.assertEqual((service.key, service.lossless, music_services.song_link(saved)), (None, False, None))
        for saved in ("0" * 22, "7n42nS8oMTNXSzCjJGnmi7", "7" + "z" * 21, "", None):
            with self.subTest(saved=saved):
                self.assertEqual(music_services.of_song(saved).key, "spotify")

    def test_every_service_has_a_letter_that_no_other_id_starts_with(self):
        letters = [service.letter for service in (*music_services.SERVICES.values(), MADE_UP) if service.key != "spotify"]
        self.assertEqual(len(set(letters)), len(letters))
        # Spotify's IDs start with a digit, and those of the songs that someone asked for with a digit or a letter up to f.
        self.assertRegex("".join(letters), r"^[g-zA-Z]+$")


class OtherServiceTests(unittest.TestCase):
    def setUp(self):
        with_made_up_service(self)

    def test_every_id_can_be_read_back(self):
        longest = "_" * music_services.LONGEST_OWN_ID
        for own in ("XZXLFaGcy4Y", "-_-", "a", "0", "00", "A0", "---------", "ZZZZZZZZZZZ", longest, "z" * music_services.LONGEST_OWN_ID):
            with self.subTest(own=own):
                saved = MADE_UP.saved_id(own)
                self.assertRegex(saved, r"^[A-Za-z0-9]{22}$")
                self.assertTrue(saved.startswith(MADE_UP.letter))
                self.assertEqual(MADE_UP.own_id(saved), own)
                self.assertEqual(music_services.of_song(saved), MADE_UP)
                self.assertEqual(music_services.song_link(saved), f"https://tunes.example/song/{own}")

    def test_different_ids_stay_different(self):
        owns = ["a", "-a", "a-", "_a", "0a", "00a", "A", "aa"]
        self.assertEqual(len({MADE_UP.saved_id(own) for own in owns}), len(owns))

    def test_ids_that_do_not_fit_are_refused(self):
        for own in ("", "a b", "ä", "x" * (music_services.LONGEST_OWN_ID + 1), None, 5):
            with self.subTest(own=own), self.assertRaises(ValueError):
                MADE_UP.saved_id(own)

    def test_a_damaged_id_has_no_link(self):
        for saved in (MADE_UP.letter + "z" * 21, MADE_UP.letter + "0" * 21, MADE_UP.letter + "0" * 20, None, 5, ""):
            with self.subTest(saved=saved):
                self.assertIsNone(music_services.song_link(saved))

    def test_the_service_is_recognized_by_the_link(self):
        service, identifier = music_services.find_playlist("https://tunes.example/list/PL-1_x")
        self.assertEqual((service, identifier), (MADE_UP, "PL-1_x"))
        # An ID alone still means Spotify.
        self.assertEqual(music_services.find_playlist(PLAYLIST)[0].key, "spotify")
        with self.assertRaisesRegex(ValueError, "^Enter the link of a playlist on Spotify or Made-up Tunes, or a Spotify ID.$"):
            music_services.find_playlist("https://example.com/")

    def test_covers_come_from_the_known_services_only(self):
        from playlist_artwork import spotify_artwork_url

        for url in ("https://i.scdn.co/image/1", "https://pictures.tunes.example/1.jpg"):
            self.assertEqual(spotify_artwork_url(url), url)
        for url in ("https://tunes.example.evil/1", "https://notscdn.co/1", "http://i.scdn.co/1"):
            self.assertIsNone(spotify_artwork_url(url))


class PlaceTests(unittest.TestCase):
    """What belongs to one service is written down in one place, so that another one can be added without a search."""
    # What only talks to Spotify itself, and the downloader, which runs without the other files of BeetList.
    SPOTIFY_FILES = {"music_services.py", "spotify_api.py", "spotify_auth.py", "spotify_search.py", "spotify_playlists.py", "spotify_settings.py",
                     "mornye_download.py"}

    @staticmethod
    def sources():
        for path in sorted(APP_DIR.rglob("*.py")):
            if not path.name.startswith("test"):
                yield path, path.read_text(encoding="utf-8")

    def test_addresses_of_spotify_are_in_its_own_files(self):
        found = {path.name for path, text in self.sources() if re.search(r"spotify\\?\.com|scdn\\?\.co|spotifycdn", text)}
        self.assertEqual(found - self.SPOTIFY_FILES, set())

    def test_the_form_of_a_song_id_is_written_once(self):
        found = {path.name for path, text in self.sources() if "{22}" in text}
        self.assertEqual(found, {"music_services.py", "mornye_download.py"})

    def test_only_its_own_files_load_the_module_of_spotify(self):
        found = {path.name for path, text in self.sources() if re.search(r"(?:from|import) spotify_api|\"spotify_api\"", text)}
        self.assertEqual(found - self.SPOTIFY_FILES, set())


if __name__ == "__main__":
    unittest.main()
