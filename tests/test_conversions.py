"""Turn FLACs that only lossy playlists use into Opus files, and back."""

import errno
import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import unittest
from contextlib import closing
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

from own_music_case import write_song
from test_playlist_quality import set_goal
from test_trash_actions import Stop, TrashCase
from song_deletion_case import track_id
import file_choices
import library_checks
import local_playlist_tracks
import lossless_upgrades
import quality_goals
import replacement_apply
import snapshot_requests
import state_store
import status_api
import track_manager
import track_replacements


conversions = importlib.import_module("conversions")
conversion_worker = importlib.import_module("conversion_worker")


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class ConversionCase(TrashCase):
    def setUp(self):
        super().setUp()
        self.exports = self.root / "exports"
        self.exports.mkdir()
        self.enterContext(patch.object(replacement_apply, "PLAYLIST_DIR", self.exports))
        for module in (replacement_apply, quality_goals, conversions, conversion_worker, file_choices):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.enterContext(patch.object(conversion_worker, "TRASH_DIR", self.trash))
        # The tests can run on a small disk.
        self.enterContext(patch.object(conversion_worker, "free_bytes", return_value=100 * 1024 ** 3))
        self.enterContext(patch.object(lossless_upgrades, "STATE_ROOT", self.root / "state"))
        with closing(sqlite3.connect(self.database)) as db, db:
            for column in ("length REAL", "bitrate INTEGER", "bitdepth INTEGER", "samplerate INTEGER", "channels INTEGER", "mtime REAL"):
                db.execute(f"ALTER TABLE items ADD COLUMN {column}")
        self.report()

    def song(self, number, name, **tags):
        path = self.media / name
        write_song(path, title=path.stem, artist="Artist", spotify_track_id=track_id(chr(64 + number)), comment=number, **tags)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO items (id, path, title, artist, album, format, added) VALUES (?, ?, ?, 'Artist', 'Album', 'FLAC', 5)",
                       (number, os.fsencode(name), path.stem))
            db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (?, 'mood', 'x')", (number,))
        local_playlist_tracks.publish_library_songs()
        return path

    def save(self, *paths, playlist="one", **extra):
        export = getattr(self, "exports", self.root) / f"{playlist}.m3u8"
        export.write_text("#EXTM3U\n" + "".join(f"{os.path.relpath(path, export.parent)}\n" for path in paths))
        super().save(*paths, playlist=playlist, m3u_path=str(export), **extra)

    def lossy(self, *names):
        """Put songs into a lossy playlist."""
        paths = [self.song(number, name) for number, name in enumerate(names or ("Song.flac",), 1)]
        self.save(*paths)
        set_goal(self.config, "one")
        return paths

    def convert(self, *titles, code=200, **answers):
        rows = self.rows()
        status, answer = track_manager.manager_action(self.config, "convert", [rows[title]["id"] for title in titles or ("Song",)], **{"shared": True, **answers})
        self.assertEqual(status, code, answer)
        return answer

    def work(self):
        return conversion_worker.process_requests(self.config)

    def row(self, title="Song"):
        return self.rows()[title]

    def requests_left(self):
        return sorted(path.name for path in self.requests.glob("convert-*"))

    def saved_paths(self, playlist="one"):
        return [track["path"] for track in state_store.load_playlist_state(playlist)["resolved"]]

    def in_beets(self, number=1):
        with closing(sqlite3.connect(self.database)) as db:
            path, kind, added = db.execute("SELECT path, format, added FROM items WHERE id = ?", (number,)).fetchone()
        return os.fsdecode(path), kind, added

    def assert_lossless(self, song):
        self.assertTrue(song.is_file())
        self.assertFalse(song.with_suffix(".opus").exists())
        self.assertEqual((self.saved_paths(), self.in_beets()[:2]), ([str(song)], (song.name, "FLAC")))

    def assert_converted(self, song):
        opus = song.with_suffix(".opus")
        self.assertFalse(song.exists())
        self.assertEqual(OggOpus(opus)["title"], [song.stem])
        self.assertEqual((self.saved_paths(), self.in_beets()), ([str(opus)], (opus.name, "Opus", 5)))
        self.assertEqual((self.exports / "one.m3u8").read_text(), f"#EXTM3U\n../media/{opus.name}\n")
        self.assertEqual(self.requests_left(), [])


