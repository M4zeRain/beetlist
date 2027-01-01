"""Bring files back from the trash, or delete them for good."""

import errno
import json
import os
import shutil
import sqlite3
import subprocess
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import kept_songs
import own_music
import own_music_archive
import own_music_intake
import own_music_library
import song_deletion
import state_store
import track_manager
import trash_actions
import trash_requests
import trash_retention
from orphan_settings import load_leaving_rule, load_orphan_grace_days, save_leaving_rule
from song_deletion_case import DeletionCase


class Stop(BaseException):
    pass


class TrashCase(DeletionCase):
    def setUp(self):
        super().setUp()
        self.own = self.root / "own-music"
        self.own.mkdir()
        self.enterContext(patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_DIR": str(self.own)}))
        self.enterContext(patch.object(own_music_archive, "free_bytes", return_value=100 * 1024 ** 3))
        own_music.create_folders()
        # An empty library looks like a disk that is missing.
        (self.media / "Other").mkdir()
        for module in (own_music_library, trash_actions):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.enterContext(patch.object(trash_actions, "TRASH_DIR", self.trash))
        self.beets = self.enterContext(patch.object(trash_actions, "run_beets", side_effect=self.add_to_beets))

    def add_to_beets(self, record, *args, purpose):
        """Stand in for `beet import` of one song."""
        self.assertEqual((args[:-1], purpose), (("import", "-A", "-C", "-q", "-s"), "restore"))
        path = Path(args[-1])
        self.assertTrue(path.is_file())
        with closing(sqlite3.connect(self.database)) as db, db:
            item = db.execute("INSERT INTO items (path, title, artist, format, added) VALUES (?, ?, 'Artist', 'FLAC', 99)",
                              (os.fsencode(path.relative_to(self.media)), path.stem)).lastrowid
            db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, 'spotify_track_id', 'from the file')", (item,))

    def orphan(self, number=1, name="Song.flac", lyrics=True):
        """Move a song to the trash like the monitor does after its last playlist dropped it."""
        song = self.song(number, name)
        if lyrics:
            song.with_suffix(".lrc").write_text(f"lyrics {number}")
        self.leave(song, days_ago=20)
        self.report()
        self.assertFalse(song.exists())
        return song

    def deleted(self, number=1, name="Song.flac"):
        song = self.song(number, name)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, 'own_music', 'key')", (number,))
            db.execute("UPDATE items SET added = 5 WHERE id = ?", (number,))
        song_deletion.request_deletion(number, state_store.load_library_songs()[number], permanent=False)
        self.assertEqual(self.run_monitor(), 1)
        self.report()
        return song

    def upgraded(self, name="Song", old=".mp3"):
        """Put a file into the trash that a better one replaced."""
        new, archive = self.song(1, f"{name}.flac"), self.trash / "upgraded-lossy" / f"{name}{old}"
        archive.parent.mkdir(exist_ok=True)
        archive.write_bytes(b"the lossy file")
        journal = state_store.STATE_DIR.parent / "lossless-upgrades" / "x"
        journal.mkdir(parents=True)
        (journal / "applied-1.json").write_text(json.dumps({
            "status": "applied", "archive_reason": "superseded_by_upgrade", "archived_path": str(archive), "replacement_path": str(new),
            "archived_at": "2026-12-01T00:00:00+00:00", "title": name, "artist": "Artist"}))
        self.report()
        return new, archive

    def replaced(self, name="Song.flac", manifest=True):
        """Put an incorrect copy where an approved replacement leaves it."""
        new, folder = self.song(1, name), state_store.STATE_DIR.parent / "replacement-originals" / ("a" * 64) / ("b" * 32)
        folder.mkdir(parents=True)
        archive = folder / name
        archive.write_bytes(b"the incorrect file")
        if manifest:
            (folder / "archive.json").write_text(json.dumps({"file": name, "archived_at": "2026-12-01T00:00:00+00:00", "original_file": name, "replacement_path": str(new)}))
        self.report()
        return new, archive

    def trash_row(self, title="Song"):
        code, report = track_manager.manager_response(self.config, {"show": "trash"})
        self.assertEqual(code, 200, report)
        return {row["title"]: row for row in report["tracks"]}.get(title)

    def act(self, action, *titles, code=200, **choice):
        status, answer = track_manager.manager_action(self.config, action, [self.trash_row(title)["id"] for title in titles or ("Song",)], **choice)
        self.assertEqual(status, code, answer)
        return answer

    def work(self):
        return trash_actions.process_requests(self.config)

    def waiting(self):
        return sorted(path.name for path in self.requests.glob("trash-*"))

    def attributes(self, item):
        with closing(sqlite3.connect(self.database)) as db:
            return dict(db.execute("SELECT key, value FROM item_attributes WHERE entity_id = ?", (item,)))

    def expire_at_once(self):
        """Let every file in the trash be older than its last day."""
        save_leaving_rule(self.config, "days", 14, {"orphan_trash_days": 1, "incorrect_copy_days": 1, "superseded_copy_days": 1})
        real = trash_retention.configured_expiry

        def expired(row, retention):
            found = real(row, retention)
            return found and found.replace(year=2000)

        self.enterContext(patch.object(trash_retention, "configured_expiry", expired))

    def interrupt(self, step, work, names):
        """Stop before or after the given step, and return whether the work got that far."""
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

        patches = [patch.object(target, name, interrupted(getattr(target, name))) for target, name in ((Path, "unlink"), (Path, "rename"), (Path, "rmdir"), *names)]
        for each in patches:
            each.start()
        try:
            work()
        except Stop:
            return True
        finally:
            for each in patches:
                each.stop()
        return False


