import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import state_store
import track_names
from playlist_config import import_playlist_settings
from soulseek_match import search_text
from track_replacements import library_copy_id


TRACK_ID, OTHER_ID = "1" * 22, "2" * 22
TRACK = {"spotify_track_id": TRACK_ID, "title": "オメガリズム", "artists": ["アップリフトスパイス", "Guest"], "duration_ms": 60000}


class TrackNameTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.yaml, self.config = self.root / "playlists.yaml", self.root / "settings.sqlite3"
        self.yaml.write_text("playlists: [{name: One, playlist_id: one, m3u_name: One.m3u8}]")
        import_playlist_settings(self.yaml, self.config)

    def save(self, title="", artist="", track=TRACK):
        track_names.save_names(self.config, track, title=title, artist=artist)

    def load(self, track=TRACK):
        return track_names.load_names(self.config, track)

    def searches(self, track=TRACK):
        return [(row["title"], row["artists"][0], row["kind"]) for row in track_names.search_names(track, self.load(track))]

    def test_saves_changes_and_clears(self):
        self.assertEqual(self.load(), {"title": None, "artist": None})
        self.save(" Omega  Rhythm ", "Uplift Spice")
        self.assertEqual(self.load(), {"title": "Omega Rhythm", "artist": "Uplift Spice"})
        self.save("Omegarhythm", "")
        self.assertEqual(self.load(), {"title": "Omegarhythm", "artist": None})
        self.save()
        self.assertEqual(self.load(), {"title": None, "artist": None})

    def test_an_artist_name_applies_to_every_track_by_the_artist(self):
        self.save("Omega Rhythm", "Uplift Spice")
        other = {**TRACK, "spotify_track_id": OTHER_ID, "title": "Other"}
        self.assertEqual(self.load(other), {"title": None, "artist": "Uplift Spice"})
        self.assertEqual(self.load({**other, "artists": ["Guest"]}), {"title": None, "artist": None})

    def test_refuses_unusable_names(self):
        for title in ("x" * 201, "?!", 5, None, "a\0b"):
            with self.subTest(title=title), self.assertRaises((TypeError, ValueError)):
                self.save(title, "Uplift Spice")
        self.assertEqual(self.load(), {"title": None, "artist": None})
        with self.assertRaisesRegex(ValueError, "settings database"):
            track_names.save_names(self.yaml, TRACK, title="A", artist="")
        self.assertEqual(track_names.load_names(self.yaml, TRACK), {"title": None, "artist": None})

    def test_invisible_characters_are_left_out(self):
        self.save("\u200eOmega Rhythm\u200f", "\ufeffUplift Spice")
        self.assertEqual(self.load(), {"title": "Omega Rhythm", "artist": "Uplift Spice"})

    def test_an_added_title_keeps_the_version_of_the_spotify_title(self):
        for title, added, versions, text in (
            ("Название (Remix)", "Nazvanie Song", ["remix"], "band nazvanie song remix"),
            ("Song Title - Live at Wembley", "Song Titel", ["live"], "band song titel live"),
            ("Название (Remix)", "Nazvanie Remix", [], "band nazvanie remix"),
            ("Название", "Nazvanie", [], "band nazvanie"),
        ):
            with self.subTest(title=title, added=added):
                track = {**TRACK, "title": title, "artists": ["Band"]}
                spotify, row = track_names.search_names(track, {"title": added, "artist": None})
                self.assertEqual((row.get("versions", []), search_text(row)), (versions, text))
                self.assertNotIn("versions", spotify)

    def test_spotify_goes_first_and_no_search_repeats(self):
        spotify = ("オメガリズム", "アップリフトスパイス", "spotify")
        self.assertEqual(self.searches(), [spotify])
        self.save("Omega Rhythm")
        self.assertEqual(self.searches(), [spotify, ("Omega Rhythm", "アップリフトスパイス", "added")])
        self.save("Omega Rhythm", "Uplift Spice")
        self.assertEqual(self.searches(), [
            spotify, ("Omega Rhythm", "Uplift Spice", "added"), ("Omega Rhythm", "アップリフトスパイス", "added"),
            ("オメガリズム", "Uplift Spice", "added")])
        english = {**TRACK, "spotify_track_id": OTHER_ID, "title": "Déjà Vu", "artists": ["Someone"]}
        self.save("deja vu", "SOMEONE", english)
        self.assertEqual(self.searches(english), [("Déjà Vu", "Someone", "spotify")])

    def test_a_name_without_letters_can_get_one(self):
        track = {**TRACK, "title": "???", "artists": ["!!!"]}
        self.assertEqual(self.searches(track), [])
        self.save("Questions", "Chk Chk Chk", track)
        self.assertEqual(self.searches(track), [("Questions", "Chk Chk Chk", "added")])

    def test_finds_the_saved_track_of_a_library_copy(self):
        path = self.root / "media" / "track.opus"
        with patch.object(state_store, "STATE_DIR", self.root / "state"):
            state_store.save_playlist_state("one", {"resolved": [{**TRACK, "path": str(path)}]})
            self.assertEqual(track_names.saved_track(self.config, TRACK_ID, library_copy_id(path))["title"], TRACK["title"])
            self.assertIsNone(track_names.saved_track(self.config, OTHER_ID, library_copy_id(path)))
            self.assertIsNone(track_names.saved_track(self.config, TRACK_ID, "0" * 64))


if __name__ == "__main__":
    unittest.main()
