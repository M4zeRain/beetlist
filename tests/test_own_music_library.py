import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from own_music_case import FIRST, SECOND
from test_own_music_import import ImportCase

import audio_check_worker
import local_playlist_tracks
import lossless_upgrades
import notices
import orphan_maintenance
import orphan_settings
import orphan_status
import own_music
import own_music_library
import own_music_settings
import own_music_worker
import state_store


class LibraryCase(ImportCase):
    def setUp(self):
        super().setUp()
        for module in (own_music_library, lossless_upgrades, orphan_status):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.enterContext(patch.object(orphan_status, "TRASH_DIR", self.trash))
        self.enterContext(patch.object(orphan_status, "PLAYLIST_STATE_DIR", self.root / "state"))
        self.enterContext(patch.object(lossless_upgrades, "STATE_ROOT", self.root / "work-state"))
        with closing(sqlite3.connect(self.database)) as db, db:
            for column in ("format TEXT", "bitdepth INTEGER", "samplerate INTEGER"):
                db.execute(f"ALTER TABLE items ADD COLUMN {column}")

    def mark(self, number, *, upgrades=False, kind="FLAC"):
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE items SET format = ? WHERE id = ?", (kind, number))
            db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, 'own_music', 'k')", (number,))
            if upgrades:
                db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, 'own_music_upgrade', '1')", (number,))


class OwnedFileTests(LibraryCase):
    def test_own_files_never_become_orphans(self):
        own, other = self.owned("Own.flac", 1), self.owned("Other.flac", 2)
        self.mark(1)
        long_ago = "2020-01-01T00:00:00+00:00"
        state_store.save_playlist_state("road", {"tracks": [], "resolved": [], "orphan_membership": [], "resolved_history": {
            str(path): {"title": path.stem, "memberships": {FIRST: long_ago}} for path in (own, other)}})
        self.assertEqual(list(orphan_maintenance.orphan_candidates(self.config)), [str(other)])

    def test_without_a_readable_library_no_orphan_is_moved(self):
        path = self.owned("Other.flac", 2)
        state_store.save_playlist_state("road", {"tracks": [], "resolved": [], "orphan_membership": [], "resolved_history": {
            str(path): {"title": "x", "memberships": {FIRST: "2020-01-01T00:00:00+00:00"}}}})
        self.database.write_bytes(b"damaged" * 1000)
        with self.assertRaises(sqlite3.Error):
            orphan_maintenance.orphan_candidates(self.config)

    def test_own_lossy_files_are_upgraded_only_if_allowed_or_asked_for(self):
        paths = [self.owned(f"{number}.mp3", number) for number in (1, 2, 3)]
        self.mark(1, kind="MP3")
        self.mark(2, kind="MP3", upgrades=True)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE items SET format = 'MP3' WHERE id = 3")
        ids = [str(number) * 22 for number in (1, 2, 3)]
        tracks = [{"spotify_track_id": track_id, "title": "T", "artists": ["A"], "duration_ms": 1000, "path": str(path)}
                  for track_id, path in zip(ids, paths)]
        state_store.save_playlist_state("road", {"tracks": tracks, "resolved": tracks})
        now = datetime(2026, 12, 26, tzinfo=timezone.utc)

        def found(**options):
            return [track["spotify_track_id"] for track, _, _ in lossless_upgrades.upgrade_candidates(self.config, None, now, False, **options)]

        self.assertEqual(found(), ids[1:])
        self.assertEqual(found(target=(ids[0], lossless_upgrades.library_copy_id(paths[0]))), ids[:1])
        with patch.object(lossless_upgrades.download_sources, "plan", return_value=("lossless",)):
            lossless_upgrades.publish_upgrade_queue(self.config, True)
        rows = {row["track_id"]: row["status"] for row in state_store._read_json(state_store.STATE_DIR / ".audio-upgrade-queue.json")["tracks"]}
        self.assertEqual((rows[ids[0]], rows[ids[1]] == "manual_only"), ("manual_only", False))

    def test_the_dashboard_learns_which_songs_are_the_users(self):
        for number in (1, 2, 3):
            self.owned(f"{number}.flac", number)
        self.mark(1)
        self.mark(2, upgrades=True)
        local_playlist_tracks.publish_library_songs()
        songs = state_store.load_library_songs()
        self.assertEqual([songs[number].get("own") for number in (1, 2, 3)], [{"upgrades": False}, {"upgrades": True}, None])

    def test_the_choice_for_one_song_can_change(self):
        for number in (1, 2):
            self.owned(f"{number}.flac", number)
        self.mark(1)
        self.mark(2, upgrades=True)
        own_music_library.request_upgrades(1, str(self.media / "1.flac"), True)
        own_music_library.request_upgrades(2, str(self.media / "another.flac"), False)
        self.assertEqual(own_music_library.requested_changes(), {1: True, 2: False})
        self.assertEqual(own_music_library.process_upgrade_requests(), 1)
        self.assertEqual({number: upgrades for number, (_, upgrades) in own_music_library.owned_songs().items()}, {1: True, 2: True})
        self.assertEqual(own_music_library.requested_changes(), {})