class RestoreTests(TrashCase):
    def test_an_orphan_goes_back_and_is_kept(self):
        song = self.orphan()
        row = self.trash_row()
        self.assertEqual((row["actions"], row["trash"]["restores"], row["trash"]["pending"]), (["restore", "erase"], "library", None))
        answer = self.act("restore")
        self.assertEqual((answer["done"], answer["tracks"][0]["trash"]["pending"], answer["tracks"][0]["actions"]), (1, "restore", []))
        save_leaving_rule(self.config, "now", 14)
        self.assertEqual(self.work(), 1)
        self.assertEqual((song.read_bytes(), song.with_suffix(".lrc").read_text()), (b"audio 1", "lyrics 1"))
        self.assertEqual((self.items(), self.waiting(), self.trash_row(), self.trashed()), ([1], [], None, []))
        self.assertEqual(list((self.trash / "orphaned").glob("*/")), [])
        self.beets.assert_not_called()
        # It is outside the playlists since long ago, but the user wants it now.
        self.assertEqual((self.report(), song.exists(), self.rows()["Song"]["flags"]), ({}, True, ["unused"]))

    def test_a_deleted_song_gets_its_library_entry_back(self):
        song = self.deleted()
        self.assertEqual(self.items(), [])
        self.act("restore")
        self.assertEqual(self.work(), 1)
        [item] = self.items()
        saved = self.attributes(item)
        self.assertTrue(saved.pop(kept_songs.KEPT))
        self.assertEqual((saved, self.items(column="added")), ({"spotify_track_id": "x", "own_music": "key"}, [5]))
        self.assertEqual((song.read_bytes(), list(state_store.load_library_songs()), self.trashed()), (b"audio 1", [item], []))

    def test_a_file_that_the_user_wants_back_does_not_expire(self):
        for kind, choice in (("orphan", {}), ("deleted", {}), ("upgraded", {"shared": True}), ("replaced", {"shared": True})):
            with self.subTest(kind):
                self.setUp()
                getattr(self, kind)()
                self.act("restore", **choice)
                self.expire_at_once()
                self.report()
                self.assertIsNotNone(self.trash_row())
                self.assertEqual(self.work(), 1)
                self.doCleanups()
        self.setUp()
        self.orphan()
        self.expire_at_once()
        self.report()
        self.assertIsNone(self.trash_row())

    def test_the_page_learns_that_a_file_was_gone_before_it_could_return(self):
        self.orphan()
        key = self.trash_row()["id"]
        self.act("restore")
        shutil.rmtree(next((self.trash / "orphaned").glob("*/")))
        with self.assertLogs("trash_actions", "WARNING"):
            self.assertEqual(self.work(), 0)
        self.report()
        code, answer = track_manager.manager_response(self.config, {"show": "trash", "ids": key})
        self.assertEqual((code, answer["tracks"], answer["lost"]), (200, [], [key]))

    def test_an_older_version_leaves_a_restored_song_alone(self):
        self.orphan()
        self.act("restore")
        self.assertEqual((load_orphan_grace_days(self.config), load_leaving_rule(self.config).days), (36500, 14))

    def test_a_song_that_an_older_version_deleted_can_return_too(self):
        song = self.deleted()
        [record] = (self.trash / "orphaned").glob("*/archive.json")
        saved = json.loads(record.read_text())
        del saved["library_entry"]
        record.write_text(json.dumps(saved))
        self.act("restore")
        self.assertEqual((self.work(), song.exists(), self.items(column="added")), (1, True, [99]))

    def test_a_song_goes_back_into_a_folder_that_is_gone(self):
        song = self.orphan(name="Band/Album/Song.flac")
        shutil.rmtree(self.media / "Band")
        self.act("restore")
        self.assertEqual((self.work(), song.exists()), (1, True))

    def test_nothing_is_overwritten(self):
        song = self.orphan()
        self.act("restore")
        song.write_bytes(b"another file")
        with self.assertLogs("trash_actions", "WARNING"):
            self.assertEqual(self.work(), 0)
        self.assertEqual((song.read_bytes(), self.trashed()), (b"another file", ["Song.flac", "Song.lrc"]))
        self.report()
        row = self.trash_row()
        self.assertEqual((row["trash"]["failed"], row["trash"]["restores"], row["actions"]), ({"action": "restore", "reason": "taken"}, "taken", ["erase"]))
        # The user moves the other file away.
        song.unlink()
        self.report()
        self.act("restore")
        self.assertIsNone(self.trash_row()["trash"]["failed"])
        self.assertEqual((self.work(), song.read_bytes()), (1, b"audio 1"))

    def test_lyrics_of_another_song_with_the_same_name_stay(self):
        song = self.orphan()
        song.with_suffix(".lrc").write_text("other lyrics")
        self.act("restore")
        self.assertEqual((self.work(), song.exists(), song.with_suffix(".lrc").read_text()), (1, True, "other lyrics"))

    def test_a_problem_leaves_everything_as_it_was(self):
        def damaged():
            [archive] = (self.trash / "orphaned").glob("*/Song.flac")
            archive.write_bytes(b"damaged")

        def full():
            self.enterContext(patch.object(trash_actions, "copy_audio", side_effect=OSError(errno.ENOSPC, "full")))

        def beets():
            self.beets.side_effect = subprocess.CalledProcessError(1, "beet")

        def no_entry():
            self.beets.side_effect = None

        for change, reason in ((damaged, "changed"), (full, "no_space"), (beets, "failed"), (no_entry, "failed")):
            with self.subTest(change.__name__):
                self.setUp()
                song = self.deleted()
                self.act("restore")
                change()
                with self.assertLogs("trash_actions", "WARNING"):
                    self.assertEqual(self.work(), 0)
                self.assertEqual((self.work(), song.exists(), self.items(), self.trashed()), (0, False, [], ["Song.flac"]))
                row = self.trash_row()
                self.assertEqual((row["trash"]["failed"], row["actions"]), ({"action": "restore", "reason": reason}, ["restore", "erase"]))
                self.doCleanups()

    def test_a_failure_after_the_import_loses_nothing(self):
        song = self.deleted()
        self.act("restore")
        with patch.object(trash_actions, "mark_kept", side_effect=sqlite3.OperationalError("database is locked")), self.assertLogs("trash_actions", "WARNING"):
            self.assertEqual(self.work(), 0)
        self.assertEqual((song.exists(), self.items()), (False, []))
        self.act("restore")
        self.assertEqual(self.work(), 1)
        [item] = self.items()
        self.assertEqual((self.attributes(item)["own_music"], self.items(column="added")), ("key", [5]))

    def test_a_full_state_disk_does_not_hold_up_other_requests(self):
        songs = [self.orphan(number, name) for number, name in ((1, "A.flac"), (2, "B.flac"))]
        self.act("restore", "A", "B")
        first, write = self.waiting()[0], trash_actions._write_json

        def full(path, data):
            if path.name == first:
                raise OSError(errno.ENOSPC, "full")
            write(path, data)

        with patch.object(trash_actions, "_write_json", side_effect=full), self.assertLogs("trash_actions", "WARNING"):
            self.assertEqual(self.work(), 1)
        self.assertEqual((sum(song.exists() for song in songs), self.waiting()), (1, [first]))
        self.assertEqual((self.work(), [song.exists() for song in songs]), (1, [True, True]))

    def test_nothing_goes_back_while_the_library_is_not_there(self):
        song = self.orphan()
        self.act("restore")
        (self.media / "Other").rmdir()
        with self.assertLogs("trash_actions", "WARNING"):
            self.assertEqual(self.work(), 0)
        self.assertEqual((song.exists(), self.trashed()), (False, ["Song.flac", "Song.lrc"]))

    def test_a_deletion_that_is_not_finished_comes_first(self):
        song = self.deleted()
        self.act("restore")
        song_deletion._write_json(song_deletion.request_file(1), {"path": str(song), "permanent": False, "requested_at": "2026-12-27T00:00:00+00:00",
                                                                 "started_at": "2026-12-27T00:00:00+00:00", "unfinished": True})
        self.assertEqual((self.work(), song.exists(), len(self.waiting())), (0, False, 1))
        song_deletion.request_file(1).unlink()
        self.assertEqual((self.work(), song.exists()), (1, True))

    def test_several_songs(self):
        songs = [self.orphan(number, name) for number, name in ((1, "A.flac"), (2, "B.flac"))]
        self.assertEqual(self.act("restore", "A", "B")["done"], 2)
        self.assertEqual((self.work(), [song.exists() for song in songs]), (2, [True, True]))

    def test_a_restart_between_any_two_steps_finishes_it(self):
        names = [(trash_actions, "_write_json"), (trash_retention, "_write_json"), (trash_actions, "copy_audio"), (trash_actions, "run_beets"),
                 (trash_actions, "mark_kept"), (trash_actions, "publish_library_songs"), (trash_actions, "forget_trash")]
        for kind in ("orphan", "deleted"):
            step, stopped = 0, True
            while stopped:
                step += 1
                with self.subTest(step=step, kind=kind):
                    self.setUp()
                    other = self.song(9, "Other.flac")
                    song = getattr(self, kind)()
                    self.act("restore")
                    self.expire_at_once()
                    stopped = self.interrupt(step, self.work, names)
                    # The report of the monitor can come first after the restart, and it deletes nothing that the user wants back.
                    if step % 2:
                        self.report()
                    self.work()
                    self.assertEqual((song.read_bytes(), other.exists(), self.waiting(), self.trashed()), (b"audio 1", True, [], []))
                    self.assertEqual(len(self.items()), 2)
                    if kind == "deleted":
                        saved = self.attributes(next(item for item in self.items() if item != 9))
                        self.assertTrue(saved.pop(kept_songs.KEPT))
                        self.assertEqual((saved, sorted(self.items(column="added"))), ({"spotify_track_id": "x", "own_music": "key"}, [0, 5]))
                    self.assertEqual(self.report(), {})
                    self.assertTrue(song.exists())
                    self.doCleanups()
            self.assertGreater(step, 12)


