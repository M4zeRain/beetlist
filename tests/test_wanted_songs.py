"""Songs that someone chose from a search and that BeetList looks for, outside every playlist."""

import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import failure_backoff
import own_music_match
import playlist_config
import song_search
import state_store
import wanted_songs


NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
SEARCH, WEEK = "a" * 32, timedelta(days=7)
SONG = {"id": "spotify:0VR6D8voTii804KGuO3nQR", "title": "Song", "artist": "Artist", "artists": ["Artist"], "album": "Album", "albumartist": "Artist",
        "year": 2009, "track": 3, "disc": 1, "length": 200.0, "cover": None, "note": "", "fits": True, "same_length": False}
OTHER = {**SONG, "id": "musicbrainz:868917b2-5cd4-44d0-ac7d-7dec64c4775a", "title": "Other", "length": None}


class WantedCase(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.requests = root / "requests"
        self.requests.mkdir()
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests)}))
        self.enterContext(patch.object(state_store, "STATE_DIR", root / "state"))
        self.clock = [NOW]
        for module in (failure_backoff, wanted_songs):
            self.enterContext(patch.object(module, "now_utc", side_effect=lambda: self.clock[0]))
        self.answer(SONG, OTHER)

    def answer(self, *songs):
        song_search.answers().mkdir(parents=True, exist_ok=True)
        state_store._write_json(song_search.answer_file(SEARCH), {
            "done": True, "more": [], "parts": [{"service": "spotify", "name": "Spotify", "songs": list(songs), "problem": None}]})

    def start(self, number=0, **more):
        return wanted_songs.start_song({"search": SEARCH, "part": 0, "number": number, **more})

    def wanted(self, number=0, **more):
        status, song = self.start(number, **more)
        self.assertEqual(status, 202, song)
        wanted_songs.take_requests()
        return song["id"]


