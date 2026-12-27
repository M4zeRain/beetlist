"""What happens to songs after their last playlist drops them."""

import sqlite3
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

import kept_songs
import orphan_maintenance
import playlist_config
import track_manager
from failure_backoff import now_utc
from orphan_settings import (
    LeavingRule, load_leaving_rule, load_orphan_grace_days, next_rule, save_leaving_rule, save_orphan_grace_days, songs_due_at_once,
)
from song_deletion_case import DeletionCase


class RuleTests(DeletionCase):
    def test_the_choice_decides_whether_and_when_a_song_leaves(self):
        old, new = self.song(1, "Old.flac"), self.song(2, "New.flac")
        self.leave(old, new, days_ago=10)
        self.assertEqual(self.report()["Old.flac"]["status"], "waiting")
        save_leaving_rule(self.config, "keep", 14)
        rows = self.report()
        self.assertEqual({(row["status"], row["eligible_at"]) for row in rows.values()}, {("kept", None)})
        self.assertEqual((self.rows()["Old"]["flags"], "leaves" in self.rows()["Old"]), (["unused"], False))
        save_leaving_rule(self.config, "now", 14)
        self.assertEqual({row["status"] for row in self.report().values()}, {"in_trash"})
        self.assertFalse(old.exists() or new.exists())

    def test_songs_that_were_kept_until_now_get_the_whole_time(self):
        self.leave(self.song(1, "Song.flac"), days_ago=400)
        save_leaving_rule(self.config, "keep", 14)
        save_leaving_rule(self.config, "days", 5)
        [row] = self.report().values()
        self.assertEqual(row["status"], "waiting")
        left = orphan_maintenance.parse_iso(row["eligible_at"]) - now_utc()
        self.assertTrue(timedelta(days=4, hours=23) < left <= timedelta(days=5), left)
        # Saving other settings doesn't start the time again.
        save_leaving_rule(self.config, "days", 5)
        self.assertEqual(self.report()["Song.flac"]["eligible_at"], row["eligible_at"])

    def test_songs_that_would_leave_at_once_can_stay(self):
        early, late = self.song(1, "Early.flac"), self.song(2, "Late.flac")
        self.leave(early, days_ago=10)
        self.leave(late, days_ago=1)
        self.report()
        save_leaving_rule(self.config, "days", 5, keep_due=True)
        rows = self.report()
        self.assertEqual((sorted(rows), early.exists(), rows["Late.flac"]["status"]), (["Late.flac"], True, "waiting"))
        save_leaving_rule(self.config, "now", 5)
        self.assertEqual((sorted(self.report()), early.exists(), late.exists()), (["Late.flac"], True, False))
        # The next removal from a playlist counts again.
        self.leave(early)
        self.report()
        self.assertFalse(early.exists())

    def test_what_was_saved_before_keeps_its_meaning(self):
        self.assertEqual(load_leaving_rule(self.config), LeavingRule("days", 14))
        save_orphan_grace_days(self.config, 0)
        self.assertEqual(load_leaving_rule(self.config), LeavingRule("now", 14))
        save_orphan_grace_days(self.config, 30)
        self.assertEqual(load_leaving_rule(self.config), LeavingRule("days", 30))
        # An older version doesn't know which songs the user kept, so it has to wait. It changes only its own setting.
        for choice, keep_due in (("keep", False), ("days", False), ("now", True)):
            save_leaving_rule(self.config, choice, 30, keep_due=keep_due)
            self.assertEqual((load_orphan_grace_days(self.config), load_leaving_rule(self.config).choice), (36500, choice))
        save_orphan_grace_days(self.config, 7)
        self.assertEqual(load_leaving_rule(self.config).choice, "days")
        self.assertEqual(load_leaving_rule(self.config).days, 7)

    def due(self, choice, days=14):
        return songs_due_at_once(self.config, next_rule(load_leaving_rule(self.config), choice, days))

    def test_a_playlist_that_was_not_checked_yet_hides_which_songs_would_leave(self):
        self.leave(self.song(1, "Song.flac"), days_ago=5)
        self.report()
        self.assertEqual(self.due("now"), 1)
        yaml = self.root / "two.yaml"
        yaml.write_text("playlists:\n  - {name: One, playlist_id: one, m3u_name: One.m3u8}\n  - {name: Two, playlist_id: two, m3u_name: Two.m3u8}\n")
        self.config.unlink()
        playlist_config.import_playlist_settings(yaml, self.config)
        self.report()
        self.assertEqual([self.due("now"), self.due("days", 3)], [None, None])
        # A choice that moves nothing sooner has nothing to say.
        self.assertEqual([self.due("days"), self.due("days", 30), self.due("keep")], [0, 0, 0])

    def test_without_a_report_nobody_knows_which_songs_would_leave(self):
        self.leave(self.song(1, "Song.flac"), days_ago=5)
        self.assertEqual([self.due("now"), self.due("days", 14)], [None, 0])

    def test_nothing_moves_while_the_library_database_is_missing_or_empty(self):
        song = self.song(1, "Song.flac")
        self.leave(song, days_ago=50)
        away = self.root / "away.db"
        self.database.rename(away)
        with self.assertLogs("trash_retention", "WARNING"):
            self.report()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB)")
        with self.assertLogs("trash_retention", "WARNING"):
            self.report()
        self.assertTrue(song.exists())
        away.rename(self.database)
        self.report()
        self.assertFalse(song.exists())

    def test_invalid_choices_change_nothing(self):
        for choice, days in (("later", 1), ("days", 0), ("days", 36501), ("days", True), ("keep", "3"), (None, 3)):
            with self.assertRaises(ValueError, msg=(choice, days)):
                save_leaving_rule(self.config, choice, days)
        self.assertEqual(load_leaving_rule(self.config), LeavingRule("days", 14))

    def test_the_command_line_follows_the_choice(self):
        self.leave(self.song(1, "Song.flac"), days_ago=20)
        with patch.object(orphan_maintenance, "CONFIG_FILE", self.config), patch.object(orphan_maintenance, "ORPHAN_STATE_FILE", self.root / "orphans.json"):
            self.assertEqual(orphan_maintenance.audit_orphans()["expired"], 1)
            save_leaving_rule(self.config, "keep", 14)
            self.assertEqual(orphan_maintenance.audit_orphans()["expired"], 0)
            self.assertEqual(orphan_maintenance.trash_expired_orphans()["moved_audio_files"], 0)
            self.assertEqual(orphan_maintenance.audit_orphans(grace_days=5)["expired"], 1)