class ConvertTests(ConversionCase):
    def test_a_flac_becomes_opus_and_goes_to_the_trash(self):
        [song] = self.lossy()
        song.with_suffix(".lrc").write_text("lyrics")
        before = song.read_bytes()
        self.assertEqual(self.convert()["done"], 1)
        self.assertEqual(self.row()["conversion"], "waiting")
        self.assertEqual(self.work(), 1)
        self.assert_converted(song)
        self.assertEqual(self.attributes(1)["mood"], "x")
        # The sidecar has the same name as the new file, so it stays with it.
        self.assertTrue(song.with_suffix(".lrc").is_file())
        row = self.report()["Song.flac"]
        self.assertEqual((row["archive_reason"], row["original_file"], row["replacement_file"]), ("converted_to_lossy", "Song.flac", "Song.opus"))
        self.assertEqual((self.trash / row["file"]).read_bytes(), before)
        self.assertEqual(self.trashed(), ["Song.flac"])
        self.assertNotIn("conversion", self.row())
        self.assertEqual(list((self.root / "state" / "conversions").glob("*")), [])

    def test_a_file_of_several_songs_is_converted_once_for_all_of_them(self):
        [song] = self.lossy()
        self.save(song, song)
        rows = [row for row in track_manager.manager_response(self.config, {})[1]["tracks"] if "convert" in row["actions"]]
        self.assertEqual(len(rows), 2)
        code, answer = track_manager.manager_action(self.config, "convert", [row["id"] for row in rows])
        self.assertEqual((code, answer["conversion"]["count"]), (409, 1))
        track_manager.manager_action(self.config, "convert", [row["id"] for row in rows], shared=True)
        self.assertEqual(self.work(), 1)
        self.assertEqual(self.saved_paths(), [str(song.with_suffix(".opus"))] * 2)

    def test_a_song_that_the_user_added_without_a_streaming_track_works_too(self):
        song = self.song(1, "Song.flac")
        audio = FLAC(song)
        del audio["spotify_track_id"]
        audio.save()
        export = self.exports / "one.m3u8"
        export.write_text("#EXTM3U\n../media/Song.flac\n")
        entry = {"entry_id": "e1", "beets_id": 1, "title": "Song", "artist": "Artist", "album": "Album", "path": str(song)}
        state_store.save_playlist_state("one", {"tracks": [], "resolved": [], "missing": [], "local_tracks": [entry], "m3u_path": str(export)})
        set_goal(self.config, "one")
        conversions.request_conversion(1, "Song.flac")
        self.assertEqual(self.work(), 1)
        self.assertEqual(state_store.load_playlist_state("one")["local_tracks"][0]["path"], str(song.with_suffix(".opus")))
        self.assertEqual(self.in_beets()[:2], ("Song.opus", "Opus"))

    def test_a_lossless_playlist_protects_a_file_until_the_last_moment(self):
        [song] = self.lossy()
        self.convert()
        set_goal(self.config, "one", "lossless")
        self.assertEqual(self.work(), 0)
        self.assert_lossless(song)
        # The user changed the goal, so there is nothing to tell or to try again.
        self.assertEqual((self.requests_left(), "conversion" in self.row()), ([], False))

    def test_nothing_is_converted_while_something_else_needs_the_file(self):
        for name, patched in (("report", ("has_pending_replacement", lambda path: True)), ("review", ("files_in_review", lambda config: {self.media / "Song.flac": {"x"}})),
                              ("change", ("files_of_unfinished_changes", lambda: {self.media / "Song.flac"})), ("search", ("better_copies", SimpleNamespace(saved_marks=lambda config: {"x": (self.media / "Song.flac", "digest")})))):
            with self.subTest(name):
                self.setUp()
                [song] = self.lossy()
                self.convert()
                with patch.object(conversion_worker, *patched):
                    self.assertEqual(self.work(), 0)
                self.assert_lossless(song)
                self.assertEqual(conversions.saved_requests()[1]["failed"], "busy")

    def test_without_trash_there_is_no_place_for_the_original(self):
        [song] = self.lossy()
        self.convert()
        with patch.dict(os.environ, {"BEETLIST_MANAGE_TRASH": "0"}):
            self.assertEqual(self.work(), 0)
        self.assert_lossless(song)
        self.assertEqual(conversions.saved_requests()[1]["failed"], "no_trash")

    def test_a_failed_conversion_leaves_everything_as_it_was_and_can_be_repeated(self):
        [song] = self.lossy()
        self.convert()
        with patch.object(conversion_worker, "make_copy", side_effect=OSError), self.assertLogs("conversion_worker", "WARNING"):
            self.assertEqual(self.work(), 0)
        self.assert_lossless(song)
        self.assertEqual((self.row()["conversion"], "convert" in self.row()["actions"]), ("failed", True))
        self.assertEqual(self.work(), 0)
        self.convert()
        self.assertEqual(self.work(), 1)
        self.assert_converted(song)

    def test_another_file_can_have_the_name_of_the_copy(self):
        [song] = self.lossy()
        other = song.with_suffix(".opus")
        other.write_bytes(b"another file")
        self.convert()
        self.assertEqual(self.work(), 0)
        self.assertEqual((conversions.saved_requests()[1]["failed"], other.read_bytes(), song.is_file()), ("name", b"another file", True))

    def test_a_changed_playlist_file_stops_the_swap(self):
        [song] = self.lossy()
        self.convert()
        (self.exports / "one.m3u8").write_text("#EXTM3U\n")
        with self.assertLogs("conversion_worker", "WARNING"):
            self.assertEqual(self.work(), 0)
        self.assert_lossless(song)
        self.assertEqual((self.trashed(), list((self.trash / "orphaned").glob("*/*"))), ([], []))

    def test_a_busy_library_only_delays_the_swap(self):
        [song] = self.lossy()
        self.convert()
        with patch.object(conversion_worker, "reconciliation_lock", side_effect=[state_store.ReconciliationBusy(), importlib.import_module("contextlib").nullcontext()]):
            self.assertRaises(state_store.ReconciliationBusy, self.work)
        self.assertNotIn("failed", conversions.saved_requests()[1])
        self.assert_lossless(song)
        # The next pass has the copy already.
        with patch.object(conversion_worker, "make_copy", side_effect=AssertionError):
            self.assertEqual(self.work(), 1)
        self.assert_converted(song)

    def test_a_failure_after_the_library_changed_is_finished_later(self):
        [song] = self.lossy()
        self.convert()
        with patch.object(replacement_apply, "save_playlists", side_effect=OSError), self.assertLogs("conversion_worker", "WARNING"):
            self.assertEqual(self.work(), 0)
        self.assertNotIn("failed", conversions.saved_requests()[1])
        self.assertEqual(self.row()["conversion"], "waiting")
        self.assertEqual(self.work(), 1)
        self.assert_converted(song)

    def test_too_little_space_is_said_before_anything_is_written(self):
        [song] = self.lossy()
        self.convert()
        with patch.object(conversion_worker, "free_bytes", return_value=1000):
            self.assertEqual(self.work(), 0)
        self.assert_lossless(song)
        self.assertEqual(conversions.saved_requests()[1]["failed"], "no_space")

    def test_a_file_that_left_the_library_or_got_another_number_is_left_alone(self):
        [song] = self.lossy()
        self.convert()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE items SET path = 'Other.flac' WHERE id = 1")
        self.assertEqual((self.work(), song.is_file(), self.requests_left()), (0, True, []))

    def test_a_request_follows_a_renamed_file(self):
        self.lossy()
        self.convert()
        conversions.follow_file(self.media / "Song.flac", self.media / "New.flac")
        self.assertEqual(conversions.saved_requests()[1]["path"], str(self.media / "New.flac"))

    def test_an_interruption_at_any_point_ends_with_one_file(self):
        for module, name in ((conversion_worker, "_write_json"), (conversion_worker, "apply_candidate"), (replacement_apply, "copy_audio"), (replacement_apply, "save_playlists"),
                             (state_store, "_write_json"), (conversion_worker, "follow_replacement"), (conversion_worker, "keep_applied_record")):
            for when in ("before", "after"):
                for step in range(1, 7):
                    with self.subTest(name=name, when=when, step=step):
                        self.setUp()
                        [song] = self.lossy()
                        self.convert()
                        real, calls = getattr(module, name), 0

                        def interrupted(*args, **kwargs):
                            nonlocal calls
                            calls += 1
                            if calls == step and when == "before":
                                raise Stop
                            answer = real(*args, **kwargs)
                            if calls == step:
                                raise Stop
                            return answer

                        with patch.object(module, name, interrupted):
                            try:
                                self.work()
                            except Stop:
                                pass
                        self.assertTrue(song.exists() or song.with_suffix(".opus").exists())
                        self.work()
                        self.assert_converted(song)
                        self.assertEqual(self.trashed(), ["Song.flac"])
                    if calls < step:
                        self.assertGreater(step, 1, f"{name} was never reached")
                        break

    def cut_off(self, *names):
        """Stop while the original is copied to the trash, as a power cut does, so that nothing cleans up."""
        songs = self.lossy(*names)
        self.convert(*(song.stem for song in songs))

        def cut(source, destination, **options):
            (destination.parent / ".beetlist-replacement-cut").write_bytes(b"half")
            (destination.parent / "tmpcut").write_bytes(b"half")
            raise Stop

        with patch.object(replacement_apply, "copy_audio", cut), self.assertRaises(Stop):
            self.work()
        return songs

    def archived(self):
        return sorted(path.name for path in (self.trash / "orphaned").glob("*/*"))

    def test_an_error_after_a_cut_off_copy_loses_nothing(self):
        first, second = self.cut_off("First.flac", "Second.flac")
        with patch.object(conversion_worker, "apply_candidate", side_effect=sqlite3.OperationalError("database is locked")), self.assertLogs("conversion_worker", "WARNING"):
            self.assertEqual(self.work(), 0)
        self.assertEqual((first.is_file(), second.is_file(), self.archived()), (True, True, []))
        self.assertEqual({request["failed"] for request in conversions.saved_requests().values()}, {"failed"})
        self.convert("First", "Second")
        self.assertEqual((self.work(), self.archived()), (2, ["First.flac", "Second.flac", "archive.json", "archive.json"]))

    def test_nothing_of_a_cut_off_copy_stays_in_the_trash(self):
        [song] = self.cut_off("Song.flac")
        self.assertEqual((self.work(), self.archived()), (1, ["Song.flac", "archive.json"]))
        self.assert_converted(song)

    def test_a_song_that_cannot_be_taken_back_does_not_block_the_others(self):
        first, second = self.lossy("First.flac", "Second.flac")
        self.convert("First", "Second")
        real = conversion_worker.apply_candidate

        def broken(copy, original, *args, **options):
            if original == first:
                raise OSError
            return real(copy, original, *args, **options)

        with patch.object(conversion_worker, "apply_candidate", broken), patch.object(conversion_worker, "take_back", side_effect=OSError), self.assertLogs("conversion_worker", "WARNING"):
            self.assertEqual(self.work(), 1)
        self.assertEqual((first.is_file(), second.exists(), self.requests_left()), (True, False, ["convert-song-1.json"]))
        self.assertEqual((self.work(), first.exists(), self.requests_left()), (1, False, []))

    def test_a_lost_record_is_written_again(self):
        """Wherever the swap stopped, the original never stays in the trash without a record."""
        for when in ("before", "after"):
            with self.subTest(when):
                self.setUp()
                [song] = self.lossy()
                before = song.read_bytes()
                self.convert()
                with patch.object(*((conversion_worker, "apply_candidate") if when == "before" else (conversion_worker, "follow_replacement")), side_effect=Stop), self.assertRaises(Stop):
                    self.work()
                [receipt] = (self.trash / "orphaned").glob("*/archive.json")
                receipt.write_text("")
                self.assertEqual(self.work(), 1)
                self.assert_converted(song)
                row = self.report()["Song.flac"]
                self.assertEqual((row["archive_reason"], row["restore"], (self.trash / row["file"]).read_bytes()), ("converted_to_lossy", "library", before))

    def test_a_goal_that_changed_during_an_interruption_leaves_no_folder(self):
        [song] = self.lossy()
        self.convert()
        real = conversion_worker.update

        def stop(*args, **notes):
            answer = real(*args, **notes)
            if "started" in notes:
                raise Stop
            return answer

        with patch.object(conversion_worker, "update", stop), self.assertRaises(Stop):
            self.work()
        set_goal(self.config, "one", "lossless")
        self.assertEqual(self.work(), 0)
        self.assert_lossless(song)
        self.assertEqual(([path for path in (self.trash / "orphaned").glob("*") if path.is_dir()], self.requests_left()), ([], []))

    def test_a_goal_that_changed_while_the_original_was_copied_counts(self):
        [song] = self.cut_off("Song.flac")
        set_goal(self.config, "one", "lossless")
        self.assertEqual(self.work(), 0)
        self.assert_lossless(song)
        self.assertEqual((self.archived(), self.requests_left()), ([], []))

    def test_a_playlist_that_cannot_be_read_only_delays_the_conversion(self):
        first, second = self.lossy("First.flac", "Second.flac")
        self.convert("First", "Second")
        with patch.object(quality_goals, "saved_songs", side_effect=OSError), self.assertLogs("quality_goals", "WARNING") as logs:
            self.assertEqual(self.work(), 0)
        # The answer is the same for every song, so it is only said once.
        self.assertEqual((len(logs.records), first.is_file(), second.is_file()), (1, True, True))
        self.assertEqual((self.row("First")["conversion"], self.work()), ("waiting", 2))

    def test_songs_before_a_busy_library_are_published(self):
        first, second = self.lossy("First.flac", "Second.flac")
        self.convert("First", "Second")
        real = conversion_worker.make_copy

        def broken(source, copy):
            if source == second:
                raise OSError
            real(source, copy)

        library_checks.rescan.clear()
        locks = [importlib.import_module("contextlib").nullcontext(), state_store.ReconciliationBusy()]
        with patch.object(conversion_worker, "make_copy", broken), patch.object(conversion_worker, "reconciliation_lock", side_effect=locks):
            self.assertEqual(self.work(), 1)
        self.assertTrue(library_checks.rescan.is_set())
        self.assertEqual(state_store.load_library_songs()[1]["path"], str(first.with_suffix(".opus")))
        self.assertNotIn("failed", conversions.saved_requests()[2])

    def test_earlier_copies_in_the_trash_know_the_new_file(self):
        [song] = self.lossy()
        archive = self.trash / "upgraded-lossy" / "Song.mp3"
        archive.parent.mkdir()
        archive.write_bytes(b"the lossy file")
        journal = self.root / "state" / "lossless-upgrades" / track_id("A")
        journal.mkdir(parents=True)
        state_store._write_json(journal / "retry.json", {
            "spotify_track_id": track_id("A"), "status": "applied", "archive_reason": "superseded_by_upgrade", "archived_path": str(archive),
            "replacement_path": str(song), "archived_at": "2026-12-01T00:00:00+00:00", "title": "Song", "artist": "Artist"})
        self.convert()
        self.work()
        row = self.report()["Song.mp3"]
        self.assertEqual((row["archive_reason"], row["replacement_file"], "deletion_blocked" in row), ("superseded_by_upgrade", "Song.opus", False))
        # If the goal changes back, the upgrade from the past doesn't count for this file.
        self.assertFalse((journal / "retry.json").exists())


