"""What happens to songs after their last playlist drops them."""

import sqlite3
from contextlib import closing
from datetime import timedelta
from unittest.mock import patch

import kept_songs
import orphan_maintenance
import orphan_status
import state_store
import track_manager
from failure_backoff import now_utc
from orphan_settings import LeavingRule, load_leaving_rule, load_orphan_grace_days, save_leaving_rule, save_orphan_grace_days
from song_deletion_case import DeletionCase, track_id


class LeavingCase(DeletionCase):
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


class RuleTests(LeavingCase):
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
        # An older version that runs after a rollback changes only its own setting.
        save_leaving_rule(self.config, "keep", 30)
        self.assertEqual(load_orphan_grace_days(self.config), 36500)
        save_orphan_grace_days(self.config, 7)
        self.assertEqual(load_leaving_rule(self.config).choice, "days")
        self.assertEqual(load_leaving_rule(self.config).days, 7)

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


class KeepTests(LeavingCase):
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
