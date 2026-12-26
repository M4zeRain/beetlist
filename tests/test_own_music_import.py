import errno
import json
import os
import shutil
import sqlite3
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mediafile import MediaFile

from own_music_case import FIRST, SECOND, THIRD, write_song
from test_own_music_prepare import PrepareCase

import beets_query
import library_checks
import local_playlist_tracks
import orphan_maintenance
import own_music
import own_music_import
import own_music_match
import own_music_library
import own_music_prepare
import playlist_config
import playlist_writer
import replacement_apply
import song_deletion
import state_store
import sync_playlist
import track_replacements
import trash_retention
from track_ids import read_ids


SCHEMA = """
CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, album TEXT, album_id INTEGER, added REAL);
CREATE TABLE item_attributes (id INTEGER PRIMARY KEY, entity_id INTEGER, key TEXT, value TEXT, UNIQUE(entity_id, key) ON CONFLICT REPLACE);
CREATE TABLE albums (id INTEGER PRIMARY KEY, album TEXT, artpath BLOB);
CREATE TABLE album_attributes (id INTEGER PRIMARY KEY, entity_id INTEGER, key TEXT, value TEXT);
"""


class ImportCase(PrepareCase):
    def setUp(self):
        super().setUp()
        self.trash, self.playlists, self.database = self.root / "_trash", self.root / "playlists", self.root / "library.db"
        for folder in (self.trash, self.playlists, self.media):
            folder.mkdir()
        states = self.root / "state"
        for module in (local_playlist_tracks, orphan_maintenance, own_music, own_music_import, own_music_library, replacement_apply,
                       song_deletion, sync_playlist, track_replacements, trash_retention, beets_query, playlist_writer):
            if hasattr(module, "MEDIA_DIR"):
                self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
            if hasattr(module, "TRASH_DIR"):
                self.enterContext(patch.object(module, "TRASH_DIR", self.trash))
        for module in (replacement_apply, playlist_writer):
            self.enterContext(patch.object(module, "PLAYLIST_DIR", self.playlists))
        self.enterContext(patch.object(orphan_maintenance, "STATE_DIR", states))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(self.database)}))
        self.addCleanup(library_checks.rescan.clear)
        self.create_library()

    def create_library(self):
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript(SCHEMA)
        self.synced = []
        self.enterContext(patch.object(own_music_import, "run_beets", side_effect=self.beets))
        self.enterContext(patch.object(own_music_import, "sync_playlist", side_effect=lambda playlist_id, *_, **__: self.synced.append(playlist_id)))

    def beets(self, record, *args):
        """Stand in for beets, with its file names and database."""
        with closing(sqlite3.connect(self.database)) as db, db:
            if args[0] == "import":
                folder = Path(args[-1])
                files = sorted(path for path in folder.iterdir() if path.suffix != ".jpg")
                album = None if "-s" in args else db.execute("INSERT INTO albums (album) VALUES ('Album')").lastrowid
                for path in files:
                    audio = MediaFile(path)
                    db.execute("INSERT INTO items (path, title, artist, album, album_id, added) VALUES (?, ?, ?, ?, ?, 1)",
                               (os.fsencode(path.relative_to(self.media)), audio.title, audio.artist, audio.album, album))
                return
            self.assertEqual(args[0], "move")
            for query in args[1:]:
                if query == ",":
                    continue
                item = int(query.removeprefix("id:"))
                saved, title, artist = db.execute("SELECT path, title, artist FROM items WHERE id = ?", (item,)).fetchone()
                source, number = Path(os.fsdecode(saved)), 1
                target = self.media / artist / f"{title}{source.suffix}"
                while target.exists():
                    target, number = target.with_stem(f"{title}.{number}"), number + 1
                target.parent.mkdir(exist_ok=True)
                (self.media / source).replace(target)
                db.execute("UPDATE items SET path = ? WHERE id = ?", (os.fsencode(target.relative_to(self.media)), item))

    def rows(self, query, *values):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute(query, values).fetchall()

    def owned(self, name, number, **tags):
        """Add a song that is in the library already."""
        path = write_song(self.media / name, **{"title": "Song 1", "artist": "Artist", **tags})
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO items (id, path, title, artist, added) VALUES (?, ?, ?, ?, 0)",
                       (number, os.fsencode(path.relative_to(self.media)), tags.get("title", "Song 1"), "Artist"))
        local_playlist_tracks.publish_library_songs()
        return path

    def saved(self, playlist_id="road", *, tracks=(), files=None, name="Road trip", local=()):
        """Save a checked playlist with its file, as the monitor does. Without a file, a track is missing."""
        files = files or {}
        rows = [{"spotify_track_id": track_id, "title": title, "artists": ["Artist"], "album": "Album", "isrc": "", "duration_ms": 60000}
                for track_id, title in tracks]
        resolved = [{**row, "path": str(files[row["spotify_track_id"]])} for row in rows if row["spotify_track_id"] in files]
        export = playlist_writer.write_m3u8(f"{playlist_id}.m3u8", [*resolved, *local], source_id=playlist_id, source_url="x")
        state_store.save_playlist_state(playlist_id, {
            "playlist_id": playlist_id, "name": name, "snapshot_id": "s", "tracks": rows, "resolved": resolved,
            "missing": [row for row in rows if row["spotify_track_id"] not in files], "m3u_path": str(export),
            **({"local_tracks": list(local)} if local else {})})
        return export

    def library_files(self):
        return sorted(path for path in self.media.rglob("*") if path.is_file())

    def ready_import(self, songs=None, **options):
        [record] = self.scan()
        chosen = {str(song["id"]): {"tracks": [], "choice": None, "replaces": []} for song in record["songs"]}
        chosen.update(songs or {})
        self.ask(record, "approve", songs=chosen, **{"convert": False, "delete_originals": False, "upgrade": False, **options})
        record = self.prepare(record)
        self.assertEqual((record["status"], record["error"]), ("ready", None))
        return record

    def carry_out(self, record):
        own_music_import.import_next(self.config)
        return own_music.load_import(record["key"])

    def path_of(self, item):
        return self.media / os.fsdecode(self.rows("SELECT path FROM items WHERE id = ?", item)[0][0])

    def lines(self, export):
        return [line for line in export.read_text().splitlines() if not line.startswith("#")]


