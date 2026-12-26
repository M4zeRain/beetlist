import os
import pty
import sqlite3
import subprocess
import sys
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import beets_import
import local_playlist_tracks
import song_deletion
from mutagen.flac import FLAC
from stub_downloader import SILENCE_FLAC


class BeetsOutputTests(TestCase):
    def run_import(self, code):
        file = Path(self.enterContext(TemporaryDirectory())) / "song.flac"
        file.touch()
        with patch.object(beets_import, "IMPORT", [sys.executable, "-c", code]), patch.object(beets_import, "reuse_library_cover"), \
                patch.object(beets_import, "forget_missing_files"):
            beets_import.import_downloads([file])

    def test_a_failed_import_keeps_the_output_of_beets(self):
        with self.assertLogs("beets_import", "ERROR") as logged, self.assertRaises(subprocess.CalledProcessError):
            self.run_import("import sys; print('first'); print('no permission', file=sys.stderr); sys.exit(3)")
        self.assertEqual(logged.records[0].getMessage(), "Beets could not import the files (exit code 3).")
        self.assertIn("first", logged.records[0].details)
        self.assertIn("no permission", logged.records[0].details)

    def test_a_question_of_beets_can_be_answered_in_a_terminal(self):
        main, terminal = pty.openpty()
        self.addCleanup(os.close, main)
        with open(terminal, "r+b", buffering=0) as window, patch.object(sys, "stdin", window), patch.object(beets_import.subprocess, "run") as run:
            self.run_import("")
        self.assertEqual(run.call_args.kwargs, {"check": True})

    def test_a_question_without_a_terminal_ends_the_import(self):
        with self.assertLogs("beets_import", "ERROR") as logged, self.assertRaises(subprocess.CalledProcessError):
            self.run_import("input('Keep all? ')")
        self.assertIn("Keep all?", logged.records[0].details)

    def test_a_successful_import_is_a_routine_line(self):
        with self.assertLogs("beets_import", "DEBUG") as logged:
            self.run_import(r"import sys; sys.stdout.buffer.write(b'imported \xff')")
        self.assertEqual([record.levelname for record in logged.records], ["DEBUG"])
        self.assertIn("imported", logged.records[0].details)


class LeftoverEntryTests(TestCase):
    """Beets skips a song that its database has already, also when the file of that entry is gone."""

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.media, self.database = root / "media", root / "library.db"
        self.media.mkdir()
        (self.media / "Other.flac").touch()
        for module in (local_playlist_tracks, song_deletion):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(self.database)}))
        self.enterContext(patch.object(beets_import, "reuse_library_cover"))
        self.enterContext(patch.object(beets_import, "run_import"))
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, album_id INTEGER);"
                             "CREATE TABLE item_attributes (entity_id INTEGER, key TEXT, value TEXT);"
                             "CREATE TABLE albums (id INTEGER PRIMARY KEY);"
                             "CREATE TABLE album_attributes (entity_id INTEGER, key TEXT, value TEXT);")
        self.file = root / "download.flac"
        self.file.write_bytes(SILENCE_FLAC)
        audio = FLAC(self.file)
        audio.update({"title": ["Song"], "artist": ["Artist"]})
        audio.save()

    def entry(self, name, title="Song", artist="Artist"):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO items (path, title, artist) VALUES (?, ?, ?)", (os.fsencode(name), title, artist))

    def entries(self):
        with closing(sqlite3.connect(self.database)) as db:
            return [os.fsdecode(path) for path, in db.execute("SELECT path FROM items ORDER BY id")]

    def test_an_entry_without_its_file_makes_room_for_the_download(self):
        (self.media / "Kept.flac").touch()
        for name, title, artist in (("Gone.opus", "Song", "Artist"), (str(self.media / "Also gone.flac"), "Song", "Artist"), ("Kept.flac", "Song", "Artist"),
                                    ("Gone other.flac", "Song", "Somebody else"), ("Gone too.flac", "Another song", "Artist")):
            self.entry(name, title, artist)
        with self.assertLogs("beets_import", "INFO") as logged:
            beets_import.import_downloads([self.file])
        self.assertEqual(self.entries(), ["Kept.flac", "Gone other.flac", "Gone too.flac"])
        self.assertEqual([record.getMessage() for record in logged.records], [
            f"Removed the library entry of {name}, because its file is gone" for name in ("Also gone.flac", "Gone.opus")])
        beets_import.run_import.assert_called_once_with([str(self.file)])

    def test_nothing_is_forgotten_while_the_library_is_not_there(self):
        self.entry("Gone.opus")
        (self.media / "Other.flac").unlink()
        beets_import.import_downloads([self.file])
        self.assertEqual(self.entries(), ["Gone.opus"])

    def test_an_unreadable_database_does_not_stop_the_import(self):
        self.database.write_bytes(b"damaged" * 1000)
        with self.assertLogs("beets_import", "WARNING"):
            beets_import.import_downloads([self.file])
        beets_import.run_import.assert_called_once()
