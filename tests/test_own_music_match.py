import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import own_music_match
import playlist_config
import state_store


FIRST, SECOND, THIRD = "1" * 22, "2" * 22, "3" * 22


class MatchTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.media, self.requests = root / "media", root / "requests"
        self.requests.mkdir()
        yaml = root / "playlists.yaml"
        yaml.write_text("playlists: [{name: Road trip, playlist_id: road, m3u_name: road.m3u8}, "
                        "{name: Old, playlist_id: old, m3u_name: old.m3u8, enabled: false}]")
        self.config = root / "settings.sqlite3"
        playlist_config.import_playlist_settings(yaml, self.config)
        self.enterContext(patch.object(state_store, "STATE_DIR", root / "state"))
        self.enterContext(patch.object(own_music_match, "MEDIA_DIR", self.media))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests)}))
        self.songs, self.files = {}, {}

    def track(self, track_id=FIRST, title="Song", artists=("Artist",), seconds=200, isrc=None, album="Album"):
        return {"spotify_track_id": track_id, "title": title, "artists": list(artists), "album": album, "isrc": isrc,
                "duration_ms": seconds * 1000}

    def library(self, name, title="Song", artist="Artist", codec="MP3", seconds=200, isrc=None):
        path = str(self.media / name)
        self.songs[len(self.songs) + 1] = {"path": path, "title": title, "artist": artist, "album": "Album", "added": 1}
        self.files[path] = {"format": Path(name).suffix[1:].upper(), "library_path": name, "size_bytes": 5000, "lyrics": [], "metadata": {
            "codec": codec, "duration_seconds": seconds, "sample_rate_hz": 44100, "tags": {"isrc": isrc} if isrc else {}}}
        state_store.save_library_songs(self.songs)
        state_store.save_track_file_report(self.files)
        return path

    def playlist(self, *tracks, found=(), name="road", own=()):
        state_store.save_playlist_state(name, {
            "name": name.title(), "tracks": list(tracks), "resolved": [{**track, "path": path} for track, path in found],
            "missing": [track for track in tracks if all(track != known for known, _ in found)],
            "local_tracks": [{"id": "x", "beets_id": 1, "path": path, "title": "x"} for path in own], "m3u_path": "x"})

    def song(self, **values):
        return {"id": 1, "title": "Song", "artist": "Artist", "album": "Album", "isrc": None, "length": 201.0, "format": "FLAC",
                "lossless": True, "problem": None, "digest": None, **values}

    def propose(self, **values):
        return own_music_match.Catalog(self.config).propose(self.song(**values))

    def test_a_missing_track_is_matched_by_names_and_length(self):
        self.playlist(self.track())
        found = self.propose()
        [track] = found["tracks"]
        self.assertEqual((track["track_id"], track["clear"], track["playlists"]), (FIRST, True, ["Road"]))
        self.assertEqual((found["current"], found["choice"]), ([], None))

    def test_a_file_for_a_certain_track_is_ticked_for_it(self):
        self.playlist(self.track(), self.track(SECOND, title="Other", artists=("Someone",)), self.track(THIRD, title="Third"))
        catalog = own_music_match.Catalog(self.config)
        found = catalog.propose(self.song(), wanted=SECOND)
        self.assertEqual(sorted(found["chosen"]), [FIRST, SECOND])
        self.assertEqual({track["track_id"]: (track["clear"], track["wanted"]) for track in found["tracks"]}, {FIRST: (True, False), SECOND: (False, True)})
        # The user can take the tick away, and set it again.
        found = catalog.propose(self.song(), [FIRST], wanted=SECOND)
        self.assertEqual((found["chosen"], len(found["tracks"])), ([FIRST], 2))
        self.assertEqual(len(catalog.propose(self.song(), wanted="1" + "9" * 21)["tracks"]), 1)

    def test_a_file_for_a_certain_track_replaces_its_file(self):
        path = self.library("Someone/Other.flac", title="Other", artist="Someone", codec="FLAC")
        other = self.track(SECOND, title="Other", artists=("Someone",))
        self.playlist(other, found=[(other, path)])
        catalog = own_music_match.Catalog(self.config)
        found = catalog.propose(self.song(), wanted=SECOND)
        self.assertEqual(([file["path"] for file in found["current"]], found["choice"]), ([path], "use"))
        self.assertEqual(catalog.propose(self.song(same_audio=[path]), wanted=SECOND)["choice"], "skip")
        self.assertEqual(catalog.propose(self.song(), [], wanted=SECOND)["choice"], None)
        # A better file is only given up if the user says so.
        found = catalog.propose(self.song(lossless=False), wanted=SECOND)
        self.assertEqual((found["choice"], found["warnings"]), (None, ["lossy"]))

    def test_a_file_for_a_certain_track_does_not_replace_the_file_of_another(self):
        path = self.library("Artist/Song.flac", codec="FLAC")
        self.playlist(self.track(), self.track(SECOND, title="Other", artists=("Someone",)), found=[(self.track(), path)])
        found = own_music_match.Catalog(self.config).propose(self.song(), wanted=SECOND)
        self.assertEqual(([file["path"] for file in found["current"]], found["choice"]), ([path], None))

    def test_only_the_same_recording_is_a_clear_match(self):
        for values, clear in (({"length": 204.5}, False), ({"title": "Song (Live)"}, None), ({"title": "Song (feat. Guest)"}, True),
                              ({"title": "SONG", "artist": "artist"}, True), ({"artist": "Someone Else"}, None),
                              ({"artist": "Artist & Guest"}, True), ({"artist": "Artist, Guest"}, True),
                              ({"title": "Song - 2011 Remaster"}, False), ({"title": "Anything", "isrc": "CODE"}, True)):
            with self.subTest(values):
                self.playlist(self.track(isrc="CODE"))
                found = self.propose(**values)
                self.assertEqual([track["clear"] for track in found["tracks"]], [] if clear is None else [clear])

    def test_names_in_other_scripts_match(self):
        self.playlist(self.track(title="Žemė", artists=["Капитан Африка"]))
        self.assertEqual([track["clear"] for track in self.propose(title="žemė", artist="капитан африка")["tracks"]], [True])

    def test_a_better_file_is_suggested_and_a_worse_one_is_your_choice(self):
        path = self.library("old.mp3")
        self.playlist(self.track(), found=[(self.track(), path)])
        found = self.propose()
        [current] = found["current"]
        self.assertEqual((current["library_path"], current["format"], current["lossless"], current["playlists"], current["size"]),
                         ("old.mp3", "MP3", False, ["Road"], 5000))
        self.assertEqual((found["choice"], found["warnings"]), ("use", []))
        self.assertEqual(self.propose(format="MP3", lossless=False)["choice"], None)
        path = self.library("better.flac", codec="FLAC")
        self.playlist(self.track(), found=[(self.track(), path)])
        self.assertEqual(self.propose()["choice"], None)
        worse = self.propose(format="MP3", lossless=False)
        self.assertEqual((worse["choice"], worse["warnings"]), (None, ["lossy"]))

    def test_a_reported_file_should_be_replaced(self):
        path = self.library("wrong.flac", codec="FLAC", seconds=260)
        self.playlist(self.track(), found=[(self.track(), path)])
        copy = own_music_match.library_copy_id(Path(path))
        state_store._write_json(self.requests / f"replacement-{copy}.json", {"track_id": FIRST, "status": "queued"})
        found = self.propose()
        self.assertEqual((found["choice"], found["current"][0]["reported"], found["warnings"]), ("use", True, ["length"]))

    def test_songs_outside_the_playlists_count_too(self):
        self.library("loose.flac", codec="FLAC")
        self.library("live.flac", title="Song (Live)", codec="FLAC")
        found = self.propose()
        self.assertEqual([row["library_path"] for row in found["current"]], ["loose.flac"])
        self.assertEqual((found["tracks"], found["choice"]), ([], None))

    def test_the_same_audio_needs_no_second_copy(self):
        path = self.library("same.flac", codec="FLAC")
        self.playlist(self.track(), found=[(self.track(), path)])
        found = self.propose(same_audio=[path])
        self.assertEqual((found["choice"], found["current"][0]["same"]), ("skip", True))

    def test_everyone_who_uses_the_old_file_is_named(self):
        path = self.library("shared.mp3")
        other = self.track(SECOND, title="Another name")
        self.playlist(self.track(), other, found=[(self.track(), path), (other, path)])
        self.playlist(self.track(THIRD, title="Third"), found=[(self.track(THIRD, title="Third"), path)], name="old", own=[path])
        [current] = self.propose()["current"]
        self.assertEqual(current["playlists"], ["Road", "Old"])
        self.assertEqual(sorted(current["track_ids"]), [FIRST, SECOND, THIRD])

    def test_a_decision_says_what_happens(self):
        path = self.library("old.mp3")
        self.playlist(self.track(), self.track(SECOND, title="Second"), found=[(self.track(), path)])
        catalog = own_music_match.Catalog(self.config)
        song = self.song()
        self.assertEqual(catalog.plan(song, {"tracks": [FIRST], "choice": "use"}),
                         {"track_ids": [FIRST], "replaces": [path], "declined": []})
        self.assertEqual(catalog.plan(song, {"tracks": [FIRST], "choice": "both"}),
                         {"track_ids": [], "replaces": [], "declined": [FIRST]})
        # The user can point it at another track that has no file. The first one keeps its file.
        self.assertEqual(catalog.plan(song, {"tracks": [SECOND], "choice": "both"}),
                         {"track_ids": [SECOND], "replaces": [], "declined": [FIRST]})
        self.assertIsNone(catalog.plan(song, {"tracks": [FIRST], "choice": "skip"}))
        with self.assertRaisesRegex(ValueError, "choose"):
            catalog.plan(song, {"tracks": [FIRST], "choice": None})
        with self.assertRaisesRegex(ValueError, "playlist"):
            catalog.plan(song, {"tracks": [THIRD], "choice": "use"})

    def test_a_song_with_almost_the_same_name_is_offered(self):
        near = self.library("near.m4a", title="The Dragon Hunter Song (HD).mp3", codec="AAC", seconds=190)
        video = self.library("video.m4a", title="The Dragon Hunter Song (Official Video) [Remastered in 4K]", codec="AAC", seconds=195)
        length = self.library("length.mp3", title="The Dragon Hunters Song", seconds=120)
        for name, values in {"other": {"title": "Taking Off"}, "artist": {"title": "The Dragon Hunters Song", "artist": "Someone"},
                             "number": {"title": "The Dragon Hunters Song 2"}}.items():
            self.library(name + ".mp3", **values)
        used = self.library("used.mp3", title="The Dragon Hunter Song")
        self.playlist(self.track(title="Quite another name"), found=[(self.track(title="Quite another name"), used)])
        song = self.song(title="The Dragon Hunters Song")
        found = own_music_match.Catalog(self.config).propose(song)
        self.assertEqual((found["current"], found["choice"]), ([], None))
        # Songs of a playlist track are offered with that track.
        self.assertEqual({file["path"]: file["chosen"] for file in found["files"]}, {near: False, video: False, length: False})

    def test_a_chosen_library_song_is_replaced(self):
        path = self.library("old.m4a", title="Some name", artist="Uploader", codec="AAC")
        catalog, song = own_music_match.Catalog(self.config), self.song()
        self.assertEqual(catalog.propose(song)["files"], [])
        found = catalog.propose(song, [], files=[path])
        self.assertEqual(([file["path"] for file in found["current"]], found["choice"]), ([path], "use"))
        self.assertEqual([(file["path"], file["chosen"]) for file in found["files"]], [(path, True)])
        decision = {"tracks": [], "files": [path], "choice": "use"}
        self.assertEqual(catalog.plan(song, decision), {"track_ids": [], "replaces": [path], "declined": []})
        self.assertEqual(catalog.plan(song, {**decision, "choice": "both"})["replaces"], [])
        with self.assertRaisesRegex(ValueError, "choose"):
            catalog.plan(song, {**decision, "choice": None})
        with self.assertRaisesRegex(ValueError, "library"):
            catalog.plan(song, {**decision, "files": [str(self.media / "gone.mp3")]})

    def test_the_metadata_of_the_library_song_is_shown(self):
        path = self.library("old.mp3")
        self.files[path]["metadata"]["tags"] = {"title": "Song", "albumartist": "Various", "year": 2005, "track": 20, "isrc": "X", "genre": "Pop"}
        state_store.save_track_file_report(self.files)
        [current] = self.propose()["current"]
        self.assertEqual(current["tags"], {"title": "Song", "albumartist": "Various", "year": 2005, "track": 20})
        # A file that was not read yet has the names that beets knows.
        state_store.save_track_file_report({})
        self.assertEqual(self.propose()["current"][0]["tags"], {"title": "Song", "artist": "Artist", "album": "Album"})

    def test_a_chosen_better_file_is_not_replaced_without_a_decision(self):
        path = self.library("old.flac", title="Some name", codec="FLAC")
        lossy = self.song(lossless=False, format="MP3")
        found = own_music_match.Catalog(self.config).propose(lossy, [], files=[path])
        self.assertEqual((found["choice"], found["warnings"]), (None, ["lossy"]))

    def test_an_unticked_track_stays_missing(self):
        self.playlist(self.track())
        catalog = own_music_match.Catalog(self.config)
        self.assertEqual(catalog.plan(self.song(), {"tracks": [], "choice": None}), {"track_ids": [], "replaces": [], "declined": [FIRST]})
        self.assertEqual(catalog.plan(self.song(), {"tracks": [FIRST], "choice": None}), {"track_ids": [FIRST], "replaces": [], "declined": []})

    def test_every_track_of_a_replaced_file_moves_to_the_new_one(self):
        path = self.library("shared.mp3")
        other = self.track(SECOND, title="Another name")
        self.playlist(self.track(), other, found=[(self.track(), path), (other, path)])
        self.assertEqual(own_music_match.Catalog(self.config).plan(self.song(), {"tracks": [FIRST], "choice": "use"}),
                         {"track_ids": [FIRST, SECOND], "replaces": [path], "declined": []})

    def test_damaged_details_do_not_hide_the_matches(self):
        self.library("old.mp3")
        self.playlist(self.track(), {"title": None}, found=[(self.track(), str(self.media / "old.mp3"))])
        (state_store.STATE_DIR / ".track-files.json").write_text("{")
        [current] = self.propose()["current"]
        self.assertEqual((current["format"], current["lossless"], current["length"]), ("MP3", False, None))


if __name__ == "__main__":
    unittest.main()