class WantedSongTests(WantedCase):
    def test_a_chosen_result_is_looked_for_with_its_own_details(self):
        name = self.wanted(playlist="something")
        [song] = wanted_songs.load_songs()
        self.assertEqual({key: song[key] for key in ("id", "song", "title", "artist", "album", "length", "playlist", "step")}, {
            "id": name, "song": SONG["id"], "title": "Song", "artist": "Artist", "album": "Album", "length": 200.0,
            "playlist": "something", "step": "waiting"})
        self.assertEqual(wanted_songs.due_songs(WEEK), [name])

    def test_the_song_stays_known_after_its_search_is_deleted(self):
        name = self.wanted()
        song_search.answer_file(SEARCH).unlink()
        wanted_songs.take_requests()
        self.assertEqual([(song["id"], song["title"]) for song in wanted_songs.load_songs()], [(name, "Song")])

    def test_a_search_that_is_gone_before_the_monitor_looks_is_reported(self):
        self.start()
        song_search.answer_file(SEARCH).unlink()
        wanted_songs.take_requests()
        [song] = wanted_songs.load_songs()
        self.assertEqual((song["step"], song["problem"], wanted_songs.due_songs(WEEK)), ("failed", "gone", []))

    def test_own_names_need_no_search(self):
        status, _ = wanted_songs.start_song({"names": {"title": " Dragon  Hunters ", "artist": "The Cure", "album": "", "length": None}})
        self.assertEqual(status, 202)
        wanted_songs.take_requests()
        [song] = wanted_songs.load_songs()
        self.assertEqual((song["song"], song["title"], song["artist"], song["length"]), (None, "Dragon Hunters", "The Cure", None))

    def test_a_song_is_only_looked_for_once(self):
        name = self.wanted()
        self.assertEqual(self.start()[1]["id"], name)
        names = {"title": "Song", "artist": "Artist", "album": "", "length": None}
        first, second = (wanted_songs.start_song({"names": names})[1]["id"] for _ in range(2))
        self.assertEqual(first, second)
        self.assertEqual(len(wanted_songs.load_songs()), 2)

    def test_invalid_requests_are_refused(self):
        names = {"title": "Song", "artist": "Artist", "album": "", "length": None}
        for body in (None, [], {}, {"search": "../x", "part": 0, "number": 0}, {"search": SEARCH, "part": 0, "number": True},
                     {"search": SEARCH, "part": -1, "number": 0}, {"search": SEARCH, "part": 0, "number": 2},
                     {"search": SEARCH, "part": 0, "number": 0, "playlist": 3}, {"names": {**names, "title": ""}},
                     {"names": {**names, "artist": "\u200e"}}, {"names": {**names, "length": -1}}, {"names": {**names, "length": float("nan")}},
                     {"names": {**names, "album": "x" * 501}}, {"names": {"title": "Song"}}):
            with self.subTest(body=body):
                self.assertIn(wanted_songs.start_song(body)[0], (400, 404))
        self.assertEqual(list(self.requests.iterdir()), [])

    def test_there_is_a_limit(self):
        with patch.object(wanted_songs, "MAX_WANTED", 1):
            self.start()
            self.assertEqual(self.start(1)[0], 429)

    def test_a_cancelled_song_is_forgotten(self):
        name = self.wanted()
        self.assertEqual(wanted_songs.cancel_song(name)[0], 200)
        self.assertEqual((wanted_songs.load_songs(), wanted_songs.due_songs(WEEK)), ([], []))
        wanted_songs.finish_round(name, [{"provider": "slskd", "outcome": "no_search_match"}], WEEK)
        wanted_songs.take_requests()
        self.assertEqual(list(wanted_songs.folder().iterdir()), [])
        self.assertEqual(wanted_songs.cancel_song("../x")[0], 404)

    def test_a_round_without_a_file_waits_longer_each_time(self):
        name, outcomes = self.wanted(), [{"provider": "slskd", "outcome": "no_search_match"}]
        for hours in (0.5, 1, 2):
            wanted_songs.finish_round(name, outcomes, WEEK)
            [song] = wanted_songs.load_songs()
            wait = timedelta(hours=hours)
            self.assertEqual((song["outcomes"], song["next_try"]), (outcomes, (self.clock[0] + wait).isoformat()))
            self.clock[0] += wait - timedelta(seconds=1)
            self.assertEqual(wanted_songs.due_songs(WEEK), [])
            self.clock[0] += timedelta(seconds=1)
            self.assertEqual(wanted_songs.due_songs(WEEK), [name])

    def test_a_shorter_limit_applies_to_a_song_that_waits_already(self):
        name = self.wanted()
        for _ in range(9):
            wanted_songs.finish_round(name, [], WEEK)
        self.clock[0] += timedelta(days=1)
        self.assertEqual((wanted_songs.due_songs(WEEK), wanted_songs.due_songs(timedelta(days=1))), ([], [name]))

    def test_try_again_skips_one_wait(self):
        name = self.wanted()
        wanted_songs.finish_round(name, [], WEEK)
        self.clock[0] += timedelta(seconds=1)
        self.assertFalse(wanted_songs.load_songs()[0]["asked_again"])
        self.assertEqual(wanted_songs.try_again(name)[0], 202)
        self.assertTrue(wanted_songs.load_songs()[0]["asked_again"])
        self.assertEqual(wanted_songs.due_songs(WEEK), [name])
        self.clock[0] += timedelta(seconds=1)
        wanted_songs.finish_round(name, [], WEEK)
        self.assertEqual(wanted_songs.due_songs(WEEK), [])
        self.assertEqual(wanted_songs.try_again("b" * 32)[0], 404)

    def test_songs_that_someone_asked_for_again_come_first(self):
        first = self.wanted()
        self.clock[0] += timedelta(seconds=1)
        second = self.wanted(1)
        self.assertEqual(wanted_songs.due_songs(WEEK), [first, second])
        self.clock[0] += timedelta(seconds=1)
        wanted_songs.try_again(second)
        self.assertEqual(wanted_songs.due_songs(WEEK), [second, first])

    def test_damaged_files_hold_up_nothing(self):
        name = self.wanted()
        (self.requests / f"wanted-song-{'c' * 32}.json").write_text("{")
        (self.requests / f"wanted-song-{'d' * 32}.json").write_text(json.dumps({"names": 1}))
        with self.assertLogs(wanted_songs.LOG, "WARNING"):
            wanted_songs.take_requests()
        self.assertEqual([song["id"] for song in wanted_songs.load_songs()], [name])
        (wanted_songs.folder() / f"{name}.json").write_text("[")
        wanted_songs.take_requests()
        self.assertEqual(wanted_songs.due_songs(WEEK), [name])


