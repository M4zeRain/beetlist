import json
import os
import sqlite3
import time
import unittest
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import better_copies
import library_audio
import library_checks
import local_playlist_tracks
import lossless_upgrades
import orphan_maintenance
import orphan_status
import playlist_config
import possible_transcodes
import song_deletion
import state_store
import status_api
import track_files
import track_manager
import track_replacements
import trash_retention
import upgrade_review
from failure_backoff import now_utc
from orphan_settings import save_orphan_grace_days
from playlist_additions import change_additions


def track_id(letter):
    return letter * 22


class SongDeletionTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.media, self.trash, self.requests = (self.root / name for name in ("media", "_trash", "requests"))
        for folder in (self.media, self.trash / "orphaned", self.requests):
            folder.mkdir(parents=True)
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists:\n  - {name: One, playlist_id: one, m3u_name: One.m3u8}\n"
                        "  - {name: Paused, playlist_id: paused, m3u_name: Paused.m3u8, enabled: false}\n")
        self.config = self.root / "settings.sqlite3"
        playlist_config.import_playlist_settings(yaml, self.config)
        states = self.root / "state" / "playlists"
        self.enterContext(patch.object(state_store, "STATE_DIR", states))
        self.enterContext(patch.object(orphan_maintenance, "STATE_DIR", states))
        self.enterContext(patch.object(orphan_status, "PLAYLIST_STATE_DIR", states))
        for module in (local_playlist_tracks, lossless_upgrades, orphan_maintenance, orphan_status, possible_transcodes,
                       song_deletion, status_api, track_files, track_manager, trash_retention, upgrade_review, library_audio):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        for module in (orphan_maintenance, orphan_status, song_deletion):
            self.enterContext(patch.object(module, "TRASH_DIR", self.trash))
        self.database = self.root / "library.db"
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests), "BEETLIST_BEETS_DB": str(self.database), "BEETLIST_MANAGE_TRASH": "1"}))
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, album TEXT, album_id INTEGER, format TEXT, added REAL)")
            db.execute("CREATE TABLE item_attributes (id INTEGER PRIMARY KEY, entity_id INTEGER, key TEXT, value TEXT)")
            db.execute("CREATE TABLE albums (id INTEGER PRIMARY KEY, album TEXT)")
            db.execute("CREATE TABLE album_attributes (id INTEGER PRIMARY KEY, entity_id INTEGER, key TEXT, value TEXT)")
        self.addCleanup(library_checks.rescan.clear)
        self.save()

    # Fixtures

    def song(self, number, name, album=None, absolute=False):
        path = self.media / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(f"audio {number}".encode())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO items VALUES (?, ?, ?, ?, 'Album', ?, 'FLAC', 0)",
                       (number, os.fsencode(path if absolute else name), path.stem, "Artist", album))
            db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, 'spotify_track_id', 'x')", (number,))
            if album:
                db.execute("INSERT OR IGNORE INTO albums VALUES (?, 'Album')", (album,))
                db.execute("INSERT INTO album_attributes (entity_id, key, value) VALUES (?, 'mood', 'x')", (album,))
        local_playlist_tracks.publish_library_songs()
        return path

    def save(self, *paths, playlist="one", **extra):
        tracks = [{"spotify_track_id": track_id(chr(65 + number)), "title": path.stem, "artists": ["Artist"], "album": "Album",
                   "duration_ms": 60000, "path": str(path)} for number, path in enumerate(paths)]
        state_store.save_playlist_state(playlist, {"tracks": tracks, "resolved": tracks, "missing": [], **extra})

    def items(self, table="items", column="id"):
        with closing(sqlite3.connect(self.database)) as db:
            return [row[0] for row in db.execute(f"SELECT {column} FROM {table} ORDER BY 1")]

    def rows(self):
        code, report = track_manager.manager_response(self.config, {})
        self.assertEqual(code, 200, report)
        return {row["title"]: row for row in report["tracks"]}

    def ask(self, *titles, code=200, **choice):
        rows = self.rows()
        status, report = track_manager.manager_action(self.config, "delete", [rows[title]["id"] for title in titles], **choice)
        self.assertEqual(status, code, report)
        return report

    def run_monitor(self):
        return song_deletion.process_deletions(self.config)

    def trashed(self):
        return sorted(path.name for path in (self.trash / "orphaned").glob("*/*") if path.suffix != ".json")

    # The dashboard

    def test_only_unused_library_songs_can_be_deleted_and_the_page_asks_first(self):
        used, first, second = self.song(1, "Used.flac"), self.song(2, "First.flac"), self.song(3, "Second.flac")
        self.save(used)
        state_store.save_track_file_report({str(first): {"library_path": "First.flac", "format": "FLAC", "size_bytes": 1000},
                                            str(second): {"library_path": "Second.flac", "format": "FLAC", "size_bytes": 500}})
        rows = self.rows()
        self.assertEqual({title: "delete" in row["actions"] for title, row in rows.items()}, {"Used": False, "First": True, "Second": True})
        save_orphan_grace_days(self.config, 14, {"orphan_trash_days": 30, "incorrect_copy_days": None, "superseded_copy_days": None})
        orphan_status.publish_report(config_file=self.config, maintain=True)
        asked = self.ask("First", "Second", "Used", code=409)["deletion"]
        self.assertEqual(asked["songs"], [{"title": "First", "artists": ["Artist"], "album": "Album"},
                                          {"title": "Second", "artists": ["Artist"], "album": "Album"}])
        self.assertEqual((asked["count"], asked["size_bytes"], asked["trash"], asked["trash_days"]), (2, 1500, True, 30))
        self.assertEqual(list(self.requests.iterdir()), [])
        report = self.ask("First", "Used", delete="trash")
        self.assertEqual((report["done"], list(report["skipped"].values())), (1, ["in_playlist"]))
        row = self.rows()["First"]
        self.assertEqual((row["reason"], row["actions"]), ("deleting", []))
        self.assertIn("delete", self.rows()["Second"]["actions"])

    def test_without_trash_only_permanent_deletion_is_offered(self):
        song = self.song(1, "Song.flac")
        self.assertFalse(self.ask("Song", code=409)["deletion"]["trash"])
        self.ask("Song", code=409, delete="trash")
        self.ask("Song", code=400, delete="whatever")
        self.assertEqual(list(self.requests.iterdir()), [])
        self.ask("Song", delete="permanent")
        with patch.dict(os.environ, {"BEETLIST_MANAGE_TRASH": ""}):
            self.assertEqual(self.run_monitor(), 1)
        self.assertFalse(song.exists())
        self.assertEqual(self.trashed(), [])

    def test_an_unreadable_playlist_stops_the_dashboard_from_deleting(self):
        self.song(1, "Song.flac")
        (state_store.STATE_DIR / "one.json").write_text("{")
        self.assertNotIn("delete", self.rows()["Song"]["actions"])

    # The monitor

    def queue(self, number, path, permanent=False):
        song_deletion.request_deletion(number, {"path": str(path), "title": path.stem, "artist": "Artist", "album": "Album"}, permanent=permanent)

    def test_a_deleted_song_goes_to_the_trash_with_its_lyrics_and_library_entry(self):
        song, other = self.song(1, "Artist/Song.flac", album=7), self.song(2, "Artist/Other.flac", album=7, absolute=True)
        song.with_suffix(".lrc").write_text("lyrics")
        song.with_suffix(".txt").write_text("words")
        self.queue(1, song)
        self.assertEqual(self.run_monitor(), 1)
        self.assertFalse(song.exists())
        self.assertEqual(self.trashed(), ["Song.flac", "Song.lrc", "Song.txt"])
        self.assertEqual((self.items(), self.items("item_attributes", "entity_id"), self.items("albums")), ([2], [2], [7]))
        self.assertEqual(list(state_store.load_library_songs()), [2])
        self.assertTrue(library_checks.rescan.is_set())
        self.assertEqual(list(self.requests.iterdir()), [])
        self.assertTrue((self.trash / "orphaned" / ".ndignore").is_file())
        self.queue(2, other)
        self.run_monitor()
        self.assertEqual((self.items(), self.items("albums"), self.items("album_attributes")), ([], [], []))

    def test_a_deleted_song_leaves_the_saved_report_at_once(self):
        song, other = self.song(1, "Song.flac"), self.song(2, "Other.flac")
        state_store.save_orphan_report({"maintenance_enabled": True, "tracks": [
            {"file": path.name, "status": "waiting", "eligible_at": "2027-01-02T00:00:00+00:00"} for path in (song, other)] + [
            {"file": song.name, "status": "in_trash"}]})
        song_deletion.request_deletion(1, state_store.load_library_songs()[1], permanent=True)
        self.assertEqual(song_deletion.process_deletions(self.config), 1)
        report = state_store.load_orphan_report()
        self.assertEqual([(row["file"], row["status"]) for row in report["tracks"]], [("Other.flac", "waiting"), ("Song.flac", "in_trash")])
        self.assertTrue(report["maintenance_enabled"])

    def test_deleted_songs_are_listed_and_expire_with_the_orphan_setting(self):
        song = self.song(1, "Song.flac")
        self.queue(1, song)
        self.run_monitor()
        [row] = orphan_status.publish_report(config_file=self.config, maintain=True)["tracks"]
        self.assertEqual((row["title"], row["artists"], row["archive_reason"], row["status"], row["original_file"], row["orphaned_at"]),
                         ("Song", ["Artist"], "deleted_by_user", "in_trash", "Song.flac", None))
        self.assertNotIn("delete_at", row)
        # BeetList 0.8 needs this time for every file in the trash, if someone goes back to it.
        [record] = (self.trash / "orphaned").glob("*/archive.json")
        self.assertIsNotNone(datetime.fromisoformat(json.loads(record.read_text())["orphaned_at"]).utcoffset())
        save_orphan_grace_days(self.config, 14, {"orphan_trash_days": 3, "incorrect_copy_days": None, "superseded_copy_days": None})
        [row] = orphan_status.publish_report(config_file=self.config, maintain=True)["tracks"]
        self.assertIn("delete_at", row)
        self.assertNotIn("deletion_blocked", row)
        with patch.object(trash_retention, "now_utc", return_value=now_utc() + timedelta(days=4)):
            report = orphan_status.publish_report(config_file=self.config, maintain=True)
        self.assertEqual((report["tracks"], [path.name for path in (self.trash / "orphaned").iterdir()]), ([], [".ndignore"]))

    def test_permanent_deletion_leaves_nothing_but_shared_lyrics(self):
        song, twin, alone = self.song(1, "Song.flac"), self.song(2, "Song.mp3"), self.song(3, "Alone.flac")
        song.with_suffix(".lrc").write_text("both use this")
        alone.with_suffix(".lrc").write_text("lyrics")
        self.queue(1, song, permanent=True)
        self.queue(3, alone, permanent=True)
        self.assertEqual(self.run_monitor(), 2)
        self.assertEqual(sorted(path.name for path in self.media.iterdir()), ["Song.lrc", "Song.mp3"])
        self.assertEqual((self.items(), self.trashed(), twin.exists()), ([2], [], True))

    def test_every_reason_to_keep_a_file(self):
        def in_playlist(path):
            self.save(path)

        def in_paused_playlist(path):
            self.save(path, playlist="paused")

        def relative_path(path):
            self.save(path)
            state = state_store.load_playlist_state("one")
            for track in state["resolved"]:
                track["path"] = path.name
            state_store.save_playlist_state("one", state)

        def added_by_you(path):
            with playlist_config.open_settings(self.config, mode="rw") as db, db:
                db.execute("UPDATE playlists SET config = json_set(config, '$.local_entries', json(?)) WHERE json_extract(config, '$.playlist_id') = 'paused'",
                           (json.dumps([{"id": "a" * 32, "beets_id": 1, "change": 1, "after": None}]),))

        def reported(path):
            self.enterContext(patch.object(song_deletion, "has_pending_replacement", return_value=True))

        def reviewed(path):
            self.enterContext(patch.object(song_deletion, "files_in_review", return_value={path: {track_id("A")}}))

        def other_file(path):
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("UPDATE items SET path = ? WHERE id = 1", (b"Elsewhere.flac",))

        def a_link(path):
            path.rename(self.root / "outside.flac")
            path.symlink_to(self.root / "outside.flac")

        for permanent in (False, True):
            for change in (in_playlist, in_paused_playlist, relative_path, added_by_you, reported, reviewed, other_file, a_link):
                with self.subTest(change.__name__, permanent=permanent):
                    self.setUp()
                    song = self.song(1, "Song.flac")
                    self.queue(1, song, permanent=permanent)
                    change(song)
                    with self.assertLogs("song_deletion", "INFO"):
                        self.assertEqual(self.run_monitor(), 0)
                    self.assertTrue(song.exists())
                    self.assertEqual((self.items(), self.trashed(), list(self.requests.iterdir())), ([1], [], []))
                    self.doCleanups()

    def test_what_cannot_be_checked_or_done_is_shown_and_can_be_tried_again(self):
        song = self.song(1, "Song.flac")

        def broken_playlist():
            (state_store.STATE_DIR / "one.json").write_text("{")

        def unchecked_playlist():
            (state_store.STATE_DIR / "one.json").unlink()

        def no_trash():
            self.enterContext(patch.dict(os.environ, {"BEETLIST_MANAGE_TRASH": "0"}))

        for change in (broken_playlist, unchecked_playlist, no_trash):
            with self.subTest(change.__name__):
                self.queue(1, song)
                change()
                with self.assertLogs("song_deletion", "WARNING"):
                    self.assertEqual(self.run_monitor(), 0)
                self.assertEqual(self.run_monitor(), 0)
                self.assertTrue(song.exists())
                self.assertTrue(song_deletion.saved_requests()[1]["failed"])
                self.save()
        row = self.rows()["Song"]
        self.assertEqual((row["reason"], "delete" in row["actions"]), ("delete_failed", True))
        os.environ["BEETLIST_MANAGE_TRASH"] = "1"
        self.queue(1, song)
        self.assertEqual(self.rows()["Song"]["reason"], "deleting")
        self.assertEqual(self.run_monitor(), 1)
        self.assertEqual((song.exists(), self.trashed()), (False, ["Song.flac"]))

    def test_a_restart_between_any_two_steps_finishes_the_deletion(self):
        class Stop(BaseException):
            pass

        names = [(state_store, "_write_json"), (song_deletion, "_write_json"), (trash_retention, "_write_json"), (trash_retention, "copy_audio"),
                 (song_deletion, "forget_library_entry"), (song_deletion, "publish_library_songs")]
        for permanent in (False, True):
            step = 0
            while True:
                step += 1
                with self.subTest(step=step, permanent=permanent):
                    self.setUp()
                    song, _ = self.song(1, "Song.flac", album=7), self.song(2, "Other.flac")
                    song.with_suffix(".lrc").write_text("lyrics")
                    self.queue(1, song, permanent=permanent)
                    calls = 0

                    def interrupted(original):
                        def call(*args, **kwargs):
                            nonlocal calls
                            calls += 1
                            if calls == step:
                                raise Stop
                            result = original(*args, **kwargs)
                            calls += 1
                            if calls == step:
                                raise Stop
                            return result
                        return call

                    stopped = False
                    with patch.object(Path, "unlink", interrupted(Path.unlink)):
                        patches = [patch.object(module, name, interrupted(getattr(module, name))) for module, name in names if hasattr(module, name)]
                        for each in patches:
                            each.start()
                        try:
                            self.run_monitor()
                        except Stop:
                            stopped = True
                        finally:
                            for each in patches:
                                each.stop()
                    self.run_monitor()
                    self.assertFalse(song.exists() or song.with_suffix(".lrc").exists())
                    self.assertEqual((self.items(), self.items("albums"), list(self.requests.iterdir())), ([2], [], []))
                    self.assertEqual(self.trashed(), [] if permanent else ["Song.flac", "Song.lrc"])
                    self.assertEqual(list(state_store.load_library_songs()), [2])
                    self.doCleanups()
                if not stopped:
                    break
            self.assertGreater(step, 8)

    def test_a_song_added_to_a_playlist_during_an_interrupted_deletion_stays(self):
        song = self.song(1, "Song.flac")
        self.queue(1, song)
        with patch.object(trash_retention, "copy_audio", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.run_monitor()
        self.save(song)
        self.assertEqual(self.run_monitor(), 0)
        self.assertEqual((song.exists(), self.items(), list(self.requests.iterdir())), (True, [1], []))

    def test_nothing_is_forgotten_while_the_library_is_not_there(self):
        song = self.song(1, "Song.flac")
        self.queue(1, song, permanent=True)
        with patch.object(song_deletion, "MEDIA_DIR", self.root / "gone"), patch.object(local_playlist_tracks, "MEDIA_DIR", self.root / "gone"):
            self.assertEqual(self.run_monitor(), 0)
        self.assertEqual(self.items(), [1])
        self.assertTrue(song.exists())

    def test_a_busy_library_database_does_not_leave_a_deleted_song_behind(self):
        for permanent in (False, True):
            with self.subTest(permanent=permanent):
                self.setUp()
                song, _ = self.song(1, "Song.flac"), self.song(2, "Other.flac")
                self.queue(1, song, permanent=permanent)
                with patch.object(song_deletion, "forget_library_entry", side_effect=sqlite3.OperationalError("database is locked")):
                    with self.assertLogs("song_deletion", "WARNING") as logs:
                        self.assertEqual((self.run_monitor(), self.run_monitor()), (0, 0))
                self.assertEqual((song.exists(), self.items(), len(logs.records)), (False, [1, 2], 1))
                self.assertEqual(self.run_monitor(), 1)
                self.assertEqual((self.items(), list(self.requests.iterdir())), ([2], []))
                self.doCleanups()

    def approve(self, kind, original):
        job = {"track_id": track_id("A"), "original_path": str(original), "status": "approved", "approval_id": "a" * 32}
        if kind == "upgrade":
            name = f"approve-upgrade-{job['track_id']}.json"
        else:
            (self.requests / "queue").mkdir(exist_ok=True)
            self.enterContext(patch.object(track_replacements, "replacement_queue", return_value=self.requests / "queue"))
            name = f"queue/replacement-{track_replacements.library_copy_id(original)}.json"
        (self.requests / name).write_text(json.dumps(job))

    def unused(self):
        [row] = track_manager.manager_response(self.config, {"show": "unused"})[1]["tracks"]
        return row["actions"]

    def test_the_new_file_of_an_unfinished_change_stays(self):
        for kind in ("upgrade", "replacement"):
            for name in ("Song.flac", f"Song [{track_id('A')}].flac"):
                with self.subTest(kind, name=name):
                    self.setUp()
                    # beets knows the new file already, but the playlist still names the old one.
                    old, new = self.media / "Song.mp3", self.song(1, name)
                    self.save(old)
                    self.assertIn("delete", self.unused())
                    self.approve(kind, old)
                    self.assertNotIn("delete", self.unused())
                    self.queue(1, new)
                    with self.assertLogs("song_deletion", "INFO"):
                        self.assertEqual(self.run_monitor(), 0)
                    self.assertEqual((new.exists(), self.items(), list(self.requests.glob("delete-*"))), (True, [1], []))
                    self.doCleanups()

    def test_a_file_that_was_replaced_after_the_click_stays(self):
        song = self.song(1, "Song.flac")
        self.queue(1, song, permanent=True)
        time.sleep(.02)
        other = self.media / "new"
        other.write_bytes(b"other audio")
        other.replace(song)
        with self.assertLogs("song_deletion", "INFO"):
            self.assertEqual(self.run_monitor(), 0)
        self.assertEqual((song.read_bytes(), list(self.requests.iterdir())), (b"other audio", []))

    def test_an_old_request_says_nothing_about_another_song_with_its_number(self):
        song = self.song(1, "Song.flac")
        self.queue(1, self.media / "Earlier.flac")
        self.assertIsNone(self.rows()["Song"]["reason"])
        self.assertIn("delete", self.rows()["Song"]["actions"])
        self.assertTrue(song.exists())

    def test_many_songs_do_not_read_every_waiting_request(self):
        song = self.song(1, "Song.flac")
        for number in range(2, 30):
            self.queue(number, song)
        with patch.object(song_deletion, "_read_json", wraps=song_deletion._read_json) as read:
            self.queue(1, song)
        self.assertLessEqual(read.call_count, 1)

    def test_a_song_that_is_being_deleted_cannot_be_added_to_a_playlist(self):
        first, second = self.song(1, "First.flac"), self.song(2, "Second.flac")
        self.save()
        self.queue(1, first)

        def add(*songs):
            return change_additions(self.config, "one", {"action": "add", "songs": list(songs), "place": "end"})

        self.assertEqual(add(1)[0], 409)
        code, result = add(1, 2)
        self.assertEqual((code, result["done"], result["skipped"]), (200, 1, 1))
        self.run_monitor()
        self.assertEqual((first.exists(), second.exists()), (False, True))

    def test_the_monitor_needs_no_write_access_to_the_settings(self):
        song = self.song(1, "Song.flac")
        better_copies.accept(self.config, song, "digest")
        self.queue(1, song)
        with patch.object(better_copies, "open_settings", side_effect=lambda config, mode="ro": (
                self.fail("The monitor wrote to the settings.") if mode != "ro" else playlist_config.open_settings(config, mode=mode))):
            self.assertEqual(self.run_monitor(), 1)
        self.assertEqual((song.exists(), self.items()), (False, []))

    def test_marks_of_a_deleted_file_are_forgotten(self):
        song, other = self.song(1, "Song.flac"), self.song(2, "Other.flac")
        self.save()
        better_copies.accept(self.config, other, "digest")
        better_copies.accept(self.config, song, "digest")
        better_copies.mark(self.config, track_id("Z"), song, "digest")
        better_copies.accept(self.config, song, "digest")
        self.ask("Song", delete="permanent")
        self.assertEqual((better_copies.accepted_copies(self.config), better_copies.saved_marks(self.config)), ({str(other): "digest"}, {}))

    def test_a_long_list_is_deleted_in_several_passes(self):
        for number in (1, 2, 3):
            self.queue(number, self.song(number, f"Song {number}.flac"))
        with patch.object(song_deletion, "PASS_SECONDS", 1), patch("song_deletion.time.monotonic", side_effect=[0, 0, 0.5, 2]):
            self.assertEqual(self.run_monitor(), 2)
        self.assertEqual((self.items(), len(list(self.requests.iterdir()))), ([3], 1))
        self.assertEqual(self.run_monitor(), 1)

    def test_damaged_requests_are_ignored(self):
        song = self.song(1, "Song.flac")
        for name, text in (("delete-song-1.json", "{"), ("delete-song-x.json", "{}"), ("delete-song-2.json", '{"path": 3}'),
                           ("delete-song-3.json", json.dumps({"path": "/etc/passwd", "permanent": True, "requested_at": "now"}))):
            (self.requests / name).write_text(text)
        self.assertEqual(self.run_monitor(), 0)
        self.assertTrue(song.exists() and Path("/etc/passwd").exists())
        self.assertEqual(self.rows()["Song"]["reason"], None)


if __name__ == "__main__":
    unittest.main()
