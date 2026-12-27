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

from own_music_case import FIRST, SECOND, write_song
from song_edit_case import EditCase

import better_copies
import own_music_import
import playlist_config
import song_edit_worker
import song_edits
import state_store
import track_files
from rejected_audio import content_digest


class RenameTests(EditCase):
    def renamed(self, number=1):
        return self.media / "Artist" / f"New {number}.flac"

    def accept(self, path):
        better_copies.accept(self.config, path, content_digest(path))

    def test_the_file_gets_the_name_from_the_beets_settings(self):
        old = self.library_song(1, "Folder/Song.flac")
        old.with_suffix(".lrc").write_text("lyrics")
        old.chmod(0o640)
        local = {"id": "x", "beets_id": 1, "path": str(old), "title": "Song"}
        export = self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old}, local=[local])
        self.assertEqual(self.edit(1, title="New 1", rename=True), 1)
        new = self.renamed()
        self.assertEqual((self.path(1), self.library_files()), (new, [new, new.with_suffix(".lrc")]))
        self.assertEqual((new.stat().st_mode & 0o777, new.with_suffix(".lrc").read_text(), self.tags(new, "title")), (0o640, "lyrics", "New 1"))
        self.assertFalse(old.parent.exists())
        state = state_store.load_playlist_state("road")
        self.assertEqual([row["path"] for row in state["resolved"] + state["local_tracks"]], [str(new)] * 2)
        self.assertEqual(self.lines(export), [os.path.relpath(new, self.playlists)] * 2)
        self.assertEqual(state_store.load_library_songs()[1]["path"], str(new))
        self.assertEqual(song_edits.saved_requests(), {})

    def test_what_was_known_about_the_source_follows_the_file(self):
        source = {"name": "Qobuz", "date": "2026-12-20T10:00:00+00:00"}
        old = self.library_song(1, "Folder/Song.flac")
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        track_files.publish_track_files(self.config)
        report = state_store.load_track_file_report()
        report[str(old)]["history_source"] = source
        state_store.save_track_file_report(report)
        self.assertEqual(self.edit(1, title="New 1", rename=True), 1)
        [row] = state_store.load_track_file_report().values()
        self.assertEqual((row["library_path"], row["history_source"]), ("Artist/New 1.flac", source))

    def test_the_date_when_it_leaves_the_library_follows_the_file(self):
        self.library_song(1, "Folder/Song.flac")
        state_store.save_orphan_report({"tracks": [{"file": "Folder/Song.flac", "status": "eligible"}]})
        self.assertEqual(self.edit(1, title="New 1", rename=True), 1)
        self.assertEqual(state_store.load_orphan_report(), {"tracks": [{"file": "Artist/New 1.flac", "status": "eligible"}]})
        # A damaged report is written anew later, and stops nothing until then.
        (state_store.STATE_DIR / ".orphan-report.json").write_text("damaged")
        self.assertEqual(self.edit(1, title="New 2", rename=True), 1)

    def test_only_the_name_of_the_file(self):
        self.library_song(1, "Song.flac", title="New 1")
        self.assertEqual(self.edit(1, rename=True), 1)
        remembered = {"earlier": {"path": "Song.flac", "tags": {}, "edits": {}}}
        self.assertEqual((self.path(1), self.remembered(1)), (self.renamed(), remembered))
        # The name fits already, so the first one stays the earlier one.
        self.assertEqual(self.edit(1, rename=True), 1)
        self.assertEqual((self.library_files(), self.remembered(1)), ([self.renamed()], remembered))

    def test_the_earlier_name_comes_back(self):
        old = self.library_song(1, "Folder/Song.flac", album="Album")
        old.with_suffix(".lrc").write_text("lyrics")
        (old.parent / "cover.jpg").write_bytes(b"cover")
        export = self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        self.accept(old)
        before = self.library_files()
        self.edit(1, title="New 1", rename=True)
        self.assertTrue(state_store.load_library_songs()[1]["renamed"])
        self.assertEqual(self.edit(1, restore=True), 1)
        self.assertEqual((self.path(1), self.library_files(), self.tags(old, "title"), self.item(1, "title")), (old, before, "Song 1", "Song 1"))
        self.assertFalse(self.renamed().parent.exists())
        self.assertEqual(self.lines(export), [os.path.relpath(old, self.playlists)])
        self.assertEqual(list(better_copies.accepted_copies(self.config)), [str(old)])
        self.assertEqual((list(self.remembered(1)), "restorable" in state_store.load_library_songs()[1]), (["request"], False))

    def test_a_name_without_other_changes_comes_back_too(self):
        old = self.library_song(1, "Song.flac", title="New 1")
        self.edit(1, rename=True)
        self.edit(1, restore=True)
        self.assertEqual((self.path(1), self.library_files(), list(self.remembered(1))), (old, [old], ["request"]))

    def test_a_later_rename_belongs_to_the_change_before_it(self):
        old = self.library_song(1, "Song.flac")
        self.edit(1, title="New 1")
        self.assertNotIn("renamed", state_store.load_library_songs()[1])
        self.edit(1, rename=True)
        self.edit(1, restore=True)
        self.assertEqual((self.path(1), self.tags(old, "title")), (old, "Song 1"))

    def test_only_the_last_change_gives_its_name_back(self):
        self.library_song(1, "Song.flac")
        self.edit(1, title="New 1", rename=True)
        self.edit(1, title="New 2")
        self.edit(1, restore=True)
        self.assertEqual((self.path(1), self.tags(self.renamed(), "title")), (self.renamed(), "New 1"))

    def test_an_earlier_name_that_is_taken_now(self):
        old = self.library_song(1, "Song.flac")
        self.edit(1, title="New 1", rename=True)
        other = write_song(old, title="Someone else's")
        before = other.read_bytes()
        with self.assertLogs(song_edit_worker.LOG, "WARNING") as log:
            self.edit(1, restore=True)
        self.assertEqual((self.path(1), self.tags(self.renamed(), "title"), other.read_bytes(), self.failure(1)), (self.renamed(), "Song 1", before, "name"))
        self.assertIn("Song.flac", "".join(log.output))

    def test_an_earlier_name_that_cannot_be_written(self):
        self.library_song(1, "Folder/Song.flac")
        self.edit(1, title="New 1", rename=True)
        with patch.object(song_edit_worker, "copy_audio", side_effect=PermissionError("denied")), self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.edit(1, restore=True)
        self.assertEqual((self.path(1), self.library_files(), self.tags(self.renamed(), "title"), self.failure(1)),
                         (self.renamed(), [self.renamed()], "Song 1", "name"))

    def test_a_playlist_file_that_differs_only_keeps_the_name_of_a_restored_song(self):
        old = self.library_song(1, "Folder/Song.flac")
        export = self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        self.edit(1, title="New 1", rename=True)
        export.unlink()
        with self.assertLogs(song_edit_worker.LOG, "WARNING") as log:
            self.edit(1, restore=True)
        self.assertEqual((self.path(1), self.library_files(), self.tags(self.renamed(), "title"), self.failure(1)),
                         (self.renamed(), [self.renamed()], "Song 1", "name"))
        self.assertIn("a playlist file differs", "".join(log.output))

    def test_a_restart_before_any_step_of_a_restore(self):
        self.stop_at_each_step(1, restore=True)

    def test_a_name_that_is_taken(self):
        other = write_song(self.renamed(), title="Someone else's")
        before = other.read_bytes()
        self.library_song(1, "Song.flac")
        self.edit(1, title="New 1", rename=True)
        self.assertEqual((self.path(1).name, other.read_bytes()), ("New 1.1.flac", before))

    def test_a_name_that_players_cannot_use(self):
        old = self.library_song(1, "Song.flac")
        with patch.object(song_edit_worker, "run_beets", side_effect=lambda record, *args, purpose: self.move_to("New\n1.flac")), \
                self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.edit(1, title="New 1", rename=True)
        self.assertEqual((self.path(1), self.library_files(), self.failure(1), self.tags(old, "title")), (old, [old], "name", "New 1"))

    def move_to(self, name):
        source = self.path(1)
        (self.media / name).write_bytes(source.read_bytes())
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE items SET path = ?", (os.fsencode(name),))

    def test_a_name_that_only_differs_in_case_on_a_disk_that_ignores_it(self):
        old = self.library_song(1, "artist/song 1.flac")
        old.with_suffix(".lrc").write_text("lyrics")
        before = old.read_bytes()

        def beets(record, *args, purpose):
            """The new name leads to the same file, so beets copies nothing."""
            (self.media / "Artist").symlink_to("artist")
            (self.media / "Artist/Song 1.flac").hardlink_to(old)
            with closing(sqlite3.connect(self.database)) as db, db:
                db.execute("UPDATE items SET path = 'Artist/Song 1.flac'")

        with patch.object(song_edit_worker, "run_beets", side_effect=beets), self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.edit(1, rename=True)
        self.assertEqual((self.path(1), old.read_bytes(), old.with_suffix(".lrc").read_text(), self.failure(1)), (old, before, "lyrics", "same_name"))

    def test_lyrics_of_another_song_in_the_way(self):
        old = self.library_song(1, "Folder/Song.flac")
        old.with_suffix(".lrc").write_text("my lyrics")
        self.renamed().parent.mkdir()
        other = self.renamed().with_suffix(".lrc")
        other.write_text("other lyrics")
        with self.assertLogs(song_edit_worker.LOG, "WARNING") as log:
            self.edit(1, title="New 1", rename=True)
        self.assertEqual((self.path(1), self.failure(1), self.tags(old, "title")), (old, "name", "New 1"))
        self.assertEqual((old.with_suffix(".lrc").read_text(), other.read_text(), self.renamed().exists()), ("my lyrics", "other lyrics", False))
        self.assertIn("New 1.lrc", "".join(log.output))

    def test_a_file_that_beets_lists_twice(self):
        old = self.library_song(1, "Song.flac")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO items (id, path, title, artist, added) SELECT 2, path, title, artist, added FROM items")
        with self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.edit(1, title="New 1", rename=True)
        self.assertEqual((self.failure(1), self.tags(old, "title"), self.library_files()), ("twice", "Song 1", [old]))
        self.assertEqual(self.edit(1, title="New 1"), 1)

    def test_too_little_space(self):
        old = self.library_song(1, "Song.flac")
        with patch.object(song_edit_worker, "free_bytes", return_value=old.stat().st_size), self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.edit(1, title="New 1", rename=True)
        self.assertEqual((self.failure(1), self.tags(old, "title"), self.library_files()), ("space", "Song 1", [old]))

    def test_an_unfinished_copy_disappears(self):
        old = self.library_song(1, "Song.flac")
        other = write_song(self.media / "Artist/Mine.flac")
        same = other.with_name("Same.flac")
        same.write_bytes(old.read_bytes())
        os.utime(same, (0, 0))

        def cut_off(error):
            def beets(record, *args, purpose):
                self.renamed().write_bytes(old.read_bytes()[:50])
                raise error
            return beets

        with patch.object(song_edit_worker, "run_beets", side_effect=cut_off(subprocess.CalledProcessError(1, "beet"))), \
                self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.edit(1, title="New 1", rename=True)
        self.assertEqual((self.library_files(), self.failure(1)), (sorted([old, other, same]), "name"))
        self.ask(1, rename=True)
        with patch.object(song_edit_worker, "run_beets", side_effect=cut_off(KeyboardInterrupt)), self.assertRaises(KeyboardInterrupt):
            song_edit_worker.process_edits(self.config)
        self.assertEqual(song_edit_worker.process_edits(self.config), 1)
        self.assertEqual((self.path(1), self.library_files()), (self.renamed(), sorted([self.renamed(), other, same])))

    def test_replaced_copies_in_the_trash_know_the_new_name(self):
        old = self.library_song(1, "Song.flac")
        root = state_store.STATE_DIR.parent
        records = {
            root / "lossless-upgrades" / FIRST / "applied-1.json": {"replacement_path": str(old), "status": "applied"},
            root / "lossless-upgrades" / FIRST / "retry.json": {"replacement_path": str(old), "status": "applied"},
            root / "lossless-upgrades" / SECOND / "retry.json": {"replacement_path": "/other.flac"},
            root / "replacement-originals" / ("a" * 64) / ("b" * 32) / "archive.json": {"replacement_path": str(old), "file": "Song.opus"},
            song_edits.request_file(1).with_name(f"replacement-{'a' * 64}.json"): {"replacement_path": str(old), "status": "applied"},
            self.trash / "orphaned" / ("c" * 64) / "archive.json": {"replacement_file": "Song.flac", "reason": "superseded_by_own_music"},
        }
        for file, record in records.items():
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(json.dumps(record))
        self.edit(1, title="New 1", rename=True)
        new = str(self.renamed())
        found = [json.loads(file.read_text()) for file in records]
        self.assertEqual([record.get("replacement_path") or record["replacement_file"] for record in found],
                         [new, new, "/other.flac", new, new, "Artist/New 1.flac"])
        self.assertEqual([record.keys() for record in found], [record.keys() for record in records.values()])

    def test_beets_fails(self):
        old = self.library_song(1, "Song.flac")
        with patch.object(song_edit_worker, "run_beets", side_effect=subprocess.CalledProcessError(1, "beet")), self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.edit(1, title="New 1", rename=True)
        self.assertEqual((self.path(1), self.library_files(), self.failure(1), self.tags(old, "title")), (old, [old], "name", "New 1"))

    def test_a_playlist_file_that_differs_stops_it_before_anything_changes(self):
        old = self.library_song(1, "Song.flac")
        export = self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        export.unlink()
        with self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.edit(1, title="New 1", rename=True)
        self.assertEqual((self.failure(1), self.tags(old, "title"), self.path(1)), ("playlist_file", "Song 1", old))

    def test_lyrics_that_another_version_uses_stay(self):
        old = self.library_song(1, "Folder/Song.flac")
        other = old.with_suffix(".opus")
        other.write_bytes(b"other version")
        old.with_suffix(".lrc").write_text("lyrics")
        self.edit(1, title="New 1", rename=True)
        self.assertEqual(self.library_files(), sorted([self.renamed(), self.renamed().with_suffix(".lrc"), other, old.with_suffix(".lrc")]))

    def test_the_last_song_takes_the_cover_along(self):
        first, second = self.library_song(1, "Folder/1.flac"), self.library_song(2, "Folder/2.flac")
        (first.parent / "cover.jpg").write_bytes(b"cover")
        self.edit(1, title="New 1", rename=True)
        self.assertTrue((second.parent / "cover.jpg").exists())
        self.edit(2, title="New 2", rename=True)
        self.assertEqual(self.library_files(), [self.renamed(1), self.renamed(2), self.renamed().with_name("cover.jpg")])
        self.assertFalse(first.parent.exists())

    def test_a_folder_with_something_else_stays(self):
        old = self.library_song(1, "Folder/1.flac")
        (old.parent / "notes.txt").write_text("mine")
        self.edit(1, title="New 1", rename=True)
        self.assertEqual(list(old.parent.iterdir()), [old.parent / "notes.txt"])

    def test_a_song_that_left_its_playlist_is_still_remembered(self):
        old = self.library_song(1, "Song.flac")
        self.saved()
        state = state_store.load_playlist_state("road")
        state_store.save_playlist_state("road", {**state, "resolved_history": {str(old): {"track": 1}}, "local_release_history": {str(old): "then"},
                                                 "local_last_seen": {"x": str(old), "y": "/other"}})
        self.edit(1, title="New 1", rename=True)
        state, new = state_store.load_playlist_state("road"), str(self.renamed())
        self.assertEqual((state["resolved_history"], state["local_release_history"], state["local_last_seen"]),
                         ({new: {"track": 1}}, {new: "then"}, {"x": new, "y": "/other"}))

    def test_decisions_follow_the_file(self):
        old, other = self.library_song(1, "Song.flac"), self.library_song(2, "Other.flac")
        self.accept(old)
        self.edit(1, title="New 1", rename=True)
        self.assertEqual(list(better_copies.accepted_copies(self.config)), [str(self.renamed())])
        self.edit(1, title="New 3", rename=True)
        self.assertEqual(list(better_copies.accepted_copies(self.config)), [str(self.renamed(3))])
        better_copies.reset(self.config, self.renamed(3))
        self.assertEqual(better_copies.accepted_copies(self.config), {})
        self.accept(other)
        better_copies.forget_files(self.config, {other})
        self.assertEqual(better_copies.accepted_copies(self.config), {})

    def test_a_restart_before_any_step_finishes_the_change(self):
        self.stop_at_each_step(1)

    def test_a_restart_after_any_step_finishes_the_change(self):
        self.stop_at_each_step(2)

    def stop_at_each_step(self, first, restore=False):
        class Stop(BaseException):
            pass

        names = [(state_store, "_write_json"), (song_edit_worker, "_write_json"), (song_edit_worker, "write_file"), (song_edit_worker, "copy_audio"),
                 (song_edit_worker, "save_edits"), (song_edit_worker, "change_file"), (song_edit_worker, "update_library"),
                 (song_edit_worker, "run_beets"), (song_edit_worker, "save_playlists"), (song_edit_worker, "tidy_folder"),
                 (song_edit_worker, "publish_library_songs")]
        step = first - 2
        while True:
            step += 2
            with self.subTest(step=step):
                self.setUp()
                old = self.library_song(1, "Folder/Song.flac", artist_sort="Sort", of=1, album="Album")
                self.library_song(2, "Folder 2/Other.flac", of=1, album="Album")
                (old.parent / "cover.jpg").write_bytes(b"cover")
                old.with_suffix(".lrc").write_text("lyrics")
                export = self.saved(tracks=[(FIRST, "Song 1"), (SECOND, "Song 1")], files={FIRST: old, SECOND: old})
                self.accept(old)
                files = self.library_files()
                self.ask(1, title="New 1", artist="Artist", album="Other album", rename=True)
                if restore:
                    song_edit_worker.process_edits(self.config)
                    self.ask(1, restore=True)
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

                stopped = False
                patches = [patch.object(module, name, interrupted(getattr(module, name))) for module, name in names]
                patches += [patch.object(Path, name, interrupted(getattr(Path, name))) for name in ("unlink", "replace")]
                for each in patches:
                    each.start()
                try:
                    song_edit_worker.process_edits(self.config)
                except Stop:
                    stopped = True
                finally:
                    for each in patches:
                        each.stop()
                for _ in range(2):
                    song_edit_worker.process_edits(self.config)
                new = self.path(1)
                if restore:
                    self.assertEqual((new, self.library_files(), self.tags(new, "title", "album"), self.item(1, "title", "album")),
                                     (old, files, ("Song 1", "Album"), ("Song 1", "Album")))
                    self.assertEqual(self.lines(export), [os.path.relpath(old, self.playlists)] * 2)
                    self.assertEqual((song_edits.saved_requests(), list(better_copies.accepted_copies(self.config))), ({}, [str(old)]))
                    self.doCleanups()
                    if stopped:
                        continue
                    break
                self.assertEqual((new.parent, new.stem.startswith("New 1")), (self.media / "Artist", True))
                self.assertFalse(old.exists())
                self.assertEqual(self.tags(new, "title", "album"), ("New 1", "Other album"))
                self.assertEqual(self.item(1, "title", "album"), ("New 1", "Other album"))
                self.assertEqual(self.rows("SELECT count(DISTINCT album_id) FROM items"), [(2,)])
                self.assertEqual(self.lines(export), [os.path.relpath(new, self.playlists)] * 2)
                self.assertEqual(new.with_suffix(".lrc").read_text(), "lyrics")
                self.assertEqual(self.remembered(1)["earlier"]["tags"]["title"], "Song 1")
                self.assertEqual(list(better_copies.accepted_copies(self.config)), [str(new)])
                self.assertEqual((song_edits.saved_requests(), state_store.load_library_songs()[1]["path"]), ({}, str(new)))
                self.doCleanups()
            if not stopped:
                break
        self.assertGreater(step, 25)