class ReplacedCopyTests(TrashCase):
    def arrived(self):
        return sorted((self.own / "work").glob("incoming-*"))

    def test_a_replaced_copy_goes_to_the_import_folder(self):
        for kind in ("upgraded", "replaced"):
            with self.subTest(kind):
                self.setUp()
                new, archive = getattr(self, kind)()
                row = self.trash_row()
                self.assertEqual((row["trash"]["restores"], row["trash"]["replacement_file"], row["actions"]), ("import", "Song.flac", ["restore", "erase"]))
                answer = self.act("restore", code=409)
                self.assertEqual(answer["restoring"], {"count": 1, "imports": [{"title": "Song", "artists": row["artists"], "replacement_file": "Song.flac"}]})
                self.assertEqual(self.act("restore", shared=True)["done"], 1)
                with patch.object(trash_actions, "read_ids", return_value=(["1" + "T" * 21], "")):
                    self.assertEqual(self.work(), 1)
                [folder] = self.arrived()
                self.assertTrue(own_music.KEY.fullmatch(folder.name.removeprefix(own_music_intake.PREFIX)))
                self.assertEqual([(path.name, path.read_bytes()) for path in (folder / "files").iterdir()], [(archive.name, archive.read_bytes())])
                self.assertEqual(json.loads((folder / "goal.json").read_text()), {"goal": {"track": "1" + "T" * 21}})
                # The user hasn't decided yet, so both files stay where they are.
                self.assertEqual((new.exists(), archive.exists(), self.waiting(), self.trash_row()["trash"]["pending"]), (True, True, [], None))
                self.assertTrue(own_music_intake.take_next(own_music.Scanner()))
                self.assertEqual([path.name for path in (self.own / "inbox").iterdir()], [archive.name])
                self.doCleanups()

    def test_without_an_import_folder_a_replaced_copy_can_only_be_deleted(self):
        os.environ.pop("BEETLIST_OWN_MUSIC_DIR")
        self.upgraded()
        self.assertEqual((self.trash_row()["trash"]["restores"], self.trash_row()["actions"]), (None, ["erase"]))

    def test_a_full_disk_is_reported(self):
        self.upgraded()
        self.act("restore", shared=True)
        with patch.object(own_music_archive, "free_bytes", return_value=0), self.assertLogs("trash_actions", "WARNING"):
            self.assertEqual(self.work(), 0)
        self.assertEqual((self.trash_row()["trash"]["failed"]["reason"], list((self.own / "work").glob("*-*"))), ("no_space", []))

    def test_a_restart_between_any_two_steps_brings_one_copy(self):
        step, stopped = 0, True
        while stopped:
            step += 1
            with self.subTest(step=step):
                self.setUp()
                self.upgraded()
                self.act("restore", shared=True)
                stopped = self.interrupt(step, self.work, [(trash_actions, "_write_json"), (trash_actions, "copy_audio")])
                # The import folder has its own thread, so it can be faster.
                taken = own_music_intake.take_next(own_music.Scanner())
                self.work()
                self.assertEqual(own_music_intake.take_next(own_music.Scanner()), not taken)
                self.assertEqual(([path.name for path in (self.own / "inbox").iterdir()], self.waiting()), (["Song.mp3"], []))
                self.doCleanups()
        self.assertGreater(step, 8)