class RestoreTests(ConversionCase):
    def converted(self):
        [song] = self.lossy()
        self.before = song.read_bytes()
        self.convert()
        self.work()
        self.report()
        return song

    def restore(self, title="Song", **choice):
        code, answer = track_manager.manager_action(self.config, "restore", [self.trash_row(title)["id"]], **choice)
        self.assertEqual(code, 200, answer)

    def restored(self):
        return importlib.import_module("trash_actions").process_requests(self.config)

    def test_restoring_swaps_the_original_back(self):
        song = self.converted()
        row = self.trash_row()
        self.assertEqual((row["trash"]["restores"], row["trash"]["reason"]), ("library", "converted_to_lossy"))
        self.restore()
        self.assertEqual(self.restored(), 1)
        self.assert_lossless(song)
        self.assertEqual((song.read_bytes(), self.trashed(), self.attributes(1)["mood"]), (self.before, [], "x"))
        self.assertEqual((self.exports / "one.m3u8").read_text(), "#EXTM3U\n../media/Song.flac\n")
        self.beets.assert_not_called()
        self.assertIn("convert", self.row()["actions"])

    def test_the_original_takes_the_present_name(self):
        song = self.converted()
        opus, new = song.with_suffix(".opus"), self.media / "New.opus"
        opus.rename(new)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE items SET path = 'New.opus' WHERE id = 1")
        self.save(new)
        importlib.import_module("orphan_status").follow_replacement(opus, new)
        self.report()
        self.restore()
        self.assertEqual(self.restored(), 1)
        self.assertEqual((self.saved_paths(), new.exists()), ([str(self.media / "New.flac")], False))

    def test_a_song_whose_copy_is_gone_returns_as_a_new_one(self):
        song = self.converted()
        song.with_suffix(".opus").unlink()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("DELETE FROM items")
        self.save()
        self.report()
        self.restore()
        self.assertEqual(self.restored(), 1)
        self.assertEqual((song.read_bytes(), self.trashed()), (self.before, []))
        self.beets.assert_called_once()

    def test_another_file_can_have_the_name_of_the_original(self):
        song = self.converted()
        song.write_bytes(b"another file")
        self.report()
        # The user compares both in Add music.
        self.assertEqual((self.trash_row()["trash"]["restores"], "restore" in self.trash_row()["actions"]), ("import", True))
        self.restore(shared=True)
        self.restored()
        self.assertEqual((song.read_bytes(), song.with_suffix(".opus").is_file(), self.trashed()), (b"another file", True, ["Song.flac"]))
        os.environ.pop("BEETLIST_OWN_MUSIC_DIR")
        self.report()
        self.assertEqual((self.trash_row()["trash"]["restores"], "restore" in self.trash_row()["actions"]), ("taken", False))

    def test_a_file_that_replaced_the_copy_is_never_deleted(self):
        song = self.converted()
        opus = song.with_suffix(".opus")
        other = self.root / "other.flac"
        subprocess.run(["ffmpeg", "-v", "error", "-y", "-f", "lavfi", "-i", "sine=frequency=990:duration=2", str(other)], check=True)
        conversion_worker.make_copy(other, opus)
        newer = opus.read_bytes()
        self.report()
        self.assertEqual(self.trash_row()["trash"]["restores"], "import")
        self.restore(shared=True)
        self.restored()
        self.assertEqual((opus.read_bytes(), song.exists(), self.trashed()), (newer, False, ["Song.flac"]))

    def test_new_metadata_does_not_make_the_copy_another_file(self):
        song = self.converted()
        audio = OggOpus(song.with_suffix(".opus"))
        audio["genre"] = ["New"] * 500
        audio.save()
        self.report()
        self.assertEqual(self.trash_row()["trash"]["restores"], "library")
        self.restore()
        self.assertEqual(self.restored(), 1)
        self.assert_lossless(song)

    def test_an_error_at_any_point_of_a_restoration_can_be_tried_again(self):
        actions = importlib.import_module("trash_actions")
        for module, name in ((replacement_apply, "copy_audio"), (replacement_apply, "save_playlists"), (importlib.import_module("orphan_status"), "follow_replacement"), (actions, "update"), (actions, "discard")):
            for step, when in ((step, when) for step in (1, 2, 3) for when in ("before", "after")):
                with self.subTest(name=name, step=step, when=when):
                    self.setUp()
                    song = self.converted()
                    opus = song.with_suffix(".opus")
                    self.restore()
                    real, calls = getattr(module, name), 0

                    def full(*args, **kwargs):
                        nonlocal calls
                        calls += 1
                        if calls == step and when == "before":
                            raise OSError(errno.ENOSPC, "full")
                        answer = real(*args, **kwargs)
                        if calls == step:
                            raise OSError(errno.ENOSPC, "full")
                        return answer

                    with patch.object(module, name, full), self.assertLogs("trash_actions"):
                        self.restored()
                    # The song is always in the library as one of the two, under the name that beets has.
                    self.assertTrue((self.media / self.in_beets()[0]).is_file())
                    if calls < step:
                        self.assertGreater(step, 1, f"{name} was never reached")
                        break
                    failed = any(request.get("failed") for request in importlib.import_module("trash_requests").saved_requests().values())
                    if failed and opus.is_file():
                        # The library is as it was, so the user can edit the copy before they try again.
                        self.assertEqual((song.exists(), self.saved_paths(), self.in_beets()[0]), (False, [str(opus)], "Song.opus"))
                        audio = OggOpus(opus)
                        audio["genre"] = ["New"]
                        audio.save()
                    if failed:
                        self.report()
                        self.restore()
                    self.restored()
                    self.assert_lossless(song)
                    self.assertEqual((song.read_bytes(), self.trashed(), list((self.root / "state" / "conversions").glob("*"))), (self.before, [], []))

    def stop_half_way(self):
        """Stop a restoration when beets has the original again, but the playlist doesn't."""
        song = self.converted()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (1, ?, ?)", (replacement_apply.EDITS, json.dumps({"tags": {"genre": "Mine"}})))
        self.restore()
        with patch.object(replacement_apply, "save_playlists", side_effect=Stop), self.assertRaises(Stop):
            self.restored()
        self.assertEqual((self.in_beets()[0], self.saved_paths()), ("Song.flac", [str(song.with_suffix(".opus"))]))
        return song

    def test_the_users_metadata_waits_for_an_interrupted_restoration(self):
        song = self.stop_half_way()
        edits = importlib.import_module("song_edit_worker")
        self.enterContext(patch.object(edits, "MEDIA_DIR", self.media))
        edits.edits_due.set()
        edits.process_edits(self.config)
        self.assertEqual(song.read_bytes(), self.before)
        self.assertEqual(self.restored(), 1)
        self.assert_lossless(song)
        self.assertEqual(self.trashed(), [])
        with patch.object(edits, "due_again", 0):
            edits.edits_due.set()
            edits.process_edits(self.config)
        self.assertEqual(FLAC(song)["genre"], ["Mine"])

    def test_a_locked_database_only_delays_an_interrupted_restoration(self):
        song = self.stop_half_way()
        with patch.object(importlib.import_module("trash_actions"), "in_library", side_effect=sqlite3.OperationalError("database is locked")), self.assertLogs("trash_actions", "WARNING"):
            self.assertEqual(self.restored(), 0)
        self.assertEqual(self.restored(), 1)
        self.assert_lossless(song)

    def test_an_interrupted_return_without_a_copy_goes_on(self):
        actions = importlib.import_module("trash_actions")
        for name, when in (("copy_audio", "after"), ("run_beets", "before"), ("run_beets", "after")):
            with self.subTest(name=name, when=when):
                self.setUp()
                song = self.converted()
                song.with_suffix(".opus").unlink()
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute("DELETE FROM items")
                self.save()
                self.report()
                self.restore()
                real = getattr(actions, name)

                def interrupted(*args, **options):
                    if when == "after":
                        real(*args, **options)
                    raise Stop

                with patch.object(actions, name, interrupted), self.assertRaises(Stop):
                    self.restored()
                self.assertEqual(self.restored(), 1)
                self.assertEqual((song.read_bytes(), self.trashed(), [path for path in self.own.rglob("*") if path.is_file()]), (self.before, [], []))

    def test_the_original_stays_when_it_is_the_last_copy(self):
        song = self.converted()
        song.with_suffix(".opus").unlink()
        self.expire_at_once()
        row = self.report()["Song.flac"]
        self.assertEqual((self.trashed(), row["deletion_blocked"]), (["Song.flac"], "replacement_unavailable"))

    def test_a_copy_that_is_being_replaced_stays(self):
        song = self.converted()
        self.restore()
        with patch.object(importlib.import_module("trash_actions"), "has_pending_replacement", return_value=True):
            self.assertEqual(self.restored(), 0)
        self.assertTrue(song.with_suffix(".opus").is_file())
        self.report()
        self.assertEqual(self.trash_row()["trash"]["failed"], {"action": "restore", "reason": "busy"})

    def test_an_interrupted_restoration_goes_on(self):
        actions, status = importlib.import_module("trash_actions"), importlib.import_module("orphan_status")
        for module, name in ((replacement_apply, "copy_audio"), (replacement_apply, "save_playlists"), (status, "follow_replacement"), (actions, "update"), (actions, "discard")):
            for step in (1, 2, 3):
                for when in ("before", "after"):
                    with self.subTest(name=name, step=step, when=when):
                        self.setUp()
                        song = self.converted()
                        self.restore()
                        real, calls = getattr(module, name), 0

                        def interrupted(*args, **kwargs):
                            nonlocal calls
                            calls += 1
                            if calls == step and when == "before":
                                raise Stop
                            answer = real(*args, **kwargs)
                            if calls == step:
                                raise Stop
                            return answer

                        with patch.object(module, name, interrupted):
                            try:
                                self.restored()
                            except Stop:
                                pass
                        self.restored()
                        self.assert_lossless(song)
                        self.assertEqual((song.read_bytes(), self.trashed()), (self.before, []))

    def test_the_original_expires_like_an_upgraded_copy(self):
        self.converted()
        self.expire_at_once()
        self.report()
        self.assertEqual(self.trashed(), [])