class ImportTests(ImportCase):
    def test_an_album_goes_into_the_library_as_the_users_own_music(self):
        folder = self.album()
        (folder / "cover.jpg").write_bytes(b"cover")
        self.saved(tracks=[(FIRST, "Song 1")])
        record = self.carry_out(self.ready_import({"1": {"tracks": [FIRST], "choice": None, "replaces": []}}))
        self.assertEqual((record["status"], record["error"]), ("imported", None))
        self.assertEqual(len(self.rows("SELECT * FROM albums")), 1)
        paths = [Path(song["library_path"]) for song in record["songs"]]
        self.assertEqual([path.relative_to(self.media).as_posix() for path in paths], ["Artist/Song 1.flac", "Artist/Song 2.flac"])
        self.assertEqual([read_ids(path)[0] for path in paths], [[FIRST], []])
        self.assertEqual((self.media / "Artist/cover.jpg").read_bytes(), b"cover")
        self.assertEqual(self.rows("SELECT DISTINCT key, value FROM item_attributes"), [("own_music", record["key"])])
        self.assertEqual(self.synced, ["road"])
        self.assertTrue(library_checks.rescan.is_set())
        self.assertEqual(sorted(song["title"] for song in state_store.load_library_songs().values()), ["Song 1", "Song 2"])
        own_music_prepare.finish_next()
        self.assertEqual(own_music.load_import(record["key"])["status"], "done")
        self.assertTrue(all(path.is_file() for path in paths))

    def test_a_chosen_library_song_with_another_name_is_replaced_and_keeps_its_place(self):
        old = self.owned("Old/The Dragon Hunter Theme Song.flac", 7, title="The Dragon Hunter Theme Song")
        entry = {"id": "a" * 32, "beets_id": 7, "after": None, "occurrence": 1, "change": 1}
        with playlist_config.open_settings(self.config, mode="rw") as db, db:
            db.execute("UPDATE playlists SET config = json_set(config, '$.local_entries', json(?))", (json.dumps([entry]),))
        export = self.saved(local=[{"id": entry["id"], "beets_id": 7, "path": str(old), "title": "The Dragon Hunter Theme Song"}])
        write_song(self.inbox / "song.flac", title="The Dragon Hunters Song", artist="Artist")
        [record] = self.scan()
        [near] = own_music_match.Catalog(self.config).propose(record["songs"][0])["files"]
        self.assertEqual((near["path"], near["chosen"]), (str(old), False))
        choice = {"tracks": [], "files": [str(old)], "choice": "use", "replaces": [str(old)]}
        record = self.carry_out(self.ready_import({"1": choice}))
        self.assertEqual((record["status"], record["error"]), ("imported", None))
        self.assertFalse(old.exists())
        self.assertEqual(self.rows("SELECT id, title FROM items"), [(7, "The Dragon Hunters Song")])
        [line] = self.lines(export)
        self.assertTrue(line.endswith("The Dragon Hunters Song.flac"), line)

    def test_the_library_file_is_named_after_the_names_that_the_user_entered(self):
        write_song(self.inbox / "Artist - Radio Song (HD).mp3.flac", title="Radio Song (HD).mp3", artist="Artist")
        [record] = self.scan()
        self.ask(record, "tags", songs={"1": {"title": "Theme Song"}})
        record = self.carry_out(self.ready_import())
        [path] = [Path(song["library_path"]) for song in record["songs"]]
        self.assertEqual((record["status"], path.stem.endswith("Theme Song"), "mp3" in path.name), ("imported", True, False), path)

    def test_a_replaced_file_goes_to_the_trash_and_its_places_stay(self):
        old = self.owned("Old/Song 1.flac", 7, spotify_track_id=FIRST)
        entry = {"id": "a" * 32, "beets_id": 7, "after": None, "occurrence": 1, "change": 1}
        with playlist_config.open_settings(self.config, mode="rw") as db, db:
            db.execute("UPDATE playlists SET config = json_set(config, '$.local_entries', json(?))", (json.dumps([entry]),))
        export = self.saved(tracks=[(FIRST, "Song 1"), (SECOND, "Other name")], files={FIRST: old, SECOND: old},
                            local=[{"id": entry["id"], "beets_id": 7, "path": str(old), "title": "Song 1"}])
        self.album(songs=1)
        record = self.carry_out(self.ready_import({"1": {"tracks": [FIRST], "choice": "use", "replaces": [str(old)]}}))
        self.assertEqual(record["status"], "imported")
        new = Path(record["songs"][0]["library_path"])
        self.assertFalse(old.exists())
        self.assertEqual(read_ids(new)[0], [FIRST, SECOND])
        self.assertEqual(self.rows("SELECT id FROM items"), [(7,)])
        self.assertEqual((record["songs"][0]["item_id"], self.path_of(7)), (7, new))
        self.assertEqual(self.rows("SELECT entity_id, value FROM item_attributes WHERE key = 'own_music'"), [(7, record["key"])])
        self.assertEqual(self.lines(export), [os.path.relpath(new, self.playlists)] * 3)
        [receipt] = [json.loads(path.read_text()) for path in self.trash.glob("orphaned/*/archive.json")]
        self.assertEqual((receipt["reason"], receipt["original_file"]), ("superseded_by_own_music", "Old/Song 1.flac"))
        self.assertTrue(receipt["archived_at"] and receipt["orphaned_at"])

    def test_two_replaced_files_with_places_both_follow(self):
        first, second = (self.owned(f"Old/{number}.flac", number) for number in (3, 5))
        entries = [{"id": letter * 32, "beets_id": number, "after": None, "occurrence": 1, "change": 1} for letter, number in (("a", 3), ("b", 5))]
        with playlist_config.open_settings(self.config, mode="rw") as db, db:
            db.execute("UPDATE playlists SET config = json_set(config, '$.local_entries', json(?))", (json.dumps(entries),))
        self.saved(local=[{"id": entry["id"], "beets_id": entry["beets_id"], "path": str(path), "title": "x"} for entry, path in zip(entries, (first, second))])
        self.album(songs=1)
        record = self.carry_out(self.ready_import({"1": {"tracks": [], "choice": "use", "replaces": [str(first), str(second)]}}))
        self.assertEqual(record["status"], "imported")
        self.assertEqual(self.rows("SELECT id FROM items"), [(5,)])
        [playlist] = playlist_config.load_playlists(self.config)
        self.assertEqual([entry["beets_id"] for entry in playlist["local_entries"]], [5, 5])

    def test_keeping_both_marks_the_new_file(self):
        old = self.owned("Old/Song 1.flac", 7, spotify_track_id=FIRST)
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        self.album(songs=1)
        record = self.carry_out(self.ready_import({"1": {"tracks": [FIRST], "choice": "both", "replaces": []}}))
        self.assertTrue(old.exists())
        self.assertEqual(self.rows("SELECT entity_id, value FROM item_attributes WHERE key = 'own_music_declined'"),
                         [(record["songs"][0]["item_id"], FIRST)])

    def test_a_lossy_song_can_ask_for_upgrades(self):
        self.album(songs=1)
        record = self.ready_import(upgrade=True)
        own_music.save_import({**record, "songs": [{**record["songs"][0], "lossless": False}]})
        self.carry_out(record)
        self.assertIn(("own_music_upgrade", "1"), self.rows("SELECT key, value FROM item_attributes"))

    def test_the_library_must_be_the_one_the_user_saw(self):
        old = self.owned("Old/Song 1.flac", 7)
        self.album(songs=1)
        record = self.ready_import({"1": {"tracks": [], "choice": "use", "replaces": [str(old)]}})
        self.owned("Old/Again.flac", 8)
        record = self.carry_out(record)
        self.assertEqual((record["status"], record["error"], record["decision"]), ("waiting", "library_changed", None))
        self.assertEqual(len(self.rows("SELECT * FROM items")), 2)

    def test_it_waits_for_other_changes_to_the_same_file(self):
        old = self.owned("Old/Song 1.flac", 7)
        self.album(songs=1)
        record = self.ready_import({"1": {"tracks": [], "choice": "use", "replaces": [str(old)]}})
        with patch.object(own_music_import, "files_of_unfinished_changes", return_value={old}):
            self.assertEqual(self.carry_out(record)["status"], "ready")
        own_music_prepare.request_action(record["key"], {"action": "cancel"})
        self.assertEqual(self.carry_out(record)["status"], "ready")
        own_music_prepare.process_requests(self.config)
        self.assertEqual(own_music.load_import(record["key"])["status"], "waiting")

    def test_a_library_that_is_not_mounted_is_left_alone(self):
        old = self.owned("Song.flac", 7, title="Unrelated")
        self.album(songs=1)
        record = self.ready_import()
        old.unlink()
        self.assertEqual(self.carry_out(record)["status"], "ready")

    def test_a_failed_import_leaves_nothing_behind(self):
        self.album()
        record = self.ready_import()

        def broken(record, *args):
            self.beets(record, *args)
            raise subprocess.CalledProcessError(1, "beet")

        with patch.object(own_music_import, "run_beets", side_effect=broken), self.assertLogs(own_music_import.LOG, "ERROR"):
            failed = self.carry_out(record)
        self.assertEqual((failed["status"], failed["error"]), ("failed", "beets"))
        self.assertEqual((self.rows("SELECT * FROM items"), self.rows("SELECT * FROM albums")), ([], []))
        self.assertEqual(self.ask(record, "retry")["status"], "ready")
        self.assertEqual(self.carry_out(record)["status"], "imported")

    def test_a_failed_import_can_be_taken_back_while_the_library_is_unchanged(self):
        self.album()
        record = self.ready_import()
        with patch.object(own_music_import, "run_beets", side_effect=subprocess.CalledProcessError(1, "beet")), \
                self.assertLogs(own_music_import.LOG, "ERROR"):
            self.carry_out(record)
        self.assertEqual(self.ask(record, "cancel")["status"], "waiting")

    def test_beets_must_have_added_every_song(self):
        self.album()
        record = self.ready_import()
        with patch.object(own_music_import, "run_beets"), self.assertLogs(own_music_import.LOG, "ERROR"):
            self.assertEqual(self.carry_out(record)["error"], "beets")

    def test_a_report_of_the_replaced_file_is_closed(self):
        old = self.owned("Old/Song 1.flac", 7, spotify_track_id=FIRST)
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        request = self.requests / f"replacement-{track_replacements.library_copy_id(old)}.json"
        request.write_text(json.dumps({"track_id": FIRST, "status": "failed", "original_path": str(old)}))
        self.album(songs=1)
        self.carry_out(self.ready_import({"1": {"tracks": [FIRST], "choice": "use", "replaces": [str(old)]}}))
        self.assertFalse(request.exists())

    def test_a_song_added_to_a_playlist_before_the_import_finds_its_file(self):
        self.album(songs=1)
        self.saved(tracks=[(THIRD, "Unrelated")])
        record = self.ready_import()
        entry = {"id": "a" * 32, "beets_id": own_music.waiting_id(record["key"], 1), "after": None, "occurrence": 1, "change": 1}
        with playlist_config.open_settings(self.config, mode="rw") as db, db:
            db.execute("UPDATE playlists SET config = json_set(config, '$.local_entries', json(?))", (json.dumps([entry]),))
        self.assertLess(entry["beets_id"], 0)
        self.assertEqual(playlist_config.load_playlists(self.config)[0]["local_entries"], [entry])
        record = self.carry_out(record)
        item = record["songs"][0]["item_id"]
        self.assertEqual(playlist_config.load_playlists(self.config)[0]["local_entries"][0]["beets_id"], item)
        self.assertEqual(playlist_config.load_enabled_sqlite_playlist(self.config, "road")["local_entries"][0]["beets_id"], item)
        self.assertEqual(self.synced, ["road"])
        local_playlist_tracks.change_entries(self.config, "road", lambda entries: self.assertEqual(entries[0]["beets_id"], item))

    def test_a_playlist_that_is_busy_is_updated_later(self):
        self.album(songs=1)
        self.saved(tracks=[(FIRST, "Song 1")])
        record = self.ready_import({"1": {"tracks": [FIRST], "choice": None, "replaces": []}})
        with patch.object(own_music_import, "sync_playlist", side_effect=state_store.ReconciliationBusy("busy")):
            self.assertEqual(self.carry_out(record)["status"], "importing")
        self.assertEqual(self.carry_out(record)["status"], "imported")
        self.assertEqual(self.synced, ["road"])

    def test_a_restart_at_any_step_goes_on(self):
        steps = ("copy_to_library", "run_beets", "save_items", "move_into_place", "note_old_entries", "copy_covers", "save_playlists", "archive_song", "take_over_entry",
                 "close_report", "save_imported_ids", "affected_playlists", "publish_library_songs", "record_audio_successes", "sync_playlist")
        for step in steps:
            for after in (False, True):
                with self.subTest(step=step, after=after):
                    # A fresh library for every case.
                    for folder in (self.media, self.trash, self.playlists, self.own, self.root / "state"):
                        shutil.rmtree(folder, ignore_errors=True)
                    for folder in (self.media, self.trash, self.playlists, self.own):
                        folder.mkdir()
                    own_music.create_folders()
                    self.scanner = own_music.Scanner()
                    with closing(sqlite3.connect(self.database)) as db, db:
                        for table in ("items", "item_attributes", "albums"):
                            db.execute(f"DELETE FROM {table}")
                    old = self.owned("Old/Song 1.flac", 7, spotify_track_id=FIRST)
                    export = self.saved(tracks=[(FIRST, "Song 1"), (SECOND, "Song 2")], files={FIRST: old})
                    self.album()
                    record = self.ready_import({"1": {"tracks": [FIRST], "choice": "use", "replaces": [str(old)]},
                                                "2": {"tracks": [SECOND], "choice": None, "replaces": []}})
                    real = getattr(own_music_import, step)

                    def stop(*args, **kwargs):
                        if after:
                            real(*args, **kwargs)
                        raise KeyboardInterrupt

                    with patch.object(own_music_import, step, side_effect=stop), self.assertRaises(KeyboardInterrupt):
                        own_music_import.import_next(self.config)
                    record = self.carry_out(record)
                    self.assertEqual((record["status"], record["error"]), ("imported", None))
                    self.assertEqual(sorted(row[0] for row in self.rows("SELECT id FROM items")), sorted(song["item_id"] for song in record["songs"]))
                    self.assertEqual(record["songs"][0]["item_id"], 7)
                    self.assertEqual(self.lines(export), [os.path.relpath(record["songs"][0]["library_path"], self.playlists)])
                    self.assertFalse(old.exists())
                    self.assertEqual(len(list(self.trash.glob("orphaned/*/Song 1.flac"))), 1)
                    self.assertTrue(all(Path(song["library_path"]).is_file() for song in record["songs"]))
                    self.assertEqual(self.library_files(), sorted(Path(song["library_path"]) for song in record["songs"]))
                    self.assertEqual([path for path in self.media.iterdir() if path.name.startswith(".")], [])


