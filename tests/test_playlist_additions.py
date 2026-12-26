import importlib
import os
import sqlite3
import unittest
from unittest.mock import patch

import test_own_songs as own


class PlaylistAdditionsTests(unittest.TestCase):
    """What the dashboard shows and changes, with the monitor's part done by process_export_requests."""

    sync_songs, exported, saved, rebuild = (getattr(own.OwnSongsTests, name) for name in ("sync_songs", "exported", "saved", "rebuild"))

    def setUp(self):
        own.OwnSongsTests.setUp(self)
        self.additions = importlib.import_module("playlist_additions")
        self.manager = importlib.import_module("track_manager")
        status = importlib.import_module("status_api")
        for module in (self.manager, status):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.local.publish_library_songs()

    def view(self):
        code, view = self.additions.playlist_version_response(self.config, "playlist-id")
        self.assertEqual(code, 200, view)
        return view

    def shown(self):
        return "".join(row["title"].removeprefix("Title ").removeprefix("Own ") for row in self.view()["rows"])

    def ids(self, *names):
        rows = {row["title"]: row["id"] for row in self.manager.manager_response(self.config, {"limit": "100"})[1]["tracks"]}
        return [rows[name] for name in names]

    def change(self, action, code=200, **body):
        answer, result = self.additions.change_additions(self.config, "playlist-id", {"action": action, **body})
        self.assertEqual(answer, code, result)
        return result

    def add(self, *numbers, place, **more):
        return self.change("add", ids=self.ids(*(f"Own {number}" for number in numbers)), place=place, **more)

    def after(self, name):
        source = [track["spotify_track_id"] for track in self.saved()["tracks"]]
        return {"track_id": name, "position": source.index(name) + 1}

    def entry(self, number):
        return next(row["entry_id"] for row in self.view()["rows"] if row["title"] == f"Own {number}")

    def test_a_song_can_be_added_moved_and_removed(self):
        self.assertEqual(self.add(1, place=self.after("c")), {"done": 1, "skipped": 0, "numbers": [4]})
        self.assertEqual(self.shown(), "abc1de")
        self.assertTrue(self.view()["updating"])
        self.local.process_export_requests(self.config)
        self.assertEqual(self.exported(), "abc1de")
        self.assertFalse(self.view()["updating"])

        self.change("move", entries=[self.entry(1)], place="start")
        self.assertEqual(self.shown(), "1abcde")
        self.local.process_export_requests(self.config)
        self.assertEqual(self.exported(), "1abcde")

        self.assertEqual(self.change("remove", entries=[self.entry(1)]), {"done": 1, "skipped": 0, "numbers": []})
        self.assertEqual(self.shown(), "abcde")
        self.local.process_export_requests(self.config)
        self.assertEqual(self.exported(), "abcde")

    def test_several_songs_keep_their_order(self):
        self.assertEqual(self.add(3, 1, 2, place=self.after("b"))["numbers"], [3, 4, 5])
        self.assertEqual(self.shown(), "ab312cde")
        self.change("move", entries=[self.entry(2), self.entry(3)], place="end")
        self.assertEqual(self.shown(), "ab1cde23")
        self.change("move", entries=[self.entry(1)], place={"entry_id": self.entry(2)})
        self.assertEqual(self.shown(), "abcde213")
        self.change("move", entries=[self.entry(3)], place={"entry_id": self.entry(2)})
        self.assertEqual(self.shown(), "abcde231")

    def test_the_playlist_can_change_before_the_choice_is_saved(self):
        place = self.after("d")
        self.sync_songs("bcdea")
        self.assertEqual(self.add(1, place=place)["numbers"], [4])
        self.assertEqual(self.shown(), "bcd1ea")
        place = self.after("e")
        self.sync_songs("bcd")
        error = self.change("add", 409, ids=self.ids("Own 2"), place=place)["error"]
        self.assertIn("changed", error)
        self.assertEqual(self.shown(), "bcd1")

    def test_a_song_that_left_the_library_is_skipped(self):
        ids = self.ids("Own 1", "Own 2")
        (self.media / "Own 1.flac").unlink()
        self.local.publish_library_songs()
        self.assertEqual(self.change("add", ids=ids, place="end"), {"done": 1, "skipped": 1, "numbers": [6]})
        self.assertEqual(self.change("add", 409, ids=ids[:1], place="end"), {"error": "This song is no longer in the library."})

    def test_a_removed_entry_can_not_be_moved(self):
        self.add(1, place="end")
        entry = self.entry(1)
        self.change("remove", entries=[entry])
        for action, body in (("remove", {}), ("move", {"place": "end"})):
            self.assertIn("error", self.change(action, 409, entries=[entry], **body))

    def test_wrong_requests_are_refused(self):
        self.add(1, place="end")
        entry, ids = self.entry(1), self.ids("Own 2")
        for body in ({}, {"action": "add"}, {"action": "add", "ids": [], "place": "end"}, {"action": "add", "ids": ids}, {"action": "add", "ids": "x", "place": "end"},
                     {"action": "add", "ids": ids, "place": "middle"}, {"action": "add", "ids": ids, "place": {"position": 1}},
                     {"action": "add", "ids": ids, "place": {"track_id": "a", "position": True}}, {"action": "add", "ids": ids, "place": {"entry_id": 5}},
                     {"action": "move", "entries": [entry], "place": {"entry_id": entry}}, {"action": "move", "entries": [entry, entry], "place": "end"},
                     {"action": "drop", "entries": [entry]}, [], None):
            with self.subTest(body=body):
                self.assertEqual(self.additions.change_additions(self.config, "playlist-id", body)[0], 400)
        self.assertEqual(self.additions.change_additions(self.config, "other", {"action": "remove", "entries": [entry]})[0], 404)
        self.assertEqual(self.additions.playlist_version_response(self.config, "other")[0], 404)

    def test_nothing_is_offered_without_the_monitor(self):
        ids = self.ids("Own 1")
        with patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": ""}):
            self.assertFalse(self.view()["editable"])
            self.change("add", 503, ids=ids, place="end")
        importlib.import_module("playlist_config").save_playlist_settings(self.config, "playlist-id", {"enabled": False})
        self.assertFalse(self.view()["editable"])
        self.change("add", 409, ids=ids, place="end")

    def test_a_playlist_without_a_saved_list(self):
        (self.state.STATE_DIR / "playlist-id.json").unlink()
        self.assertEqual((self.view()["saved"], self.view()["rows"], self.view()["editable"]), (False, [], False))
        self.change("add", 409, ids=self.ids("Own 1"), place="end")

    def test_every_difference_is_marked(self):
        del self.library["by_spotify_track_id"]["b"]
        self.library["by_spotify_track_id"]["e"] = self.library["by_spotify_track_id"]["d"]
        self.fetch.return_value = [own.item(name) for name in "abcde"]
        for row, isrc in zip(self.fetch.return_value, ("AA", "BB", "cc", "DD", "")):
            row["item"]["external_ids"] = {"isrc": isrc}
        with patch.object(self.sync, "print", create=True):
            self.sync.sync_playlist("playlist-id", "playlist.m3u8", library_only=True, refresh=True, config_file=self.config)
        self.state.save_track_file_report({str(self.media / f"{name}.flac"): {"library_path": f"{name}.flac", "metadata": {
            "tags": {"isrc": isrc, "title": f"Live {name}", "artist": "Artist"}}} for name, isrc in (("a", "XX"), ("c", "CC"), ("d", "DD"))})
        self.add(1, place=self.after("c"))
        view = self.view()
        self.assertEqual([(row["number"], row.get("position"), row["marks"]) for row in view["rows"]], [
            (1, 1, ["other_version"]), (2, 2, ["missing"]), (3, 3, []), (4, None, ["added"]), (5, 4, ["same_file"]), (6, 5, ["same_file"])])
        self.assertEqual(view["counts"], {"source": 5, "total": 6, "added": 1, "missing": 1, "other_version": 1, "same_file": 2})
        self.assertEqual(view["rows"][0]["file"], {"title": "Live a", "artist": "Artist", "album": ""})
        self.assertNotIn(str(self.media), str(view))
        self.assertEqual((view["service"], view["name"]), ("Spotify", "Playlist"))

    def test_the_comparison_follows_the_export(self):
        self.add(1, 2, place=self.after("c"))
        self.add(3, place="start")
        self.local.process_export_requests(self.config)
        for names in ("abde", "de", "zed", ""):
            self.sync_songs(names)
            with_files = [row for row in self.view()["rows"] if "missing" not in row["marks"]]
            self.assertEqual("".join(row["title"].split()[-1] for row in with_files), self.exported())

    def test_a_song_keeps_its_name_without_a_file(self):
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE items SET title = 'A good name', album = 'EP' WHERE id = 1")
        self.local.publish_library_songs()
        self.change("add", ids=self.ids("A good name"), place="start")
        self.local.process_export_requests(self.config)
        (self.media / "Own 1.flac").unlink()
        self.local.publish_library_songs()
        row = self.view()["rows"][0]
        self.assertEqual((row["title"], row["artists"], row["album"]), ("A good name", ["Me"], "EP"))

    def test_a_missing_file_is_named(self):
        self.add(1, place=self.after("c"))
        self.local.process_export_requests(self.config)
        (self.media / "Own 1.flac").unlink()
        self.sync_songs("abcde")
        self.local.publish_library_songs()
        row = self.view()["rows"][3]
        self.assertEqual((row["title"], row["marks"], row["file_missing"]), ("Own 1", ["added"], True))
        status = importlib.import_module("status_api").playlist_status(self.config)["playlists"][0]
        self.assertEqual(status["added_tracks"], {"count": 1, "without_file": 1})
        notices = importlib.import_module("notices")
        [notice] = [row for row in notices.notices_response(self.config, self.state.STATE_DIR)[1]["notices"] if row["kind"] == "own_songs"]
        self.assertEqual((notice["count"], notice["playlist_id"], notice["keys"]), (1, "playlist-id", [f"own:{row['entry_id']}"]))
        notices.dismiss(self.config, self.state.STATE_DIR, notice["keys"])
        self.assertEqual([row for row in notices.notices_response(self.config, self.state.STATE_DIR)[1]["notices"] if row["kind"] == "own_songs"], [])

    def test_the_tracks_page_lists_own_songs_at_their_place(self):
        self.add(1, place=self.after("b"))
        code, report = self.manager.manager_response(self.config, {"playlist": "playlist-id", "sort": "playlist"})
        self.assertEqual([(row["position"], row["title"]) for row in report["tracks"]],
                         [(1, "Title a"), (2, "Title b"), (3, "Own 1"), (4, "Title c"), (5, "Title d"), (6, "Title e")])
        row = report["tracks"][2]
        self.assertEqual((row["entry_id"], row["status"], row["flags"], row["actions"]), (self.entry(1), "added", ["added"], ["add", "move", "remove"]))
        self.assertEqual(report["counts"]["added"], 1)

    def test_the_tracks_page_lists_the_whole_library(self):
        self.add(1, place="end")
        code, report = self.manager.manager_response(self.config, {})
        rows = {row["title"]: row for row in report["tracks"]}
        self.assertEqual(rows["Own 1"]["playlists"], [{"id": "playlist-id", "name": "Playlist", "added": True}])
        self.assertEqual((rows["Own 1"]["flags"], rows["Own 1"]["status"]), (["added"], "library"))
        self.assertEqual((rows["Own 2"]["playlists"], rows["Own 2"]["flags"], rows["Own 2"]["artists"]), ([], ["unused"], ["Me"]))
        self.assertEqual(self.manager.manager_response(self.config, {"show": "unused"})[1]["total"], 2)
        self.assertEqual(self.manager.manager_response(self.config, {"ids_only": "1", "show": "unused"})[1]["actions"],
                         {row_id: ["add"] for row_id in self.ids("Own 2", "Own 3")})

    def test_a_song_of_the_playlist_can_be_added_once_more(self):
        """A beets library lists the files of streamed songs too."""
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO items VALUES (9, 'a.flac', 'Title a', 'Artist', 'Album')")
        self.local.publish_library_songs()
        self.assertEqual(self.change("add", ids=self.ids("Title a"), place="end")["numbers"], [6])
        self.local.process_export_requests(self.config)
        self.assertEqual(self.exported(), "abcdea")
        rows = self.manager.manager_response(self.config, {})[1]["tracks"]
        self.assertEqual([len(row["playlists"]) for row in rows if row["title"] == "Title a"], [1])


if __name__ == "__main__":
    unittest.main()
