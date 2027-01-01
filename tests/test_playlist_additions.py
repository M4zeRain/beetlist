import importlib
import os
import random
import sqlite3
import time
import unittest
from unittest.mock import patch

import test_own_songs as own
from orphan_settings import LeavingRule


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

    def songs(self, *names):
        rows = {row["title"]: row.get("song_id") for row in self.manager.manager_response(self.config, {"limit": "100"})[1]["tracks"]}
        return [rows[name] for name in names]

    def change(self, action, code=200, **body):
        answer, result = self.additions.change_additions(self.config, "playlist-id", {"action": action, **body})
        self.assertEqual(answer, code, result)
        return result

    def add(self, *numbers, place, **more):
        return self.change("add", songs=self.songs(*(f"Own {number}" for number in numbers)), place=place, **more)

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
        error = self.change("add", 409, songs=self.songs("Own 2"), place=place)["error"]
        self.assertIn("changed", error)
        self.assertEqual(self.shown(), "bcd1")

    def test_a_song_that_left_the_library_is_skipped(self):
        songs = self.songs("Own 1", "Own 2")
        (self.media / "Own 1.flac").unlink()
        self.local.publish_library_songs()
        self.assertEqual(self.change("add", songs=songs, place="end"), {"done": 1, "skipped": 1, "numbers": [6]})
        self.assertEqual(self.change("add", 409, songs=songs[:1], place="end"), {"error": "This song is no longer in the library."})

    def test_a_removed_entry_can_not_be_moved(self):
        self.add(1, place="end")
        entry = self.entry(1)
        self.change("remove", entries=[entry])
        for action, body in (("remove", {}), ("move", {"place": "end"})):
            self.assertIn("error", self.change(action, 409, entries=[entry], **body))

    def test_wrong_requests_are_refused(self):
        self.add(1, place="end")
        entry, songs = self.entry(1), self.songs("Own 2")
        for body in ({}, {"action": "add"}, {"action": "add", "songs": [], "place": "end"}, {"action": "add", "songs": songs}, {"action": "add", "songs": "x", "place": "end"},
                     {"action": "add", "songs": songs, "place": "middle"}, {"action": "add", "songs": songs, "place": {"position": 1}},
                     {"action": "add", "songs": songs, "place": {"track_id": "a", "position": True}}, {"action": "add", "songs": songs, "place": {"entry_id": 5}},
                     {"action": "move", "entries": [entry], "place": {"entry_id": entry}}, {"action": "move", "entries": [entry, entry], "place": "end"},
                     {"action": "add", "songs": songs * 2, "place": "end"}, {"action": "add", "songs": [str(songs[0])], "place": "end"},
                     {"action": "add", "songs": [True], "place": "end"}, {"action": "add", "songs": list(range(1, 102)), "place": "end"},
                     {"action": "drop", "entries": [entry]}, [], None):
            with self.subTest(body=body):
                self.assertEqual(self.additions.change_additions(self.config, "playlist-id", body)[0], 400)
        # A page from before an update sends its rows instead.
        code, result = self.additions.change_additions(self.config, "playlist-id", {"action": "add", "ids": ["row"], "playlist": "", "place": "end"})
        self.assertEqual((code, "Reload" in result["error"]), (409, True))
        self.assertEqual(self.additions.change_additions(self.config, "other", {"action": "remove", "entries": [entry]})[0], 404)
        self.assertEqual(self.additions.playlist_version_response(self.config, "other")[0], 404)

    def test_nothing_is_offered_without_the_monitor(self):
        songs = self.songs("Own 1")
        with patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": ""}):
            self.assertFalse(self.view()["editable"])
            self.change("add", 503, songs=songs, place="end")
        importlib.import_module("playlist_config").save_playlist_settings(self.config, "playlist-id", {"enabled": False})
        self.assertFalse(self.view()["editable"])
        self.change("add", 409, songs=songs, place="end")

    def test_a_playlist_without_a_saved_list(self):
        (self.state.STATE_DIR / "playlist-id.json").unlink()
        self.assertEqual((self.view()["saved"], self.view()["rows"], self.view()["editable"]), (False, [], False))
        self.change("add", 409, songs=self.songs("Own 1"), place="end")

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
        self.assertEqual(view["rows"][0]["file"], {"title": "Live a", "artist": "Artist", "album": "", "length": None, "differs": ["title"]})
        self.assertNotIn(str(self.media), str(view))
        self.assertEqual((view["service"], view["name"]), ("Spotify", "Playlist"))

    def test_another_release_of_the_same_recording_is_no_difference(self):
        track = {"title": "Song", "artists": ["Artist", "Guest"], "album": "Single", "isrc": "AA", "duration_ms": 200_000, "spotify_track_id": "a"}

        def compared(tags, length=200.4):
            report = {"a.flac": {"metadata": {"tags": {"isrc": "XX", **tags}, "duration_seconds": length}}}
            row = self.additions.compared_song(track, {"path": "a.flac"}, {"a.flac": 1}, report)
            return row["marks"], row.get("file", {}).get("differs")
        names = {"title": "Song", "artist": "Artist", "album": "Album"}
        for tags in (names, names | {"title": "song (feat. Guest)"}, names | {"artist": "Artist, Guest"}, {}):
            with self.subTest(tags=tags):
                self.assertEqual(compared(tags), ([], None))
        for tags, length, differs in ((names | {"title": "Song (Live)"}, 200, ["title"]), (names | {"artist": "Cover Band"}, 200, ["artist"]),
                                      (names, 204, ["length"]), (names | {"title": "Song (Live)"}, 190, ["title", "length"])):
            with self.subTest(differs=differs):
                self.assertEqual(compared(tags, length), (["other_version"], differs))
        self.assertEqual(compared(names, None), ([], None))
        self.assertEqual(compared(names | {"isrc": "aa", "title": "Song (Live)"}), ([], None))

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
        self.change("add", songs=self.songs("A good name"), place="start")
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
        self.assertEqual((row["entry_id"], row["status"], row["flags"], row["actions"]), (self.entry(1), "added", ["added"], ["add", "move", "remove", "edit"]))
        self.assertEqual(report["counts"]["library"]["added"], 1)

    def test_the_tracks_page_lists_the_whole_library(self):
        self.add(1, place="end")
        code, report = self.manager.manager_response(self.config, {})
        rows = {row["title"]: row for row in report["tracks"]}
        self.assertEqual(rows["Own 1"]["playlists"], [{"id": "playlist-id", "name": "Playlist", "added": True}])
        self.assertEqual((rows["Own 1"]["flags"], rows["Own 1"]["status"]), (["added"], "library"))
        self.assertEqual((rows["Own 2"]["playlists"], rows["Own 2"]["flags"], rows["Own 2"]["artists"]), ([], ["unused"], ["Me"]))
        self.assertEqual(self.manager.manager_response(self.config, {"library": "unused"})[1]["total"], 2)
        unused = {row["id"]: row["song_id"] for row in rows.values() if not row["playlists"]}
        self.assertEqual(sorted(unused.values()), sorted(self.songs("Own 2", "Own 3")))
        answer = self.manager.manager_response(self.config, {"ids_only": "1", "library": "unused"})[1]
        self.assertEqual((answer["actions"], answer["songs"]), ({row_id: ["add", "edit", "delete"] for row_id in unused}, unused))

    def test_the_tracks_page_knows_when_beets_added_a_song(self):
        import sqlite3

        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE items SET added = X'00' WHERE id = 3")
        db.close()
        self.local.publish_library_songs()
        report = self.manager.manager_response(self.config, {"library": "unused", "sort": "added"})[1]
        self.assertEqual([(row["title"], row["added"]) for row in report["tracks"]],
                         [("Own 2", "2023-11-14T22:13:22+00:00"), ("Own 1", "2023-11-14T22:13:21+00:00"), ("Own 3", None)])
        # The date belongs to the library, so the playlist settings don't get it.
        self.add(1, place="end")
        [playlist] = importlib.import_module("playlist_config").load_playlists(self.config)
        self.assertNotIn("added", playlist["local_entries"][0])

    def test_a_song_of_the_playlist_can_be_added_once_more(self):
        """A beets library lists the files of streamed songs too."""
        import sqlite3
        from contextlib import closing

        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO items VALUES (9, 'a.flac', 'Title a', 'Artist', 'Album', NULL)")
        self.local.publish_library_songs()
        self.assertEqual(self.change("add", songs=self.songs("Title a"), place="end")["numbers"], [6])
        self.local.process_export_requests(self.config)
        self.assertEqual(self.exported(), "abcdea")
        rows = self.manager.manager_response(self.config, {})[1]["tracks"]
        self.assertEqual([len(row["playlists"]) for row in rows if row["title"] == "Title a"], [1])

    def test_quick_changes_keep_the_order_that_was_shown(self):
        # Without the monitor in between, every choice still depends on the ones before it.
        for monitor in (0, .3, 1):
            for seed in range(40):
                with self.subTest(monitor=monitor, seed=seed):
                    self.local.change_entries(self.config, "playlist-id", lambda entries: entries.clear() or [])
                    self.rebuild()
                    self.random_changes(random.Random(seed), monitor)

    def random_changes(self, chance, monitor):
        expected = list("abcde")
        for _ in range(8):
            own_songs = {row["title"].removeprefix("Own "): row["entry_id"] for row in self.view()["rows"] if "entry_id" in row}
            absent = [name for name in "123" if name not in own_songs]
            action = chance.choice((["add"] if absent else []) + (["move", "remove"] if own_songs else []))
            if action == "add":
                names = chance.sample(absent, chance.randint(1, len(absent)))
            else:
                names = [chance.choice(sorted(own_songs))]
            expected = [name for name in expected if name not in names]
            index = chance.randint(0, len(expected))
            before = expected[index - 1] if index else None
            place = ("start" if before is None else "end" if index == len(expected) and chance.random() < .5
                     else {"entry_id": own_songs[before]} if before in own_songs else self.after(before))
            if action == "add":
                self.add(*map(int, names), place=place)
            else:
                self.change(action, entries=[own_songs[names[0]]], **({"place": place} if action == "move" else {}))
            if action != "remove":
                expected[index:index] = names
            self.assertEqual(self.shown(), "".join(expected))
            if chance.random() < monitor:
                self.local.process_export_requests(self.config)
                self.assertEqual(self.exported(), "".join(expected))

    def test_a_failed_update_is_repaired(self):
        self.add(1, place=self.after("b"))
        with patch.object(self.local, "open_library", side_effect=sqlite3.OperationalError("database is locked")), self.assertLogs(level="ERROR"):
            self.local.process_export_requests(self.config)
        self.assertEqual(self.exported(), "abcde")
        importlib.import_module("monitor").refresh_reports(self.config, None, False)
        self.assertEqual(self.exported(), "ab1cde")
        self.assertFalse(self.view()["updating"])

    def test_the_file_follows_what_happens_in_the_library(self):
        self.add(1, place=self.after("b"))
        self.local.process_export_requests(self.config)
        file, away = self.media / "Own 1.flac", self.media / "away"
        file.rename(away)
        self.local.repair_exports(self.config)
        self.assertEqual(self.exported(), "abcde")
        away.rename(self.media / "New.flac")
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE items SET path = 'New.flac' WHERE id = 1")
        self.local.repair_exports(self.config)
        self.assertEqual(self.exported(), "abNewcde")

    def test_a_correct_export_is_not_written_again(self):
        self.add(1, place=self.after("b"))
        self.local.process_export_requests(self.config)
        with patch.object(self.local, "write_m3u8") as write:
            self.local.repair_exports(self.config)
        write.assert_not_called()

    def test_places_of_an_older_release_are_saved_once(self):
        self.local.change_entries(self.config, "playlist-id",
                                  lambda entries: entries.append({"id": "a" * 32, "beets_id": 1, "after": "b", "occurrence": 1}) or [])
        self.rebuild()
        state = self.saved()
        del state["local_places"]
        self.state.save_playlist_state("playlist-id", state)
        self.assertTrue(self.view()["updating"])
        self.local.repair_exports(self.config)
        self.assertFalse(self.view()["updating"])
        self.assertEqual(self.exported(), "ab1cde")

    def test_a_damaged_song_list_is_written_again(self):
        self.add(1, place=self.after("b"))
        saved = self.state.STATE_DIR / ".library-songs.json"
        saved.write_text("")
        self.assertEqual(self.shown(), "ab1cde")
        self.local.publish_library_songs()
        self.assertEqual(len(self.state.load_library_songs()), 3)

    def test_unusual_library_entries(self):
        with sqlite3.connect(self.database) as db:
            db.execute("UPDATE items SET title = X'ff41' WHERE id = 1")
        (self.media / "Own 2.flac").rename(self.media / "real.flac")
        (self.media / "Own 2.flac").symlink_to(self.media / "real.flac")
        self.local.publish_library_songs()
        # A song behind a link can't be exported, so it isn't offered.
        self.assertEqual({key: song["title"] for key, song in self.state.load_library_songs().items()}, {1: "Own 1", 3: "Own 3"})

    def test_a_saved_choice_is_not_reported_as_failed(self):
        songs = self.songs("Own 1")
        with patch.object(self.additions, "request_snapshot", side_effect=PermissionError):
            self.change("add", songs=songs, place="end")
        self.assertEqual(self.shown(), "abcde1")

    def test_a_damaged_playlist_is_not_described_with_parser_text(self):
        (self.state.STATE_DIR / "playlist-id.json").write_text("")
        self.assertEqual(self.change("remove", code=503, entries=["x"]), {"error": "Could not save the change."})

    def test_a_failed_check_is_named(self):
        now = time.time()
        self.state.save_playlist_checks({"playlist-id": now})
        self.assertFalse(self.view()["check_failed"])
        self.state.save_spotify_check_outcomes({"playlist-id": {"at": now, "outcome": "failed"}})
        self.assertTrue(self.view()["check_failed"])
        self.state.save_spotify_check_outcomes({"playlist-id": {"at": now, "outcome": "succeeded"}})
        self.assertFalse(self.view()["check_failed"])

    def test_without_a_song_list_unused_songs_are_not_counted(self):
        (self.state.STATE_DIR / ".library-songs.json").unlink()
        self.assertIsNone(self.manager.manager_response(self.config, {})[1]["counts"]["library"]["unused"])

    def test_a_song_added_while_orphans_are_moved_stays(self):
        maintenance, trash = importlib.import_module("orphan_maintenance"), importlib.import_module("trash_retention")
        for module in (maintenance, trash):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.enterContext(patch.object(maintenance, "STATE_DIR", self.state.STATE_DIR))
        self.enterContext(patch.object(trash, "has_pending_replacement", return_value=False))
        state = self.saved()
        state["resolved_history"].update({str(self.media / f"Own {number}.flac"): {"title": "x", "artists": [], "memberships": {"gone": "2020-01-01T00:00:00+00:00"}}
                                          for number in (1, 2, 3)})
        self.state.save_playlist_state("playlist-id", state)
        folder = self.media.parent / "trash"
        folder.mkdir()
        move, moved = trash.move_orphan, []

        def add_during_the_first(path, removed, **options):
            if not moved:
                self.add(3, place="end")
            moved.append(path.name)
            return move(path, removed, **options)

        with patch.object(trash, "move_orphan", add_during_the_first):
            self.assertEqual(trash.move_due_orphans(self.config, LeavingRule("days", 30), trash_dir=folder), 2)
        self.assertEqual(moved, ["Own 1.flac", "Own 2.flac"])
        self.local.process_export_requests(self.config)
        self.assertEqual(self.exported(), "abcde3")


if __name__ == "__main__":
    unittest.main()