class PageTests(ConversionCase):
    def titles(self, **params):
        code, report = track_manager.manager_response(self.config, {"quality": "convertible", **params})
        self.assertEqual(code, 200, report)
        return sorted(row["title"] for row in report["tracks"])

    def counts(self):
        return track_manager.manager_response(self.config, {})[1]["counts"]

    def test_the_view_is_only_there_with_a_lossy_playlist(self):
        self.save(self.song(1, "Song.flac"))
        self.assertNotIn("convertible", self.counts()["quality"])
        self.assertNotIn("convert", self.row()["actions"])
        set_goal(self.config, "one")
        self.assertEqual((self.counts()["quality"]["convertible"], self.titles()), (1, ["Song"]))
        self.assertIn("convert", self.row()["actions"])

    def test_a_song_of_a_lossless_playlist_is_not_offered(self):
        first, second = self.lossy("First.flac", "Second.flac")
        yaml = self.root / "two.yaml"
        yaml.write_text("playlists:\n  - {name: One, playlist_id: one, m3u_name: One.m3u8, quality: lossy}\n  - {name: Two, playlist_id: two, m3u_name: Two.m3u8}\n")
        self.config.unlink()
        importlib.import_module("playlist_config").import_playlist_settings(yaml, self.config)
        self.save(first, playlist="two")
        self.assertEqual(self.titles(), ["Second"])
        self.assertEqual(self.convert("First")["skipped"], {self.row("First")["id"]: "changed"})

    def test_the_question_says_how_much_space_it_is_about(self):
        [song] = self.lossy()
        state_store.save_track_file_report({str(song): {"format": "FLAC", "library_path": "Song.flac", "size_bytes": 30_000_000, "metadata": {"codec": "FLAC", "duration_seconds": 200}}})
        about = self.convert(code=409, shared=False)["conversion"]
        self.assertEqual(about, {"count": 1, "songs": [{"title": "Song", "artists": ["Artist"], "album": "Album"}], "size_bytes": 30_000_000,
                                 "copy_bytes": 4_000_000, "own": 0, "trash_days": None})
        self.assertEqual(self.requests_left(), [])

    def test_without_trash_the_page_says_so(self):
        self.lossy()
        with patch.object(track_manager, "trash_is_managed", return_value=False):
            self.assertIn("trash", self.convert(code=409)["error"])
        self.assertEqual(self.requests_left(), [])

    def test_the_users_own_files_are_named(self):
        self.lossy("First.flac", "Second.flac")
        songs = state_store.load_library_songs()
        songs[1]["own"] = {"upgrades": False}
        state_store.save_library_songs(songs)
        code, report = track_manager.manager_response(self.config, {"quality": "convertible", "ids_only": "1"})
        self.assertEqual((code, report["own"]), (200, [self.row("First")["id"]]))
        self.assertEqual(self.convert("First", "Second", code=409, shared=False)["conversion"]["own"], 1)
        self.save(self.media / "First.flac", self.media / "First.flac")
        report = track_manager.manager_response(self.config, {"quality": "convertible", "ids_only": "1"})[1]
        self.assertEqual((len(report["own"]), report["own_files"]), (2, 1))

    def test_a_failure_is_only_told_where_the_user_can_try_again(self):
        self.lossy()
        self.convert()
        conversion_worker.give_up(1, conversions.saved_requests()[1], "busy")
        self.assertEqual(self.row()["conversion"], "busy")
        set_goal(self.config, "one", "lossless")
        self.assertNotIn("conversion", self.row())

    def test_a_file_with_other_work_is_not_offered(self):
        [song] = self.lossy()
        with patch.object(track_manager, "has_pending_replacement", return_value=True):
            self.assertNotIn("convert", self.row()["actions"])
        with patch.object(track_manager.song_edits, "saved_requests", return_value={1: {"path": str(song)}}):
            self.assertNotIn("convert", self.row()["actions"])
        self.convert()
        row = self.row()
        self.assertEqual((row["conversion"], {"convert", "edit"} & set(row["actions"]), self.titles()), ("waiting", set(), []))

    def test_the_totals_of_a_playlist_count_what_can_be_converted(self):
        first, second = self.lossy("First.flac", "Second.flac")
        state_store.save_track_file_report({str(path): {"format": "FLAC", "size_bytes": 10} for path in (first, second)})
        with patch.object(status_api, "MEDIA_DIR", self.media):
            totals = status_api.playlist_totals_response(self.config, "one")[1]
            self.assertEqual((totals["convertible"], totals["converting"]), ({"files": 2, "size_bytes": 20}, 0))
            self.convert("First")
            totals = status_api.playlist_totals_response(self.config, "one")[1]
            self.assertEqual((totals["convertible"], totals["converting"]), ({"files": 1, "size_bytes": 10}, 1))
            set_goal(self.config, "one", "lossless")
            self.assertEqual(status_api.playlist_totals_response(self.config, "one")[1]["convertible"], {"files": 0, "size_bytes": 0})

    def test_the_trash_can_show_only_converted_originals(self):
        self.lossy()
        self.convert()
        self.work()
        self.report()
        code, report = track_manager.manager_response(self.config, {"show": "trash", "reason": "converted"})
        self.assertEqual((code, report["counts"]["reason"]["converted"], [row["title"] for row in report["tracks"]]), (200, 1, ["Song"]))


if __name__ == "__main__":
    unittest.main()