class KeepTests(DeletionCase):
    def keep(self, *titles):
        rows = self.rows()
        return track_manager.manager_action(self.config, "keep", [rows[title]["id"] for title in titles])

    def marks(self):
        with closing(sqlite3.connect(self.database)) as db:
            return [row[0] for row in db.execute("SELECT entity_id FROM item_attributes WHERE key = ?", (kept_songs.KEPT,))]

    def test_a_kept_song_stays_until_a_playlist_drops_it_again(self):
        song, other = self.song(1, "Song.flac"), self.song(2, "Other.flac")
        self.leave(song, other, days_ago=5)
        self.report()
        self.assertIn("keep", self.rows()["Song"]["actions"])
        code, answer = self.keep("Song")
        self.assertEqual((code, answer["done"], answer["tracks"][0]["flags"]), (200, 1, ["unused"]))
        # Even a report that comes first leaves the song alone.
        save_leaving_rule(self.config, "now", 14)
        self.assertEqual(sorted(self.report()), ["Other.flac"])
        self.assertTrue(song.exists())
        self.assertEqual((kept_songs.process_requests(), self.marks(), list(self.requests.glob("keep-*"))), ([song], [1], []))
        self.assertEqual(sorted(self.report()), ["Other.flac"])
        self.assertNotIn("keep", self.rows()["Song"]["actions"])
        self.leave(song)
        self.report()
        self.assertFalse(song.exists())

    def test_an_older_version_leaves_a_kept_song_alone(self):
        self.leave(self.song(1, "Song.flac"), days_ago=5)
        self.report()
        self.assertEqual(load_orphan_grace_days(self.config), 14)
        self.keep("Song")
        self.assertEqual((load_orphan_grace_days(self.config), load_leaving_rule(self.config)), (36500, LeavingRule("days", 14)))

    def test_a_renamed_song_is_still_kept(self):
        song = self.song(1, "Song.flac")
        self.leave(song, days_ago=5)
        self.report()
        self.keep("Song")
        kept_songs.follow_kept_song(song, self.media / "Renamed.flac")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE items SET path = 'Renamed.flac'")
        self.assertEqual((kept_songs.process_requests(), self.marks()), ([self.media / "Renamed.flac"], [1]))

    def test_a_song_whose_file_is_being_renamed_cannot_be_kept(self):
        self.leave(self.song(1, "Song.flac"), days_ago=5)
        self.report()
        with patch.object(track_manager.Library, "judge_edit", lambda library, row, actions: row.update(edit="editing")):
            self.assertNotIn("keep", self.rows()["Song"]["actions"])

    def test_only_leaving_songs_can_be_kept(self):
        self.song(1, "Loose.flac")
        self.report()
        code, answer = self.keep("Loose")
        self.assertEqual((code, answer["done"], list(answer["skipped"].values())), (200, 0, ["changed"]))

    def test_an_old_request_says_nothing_about_another_song_with_its_number(self):
        self.song(1, "New.flac")
        kept_songs.request_keep(1, str(self.media / "Old.flac"))
        self.assertEqual((kept_songs.process_requests(), self.marks(), list(self.requests.glob("keep-*"))), ([], [], []))
        for text in ("[]", "{", '{"path": 1}'):
            (self.requests / "keep-song-1.json").write_text(text)
            self.assertEqual(kept_songs.process_requests(), [])

    def test_several_songs_at_once(self):
        self.leave(self.song(1, "A.flac"), self.song(2, "B.flac"), days_ago=5)
        self.report()
        self.assertEqual(self.keep("A", "B")[1]["done"], 2)
        self.assertEqual(len(kept_songs.process_requests()), 2)
        self.assertEqual(self.report(), {})
