import importlib
import json
import os
import sqlite3
import unittest
from contextlib import closing, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

import test_playlist_reconciliation as reconciliation


def item(name):
    return {"item": {"id": name, "name": f"Title {name}", "artists": [{"name": "Artist"}], "album": {"name": "Album"}}}


class OwnSongsTests(unittest.TestCase):
    """The playlist has the songs a to e with a file each. The library also has the operator's own songs 1 to 3."""

    def setUp(self):
        reconciliation.PlaylistReconciliationTests.setUp(self)
        self.local = importlib.import_module("local_playlist_tracks")
        self.requests = importlib.import_module("snapshot_requests")
        config_module = importlib.import_module("playlist_config")
        root = self.playlist_dir.parent
        self.media, self.config, self.database = root / "media", root / "settings.sqlite3", root / "library.db"
        self.request_dir = root / "requests"
        for folder in (self.media, self.request_dir):
            folder.mkdir()
        (root / "playlists.yaml").write_text("playlists: [{name: Playlist, playlist_id: playlist-id, m3u_name: playlist.m3u8}]")
        config_module.import_playlist_settings(root / "playlists.yaml", self.config)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, album TEXT, added REAL)")
            for number in (1, 2, 3):
                (self.media / f"Own {number}.flac").touch()
                db.execute("INSERT INTO items VALUES (?, ?, ?, 'Me', '', ?)", (number, os.fsencode(f"Own {number}.flac"), f"Own {number}", 1700000000.5 + number))
        for name in "abcdefgh":
            (self.media / f"{name}.flac").touch()
            self.library["by_spotify_track_id"][name] = [{"path": str(self.media / f"{name}.flac")}]
        self.enterContext(patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(self.database), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.request_dir)}))
        self.enterContext(patch.object(self.local, "MEDIA_DIR", self.media))
        self.sync_songs("abcde")

    def sync_songs(self, names, **options):
        self.fetch.return_value = [item(name) for name in names]
        with redirect_stdout(StringIO()):
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", **{"library_only": True, "refresh": True, "config_file": self.config, **options})

    def exported(self):
        lines = (self.playlist_dir / "playlist.m3u8").read_text().splitlines()
        return "".join(Path(line).stem.removeprefix("Own ") for line in lines if not line.startswith("#"))

    def saved(self):
        return self.state.load_playlist_state("playlist-id")

    def add(self, *songs, position=None, after_entry=None):
        source = self.saved()["tracks"]
        return self.local.change_entries(self.config, "playlist-id", lambda entries: self.local.with_songs(
            entries, list(songs), source, position, after_entry))

    def rebuild(self):
        self.requests.request_snapshot(self.requests.export_request_file("playlist-id"))
        self.local.process_export_requests(self.config)

    def test_a_song_moves_with_the_playlist(self):
        self.add(1, position=3)
        self.rebuild()
        self.assertEqual(self.exported(), "abc1de")
        self.sync_songs("cdef")
        self.assertEqual(self.exported(), "c1def")
        self.sync_songs("adef")
        self.assertEqual(self.exported(), "1adef")
        self.assertEqual(self.saved()["local_places"][0]["position"], 0)
        self.assertEqual([track["spotify_track_id"] for track in self.saved()["tracks"]], list("adef"))

    def test_several_songs_keep_the_given_order(self):
        self.add(3, 1, 2, position=2)
        self.rebuild()
        self.assertEqual(self.exported(), "ab312cde")
        self.add(1, position=0)
        self.add(2)
        self.rebuild()
        self.assertEqual(self.exported(), "1ab312cde2")

    def test_a_song_can_follow_another_own_song(self):
        first, = self.add(1, position=2)
        self.add(2, position=2)
        self.add(3, position=2, after_entry=first["id"])
        self.rebuild()
        self.assertEqual(self.exported(), "ab213cde")

    def test_a_missing_source_song_still_counts_as_a_place(self):
        del self.library["by_spotify_track_id"]["b"]
        self.sync_songs("abcde")
        self.add(1, position=2)
        self.rebuild()
        self.assertEqual(self.exported(), "a1cde")
        self.library["by_spotify_track_id"]["b"] = [{"path": str(self.media / "b.flac")}]
        self.sync_songs("abcde")
        self.assertEqual(self.exported(), "ab1cde")

    def test_a_choice_during_a_check_is_in_its_result(self):
        def fetch(_):
            self.add(1, position=3)
            return [item(name) for name in "abde"]
        self.fetch.side_effect = fetch
        with redirect_stdout(StringIO()):
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", library_only=True, refresh=True, config_file=self.config)
        self.assertEqual(self.exported(), "ab1de")

    def test_a_choice_while_the_cover_loads_uses_the_new_list(self):
        self.fetch.return_value = [item(name) for name in "cde"]
        meta = {"id": "playlist-id", "name": "Playlist", "snapshot_id": "new", "images": []}
        shown = []
        with (patch.object(self.spotify_playlists, "get_playlist", return_value=meta), redirect_stdout(StringIO()),
              patch.object(self.sync, "refresh_spotify_cover", side_effect=lambda *_, **__: shown.extend(self.saved()["tracks"]))):
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", library_only=True, refresh=True, config_file=self.config)
        self.assertEqual([track["spotify_track_id"] for track in shown], list("cde"))

    def test_an_interrupted_check_keeps_the_place(self):
        self.add(1, position=3)
        self.rebuild()
        with patch.object(self.sync, "save_playlist_state", side_effect=OSError("disk full")), self.assertRaises(OSError):
            self.sync_songs("abde")
        self.sync_songs("abdeh")
        self.assertEqual(self.exported(), "ab1deh")

    def test_a_missing_file_leaves_the_export_but_keeps_its_place(self):
        self.add(1, position=2)
        self.rebuild()
        file = self.media / "Own 1.flac"
        file.rename(self.media / "away.flac")
        self.sync_songs("bcde")
        self.assertEqual(self.exported(), "bcde")
        (self.media / "away.flac").rename(file)
        self.sync_songs("xbcde")
        self.assertEqual(self.exported(), "b1cde")

    def test_v080_can_read_the_new_entries(self):
        """The release before places used the source song and its occurrence only."""
        entry, = self.add(1, position=4)
        self.assertEqual({name: entry[name] for name in ("beets_id", "after", "occurrence")}, {"beets_id": 1, "after": "d", "occurrence": 1})
        start, = self.add(2, position=0)
        end, = self.add(3)
        self.assertEqual((start["after"], end["after"]), ("", None))

    def test_a_removed_song_leaves_the_export_and_stays_in_the_library(self):
        entry, = self.add(1, position=2)
        self.rebuild()
        self.local.change_entries(self.config, "playlist-id", lambda entries: (entries.clear(), [])[1])
        self.rebuild()
        self.assertEqual(self.exported(), "abcde")
        self.assertEqual(self.saved()["local_places"], [])
        self.assertIn(str(self.media / "Own 1.flac"), self.saved()["local_release_history"])
        self.assertTrue((self.media / "Own 1.flac").is_file())
        self.assertNotIn(entry["id"], self.saved()["local_last_seen"])

    def test_a_rebuild_waits_for_a_running_check(self):
        self.add(1, position=1)
        self.requests.request_snapshot(self.requests.export_request_file("playlist-id"))
        busy = self.state.ReconciliationBusy
        with patch.object(self.local, "reconciliation_lock", side_effect=busy("busy")), self.assertRaises(busy):
            self.local.process_export_requests(self.config)
        self.local.process_export_requests(self.config)
        self.assertEqual(self.exported(), "a1bcde")
        self.assertEqual(list(self.request_dir.iterdir()), [])

    def test_a_rebuild_that_can_not_work_is_logged_once(self):
        saved = self.saved()
        self.state.save_playlist_state("playlist-id", {**saved, "resolved": [{**saved["resolved"][0], "title": "Other"}]})
        self.add(1, position=1)
        self.requests.request_snapshot(self.requests.export_request_file("playlist-id"))
        self.requests.request_snapshot(self.requests.export_request_file("unknown"))
        with self.assertLogs(self.local.LOG, "ERROR") as logged:
            self.local.process_export_requests(self.config)
        self.assertEqual(len(logged.records), 1)
        self.assertEqual(list(self.request_dir.iterdir()), [])
        self.assertEqual(self.exported(), "abcde")

    def test_a_rebuild_is_tried_again_when_the_settings_can_not_be_read(self):
        self.add(1, position=1)
        self.requests.request_snapshot(self.requests.export_request_file("playlist-id"))
        with patch.object(self.local, "load_enabled_playlists", side_effect=OSError("locked")), self.assertRaises(OSError):
            self.local.process_export_requests(self.config)
        self.local.process_export_requests(self.config)
        self.assertEqual(self.exported(), "a1bcde")

    def test_a_disabled_playlist_can_not_be_changed(self):
        importlib.import_module("playlist_config").save_playlist_settings(self.config, "playlist-id", {"enabled": False})
        with self.assertRaises(ValueError):
            self.add(1, position=1)

    def test_other_settings_survive_a_change(self):
        config = importlib.import_module("playlist_config")
        config.save_playlist_settings(self.config, "playlist-id", {"interval_seconds": 900, "library_only": True})
        self.add(1, position=1)
        config.save_playlist_settings(self.config, "playlist-id", {"alias": "Road"})
        playlist, = config.load_playlists(self.config)
        self.assertEqual((playlist["name"], playlist["poll_interval_seconds"], playlist["library_only"], len(playlist["local_entries"])),
                         ("Road", 900, True, 1))

    def test_the_command_adds_and_removes(self):
        with redirect_stdout(StringIO()):
            entry_id = self.local.edit_playlist(self.config, "Playlist", beets_id=1, after_position=2, remove=None)
            self.assertEqual(self.exported(), "ab1cde")
            with self.assertRaises(ValueError):
                self.local.edit_playlist(self.config, "Playlist", beets_id=99, after_position=2, remove=None)
            self.assertEqual(len(self.local.configured_local_entries(self.config)["playlist-id"]), 1)
            self.local.edit_playlist(self.config, "Playlist", beets_id=None, after_position=None, remove=entry_id)
        self.assertEqual(self.exported(), "abcde")

    def test_the_library_list_has_every_playable_song(self):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO items VALUES (4, 'gone.flac', 'Gone', 'Me', '', 0)")
            db.execute("INSERT INTO items VALUES (5, '../outside.flac', 'Outside', 'Me', '', 0)")
        self.local.publish_library_songs()
        songs = self.state.load_library_songs()
        self.assertEqual({key: song["title"] for key, song in songs.items()}, {1: "Own 1", 2: "Own 2", 3: "Own 3"})
        self.assertEqual(songs[1], {"path": str(self.media / "Own 1.flac"), "title": "Own 1", "artist": "Me", "album": "", "added": 1700000001})
        file = self.state.STATE_DIR / ".library-songs.json"
        before = file.stat().st_mtime_ns, file.stat().st_ino
        self.local.publish_library_songs()
        self.assertEqual((file.stat().st_mtime_ns, file.stat().st_ino), before)
        file.write_text(json.dumps({"songs": {"x": 1, "2": {"path": 3}}}))
        self.assertEqual(self.state.load_library_songs(), {})

    def test_names_can_have_wide_spaces_and_joined_signs(self):
        names = ["悲しみがとまらない\u3000Loneliness", "Où\u00a0?", "👩\u200d🎤"]
        refused = ["a\nb", "a\u2028b", "a\x85b", os.fsdecode(b"a\xffb")]
        with closing(sqlite3.connect(self.database)) as db, db:
            for number, name in enumerate(names + refused, 4):
                (self.media / f"{name}.flac").touch()
                db.execute("INSERT INTO items VALUES (?, ?, 'Title', 'Me', '', 0)", (number, os.fsencode(f"{name}.flac")))
        self.local.publish_library_songs()
        songs = self.state.load_library_songs()
        # Players would read a line break in a file name as the start of another file.
        self.assertEqual([Path(song["path"]).stem for song in songs.values()], ["Own 1", "Own 2", "Own 3", *names])
        self.add(4, 5, 6, position=5)
        self.rebuild()
        self.assertEqual(self.exported(), "abcde" + "".join(names))


if __name__ == "__main__":
    unittest.main()
