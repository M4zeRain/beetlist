"""A small library with beets, playlists and requests, shared by the tests for changed metadata."""

import json
import os
import sqlite3
import sys
from contextlib import closing
from hashlib import sha256
from pathlib import Path
from unittest.mock import patch

from mediafile import MediaFile

from own_music_case import write_song
from test_own_music_import import ImportCase


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import lossless_upgrades
import orphan_status
import own_music_match
import possible_transcodes
import song_edit_worker
import song_edit_page
import song_edits
import state_store
import status_api
import track_files
import track_manager
import upgrade_review


NAMES = "title TEXT DEFAULT '', artist TEXT DEFAULT '', album TEXT DEFAULT ''"
SHARED = ("albumartist TEXT DEFAULT '', albumartists TEXT DEFAULT '', albumartist_sort TEXT DEFAULT '', genres TEXT DEFAULT '', year INTEGER DEFAULT 0, "
          "month INTEGER DEFAULT 0, day INTEGER DEFAULT 0, mb_albumid TEXT DEFAULT '', mb_albumartistid TEXT DEFAULT '', added REAL")
SCHEMA = f"""
CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, {NAMES}, {SHARED}, album_id INTEGER, track INTEGER DEFAULT 0, disc INTEGER DEFAULT 0,
    lyrics TEXT DEFAULT '', mb_trackid TEXT DEFAULT '', artists TEXT DEFAULT '', artist_sort TEXT DEFAULT '', mb_artistid TEXT DEFAULT '', mtime REAL, format TEXT, length REAL, bitrate INTEGER, bitdepth INTEGER,
    samplerate INTEGER, channels INTEGER);
CREATE TABLE item_attributes (id INTEGER PRIMARY KEY, entity_id INTEGER, key TEXT, value TEXT, UNIQUE(entity_id, key) ON CONFLICT REPLACE);
CREATE TABLE albums (id INTEGER PRIMARY KEY, album TEXT DEFAULT '', {SHARED}, artpath BLOB);
CREATE TABLE album_attributes (id INTEGER PRIMARY KEY, entity_id INTEGER, key TEXT, value TEXT, UNIQUE(entity_id, key) ON CONFLICT REPLACE);
"""


class EditCase(ImportCase):
    def setUp(self):
        super().setUp()
        for module in (lossless_upgrades, orphan_status, own_music_match, possible_transcodes, song_edit_page, song_edit_worker, status_api, track_files, track_manager, upgrade_review):
            if hasattr(module, "MEDIA_DIR"):
                self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.enterContext(patch.object(orphan_status, "TRASH_DIR", self.trash))
        self.enterContext(patch.object(orphan_status, "PLAYLIST_STATE_DIR", state_store.STATE_DIR))
        self.enterContext(patch.object(song_edit_worker, "due_again", 0.0))
        self.enterContext(patch.object(song_edit_worker, "run_beets", side_effect=self.beets_copy))
        song_edit_worker.edits_due.set()

    def create_library(self):
        with closing(sqlite3.connect(self.database)) as db:
            db.executescript(SCHEMA)

    def beets_copy(self, record, *args, purpose):
        """Stand in for `beet move -c`, which copies a file to the name that its tags give."""
        self.assertEqual((args[:2], purpose), (("move", "-c"), "rename"))
        item = int(args[2].removeprefix("id:"))
        with closing(sqlite3.connect(self.database)) as db, db:
            saved, title, artist = db.execute("SELECT path, title, coalesce(nullif(albumartist, ''), artist) FROM items WHERE id = ?", (item,)).fetchone()
            source = self.media / os.fsdecode(saved)
            target, number = self.media / artist / f"{title}{source.suffix}", 1
            if target == source:
                return
            while target.exists():
                target, number = target.with_name(f"{title}.{number}{source.suffix}"), number + 1
            target.parent.mkdir(exist_ok=True)
            target.write_bytes(source.read_bytes())
            db.execute("UPDATE items SET path = ? WHERE id = ?", (os.fsencode(target.relative_to(self.media)), item))

    def library_song(self, number, name, *, of=None, **tags):
        """Add a song with the same names in its file and in beets."""
        path = write_song(self.media / name)
        audio = MediaFile(path)
        tags = {"title": f"Song {number}", "artist": "Artist", **tags}
        for field, value in tags.items():
            setattr(audio, field, value)
        audio.save()
        values = {field: "\\␀".join(value) if isinstance(value, list) else value for field, value in tags.items()}
        with closing(sqlite3.connect(self.database)) as db, db:
            if of is not None:
                shared = {field: value for field, value in values.items() if field in ("album", "albumartist", "year", "mb_albumid")}
                db.execute(f"INSERT OR IGNORE INTO albums (id, added, {', '.join(shared)}) VALUES (?, 5, {', '.join('?' * len(shared))})", (of, *shared.values()))
            values |= {"id": number, "path": os.fsencode(path.relative_to(self.media)), "album_id": of, "added": 5}
            db.execute(f"INSERT INTO items ({', '.join(values)}) VALUES ({', '.join('?' * len(values))})", tuple(values.values()))
        song_edit_worker.publish_library_songs()
        return path

    def ask(self, number, **change):
        song = state_store.load_library_songs()[number]
        rename = {name: change.pop(name) for name in ("rename", "restore", "cover", "lyrics") if name in change}
        return song_edits.request_edit(number, song, tags=change, **rename)

    def edit(self, number, **change):
        self.assertTrue(self.ask(number, **change))
        return song_edit_worker.process_edits(self.config)

    def upload(self, data):
        name = sha256(data).hexdigest()
        song_edits.requested_cover(name).write_bytes(data)
        return name

    def item(self, number, *names):
        [row] = self.rows(f"SELECT {', '.join(names)} FROM items WHERE id = ?", number)
        return row if len(names) > 1 else row[0]

    def path(self, number):
        return self.media / os.fsdecode(self.item(number, "path"))

    def tags(self, path, *names):
        audio = MediaFile(path)
        found = tuple(getattr(audio, name) or None for name in names)
        return found if len(names) > 1 else found[0]

    def remembered(self, number):
        rows = self.rows("SELECT value FROM item_attributes WHERE entity_id = ? AND key = 'beetlist_edits'", number)
        return json.loads(rows[0][0]) if rows else {}

    def failure(self, number):
        return song_edits.saved_requests()[number].get("failed")