class TakenBackTests(ImportCase):
    """An import that fails before it replaces a file leaves the library as it was."""

    def fail_at(self, step, record, error=None, *, after=False):
        real = getattr(own_music_import, step)

        def stop(*args, **kwargs):
            if after:
                real(*args, **kwargs)
            raise error or OSError(errno.EIO, "Input/output error")

        with patch.object(own_music_import, step, side_effect=stop), self.assertLogs(own_music_import.LOG, "ERROR"):
            return self.carry_out(record)

    def test_every_step_before_a_file_is_replaced_is_taken_back(self):
        old = self.owned("Old/Song 1.flac", 7, spotify_track_id=FIRST)
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        self.album()
        record = self.ready_import({"1": {"tracks": [FIRST], "choice": "use", "replaces": [str(old)]}})
        for step in ("copy_to_library", "run_beets", "save_items", "move_into_place", "note_old_entries"):
            for after in (False, True):
                with self.subTest(step=step, after=after):
                    failed = self.fail_at(step, record, after=after)
                    self.assertEqual((failed["status"], failed["error"]), ("failed", "unknown"))
                    self.assertEqual([path for path in self.media.rglob("*") if path.is_dir()], [self.media / "Old"])
                    self.assertEqual(self.library_files(), [old])
                    self.assertEqual(self.rows("SELECT id FROM items"), [(7,)])
                    self.assertFalse(any("item_id" in song or "library_path" in song or "old_ids" in song for song in failed["songs"]))
                    self.assertEqual(self.ask(record, "retry")["status"], "ready")
        self.assertEqual(self.ask(record, "cancel")["status"], "waiting")

    def test_a_failure_while_files_are_replaced_can_only_go_forward(self):
        old = self.owned("Old/Song 1.flac", 7, spotify_track_id=FIRST)
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        self.album(songs=1)
        record = self.ready_import({"1": {"tracks": [FIRST], "choice": "use", "replaces": [str(old)]}})
        self.assertTrue(self.fail_at("archive_song", record)["begun"])
        self.assertEqual(self.ask(record, "cancel")["status"], "failed")
        self.assertEqual(self.ask(record, "retry")["status"], "importing")
        self.assertEqual(self.carry_out(record)["status"], "imported")

    def test_the_replaced_file_does_not_compete_with_the_new_one(self):
        old = self.owned("Old/Song 1.flac", 7, spotify_track_id=FIRST)
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        self.album(songs=1)
        record = self.ready_import({"1": {"tracks": [FIRST], "choice": "use", "replaces": [str(old)]}})
        failed = self.fail_at("archive_song", record)
        new = failed["songs"][0]["library_path"]
        self.assertEqual(self.found_by_playlists(), [new])
        own_music.save_import({**failed, "status": "imported", "in_library": True})
        self.assertEqual(self.found_by_playlists(), [str(old), new])

    def found_by_playlists(self):
        """Return the files that beets lists and BeetList uses."""
        lines = [f"Artist\t\t{title}\tAlbum\t$own_music_declined\t{self.media / os.fsdecode(path)}"
                 for path, title in self.rows("SELECT path, title FROM items ORDER BY path DESC")]
        with patch.object(beets_query.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "\n".join(lines))):
            return [item["path"] for item in beets_query.load_library_items()]

    def test_playlists_do_not_use_an_unfinished_import(self):
        self.album(songs=1)
        record = self.ready_import()
        for step in ("save_items", "note_old_entries"):
            with patch.object(own_music_import, step, side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                own_music_import.import_next(self.config)
            self.assertEqual(len(self.rows("SELECT * FROM items")), 1)
            self.assertEqual(self.found_by_playlists(), [])
        self.assertEqual(self.carry_out(record)["status"], "imported")
        self.assertEqual(len(self.found_by_playlists()), 1)

    def test_a_library_that_cannot_be_written_is_not_touched(self):
        self.album(songs=1)
        record = self.ready_import()
        self.media.chmod(0o555)
        self.addCleanup(self.media.chmod, 0o755)
        with self.assertLogs(own_music_import.LOG, "ERROR"):
            failed = self.carry_out(record)
        self.assertEqual((failed["status"], failed["error"]), ("failed", "permission"))
        self.assertEqual(self.ask(record, "cancel")["status"], "waiting")

    def test_what_beets_says_names_the_reason(self):
        for output, code in (("[Errno 13] Permission denied: b'/music'", "permission"), ("[Errno 30] Read-only file system", "permission"),
                             ("[Errno 28] No space left on device", "no_space"), ("anything else", "beets")):
            self.assertEqual(own_music_import.error_code(subprocess.CalledProcessError(1, "beet", output)), code)

    def test_a_failure_to_take_it_back_is_tried_again(self):
        self.album(songs=1)
        record = self.ready_import()
        with patch.object(own_music_import, "undo_library", side_effect=[record, OSError(errno.EIO, "Input/output error")]):
            self.fail_at("note_old_entries", record)
        self.assertEqual(len(self.library_files()), 1)
        self.assertEqual(self.ask(record, "retry")["status"], "ready")
        self.assertEqual(self.carry_out(record)["status"], "imported")
        self.assertEqual(len(self.library_files()), 1)

    def test_cancelling_waits_until_everything_is_taken_back(self):
        self.album(songs=1)
        record = self.ready_import()
        with patch.object(own_music_import, "undo_library", side_effect=[record, OSError(errno.EIO, "Input/output error")]):
            self.fail_at("note_old_entries", record)
        with state_store.reconciliation_lock():
            self.assertEqual(self.ask(record, "cancel")["status"], "failed")
        own_music_prepare.process_requests(self.config)
        self.assertEqual(own_music.load_import(record["key"])["status"], "waiting")
        self.assertEqual((self.library_files(), self.rows("SELECT * FROM items")), ([], []))


@unittest.skipIf(shutil.which("beet") is None or shutil.which("ffmpeg") is None, "beets or FFmpeg is not installed")
class RealBeetsTests(ImportCase):
    CODECS = {"flac": "flac", "wav": "pcm_s16le", "aiff": "pcm_s16be", "alac.m4a": "alac", "aac.m4a": "aac", "mp3": "libmp3lame",
              "ogg": "libvorbis", "opus": "libopus"}

    def create_library(self):
        settings = self.root / "beets.yaml"
        # Settings that would lose files or stop beets if they counted for this import.
        settings.write_text(f"""
directory: {self.media}
library: {self.database}
threaded: no
plugins: []
import: {{incremental: yes, move: yes, singletons: yes, group_albums: yes, duplicate_action: skip, log: {self.root}/missing/import.log}}
paths:
  default: $albumartist/$album/$track $title
  singleton: %title{{singles}}/$artist/$title
""")
        command = [shutil.which("beet"), "-c", str(settings)]
        self.enterContext(patch.dict(os.environ, {"BEETSDIR": str(self.root / "beets-home")}))
        (self.root / "beets-home").mkdir()
        for module in (own_music_import, beets_query):
            self.enterContext(patch.object(module, "BEET_CMD", command))
        self.enterContext(patch.object(own_music_import, "BEETS_CONFIG", settings))
        subprocess.run([*command, "ls"], check=True, stdout=subprocess.DEVNULL)

    def tone(self, path, codec, number, **tags):
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", f"sine=frequency={300 + 40 * number}:duration=2",
                        "-c:a", codec, path], check=True, timeout=30)
        audio = MediaFile(path)
        audio.update({"title": f"Song {number}", "artist": "Artist", **tags})
        audio.save()

    def test_an_album_in_every_format(self):
        track_ids = [str(number) * 22 for number in range(1, len(self.CODECS) + 1)]
        for number, (suffix, codec) in enumerate(self.CODECS.items(), 1):
            self.tone(self.inbox / f"Album/{number}.{suffix}", codec, number, album="My Album", track=number)
        export = self.saved(tracks=[(track_id, f"Song {number}") for number, track_id in enumerate(track_ids, 1)])
        record = self.ready_import({str(number): {"tracks": [track_id], "choice": None, "replaces": []} for number, track_id in enumerate(track_ids, 1)})
        record = self.carry_out(record)
        self.assertEqual((record["status"], record["error"]), ("imported", None))
        paths = [Path(song["library_path"]).relative_to(self.media).as_posix() for song in record["songs"]]
        self.assertEqual(paths, [f"Artist/My Album/0{number} Song {number}.{suffix.split('.')[-1]}" for number, suffix in enumerate(self.CODECS, 1)])
        self.assertEqual(self.rows("SELECT count(DISTINCT album_id), count(*) FROM items"), [(1, 8)])
        self.assertEqual([read_ids(self.media / path)[0] for path in paths], [[track_id] for track_id in track_ids])
        self.assertEqual(self.lines(export), [os.path.relpath(self.media / path, self.playlists) for path in paths])
        self.assertEqual(state_store.load_playlist_state("road")["missing"], [])

    def test_the_same_song_again_with_both_choices(self):
        for number, choice in ((1, None), (2, "both"), (3, "use")):
            self.tone(self.inbox / f"Copy {number}.flac", "flac", 1)
            if number == 1:
                self.saved(tracks=[(FIRST, "Song 1")])
            current = [str(self.media / os.fsdecode(row[0])) for row in self.rows("SELECT path FROM items ORDER BY id")]
            [waiting] = [record for record in self.scan() if record["status"] == "waiting"]
            self.ask(waiting, "approve", songs={"1": {"tracks": [FIRST], "choice": choice, "replaces": current if choice == "use" else []}},
                     convert=False, delete_originals=False, upgrade=False)
            record = self.carry_out(self.prepare(waiting))
            self.assertEqual((record["status"], record["error"]), ("imported", None))
            own_music_prepare.finish_next()
        self.assertEqual(len(self.rows("SELECT * FROM items")), 1)
        [track] = state_store.load_playlist_state("road")["resolved"]
        self.assertEqual(track["path"], record["songs"][0]["library_path"])
        [left] = self.media.rglob("*.flac")
        self.assertEqual((left, left.parent), (Path(track["path"]), self.media / "Singles/Artist"))


if __name__ == "__main__":
    unittest.main()
