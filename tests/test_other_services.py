"""A playlist from a made-up service goes the whole way. Its songs have short IDs with - and _, and no albums, ISRCs or, once, artists."""

import importlib
import json
import os
import sqlite3
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

import test_playlist_reconciliation as reconciliation
from music_service_case import MADE_UP, with_made_up_service


def song(own, title, artist="Artist", **values):
    return {"spotify_track_id": MADE_UP.saved_id(own), "title": title, "artists": [artist] if artist else [], "album": "", "isrc": None, "duration_ms": 200_000,
            "date": "", "year": "", "track_number": None, "disc_number": None, **values}


class OtherServiceTests(unittest.TestCase):
    def setUp(self):
        reconciliation.PlaylistReconciliationTests.setUp(self)
        load = importlib.import_module
        self.services, self.config_module, self.monitor = load("playlist_services"), load("playlist_config"), load("monitor")
        self.songs = [song("XZXLFaGcy-Y", "First"), song("_-", "Second"), song("a", "Third", artist=None)]
        self.version = "v1"
        with_made_up_service(self, {
            "load_settings": lambda: None,
            "check": lambda playlist_id: {"snapshot_id": self.version},
            "details": lambda playlist_id: {"id": playlist_id, "name": "My list", "snapshot_id": self.version, "total": len(self.songs)},
            "songs": lambda playlist_id: list(self.songs),
        })
        root = self.playlist_dir.parent
        self.media, self.config, self.requests = root / "media", root / "settings.sqlite3", root / "requests"
        self.media.mkdir()
        self.requests.mkdir()
        self.config_module._write_playlist_settings([], self.config)
        with closing(sqlite3.connect(root / "library.db")) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, album TEXT, added REAL)")
        self.enterContext(patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(root / "library.db"), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests)}))

    def add_playlist(self, **choices):
        return self.config_module.register_playlist(self.config, {"source": "https://tunes.example/list/PL_-1", "export_name": "Mine", **choices}, self.playlist_dir)

    def has_file(self, track, *, by="id"):
        path = self.media / f"{track['title']}.flac"
        path.touch()
        item = {"path": str(path), "title": track["title"], "artist": "Artist", "album": "An album", "artists": ["Artist"]}
        if by == "id":
            # The index keeps IDs as `normalize` writes them.
            self.library["by_spotify_track_id"][track["spotify_track_id"].casefold()] = [item]
        else:
            self.library["by_artist_title"][("artist" if track["artists"] else "", track["title"].casefold())] = [item]
        return path

    def check(self):
        return self.monitor.poll_once(self.config, snapshot_only=True)

    def saved(self):
        return self.state.load_playlist_state("PL_-1")

    def titles(self, name):
        return [track["title"] for track in self.saved()[name]]

    def test_a_playlist_goes_the_whole_way(self):
        self.assertEqual(self.add_playlist(), "PL_-1")
        [playlist] = self.config_module.load_playlists(self.config)
        self.assertEqual((playlist["service"], playlist["playlist_id"]), ("tunes", "PL_-1"))

        # Check and match. The names are enough for a song that no file has the ID of.
        first = self.has_file(self.songs[0])
        self.has_file(self.songs[1], by="names")
        self.assertTrue(self.check())
        self.assertEqual((self.titles("resolved"), self.titles("missing")), (["First", "Second"], ["Third"]))
        self.assertEqual(self.saved()["name"], "My list")
        self.assertEqual((self.playlist_dir / "Mine.m3u8").read_text().splitlines()[2:],
                         ["# Source playlist ID: PL_-1", "# Source playlist URL: https://tunes.example/list/PL_-1", "../media/First.flac", "../media/Second.flac"])

        # The dashboard names the service and links to it.
        status = importlib.import_module("status_api").status_response(self.config)[1]["playlists"][0]
        self.assertEqual((status["source_name"], status["source_url"]), ("Made-up Tunes", "https://tunes.example/list/PL_-1"))
        code, view = importlib.import_module("playlist_additions").playlist_version_response(self.config, "PL_-1")
        self.assertEqual((code, view["service"], view["counts"]["source"], view["counts"]["missing"]), (200, "Made-up Tunes", 3, 1))

        # A song that leaves the playlist leaves the export.
        self.version, self.songs = "v2", self.songs[1:]
        self.assertTrue(self.check())
        self.assertEqual((self.titles("resolved"), self.titles("missing")), (["Second"], ["Third"]))
        self.assertNotIn("First", (self.playlist_dir / "Mine.m3u8").read_text())
        self.assertTrue(first.exists())

    def source_lines(self):
        return [line for line in (self.playlist_dir / "Mine.m3u8").read_text().splitlines() if line.startswith("# Source")]

    def test_every_way_to_write_the_file_names_the_service(self):
        expected = ["# Source playlist ID: PL_-1", "# Source playlist URL: https://tunes.example/list/PL_-1"]
        self.add_playlist(library_only=False)
        self.assertTrue(self.check())
        [playlist] = self.config_module.load_playlists(self.config)
        jobs, imports, own = (importlib.import_module(name) for name in ("audio_jobs", "own_music_import", "local_playlist_tracks"))
        sync = importlib.import_module("sync_playlist")

        def shared_missing():
            # Another playlist found the file of a song that this one still misses.
            self.config_module.register_playlist(self.config, {"source": "37i9dQZF1DXcBWIGoYBM5M", "export_name": "Other"}, self.playlist_dir)
            self.state.save_playlist_state("37i9dQZF1DXcBWIGoYBM5M", {**self.saved(), "resolved": [{**self.songs[0], "path": str(self.media / "x.flac")}], "missing": []})
            self.assertTrue(jobs.reconcile_shared_missing(self.config))

        for name, write in {
            "full refresh": lambda: self.monitor.poll_once(self.config, full_refresh_ids={"PL_-1"}),
            "download": lambda: jobs.download_missing(playlist, manual=True, config_file=self.config),
            "import": lambda: imports.update_playlists({"playlists_left": ["PL_-1"]}, self.config),
            "own songs": lambda: own.export_saved_playlist(playlist, self.saved()),
            "command line": lambda: sync.main(),
            "shared track": shared_missing,
        }.items():
            with (self.subTest(name), patch.object(imports, "save_import", side_effect=lambda record: record), patch.object(sync, "get_configured_playlist", return_value=playlist),
                  patch.object(sync.sys, "argv", ["sync_playlist.py", playlist["name"], "--library-only"]),
                  patch.object(self.sources, "connected", return_value=frozenset({"web"}))):
                (self.playlist_dir / "Mine.m3u8").unlink(missing_ok=True)
                write()
                self.assertEqual(self.source_lines(), expected)

    def test_after_a_rollback_its_songs_are_not_taken_for_those_of_spotify(self):
        self.add_playlist(library_only=False)
        self.assertTrue(self.check())
        [playlist] = self.config_module.load_playlists(self.config)
        services = importlib.import_module("music_services")
        del services.SERVICES[MADE_UP.key]
        with patch.object(self.sources, "connected", return_value=frozenset({"lossless"})):
            importlib.import_module("audio_jobs").download_missing(playlist, manual=True, config_file=self.config)
        self.download.assert_not_called()
        self.assertEqual(self.saved()["failures"], {})

    def test_warnings_about_another_release_name_the_service(self):
        track = {**self.songs[0], "album": "Album", "isrc": "AAA"}
        reviews, api = importlib.import_module("automatic_reviews"), importlib.import_module("status_api")
        for release, text in ({"isrc": {"expected": "AAA", "received": "BBB"}}, "recording code"), ({"album": {"expected": "Album", "received": "Other"}}, "another album"):
            with patch.object(reviews, "release_details", return_value=release):
                reason = reviews.needs_review(track, self.media / "a.flac", plain_name=True, found_as=None)
            self.assertIn(text, reason)
            self.assertIn("Made-up Tunes", reason)
        row = {"track_id": track["spotify_track_id"], "comparison": {"warnings": []}}
        api.add_release_details(row, {"isrc": {"expected": "AAA", "received": "BBB"}, "album": {"expected": "Album", "received": "Other"}})
        self.assertIn("Made-up Tunes has AAA", row["comparison"]["warnings"][0]["text"])
        self.assertEqual(row["other_album"]["service"], "Made-up Tunes")

    def test_a_song_without_an_artist_matches_no_song_by_its_title_alone(self):
        self.add_playlist()
        self.songs = [song("a", "Third", artist=None)]
        self.has_file(self.songs[0], by="names")
        self.assertTrue(self.check())
        self.assertEqual(self.titles("missing"), ["Third"])

    def test_the_lossless_providers_are_not_asked_for_its_songs(self):
        self.add_playlist(library_only=False)
        self.assertTrue(self.check())
        sources = self.sources.MissingSources(self.config, soulseek=False)
        with patch.object(self.sources, "connected", return_value=frozenset({"lossless", "soulseek", "web"})):
            self.assertEqual(sources.plan(self.songs[0]["spotify_track_id"]), ("web",))
            self.assertEqual(sources.plan("1" * 22), ("lossless", "web"))
        self.assertEqual(self.sources.in_order(("lossless", "soulseek", "web"), "convert", self.songs[0]["spotify_track_id"]), ("web", "soulseek"))
        self.download.assert_not_called()
        with self.assertRaisesRegex(RuntimeError, "Made-up Tunes"):
            self.real_download(self.songs[0]["spotify_track_id"])

    def test_a_song_that_only_providers_could_look_for_has_no_source(self):
        # That isn't a failure of the song, so it isn't called hard to find, and its details say what is wrong.
        self.add_playlist(library_only=False)
        self.assertTrue(self.check())
        steps = {kind: [{"source": source, "enabled": source == "lossless"} for source in known] for kind, known in self.sources.SOURCES.items()}
        self.sources.save_settings(self.config, {"steps": steps, "upgrades": "automatic", "import_web": False})
        with patch.dict(os.environ, {"BEETLIST_LIBRARY_ONLY": "0"}):
            code, queue = importlib.import_module("audio_queue").audio_queue_response(self.config)
            self.assertEqual((code, {row["status"] for row in queue["tracks"]}), (200, {"no_source"}))
            code, missing = importlib.import_module("status_api").missing_tracks_response(self.config, "PL_-1")
            self.assertEqual((code, missing["no_source"]), (200, True))
        with patch.object(self.sources, "connected", return_value=frozenset({"lossless"})):
            importlib.import_module("audio_jobs").download_missing(self.config_module.load_playlists(self.config)[0], manual=True, config_file=self.config)
        self.download.assert_not_called()
        self.assertEqual(self.saved()["failures"], {})

    def test_a_pause_shows_for_its_playlists_only(self):
        self.add_playlist()
        self.config_module.register_playlist(self.config, {"source": "37i9dQZF1DXcBWIGoYBM5M", "export_name": "Other"}, self.playlist_dir)
        api = importlib.import_module("status_api")
        until = api.now_utc() + timedelta(hours=9)
        self.state.save_spotify_backoff(until, "TOO_MANY", "tunes")
        status = api.status_response(self.config)[1]
        self.assertNotIn("spotify_backoff", status)
        self.assertEqual(status["service_pauses"], [{"name": "Made-up Tunes", "retry_until": until.isoformat(), "reason": "TOO_MANY"}])
        following = {row["source_name"]: row["spotify_check"]["next_at"] for row in status["playlists"]}
        self.assertEqual(following["Made-up Tunes"], until.isoformat())
        self.assertNotEqual(following["Spotify"], until.isoformat())
        # Requests are only counted for Spotify.
        estimates = {row["source_name"]: row["full_refresh_request_estimate"] for row in status["playlists"]}
        self.assertIsNone(estimates["Made-up Tunes"])

    def test_a_refused_sign_in_names_the_service(self):
        problems, notices = importlib.import_module("service_problems"), importlib.import_module("notices")
        problems.failed("tunes_sign_in")
        folder = self.playlist_dir.parent
        self.assertEqual(notices.notices_response(self.config, folder)[1]["notices"], [])
        self.add_playlist()
        [notice] = notices.notices_response(self.config, folder)[1]["notices"]
        self.assertEqual((notice["kind"], notice["service"]), ("sign_in", "Made-up Tunes"))

    def test_a_link_to_an_unknown_page_says_what_is_possible(self):
        with self.assertRaisesRegex(ValueError, "Spotify or Made-up Tunes"):
            self.config_module.register_playlist(self.config, {"source": "https://tunes.example/song/a", "export_name": "Mine"}, self.playlist_dir)

    def test_a_spotify_playlist_is_saved_as_before(self):
        self.config_module.register_playlist(self.config, {"source": "37i9dQZF1DXcBWIGoYBM5M", "export_name": "Other"}, self.playlist_dir)
        with closing(sqlite3.connect(self.config)) as db:
            [(identifier, saved)] = db.execute("SELECT spotify_id, config FROM playlists")
        self.assertEqual(identifier, "37i9dQZF1DXcBWIGoYBM5M")
        self.assertEqual(json.loads(saved).keys(), {"playlist_id", "name", "m3u_name", "display_name", "library_only"})


if __name__ == "__main__":
    unittest.main()