@unittest.skipIf(shutil.which("beet") is None or shutil.which("ffmpeg") is None, "beets or FFmpeg is not installed")
class RealBeetsTests(EditCase):
    """The same with beets itself, its database and its file names."""

    def create_library(self):
        settings = self.root / "beets.yaml"
        settings.write_text(f"""
directory: {self.media}
library: {self.database}
threaded: no
plugins: []
import: {{copy: no, move: no, write: no, autotag: no}}
paths:
  default: $albumartist/$album/$track $title
  singleton: Singles/$artist/$title
""")
        self.command = [shutil.which("beet"), "-c", str(settings)]
        self.enterContext(patch.dict(os.environ, {"BEETSDIR": str(self.root / "beets-home")}))
        (self.root / "beets-home").mkdir()
        self.enterContext(patch.object(own_music_import, "BEET_CMD", self.command))
        self.enterContext(patch.object(own_music_import, "BEETS_CONFIG", settings))
        subprocess.run([*self.command, "ls"], check=True, stdout=subprocess.DEVNULL)

    def beets_copy(self, record, *args, purpose):
        own_music_import.run_beets(record, *args, purpose=purpose)

    def tone(self, path, codec, number, **tags):
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", f"sine=frequency={300 + 40 * number}:duration=1",
                        "-c:a", codec, path], check=True, timeout=30)
        audio = MediaFile(path)
        audio.update({"title": f"Song {number}", "artist": "Artist", "album": "Album", "track": number, **tags})
        audio.save()

    def test_an_album_in_every_format(self):
        codecs = {"flac": "flac", "alac.m4a": "alac", "aac.m4a": "aac", "mp3": "libmp3lame", "ogg": "libvorbis", "opus": "libopus", "wav": "pcm_s16le", "aiff": "pcm_s16be"}
        for number, (suffix, codec) in enumerate(codecs.items(), 1):
            self.tone(self.media / f"In/{number}.{suffix}", codec, number)
        before = self.library_files()
        subprocess.run([*self.command, "import", "-q", self.media / "In"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        song_edit_worker.publish_library_songs()
        ids = {title: number for number, title in self.rows("SELECT id, title FROM items")}
        self.assertEqual(len(ids), 8)
        for number in ids.values():
            self.assertTrue(self.ask(number, album="New: album", albumartist="Someone", year=2001, genre="Rock", rename=True))
        self.assertEqual(song_edit_worker.process_edits(self.config), 8)
        names = sorted(path.relative_to(self.media).as_posix() for path in self.library_files())
        self.assertEqual(names, [f"Someone/New_ album/0{number} Song {number}.{suffix.split('.')[-1]}" for number, suffix in enumerate(codecs, 1)])
        self.assertEqual(self.rows("SELECT album, albumartist, year, genres FROM albums"), [("New: album", "Someone", 2001, "Rock")])
        listed = subprocess.run([*self.command, "ls", "-f", "$title|$album|$albumartist|$year|$genres", "album:New: album"], check=True, capture_output=True, text=True).stdout
        self.assertEqual(sorted(listed.splitlines()), [f"Song {number}|New: album|Someone|2001|Rock" for number in range(1, 9)])
        # beets finds nothing left to read from the files.
        again = subprocess.run([*self.command, "update", "-p"], check=True, capture_output=True, text=True).stdout
        self.assertEqual(again.strip(), "")
        for number in ids.values():
            self.assertTrue(self.ask(number, restore=True))
        self.assertEqual(song_edit_worker.process_edits(self.config), 8)
        self.assertEqual(self.rows("SELECT album, albumartist, year, genres FROM albums"), [("Album", "Artist", 0, "")])
        self.assertEqual(self.library_files(), before)
        again = subprocess.run([*self.command, "update", "-p"], check=True, capture_output=True, text=True).stdout
        self.assertEqual(again.strip(), "")

    def test_an_earlier_name_for_a_file_of_another_format(self):
        self.tone(self.media / "In/Song 1.5.mp3", "libmp3lame", 1)
        subprocess.run([*self.command, "import", "-q", self.media / "In"], check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        song_edit_worker.publish_library_songs()
        [[number]] = self.rows("SELECT id FROM items")
        self.assertEqual(self.edit(number, title="New", rename=True), 1)
        lossy = self.path(number)
        better = lossy.with_suffix(".flac")
        self.tone(better, "flac", 1, title="New")
        lossy.unlink()
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE items SET path = ?", (os.fsencode(better.relative_to(self.media)),))
        song_edit_worker.publish_library_songs()
        self.edit(number, restore=True)
        self.assertEqual((self.path(number), self.library_files()), (self.media / "In/Song 1.5.flac", [self.media / "In/Song 1.5.flac"]))


if __name__ == "__main__":
    unittest.main()
