"""A library with beets, playlists, requests and a trash, shared by the tests for deleting and restoring."""

import json
import os
import sqlite3
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import library_audio
import library_checks
import kept_songs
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
import trash_retention
import upgrade_review
from failure_backoff import now_utc


def track_id(letter):
    return letter * 22


class DeletionCase(unittest.TestCase):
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
        for module in (kept_songs, local_playlist_tracks, lossless_upgrades, orphan_maintenance, orphan_status, possible_transcodes,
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

    def leave(self, *paths, days_ago=0):
        """Let playlist One get these songs, and drop them again."""
        tracks = [{"spotify_track_id": track_id(path.stem[0]), "title": path.stem, "artists": ["Artist"], "path": str(path)} for path in paths]
        with patch.object(state_store, "_timestamp", return_value=(now_utc() - timedelta(days=days_ago)).isoformat()):
            for listed in (tracks, []):
                state_store.save_playlist_state("one", {"tracks": listed, "resolved": listed, "missing": []},
                                                previous=state_store.load_playlist_state("one"), remember_paths=True)

    def report(self):
        """Do what the monitor does regularly, and return what it saves by file name."""
        return {row["file"].rsplit("/", 1)[-1]: row for row in orphan_status.publish_report(config_file=self.config, maintain=True)["tracks"]}