class KnownSongTests(WantedCase):
    """Results say which songs are in the library or on a list already, so that nobody downloads them twice."""

    def setUp(self):
        super().setUp()
        root = self.requests.parent
        self.media = root / "media"
        yaml = root / "playlists.yaml"
        yaml.write_text("playlists: [{name: Road trip, playlist_id: road, m3u_name: road.m3u8}]")
        self.config = root / "settings.sqlite3"
        playlist_config.import_playlist_settings(yaml, self.config)
        self.enterContext(patch.object(own_music_match, "MEDIA_DIR", self.media))

    def library(self, title="Song", artist="Artist", seconds=200):
        path = str(self.media / f"{artist}/{title}.flac")
        state_store.save_library_songs({1: {"path": path, "title": title, "artist": artist, "album": "Album", "added": 1}})
        state_store.save_track_file_report({path: {"format": "FLAC", "library_path": f"{artist}/{title}.flac", "size_bytes": 5, "lyrics": [],
                                                   "metadata": {"codec": "FLAC", "duration_seconds": seconds, "tags": {}}}})
        return path

    def playlist(self, track_id, title="Song", path=None, seconds=200):
        track = {"spotify_track_id": track_id, "title": title, "artists": ["Artist"], "album": "Album", "isrc": None, "duration_ms": seconds * 1000}
        state_store.save_playlist_state("road", {"name": "Road", "tracks": [track], "resolved": [{**track, "path": path}] if path else [],
                                                 "missing": [] if path else [track], "local_tracks": [], "m3u_path": "x"})

    def known(self):
        status, answer = wanted_songs.known_results(self.config, SEARCH)
        self.assertEqual(status, 200)
        return [song["known"] for song in answer["parts"][0]["songs"]]

    def test_a_song_in_the_library(self):
        self.library()
        self.assertEqual(self.known(), [{"state": "library", "title": "Song", "artist": "Artist", "path": "Artist/Song.flac", "track_id": None, "playlists": []}, None])

    def test_a_song_of_another_length_or_version_is_not_known(self):
        self.library(seconds=260)
        self.assertEqual(self.known(), [None, None])
        self.library("Song (Live)")
        self.assertEqual(self.known(), [None, None])

    def test_a_track_that_a_playlist_misses(self):
        self.playlist("1" * 22)
        self.assertEqual(self.known()[0], {"state": "missing", "title": "Song", "artist": "Artist", "path": None, "track_id": "1" * 22, "playlists": ["Road"]})

    def test_a_track_that_no_playlist_downloads_can_be_looked_for(self):
        self.playlist("1" * 22)
        self.assertEqual(self.known()[0]["state"], "missing")
        with patch.dict(os.environ, {"BEETLIST_LIBRARY_ONLY": "1"}):
            self.assertIsNone(self.known()[0])
        for change in ("library_only: true", "enabled: false"):
            with self.subTest(change=change):
                yaml = self.requests.parent / "other.yaml"
                yaml.write_text(f"playlists: [{{name: Road trip, playlist_id: road, m3u_name: road.m3u8, {change}}}]")
                self.config = yaml
                self.assertIsNone(self.known()[0])

    def test_the_same_track_is_known_whatever_it_is_called_now(self):
        path = self.library("Renamed", "Someone")
        self.playlist(SONG["id"].partition(":")[2], "Renamed", path, 300)
        self.assertEqual((self.known()[0]["state"], self.known()[0]["path"]), ("library", "Someone/Renamed.flac"))

    def test_a_song_that_is_looked_for_already(self):
        name = self.wanted()
        self.assertEqual(self.known(), [{"state": "wanted", "id": name}, None])
        self.library()
        self.assertEqual(self.known()[0]["state"], "library")

    def test_a_search_without_an_answer_stays_as_it_is(self):
        self.assertEqual(wanted_songs.known_results(self.config, "c" * 32)[0], 404)


if __name__ == "__main__":
    unittest.main()