class EraseTests(TrashCase):
    def test_the_page_asks_before_a_file_is_deleted_for_good(self):
        self.orphan()
        answer = self.act("erase", code=409)
        self.assertEqual((answer["erasing"]["count"], answer["erasing"]["size_bytes"], answer["erasing"]["songs"][0]["title"]), (1, 7, "Song"))
        self.assertEqual(self.waiting(), [])
        self.act("erase", code=409, delete="trash")
        self.assertEqual(self.act("erase", delete="permanent")["tracks"][0]["trash"]["pending"], "erase")
        self.assertEqual(self.work(), 1)
        self.assertEqual((self.items(), self.trashed(), self.trash_row(), self.waiting()), ([], [], None, []))

    def test_every_kind_of_file_can_be_deleted(self):
        for kind in ("deleted", "upgraded", "replaced"):
            with self.subTest(kind):
                self.setUp()
                result = getattr(self, kind)()
                self.act("erase", delete="permanent")
                self.assertEqual((self.work(), self.trash_row(), self.waiting()), (1, None, []))
                if kind != "deleted":
                    new, archive = result
                    self.assertEqual((new.exists(), archive.exists(), self.items()), (True, False, [1]))
                self.report()
                self.assertIsNone(self.trash_row())
                self.doCleanups()

    def test_a_song_that_is_back_in_the_library_keeps_its_entry(self):
        song = self.orphan()
        song.write_bytes(b"downloaded again")
        self.act("erase", delete="permanent")
        self.assertEqual((self.work(), song.read_bytes(), self.items(), self.trashed()), (1, b"downloaded again", [1], []))

    def test_files_that_beetlist_does_not_know_get_no_actions(self):
        (self.trash / "Found.flac").write_bytes(b"x")
        self.replaced(manifest=False)
        for title in ("Found", "Song"):
            self.assertEqual((self.trash_row(title)["actions"], self.trash_row(title)["trash"]["restores"]), ([], None))
        trash_requests.request(trash_requests.trash_key("library_trash", "Found.flac"), "erase", {"file": "Found.flac", "location": "library_trash", "moved_at": None})
        self.assertEqual((self.work(), (self.trash / "Found.flac").exists(), self.waiting()), (0, True, []))

    def test_the_copy_of_an_unfinished_replacement_stays(self):
        _, archive = self.replaced()
        job = {"status": "approved", "approval_id": "b" * 32}
        with patch.object(trash_actions.orphan_status, "saved_requests", return_value=[(Path(f"replacement-{'a' * 64}.json"), job)]):
            self.report()
            self.assertEqual(self.trash_row()["actions"], [])

    def test_a_trash_that_the_monitor_cannot_change_gets_no_actions(self):
        self.upgraded()
        with patch.object(trash_actions.orphan_status, "is_writable", return_value=False):
            self.report()
        self.assertEqual(self.trash_row()["actions"], [])

    def test_a_restart_between_any_two_steps_finishes_it(self):
        names = [(trash_actions, "_write_json"), (trash_retention, "_write_json"), (trash_retention, "remove_orphan_index_entry"), (trash_actions, "forget_trash")]
        for kind in ("orphan", "deleted", "upgraded", "replaced"):
            step, stopped = 0, True
            while stopped:
                step += 1
                with self.subTest(step=step, kind=kind):
                    self.setUp()
                    result = getattr(self, kind)()
                    self.act("erase", delete="permanent")
                    stopped = self.interrupt(step, self.work, names)
                    self.work()
                    self.report()
                    self.assertEqual((self.trash_row(), self.waiting(), self.trashed()), (None, [], []))
                    self.assertEqual(self.items(), [1] if isinstance(result, tuple) else [])
                    self.assertEqual(list((self.trash / "orphaned").glob("*/*")), [])
                    self.doCleanups()
            self.assertGreater(step, 3)

    def test_a_busy_library_database_does_not_make_a_deletion_fail(self):
        self.orphan()
        self.act("erase", delete="permanent")
        with patch.object(trash_retention, "remove_orphan_index_entry", side_effect=sqlite3.OperationalError("busy")), self.assertLogs("trash_actions", "WARNING"):
            self.assertEqual(self.work(), 1)
        self.assertEqual((self.trash_row(), self.waiting(), self.items()), (None, [], [1]))
        self.report()
        self.assertEqual((self.items(), list((self.trash / "orphaned").glob("*/"))), ([], []))

    def test_damaged_requests_are_ignored(self):
        self.orphan()
        name = self.trash_row()["id"].removeprefix("trash:")
        for text in ("[]", "{", '{"action": "erase"}', '{"action": "other", "file": "x", "location": "library_trash"}'):
            (self.requests / f"trash-{name}.json").write_text(text)
            self.assertEqual((self.work(), self.trashed()), (0, ["Song.flac", "Song.lrc"]))
        self.assertEqual(self.act("erase", delete="permanent")["done"], 1)
        self.assertEqual(self.work(), 1)

    def test_a_request_never_reaches_a_file_that_came_later(self):
        _, archive = self.upgraded()
        self.act("erase", delete="permanent")
        [journal] = (state_store.STATE_DIR.parent / "lossless-upgrades").glob("*/*.json")
        journal.write_text(journal.read_text().replace("2026-12-01T", "2026-12-20T"))
        self.assertEqual((self.work(), archive.exists(), self.waiting()), (0, True, []))