class ReportTests(LibraryCase):
    def test_a_replaced_file_is_listed_and_kept_as_long_as_configured(self):
        old = self.owned("Old/Song 1.flac", 7)
        self.album(songs=1)
        self.carry_out(self.ready_import({"1": {"tracks": [], "choice": "use", "replaces": [str(old)]}}))
        self.saved(tracks=[(SECOND, "Unrelated")])
        orphan_settings.save_orphan_grace_days(self.config, 14, {"orphan_trash_days": None, "incorrect_copy_days": None, "superseded_copy_days": 10})
        [row] = orphan_status.publish_report(config_file=self.config, maintain=True)["tracks"]
        self.assertEqual((row["archive_reason"], row["original_file"], row["title"], row["orphaned_at"], row.get("deletion_blocked")),
                         ("superseded_by_own_music", "Old/Song 1.flac", "Song 1", None, None))
        self.assertIn("delete_at", row)
        later = datetime.now(timezone.utc) + timedelta(days=11)
        import trash_retention
        with patch.object(trash_retention, "now_utc", return_value=later):
            self.assertEqual(orphan_status.publish_report(config_file=self.config, maintain=True)["tracks"], [])
        self.assertEqual(list(self.trash.glob("orphaned/*/")), [])

    def test_waiting_imports_ring_the_bell_until_they_are_decided(self):
        accounts = self.root / "accounts"
        accounts.mkdir()
        self.saved(tracks=[(SECOND, "Unrelated")])
        self.album("One")
        self.album("Two")
        records = self.scan()

        def rows():
            return [row for row in notices.notices_response(self.config, accounts)[1]["notices"] if row["kind"] == "own_music"]

        [row] = rows()
        self.assertEqual((row["count"], row["keys"]), (2, sorted(f"import:{record['key']}" for record in records)))
        notices.dismiss(self.config, accounts, row["keys"][:1])
        self.assertEqual(rows()[0]["count"], 1)
        self.decide(own_music.load_import(row["keys"][1].removeprefix("import:")))
        self.assertEqual(rows(), [])

    def test_a_song_that_would_replace_another_gets_an_audio_check(self):
        old = self.owned("Old/Song 1.flac", 7)
        self.album()
        [record] = self.scan()
        own_music_worker.compare_next(self.config)
        [review] = [review for review in audio_check_worker.staged_reviews(self.config) if review.id.startswith("own:")]
        self.assertEqual((review.id, review.candidate, review.current), (f"own:{record['key']}:1", self.inbox / "Some Album/01 Song 1.flac", old))


class SettingsTests(LibraryCase):
    def test_the_defaults_change_nothing(self):
        self.assertEqual(own_music_settings.load_settings(self.config), {"convert": False, "delete_originals": False, "upgrade": False})
        self.assertEqual(own_music_settings.load_settings(self.root / "playlists.yaml"), {"convert": False, "delete_originals": False, "upgrade": False})

    def test_saved_settings(self):
        chosen = {"convert": True, "delete_originals": False, "upgrade": True}
        own_music_settings.save_settings(self.config, chosen)
        self.assertEqual(own_music_settings.load_settings(self.config), chosen)
        for damaged in ({}, None, {**chosen, "convert": 1}, {**chosen, "other": True}):
            with self.assertRaises(ValueError):
                own_music_settings.save_settings(self.config, damaged)


if __name__ == "__main__":
    unittest.main()
