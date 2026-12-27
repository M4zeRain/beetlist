import importlib
import io
import json
import os
import sqlite3
import sys
import unittest
from contextlib import ExitStack, closing, redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
NOW = datetime(2026, 12, 6, tzinfo=timezone.utc)


class OrphanStatusTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.orphans = importlib.import_module("orphan_maintenance")
        self.report = importlib.import_module("orphan_status")
        self.state = importlib.import_module("state_store")
        self.api = importlib.import_module("status_api")
        self.media = root / "media"
        self.trash = root / "_trash"
        self.media.mkdir()
        self.trash.mkdir()
        self.beets_db = root / "library.db"
        stack.enter_context(patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(self.beets_db)}))
        with closing(sqlite3.connect(self.beets_db)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, album_id INTEGER)")
            db.execute("CREATE TABLE item_attributes (entity_id INTEGER, key TEXT, value TEXT)")
        self.config = root / "playlists.yaml"
        self.config.write_text("playlists: [{name: A, playlist_id: A}, {name: B, playlist_id: B}]")
        playlists = root / "state" / "playlists"
        for module in (self.orphans, self.report):
            stack.enter_context(patch.object(module, "MEDIA_DIR", self.media))
            stack.enter_context(patch.object(module, "TRASH_DIR", self.trash))
        stack.enter_context(patch.object(self.orphans, "STATE_DIR", playlists))
        stack.enter_context(patch.object(self.orphans, "CONFIG_FILE", self.config))
        stack.enter_context(patch.object(self.orphans, "ORPHAN_STATE_FILE", root / "state" / "orphans.json"))
        stack.enter_context(patch.object(self.state, "STATE_DIR", playlists))
        stack.enter_context(patch.object(self.report, "PLAYLIST_STATE_DIR", playlists))
        stack.enter_context(patch.object(self.orphans, "now_utc", return_value=NOW))
        stack.enter_context(patch.object(self.report, "now_utc", return_value=NOW))
        self.audio = self.media / "Fixture.flac"
        self.audio.touch()
        self.track = {"spotify_track_id": "Track", "title": "Fixture", "artists": ["Artist"]}
        self.resolved = {**self.track, "path": str(self.audio)}

    def save(self, playlist, member, resolved=False, *, days_ago=0, dry_run=False):
        data = {
            "name": playlist,
            "tracks": [self.track] if member else [],
            "resolved": [self.resolved] if resolved else [],
        }
        with patch.object(self.state, "_timestamp", return_value=(NOW - timedelta(days=days_ago)).isoformat()):
            self.state.save_playlist_state(
                playlist, data, previous=self.state.load_playlist_state(playlist), remember_paths=not dry_run,
            )

    def test_waits_until_last_watched_removal_and_reports_both_playlists(self):
        self.save("A", True, True)
        self.save("B", True, True)
        self.save("A", False, days_ago=21)
        self.assertEqual(self.orphans.orphan_candidates(), {})
        self.save("B", False, days_ago=10)
        [track] = self.report.build_report()["tracks"]
        self.assertEqual(track["status"], "waiting")
        self.assertEqual(track["eligible_at"], (NOW + timedelta(days=4)).isoformat())
        self.assertEqual(track["playlists"], ["A", "B"])
        self.assertEqual(self.orphans.trash_expired_orphans(dry_run=True)["moved_audio_files"], 0)

    def test_never_queues_manual_files_or_tracks_that_lose_their_match(self):
        (self.media / "Manually imported.flac").touch()
        self.save("A", True, True)
        self.save("B", False)
        self.save("A", True)
        self.assertEqual(self.orphans.audit_orphans()["currently_orphaned"], 0)
        self.save("A", False, dry_run=True)
        self.assertEqual(self.orphans.orphan_candidates(), {})
        self.config.write_text("playlists: [{name: A, playlist_id: A, enabled: false}, {name: B, playlist_id: B}]")
        self.assertEqual(self.orphans.orphan_candidates(), {})

    def test_disabled_playlist_protects_its_saved_tracks(self):
        self.save("A", True, True)
        self.save("B", True, True)
        self.save("B", False, days_ago=21)
        self.config.write_text("playlists: [{name: A, playlist_id: A, enabled: false}, {name: B, playlist_id: B}]")

        self.assertEqual(self.orphans.orphan_candidates(), {})
        self.assertEqual(self.orphans.trash_expired_orphans(dry_run=True)["moved_audio_files"], 0)

    def test_report_lists_eligible_and_trashed_files_without_moving_them(self):
        self.save("A", True, True)
        self.save("B", False)
        self.save("A", False, days_ago=14)
        archived = self.trash / "From old backups.flac"
        archived.write_bytes(b"archived audio")
        archived.with_suffix(".lrc").write_text("lyrics")
        (self.trash / "Library link.flac").symlink_to(self.audio)
        report = self.report.build_report()
        waiting, trashed = report["tracks"]
        self.assertEqual((waiting["status"], trashed["status"]), ("eligible", "in_trash"))
        self.assertNotIn("size_bytes", waiting)
        self.assertEqual(trashed["playlists"], [])
        self.assertEqual(trashed["file"], archived.name)
        self.assertEqual(trashed["size_bytes"], len(b"archived audio"))
        self.assertEqual(trashed["storage_location"], "library_trash")
        self.assertTrue(self.audio.exists())
        self.state.save_orphan_report(report)
        self.assertEqual(self.api.orphan_response(), (200, report))
        with redirect_stdout(io.StringIO()) as preview:
            result = self.orphans.trash_expired_orphans(dry_run=True)
        self.assertIn(f"Would move to trash: {self.audio}", preview.getvalue())
        self.assertEqual(result["moved_audio_files"], 0)
        self.assertTrue(self.audio.exists())
        self.save("B", True)
        self.assertEqual(self.orphans.orphan_candidates(), {})

    def test_saved_grace_period_recalculates_eligibility_and_cli_preview(self):
        from contextlib import redirect_stdout
        from io import StringIO
        from orphan_settings import save_orphan_grace_days
        from playlist_config import import_playlist_settings

        config = self.config.with_suffix(".sqlite3")
        self.config.write_text("playlists: [{name: A, playlist_id: A, m3u_name: A.m3u8}, "
                               "{name: B, playlist_id: B, m3u_name: B.m3u8}]")
        import_playlist_settings(self.config, config)
        self.save("A", True, True)
        self.save("B", False)
        self.save("A", False, days_ago=10)
        before = self.report.build_report(config_file=config)
        [waiting] = before["tracks"]
        self.assertEqual((before["grace_days"], waiting["status"]), (14, "waiting"))

        save_orphan_grace_days(config, 7)
        after = self.report.publish_report(config_file=config)
        [eligible] = after["tracks"]
        self.assertEqual((after["grace_days"], eligible["status"]), (7, "eligible"))
        self.assertEqual(eligible["orphaned_at"], waiting["orphaned_at"])
        self.assertEqual(eligible["eligible_at"], (NOW - timedelta(days=3)).isoformat())
        preview = StringIO()
        with patch.object(self.orphans, "CONFIG_FILE", config), redirect_stdout(preview):
            self.assertEqual(self.orphans.trash_expired_orphans(dry_run=True)["grace_days"], 7)
            self.assertIn("Would move to trash:", preview.getvalue())
            self.assertEqual(self.orphans.trash_expired_orphans(grace_days=21, dry_run=True)["grace_days"], 21)
        self.assertEqual(self.report.build_report(21, config_file=config)["tracks"][0]["status"], "waiting")
        self.assertTrue(self.audio.is_file())
        self.assertEqual(list(self.trash.iterdir()), [])

    def test_report_preserves_confirmed_orphan_date_after_the_file_moves_to_trash(self):
        self.save("A", True, True)
        self.save("B", False)
        self.save("A", False, days_ago=20)
        self.audio.rename(self.trash / self.audio.name)
        [row] = self.report.build_report()["tracks"]
        self.assertEqual(row["status"], "in_trash")
        self.assertEqual(row["orphaned_at"], (NOW - timedelta(days=20)).isoformat())

    def test_automatic_moves_start_retention_at_archive_time_and_expire_only_tracked_copies(self):
        from orphan_settings import save_orphan_grace_days
        from playlist_config import import_playlist_settings

        worker = importlib.import_module("trash_retention")
        database = self.config.with_suffix(".sqlite3")
        self.config.write_text("playlists: [{name: A, playlist_id: A, m3u_name: A.m3u8}, "
                               "{name: B, playlist_id: B, m3u_name: B.m3u8}]")
        import_playlist_settings(self.config, database)
        save_orphan_grace_days(database, 14, {
            "orphan_trash_days": 3, "incorrect_copy_days": 2, "superseded_copy_days": 1,
        })
        self.save("A", True, True)
        self.save("B", False)
        self.save("A", False, days_ago=20)
        lyrics = self.audio.with_suffix(".lrc")
        lyrics.write_text("lyrics")
        with closing(sqlite3.connect(self.beets_db)) as db, db:
            db.execute("INSERT INTO items VALUES (1, ?, NULL)", (os.fsencode(self.audio.name),))
            db.execute("INSERT INTO items VALUES (2, ?, 10)", (os.fsencode("Other album.flac"),))
            db.execute("INSERT INTO item_attributes (entity_id, key) VALUES (1, 'spotify_track_id'), (2, 'spotify_track_id')")
        legacy = self.trash / "unknown.mp3"
        legacy.write_bytes(b"legacy")

        with (
            patch.object(worker, "MEDIA_DIR", self.media),
            patch.object(worker, "now_utc", return_value=NOW) as clock,
        ):
            report = self.report.publish_report(config_file=database)
            self.assertFalse(report["maintenance_enabled"])
            self.assertEqual(report["retention"], {
                "orphan_trash_days": 3, "incorrect_copy_days": 2, "superseded_copy_days": 1,
            })
            [pending] = [row for row in report["tracks"] if row["status"] == "eligible"]
            self.assertEqual(pending["delete_earliest_at"], (NOW + timedelta(days=3)).isoformat())
            self.assertNotIn("delete_at", pending)
            self.assertTrue(self.audio.is_file())
            report = self.report.publish_report(config_file=database, maintain=True)
            [archived] = [row for row in report["tracks"] if row.get("archive_reason") == "orphan_trash"]
            stored = self.trash / archived["file"]
            self.assertEqual(archived["delete_at"], (NOW + timedelta(days=3)).isoformat())
            self.assertNotIn("delete_earliest_at", archived)
            self.assertFalse(self.audio.exists())
            self.assertEqual(stored.with_suffix(".lrc").read_text(), "lyrics")
            self.assertTrue((self.trash / "orphaned" / ".ndignore").is_file())
            clock.return_value += timedelta(days=2)
            self.report.publish_report(config_file=database, maintain=True)
            self.assertTrue(stored.is_file())
            with closing(sqlite3.connect(self.beets_db)) as db:
                self.assertEqual(db.execute("SELECT id FROM items ORDER BY id").fetchall(), [(1,), (2,)])

            clock.return_value += timedelta(days=2)
            self.save("B", True)
            self.report.publish_report(config_file=database, maintain=True)
            self.assertTrue(stored.is_file())

            self.save("B", False)
            completed = self.report.publish_report(config_file=database, maintain=True)
            self.assertFalse(stored.exists())
            self.assertFalse(stored.with_suffix(".lrc").exists())
            self.assertEqual([row["file"] for row in completed["tracks"]], [legacy.name])
        with closing(sqlite3.connect(self.beets_db)) as db:
            self.assertEqual(db.execute("SELECT id FROM items").fetchall(), [(2,)])
            self.assertEqual(db.execute("SELECT entity_id FROM item_attributes").fetchall(), [(2,)])

    def test_expired_orphan_index_cleanup_keeps_restored_album_and_duplicate_entries(self):
        worker = importlib.import_module("trash_retention")
        album = self.media / "Album.flac"
        duplicate = self.media / "Duplicate.flac"
        with closing(sqlite3.connect(self.beets_db)) as db, db:
            db.executemany("INSERT INTO items VALUES (?, ?, ?)", [
                (1, os.fsencode(self.audio), None),
                (2, os.fsencode(album), 10),
                (3, os.fsencode(duplicate), None),
                (4, os.fsencode(duplicate.name), None),
            ])
        with patch.object(worker, "MEDIA_DIR", self.media):
            worker.remove_orphan_index_entry(self.audio)
            with self.assertLogs("trash_retention", "WARNING") as logs:
                worker.remove_orphan_index_entry(album)
                worker.remove_orphan_index_entry(duplicate)
            self.assertEqual(len(logs.records), 2)
        with closing(sqlite3.connect(self.beets_db)) as db:
            self.assertEqual(db.execute("SELECT id FROM items ORDER BY id").fetchall(), [(1,), (2,), (3,), (4,)])

    def test_completed_upgrade_and_replacement_expiry_requires_a_live_replacement(self):
        worker = importlib.import_module("trash_retention")
        upgraded = self.trash / "upgraded-lossy" / "before.opus"
        state_root = self.state.STATE_DIR.parent
        replaced = state_root / "replacement-originals" / ("a" * 64) / ("b" * 32) / "before.mp3"
        for archived in (upgraded, replaced):
            archived.parent.mkdir(parents=True)
            archived.write_bytes(b"original")
        rows = [
            {"archive_reason": "superseded_by_upgrade", "file": "upgraded-lossy/before.opus",
             "archived_at": (NOW - timedelta(days=5)).isoformat(), "replacement_file": self.audio.name},
            {"archive_reason": "superseded_by_replacement", "file": replaced.relative_to(state_root).as_posix(),
             "archived_at": (NOW - timedelta(days=5)).isoformat(), "replacement_file": "Missing.flac"},
            {"archive_reason": "replacement_backup", "file": replaced.relative_to(state_root).as_posix(),
             "archived_at": (NOW - timedelta(days=5)).isoformat(), "replacement_file": self.audio.name},
        ]
        options = {"config_file": self.config, "trash_dir": self.trash, "state_root": self.state.STATE_DIR.parent}
        report = {"tracks": rows}
        with patch.object(worker, "MEDIA_DIR", self.media), patch.object(worker, "now_utc", return_value=NOW):
            self.assertEqual(worker.purge_expired_archives(report, {}, **options), 0)
            retention = {"superseded_copy_days": 3, "incorrect_copy_days": 2}
            self.assertEqual(worker.purge_expired_archives(report, retention, **options), 1)
            self.assertFalse(upgraded.exists())
            self.assertTrue(replaced.is_file())
            rows[1]["replacement_file"] = self.audio.name
            self.assertEqual(worker.purge_expired_archives(report, retention, **options), 1)
        self.assertFalse(replaced.exists())
        self.assertTrue(self.audio.is_file())

    def test_retention_retires_receipts_after_interrupted_audio_deletion(self):
        worker = importlib.import_module("trash_retention")
        state_root = self.state.STATE_DIR.parent
        old = NOW - timedelta(days=5)
        archive = state_root / "replacement-originals" / ("a" * 64) / ("b" * 32) / "Before.mp3"
        archive.parent.mkdir(parents=True)
        archive.write_bytes(b"old audio")
        receipt = archive.parent / "archive.json"
        receipt.write_text(json.dumps({"file": archive.name, "archived_at": old.isoformat(),
                                       "replacement_path": str(self.audio)}))
        orphan = self.media / "Orphan.flac"
        orphan.write_bytes(b"orphaned audio")
        with closing(sqlite3.connect(self.beets_db)) as db, db:
            db.execute("INSERT INTO items VALUES (1, ?, NULL)", (os.fsencode(orphan),))
        with (
            patch.object(worker, "MEDIA_DIR", self.media),
            patch.object(worker, "now_utc", return_value=old),
        ):
            self.assertTrue(worker.move_orphan(orphan, old, trash_dir=self.trash))
        [archived_orphan] = (self.trash / "orphaned").glob("*/Orphan.flac")
        original_unlink = Path.unlink

        def interrupt_after_audio_unlink(path, *args, **kwargs):
            if path in {receipt, archived_orphan.parent / "archive.json"}:
                raise OSError("Interrupted before removing the receipt")
            original_unlink(path, *args, **kwargs)

        options = dict(config_file=self.config, trash_dir=self.trash, state_root=state_root)
        retention = {"orphan_trash_days": 3, "incorrect_copy_days": 2}
        report = self.report.build_report()
        with (
            patch.object(worker, "MEDIA_DIR", self.media),
            patch.object(worker, "now_utc", return_value=NOW),
            patch.object(worker, "orphan_candidates", return_value={str(orphan): old}),
        ):
            with (
                patch.object(Path, "unlink", interrupt_after_audio_unlink),
                patch.object(worker, "remove_orphan_index_entry", side_effect=sqlite3.OperationalError("busy")),
                self.assertLogs("trash_retention", "ERROR"),
            ):
                self.assertEqual(worker.purge_expired_archives(report, retention, **options), 2)
            self.assertFalse(archive.exists())
            self.assertFalse(archived_orphan.exists())
            for folder in (archive.parent, archived_orphan.parent):
                self.assertTrue((folder / "archive.json").is_file())
                self.assertTrue((folder / worker.DELETION_RECEIPT).is_file())
            with closing(sqlite3.connect(self.beets_db)) as db:
                self.assertEqual(db.execute("SELECT id FROM items").fetchall(), [(1,)])
            self.assertEqual(worker.purge_expired_archives({"tracks": []}, {}, **options), 0)

        with closing(sqlite3.connect(self.beets_db)) as db:
            self.assertEqual(db.execute("SELECT id FROM items").fetchall(), [])
        self.assertFalse(archive.parent.exists())
        self.assertFalse(archived_orphan.parent.exists())
        self.assertTrue(self.audio.is_file())

    def test_retention_resume_preserves_folders_with_remaining_files_or_no_marker(self):
        worker = importlib.import_module("trash_retention")
        root = self.trash / "orphaned"
        for index in ("a", "b"):
            folder = root / (index * 64)
            folder.mkdir(parents=True)
            (folder / "archive.json").write_text("{}")
            if index == "a":
                (folder / worker.DELETION_RECEIPT).write_text('{"deletion_started": true}')
                (folder / "Still here.flac").write_bytes(b"recoverable audio")
        worker.resume_archive_deletions(self.trash, self.state.STATE_DIR.parent)
        self.assertTrue((root / ("a" * 64) / "Still here.flac").is_file())
        self.assertTrue((root / ("a" * 64) / "archive.json").is_file())
        self.assertTrue((root / ("b" * 64) / "archive.json").is_file())

    def test_orphan_with_dotted_filename_leaves_other_tracks_lyrics_in_place(self):
        worker = importlib.import_module("trash_retention")
        audio = self.media / "Fixture.v2.flac"
        audio.touch()
        own_lyrics = audio.with_suffix(".lrc")
        own_lyrics.write_text("Version two lyrics")
        other_lyrics = self.audio.with_suffix(".lrc")
        other_lyrics.write_text("Version one lyrics")

        with patch.object(worker, "MEDIA_DIR", self.media):
            self.assertTrue(worker.move_orphan(audio, NOW, trash_dir=self.trash))

        [archived] = (self.trash / "orphaned").glob("*/Fixture.v2.lrc")
        self.assertEqual(archived.read_text(), "Version two lyrics")
        self.assertFalse(audio.exists())
        self.assertFalse(own_lyrics.exists())
        self.assertEqual(other_lyrics.read_text(), "Version one lyrics")

    def test_resuming_orphan_move_preserves_newly_shared_lyrics(self):
        worker = importlib.import_module("trash_retention")
        original_copy = worker.copy_audio
        original_unlink = Path.unlink
        for sidecar_copied in (False, True):
            with self.subTest(sidecar_copied=sidecar_copied):
                audio = self.media / f"Interrupted {sidecar_copied}.flac"
                audio.write_bytes(b"orphaned audio")
                lyrics = audio.with_suffix(".lrc")
                lyrics.write_text("Original lyrics")

                def interrupt_before_copy(source, destination, **kwargs):
                    if source == lyrics:
                        raise OSError("Interrupted before archiving lyrics")
                    original_copy(source, destination, **kwargs)

                def interrupt_before_unlink(path, *args, **kwargs):
                    if path == lyrics:
                        raise OSError("Interrupted before removing source lyrics")
                    original_unlink(path, *args, **kwargs)

                fault = (
                    patch.object(Path, "unlink", interrupt_before_unlink) if sidecar_copied
                    else patch.object(worker, "copy_audio", interrupt_before_copy)
                )
                with patch.object(worker, "MEDIA_DIR", self.media):
                    with fault, self.assertRaisesRegex(OSError, "Interrupted"):
                        worker.move_orphan(audio, NOW, trash_dir=self.trash)

                    another_copy = audio.with_suffix(".mp3")
                    another_copy.write_bytes(b"another recording")
                    lyrics.write_text("Lyrics now used by the other copy")
                    with patch.object(worker, "has_pending_replacement", return_value=True):
                        self.assertFalse(worker.move_orphan(audio, NOW, trash_dir=self.trash))
                        self.assertTrue(audio.is_file())
                    self.assertTrue(worker.move_orphan(audio, NOW, trash_dir=self.trash))

                [stored] = (self.trash / "orphaned").glob(f"*/{audio.name}")
                archive = json.loads((stored.parent / "archive.json").read_text())
                self.assertEqual(stored.read_bytes(), b"orphaned audio")
                self.assertFalse(audio.exists())
                self.assertEqual(another_copy.read_bytes(), b"another recording")
                self.assertEqual(lyrics.read_text(), "Lyrics now used by the other copy")
                self.assertEqual(stored.with_suffix(".lrc").exists(), sidecar_copied)
                self.assertEqual(lyrics.name in archive["files"], sidecar_copied)

    def test_resume_finalizes_archive_after_library_files_were_removed(self):
        worker = importlib.import_module("trash_retention")
        write_json = worker._write_json
        self.audio.write_bytes(b"orphaned audio")
        lyrics = self.audio.with_suffix(".lrc")
        lyrics.write_text("Original lyrics")

        def interrupt_before_final_receipt(path, data):
            if data.get("archived_at"):
                raise OSError("Interrupted before recording archive time")
            write_json(path, data)

        with patch.object(worker, "MEDIA_DIR", self.media):
            with patch.object(worker, "_write_json", interrupt_before_final_receipt):
                with self.assertRaisesRegex(OSError, "Interrupted"):
                    worker.move_orphan(self.audio, NOW, trash_dir=self.trash)
            self.assertFalse(self.audio.exists())
            self.assertFalse(lyrics.exists())
            with patch.object(worker, "has_pending_replacement", return_value=True):
                self.assertTrue(worker.move_orphan(self.audio, NOW, trash_dir=self.trash))

        [stored] = (self.trash / "orphaned").glob("*/Fixture.flac")
        self.assertEqual(stored.read_bytes(), b"orphaned audio")
        self.assertEqual(stored.with_suffix(".lrc").read_text(), "Original lyrics")
        self.assertTrue(json.loads((stored.parent / "archive.json").read_text())["archived_at"])

    def test_dashboard_report_distinguishes_completed_upgrades_from_other_trash(self):
        self.save("A", True, True)
        upgraded = self.trash / "upgraded-lossy"
        upgraded.mkdir()
        archived = upgraded / "Fixture.opus"
        archived.touch()
        plain = upgraded / "Older.opus"
        plain.touch()
        journal = self.state.STATE_DIR.parent / "lossless-upgrades"
        for name, archive, replacement in (
            ("verified", archived, self.audio),
            ("invalid", plain, self.media / ".." / "outside.flac"),
        ):
            path = journal / name / "retry.json"
            path.parent.mkdir(parents=True)
            path.write_text(json.dumps({
                "status": "applied",
                "archive_reason": "superseded_by_upgrade",
                "archived_path": str(archive),
                "replacement_path": str(replacement),
                "archived_at": NOW.isoformat(),
                "title": "Fixture",
                "artist": "Artist",
            }))
        report = self.report.publish_report()
        code, result = self.api.orphan_response()
        self.assertEqual((code, result), (200, report))
        upgrade, legacy = result["tracks"]
        self.assertEqual(upgrade, {
            "status": "in_trash",
            "orphaned_at": None,
            "eligible_at": None,
            "file": "upgraded-lossy/Fixture.opus",
            "title": "Fixture",
            "artists": ["Artist"],
            "playlists": ["A"],
            "archive_reason": "superseded_by_upgrade",
            "archived_at": NOW.isoformat(),
            "archived_format": "Opus",
            "replacement_file": "Fixture.flac",
            "storage_location": "library_trash",
            "size_bytes": 0,
            "erasable": True,
        })
        self.assertEqual(legacy["status"], "in_trash")
        self.assertNotIn("archive_reason", legacy)
        self.assertTrue(archived.is_file() and self.audio.is_file())

    def test_replacement_archives_include_completed_and_unconfirmed_files(self):
        self.save("A", True, True)
        root = self.state.STATE_DIR.parent / "replacement-originals"
        for index in ("1", "2", "3"):
            folder = root / ("a" * 64) / (index * 32)
            folder.mkdir(parents=True)
            file = folder / "Original.flac"
            if index == "3":
                file.symlink_to(self.audio)
            else:
                file.write_bytes(index.encode() * 8)
            if index == "1":
                (folder / "archive.json").write_text(json.dumps({
                    "file": file.name,
                    "archived_at": NOW.isoformat(),
                    "replacement_path": str(self.audio),
                }))
        completed, backup = self.report.publish_report()["tracks"]
        self.assertEqual(completed["archive_reason"], "superseded_by_replacement")
        self.assertEqual(completed["status"], "archived")
        self.assertEqual(completed["file"], (root / ("a" * 64) / ("1" * 32) / "Original.flac")
                         .relative_to(root.parent).as_posix())
        self.assertEqual(completed["storage_location"], "beetlist_state")
        self.assertEqual(completed["replacement_file"], "Fixture.flac")
        self.assertEqual(completed["playlists"], ["A"])
        self.assertEqual(completed["size_bytes"], 8)
        self.assertEqual(backup["archive_reason"], "replacement_backup")
        self.assertEqual(backup["size_bytes"], 8)
        self.assertIsNone(backup["replacement_file"])
        history = importlib.import_module("download_history")
        seed = history.archive_success_entries([completed, backup])
        history.record_audio_successes(seed, self.config, seed_archives=True)
        self.assertEqual([row["kind"] for row in history.successful_audio_response(self.config)[1]["entries"]], ["replacement"])
        recent = history.success_entry("missing", "new", {"title": "New track"}, (NOW + timedelta(days=1)).isoformat())
        history.record_audio_successes([recent], self.config)
        history.trim_success_history(1)
        history.record_audio_successes(seed, self.config, seed_archives=True)
        self.assertEqual(history.successful_audio_response(self.config)[1]["entries"], [recent])
        self.assertEqual(len(self.report.build_report()["tracks"]), 2)

    def test_legacy_orphan_ledger_is_not_removal_evidence(self):
        self.save("A", False)
        self.save("B", False)
        self.orphans.save_json(self.orphans.ORPHAN_STATE_FILE, {
            str(self.audio): {"orphaned_at": (NOW - timedelta(days=100)).isoformat()},
        })
        result = self.orphans.trash_expired_orphans()
        self.assertEqual(result["moved_audio_files"], 0)
        self.assertTrue(self.audio.exists())

    def test_publisher_uses_selected_config_and_preserves_report_on_mount_failure(self):
        self.save("A", True, True)
        self.save("B", False)
        self.save("A", False, days_ago=3)
        self.assertEqual(len(self.report.publish_report()["tracks"]), 1)

        alternate = self.config.with_name("alternate.yaml")
        alternate.write_text("playlists: [{name: B, playlist_id: B}]")
        published = self.report.publish_report(config_file=alternate)
        self.assertEqual(published["tracks"], [])
        self.trash.rmdir()
        with self.assertRaisesRegex(ValueError, "Trash directory is unavailable"):
            self.report.publish_report(config_file=self.config)
        self.assertEqual(self.state.load_orphan_report(), published)
