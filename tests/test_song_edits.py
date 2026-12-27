import errno
import json
import os
import sqlite3
import unittest
from contextlib import closing
from unittest.mock import patch

from mediafile import Image, ImageType, MediaFile
from PIL import Image as PillowImage

from own_music_case import FIRST, SECOND, write_song
from song_edit_case import EditCase

import library_checks
import own_music
import replacement_apply
import song_details
import song_edit_worker
import song_edits
import state_store
from test_own_music_intake import picture
from track_ids import read_ids, write_track_ids


class ChangeTests(EditCase):
    def test_only_the_changed_fields_change(self):
        path = self.library_song(1, "Artist/Song 1.flac", of=1, album="Album", track=3, year=1999)
        inode, mode = path.stat().st_ino, 0o640
        path.chmod(mode)
        self.assertEqual(self.edit(1, title="Better", track=4, genre="Rock"), 1)
        self.assertEqual(self.tags(path, "title", "artist", "album", "track", "year", "genre"), ("Better", "Artist", "Album", 4, 1999, "Rock"))
        self.assertEqual(self.item(1, "title", "artist", "album", "track", "year", "genres", "album_id"), ("Better", "Artist", "Album", 4, 1999, "Rock", 1))
        self.assertEqual((self.path(1), path.stat().st_mode & 0o777), (path, mode))
        self.assertNotEqual(path.stat().st_ino, inode)
        self.assertEqual(self.item(1, "mtime"), path.stat().st_mtime)
        self.assertEqual(state_store.load_library_songs()[1]["title"], "Better")
        self.assertTrue(state_store.load_library_songs()[1]["restorable"])
        self.assertEqual((song_edits.saved_requests(), list(path.parent.iterdir())), ({}, [path]))
        self.assertTrue(library_checks.rescan.is_set())

    def test_an_emptied_field_leaves_the_file_and_beets(self):
        path = self.library_song(1, "Song.flac", album="Album", year=1999, month=5, day=2, track=3)
        self.edit(1, album="", year=0, track=0)
        self.assertEqual(self.tags(path, "album", "year", "month", "track"), (None,) * 4)
        self.assertEqual(self.item(1, "album", "year", "month", "day", "track"), ("", 0, 0, 0, 0))

    def test_tags_that_contradict_the_new_name_disappear(self):
        path = self.library_song(1, "Song.flac", artists=["Artist"], artist_sort="Artist", mb_artistid="x")
        self.edit(1, artist="Someone else")
        self.assertEqual(self.tags(path, "artists", "artist_sort", "mb_artistid"), (None,) * 3)
        self.assertEqual(self.item(1, "artist", "artists", "artist_sort", "mb_artistid"), ("Someone else", "", "", ""))

    def test_a_song_matched_by_its_names_stays_in_its_playlist(self):
        path = self.library_song(1, "Song.flac")
        self.saved(tracks=[(FIRST, "Song 1"), (SECOND, "Song 1")], files={FIRST: path, SECOND: path})
        self.edit(1, title="Something else")
        self.assertEqual(read_ids(path)[0], [FIRST, SECOND])
        self.edit(1, title="Again")
        self.assertEqual(read_ids(path)[0], [FIRST, SECOND])

    def test_a_file_that_would_sound_different_stays(self):
        path = self.library_song(1, "Song.flac")
        before = path.read_bytes()
        with patch.object(song_edit_worker, "sound", side_effect=["a", "b"]), self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.assertEqual(self.edit(1, title="Better"), 0)
        self.assertEqual((path.read_bytes(), self.item(1, "title"), self.failure(1), list(path.parent.iterdir())), (before, "Song 1", "sound", [path]))
        self.assertEqual(self.remembered(1), {})

    def test_a_failed_change_leaves_the_last_one_as_it_was(self):
        path = self.library_song(1, "Song.flac")
        self.edit(1, title="Better")
        saved = self.remembered(1)
        for change in ({"title": "Best"}, {"restore": True}):
            with self.subTest(change):
                self.ask(1, **change)
                with patch.object(song_edit_worker, "change_file", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                    song_edit_worker.process_edits(self.config)
                with patch.object(song_edit_worker, "sound", side_effect=["a", "b"]), self.assertLogs(song_edit_worker.LOG, "WARNING"):
                    self.assertEqual(song_edit_worker.process_edits(self.config), 0)
                self.assertEqual((self.remembered(1), self.tags(path, "title")), (saved, "Better"))
        self.assertEqual((self.edit(1, restore=True), self.tags(path, "title")), (1, "Song 1"))

    def test_an_id_that_another_file_has_stays_there(self):
        """With the ID in two files, neither would count as the track."""
        one, two, third = self.library_song(1, "One.flac"), self.library_song(2, "Two.flac"), self.library_song(3, "Three.flac")
        write_track_ids(two, [FIRST])
        self.saved(tracks=[(FIRST, "Song 1"), (SECOND, "Song 3")], files={FIRST: one, SECOND: third})
        self.edit(1, title="Something else")
        self.edit(3, title="Something else")
        self.assertEqual([read_ids(path)[0] for path in (one, two, third)], [[], [FIRST], [SECOND]])

    def test_beets_catches_up_after_it_was_busy(self):
        path = self.library_song(1, "Song.flac")
        for change, title in (({"title": "Better", "genre": "Rock"}, "Better"), ({"restore": True}, "Song 1")):
            with patch.object(song_edit_worker, "update_library", side_effect=sqlite3.OperationalError), self.assertLogs(song_edit_worker.LOG, "WARNING") as log:
                self.edit(1, **change)
                self.assertEqual(song_edit_worker.process_edits(self.config), 0)
            self.assertEqual((self.tags(path, "title"), self.failure(1), len(log.records)), (title, None, 1))
            self.assertEqual(song_edit_worker.process_edits(self.config), 1)
            self.assertEqual((self.item(1, "title"), song_edits.saved_requests()), (title, {}))
        self.assertEqual((self.item(1, "genres"), list(self.remembered(1))), ("", ["request"]))

    def test_a_full_disk(self):
        path = self.library_song(1, "Song.flac")
        with patch.object(song_edit_worker, "change_file", side_effect=OSError(errno.ENOSPC, "full")), self.assertLogs(song_edit_worker.LOG, "ERROR"):
            self.edit(1, title="Better")
        self.assertEqual((self.tags(path, "title"), self.failure(1)), ("Song 1", "space"))

    def test_a_damaged_file_is_refused(self):
        path = self.library_song(1, "Song.flac")
        path.write_bytes(b"no audio")
        with self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.edit(1, title="Better")
        self.assertEqual((path.read_bytes(), self.item(1, "title"), self.failure(1), self.remembered(1)), (b"no audio", "Song 1", "format", {}))

    def test_a_song_that_left_the_library_is_forgotten(self):
        path = self.library_song(1, "Song.flac")
        self.library_song(2, "Other.flac")
        self.ask(1, title="Better")
        path.unlink()
        self.assertEqual((song_edit_worker.process_edits(self.config), song_edits.saved_requests()), (0, {}))

    def test_an_entry_with_another_file_is_left_alone(self):
        self.library_song(1, "Song.flac")
        self.ask(1, title="Better")
        other = write_song(self.media / "Other.flac", title="Other")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE items SET path = ?", (os.fsencode(other.name),))
        song_edit_worker.process_edits(self.config)
        self.assertEqual((self.tags(other, "title"), song_edits.saved_requests()), ("Other", {}))

    def test_what_a_song_waits_for(self):
        path = self.library_song(1, "Song.flac")
        reasons = {"reported": patch.object(song_edits, "has_pending_replacement", return_value=True),
                   "review": patch.object(song_edit_worker, "files_in_review", return_value={path}),
                   "unfinished": patch.object(song_edits, "files_of_unfinished_changes", return_value={path}),
                   "library": patch.object(song_edit_worker, "library_is_there", return_value=False)}
        for code, reason in reasons.items():
            with self.subTest(code), reason, self.assertLogs(song_edit_worker.LOG, "WARNING"):
                self.assertEqual(self.edit(1, title="Better"), 0)
                self.assertEqual((self.failure(1), self.tags(path, "title")), (code, "Song 1"))
        self.assertEqual(self.edit(1, title="Better"), 1)
        self.assertEqual(self.tags(path, "title"), "Better")

    def test_a_song_of_an_import_that_stopped_halfway(self):
        new, old = self.library_song(1, "New.flac"), self.library_song(2, "Old.flac")
        record = {"status": "failed", "songs": [{"library_path": str(new), "plan": {"replaces": [str(old)]}}, {"plan": None}]}
        with patch.object(own_music, "load_imports", return_value=[record]):
            self.assertEqual([song_edits.reason_to_wait(path, set()) for path in (new, old)], ["unfinished"] * 2)
            record["in_library"] = True
            self.assertEqual([song_edits.reason_to_wait(path, set()) for path in (new, old)], [None] * 2)

    def test_a_failed_request_waits_for_the_operator(self):
        self.library_song(1, "Song.flac")
        with patch.object(song_edit_worker, "change_file", side_effect=PermissionError), self.assertLogs(song_edit_worker.LOG, "ERROR"):
            self.edit(1, title="Better")
        self.assertEqual((self.failure(1), song_edit_worker.process_edits(self.config), self.item(1, "title")), ("permission", 0, "Song 1"))

    def test_a_second_change_waits_for_the_first(self):
        self.library_song(1, "Song.flac")
        self.assertTrue(self.ask(1, title="Better"))
        self.assertFalse(self.ask(1, title="Best"))
        song_edit_worker.process_edits(self.config)
        self.assertEqual(self.item(1, "title"), "Better")

    def test_damaged_requests_are_ignored(self):
        self.library_song(1, "Song.flac")
        self.ask(1, title="Better")
        good = json.loads(song_edits.request_file(1).read_text())
        for change in ({"tags": {"title": "a\nb"}}, {"tags": {"track": "1"}}, {"tags": None}, {"cover": "../x"}, {"path": 1}, {"rename": None}, {"requested_at": "x"}):
            with self.subTest(change):
                song_edits.request_file(1).write_text(json.dumps({**good, **change}))
                self.assertEqual((song_edit_worker.process_edits(self.config), self.item(1, "title")), (0, "Song 1"))
        song_edits.request_file(1).write_text("[")
        self.assertEqual(song_edit_worker.process_edits(self.config), 0)
        self.assertFalse(self.ask(1, title="Better"))


class AlbumTests(EditCase):
    def album(self, *numbers, name="Album", of=1, **tags):
        tags = {"album": name, "albumartist": "Artist", "year": 1999, **tags}
        return [self.library_song(number, f"{name}/{number}.flac", of=of, **tags) for number in numbers]

    def albums(self):
        return self.rows("SELECT id, album, albumartist, year FROM albums ORDER BY id")

    def members(self):
        return dict(self.rows("SELECT id, album_id FROM items"))

    def test_an_album_stays_one_when_all_its_songs_change(self):
        self.album(1, 2, 3)
        for number in (1, 2, 3):
            self.ask(number, album="New name", albumartist="Others", year=2001)
        self.assertEqual(song_edit_worker.process_edits(self.config), 3)
        [(album, *values)] = self.albums()
        self.assertEqual((values, self.members()), (["New name", "Others", 2001], {1: album, 2: album, 3: album}))

    def test_one_song_leaves_for_an_album_of_its_own(self):
        self.album(1, 2)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE albums SET artpath = x'61'")
            db.execute("INSERT INTO album_attributes (entity_id, key, value) VALUES (1, 'mood', 'calm')")
        self.edit(1, album="Alone")
        [(first, *_), (second, *values)] = self.albums()
        self.assertEqual((first, values, self.members()), (1, ["Alone", "Artist", 1999], {1: second, 2: 1}))
        self.assertEqual(self.rows("SELECT artpath FROM albums"), [(b"a",), (b"a",)])
        self.assertEqual(self.rows("SELECT entity_id, value FROM album_attributes ORDER BY entity_id"), [(1, "calm"), (second, "calm")])

    def test_a_song_joins_the_album_that_it_names(self):
        self.album(1, 2)
        self.album(3, name="Other", of=2)
        self.edit(3, album="Album")
        self.assertEqual((self.albums(), self.members()), ([(1, "Album", "Artist", 1999)], {1: 1, 2: 1, 3: 1}))

    def test_an_album_with_the_same_name_by_someone_else_is_another_one(self):
        self.album(1)
        self.album(2, name="Other", of=2, albumartist="Someone")
        self.edit(2, album="Album")
        self.assertEqual((len(self.albums()), self.members()), (2, {1: 1, 2: 2}))

    def test_a_song_without_an_album(self):
        self.library_song(1, "Single.flac")
        self.edit(1, title="Still single")
        self.assertEqual((self.albums(), self.members()), ([], {1: None}))
        self.edit(1, album="Album")
        [(album, name, artist, _)] = self.albums()
        self.assertEqual((name, artist, self.members()), ("Album", "Artist", {1: album}))
        self.edit(1, album="")
        self.assertEqual((self.albums(), self.members()), ([], {1: None}))

    def test_an_artist_that_stands_in_for_the_album_artist(self):
        path = self.library_song(1, "1.flac")
        self.edit(1, album="Album")
        self.edit(1, artist="New")
        self.assertEqual((self.tags(path, "albumartist"), self.item(1, "albumartist"), [row[1:3] for row in self.albums()]), (None, "New", [("Album", "New")]))

    def various(self):
        """Three songs whose files don't name the album artist that beets chose."""
        for number in (1, 2, 3):
            self.library_song(number, f"{number}.flac", of=1, album="Album", artist=f"Artist {number}")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE items SET albumartist = 'Various Artists'")
            db.execute("UPDATE albums SET albumartist = 'Various Artists'")

    def test_one_artist_does_not_split_an_album(self):
        self.various()
        self.edit(1, artist="Artist One")
        self.assertEqual((self.item(1, "albumartist"), len(self.albums()), self.members()), ("Various Artists", 1, {1: 1, 2: 1, 3: 1}))
        self.edit(1, restore=True)
        self.assertEqual((self.item(1, "artist", "albumartist"), len(self.albums())), (("Artist 1", "Various Artists"), 1))

    def test_an_album_artist_that_only_beets_knows_can_be_restored(self):
        self.various()
        self.edit(1, albumartist="Someone")
        self.assertEqual(len(self.albums()), 2)
        self.edit(1, restore=True)
        self.assertEqual((self.item(1, "albumartist"), self.members(), len(self.albums())), ("Various Artists", {1: 1, 2: 1, 3: 1}, 1))

    def test_an_album_follows_when_all_its_songs_get_another_artist(self):
        for number in (1, 2):
            self.library_song(number, f"{number}.flac", of=1, album="Album")
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("UPDATE items SET albumartist = 'Artist'")
            db.execute("UPDATE albums SET albumartist = 'Artist'")
        self.edit(1, artist="New")
        self.assertEqual((self.item(1, "albumartist"), self.members()), ("Artist", {1: 1, 2: 1}))
        self.edit(2, artist="New")
        self.assertEqual((self.rows("SELECT albumartist FROM items"), [row[:3] for row in self.albums()], self.members()),
                         ([("New",)] * 2, [(1, "Album", "New")], {1: 1, 2: 1}))
        for number in (1, 2):
            self.edit(number, restore=True)
        [(album, name, artist, _)] = self.albums()
        self.assertEqual((name, artist, self.rows("SELECT artist, albumartist FROM items"), self.members()),
                         ("Album", "Artist", [("Artist", "Artist")] * 2, {1: album, 2: album}))

    def test_a_year_changes_the_album_once_all_its_songs_have_it(self):
        self.album(1, 2)
        self.edit(1, year=2005)
        self.assertEqual(self.albums(), [(1, "Album", "Artist", 1999)])
        self.edit(2, year=2005)
        self.assertEqual(self.albums(), [(1, "Album", "Artist", 2005)])


class RestoreTests(EditCase):
    def test_the_last_change_can_be_taken_back(self):
        path = self.library_song(1, "Song.flac", artist_sort="Artist, The", year=1999, month=5, day=2)
        self.edit(1, title="First change")
        self.edit(1, artist="Second change", year=2005)
        self.assertEqual(self.edit(1, restore=True), 1)
        names = ("title", "artist", "artist_sort", "year", "month", "day")
        self.assertEqual(self.tags(path, *names), ("First change", "Artist", "Artist, The", 1999, 5, 2))
        self.assertEqual(self.item(1, *names), ("First change", "Artist", "Artist, The", 1999, 5, 2))
        self.assertEqual(self.remembered(1)["tags"], {"title": "First change"})
        self.assertNotIn("restorable", state_store.load_library_songs()[1])
        with self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.assertEqual(self.edit(1, restore=True), 0)
        self.assertEqual(self.failure(1), "nothing")

    def test_the_number_of_tracks_comes_back(self):
        path = self.library_song(1, "Song.flac", track=3, disc=1)
        audio = MediaFile(path)
        audio.tracktotal, audio.disctotal = 12, 2
        audio.save()
        self.edit(1, track=0, disc=0)
        # An MP3 loses these numbers too.
        self.assertEqual(self.remembered(1)["earlier"]["tags"], {"track": 3, "tracktotal": 12, "disc": 1, "disctotal": 2})
        self.edit(1, restore=True)
        self.assertEqual(self.tags(path, "track", "tracktotal", "disc", "disctotal"), (3, 12, 1, 2))

    def test_nothing_is_remembered_after_the_only_change_is_taken_back(self):
        self.library_song(1, "Song.flac")
        self.edit(1, title="Better")
        self.edit(1, restore=True)
        self.assertEqual((list(self.remembered(1)), self.item(1, "title")), (["request"], "Song 1"))

    def test_a_restart_before_the_request_disappears(self):
        path = self.library_song(1, "Song.flac")
        for change in ({"title": "Better"}, {"title": "Best"}, {"restore": True}):
            self.ask(1, **change)
            with patch.object(song_edit_worker, "publish_library_songs", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
                song_edit_worker.process_edits(self.config)
            self.assertEqual(song_edit_worker.process_edits(self.config), 1)
        self.assertEqual((self.tags(path, "title"), self.item(1, "title"), self.remembered(1)["tags"]), ("Better", "Better", {"title": "Better"}))

    def test_a_cover_and_back(self):
        path = self.library_song(1, "Song.flac")
        first, second = picture(), picture(size=(30, 30))
        song_details.embed_cover(path, first, None)
        self.edit(1, cover=self.upload(second))
        self.assertEqual((song_details.front_cover(path), song_details.cover_source(path)), (second, "user"))
        self.assertEqual(self.item(1, "title"), "Song 1")
        self.assertEqual(len(list(song_edit_worker.covers_folder().iterdir())), 2)
        self.edit(1, restore=True)
        self.assertEqual((song_details.front_cover(path), song_details.cover_source(path)), (first, None))
        self.assertEqual(list(song_edit_worker.covers_folder().iterdir()), [])

    def test_other_pictures_stay(self):
        path = self.library_song(1, "Song.flac")
        images = [Image(picture(size=(size, size)), type=kind) for size, kind in ((21, ImageType.back), (22, ImageType.other), (23, ImageType.other))]
        audio = MediaFile(path)
        audio.images = images
        audio.save()
        new = picture(size=(30, 30))
        self.edit(1, cover=self.upload(new))
        self.assertEqual([image.data for image in MediaFile(path).images], [images[0].data, new, images[2].data])
        self.edit(1, restore=True)
        self.assertEqual([image.data for image in MediaFile(path).images], [image.data for image in images])

    def test_a_picture_that_would_fill_the_memory(self):
        self.library_song(1, "Song.flac")
        with patch.object(PillowImage, "MAX_IMAGE_PIXELS", 100), self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.edit(1, cover=self.upload(picture()))
        self.assertEqual(self.failure(1), "cover")

    def test_a_song_without_a_cover_gets_rid_of_it_again(self):
        path = self.library_song(1, "Song.flac")
        self.edit(1, cover=self.upload(picture()), title="Better")
        self.edit(1, restore=True)
        self.assertEqual((song_details.front_cover(path), self.tags(path, "title")), (None, "Song 1"))

    def test_something_else_than_an_image_is_refused(self):
        path = self.library_song(1, "Song.flac")
        before = path.read_bytes()
        for name in (self.upload(b"no image"), "0" * 64):
            with self.subTest(name), self.assertLogs(song_edit_worker.LOG, "WARNING"):
                self.edit(1, cover=name)
                self.assertEqual((self.failure(1), path.read_bytes(), self.remembered(1)), ("cover", before, {}))

    def test_an_uploaded_cover_stays_while_a_request_may_need_it(self):
        self.library_song(1, "Song.flac")
        name = self.upload(picture())
        song_edit_worker.remove_unused_covers()
        self.assertTrue(song_edits.requested_cover(name).exists())
        os.utime(song_edits.requested_cover(name), (0, 0))
        self.ask(1, cover=name)
        song_edit_worker.remove_unused_covers()
        self.assertTrue(song_edits.requested_cover(name).exists())
        song_edit_worker.process_edits(self.config)
        self.assertFalse(song_edits.requested_cover(name).exists())


class NewFileTests(EditCase):
    """A better or another file arrives in the place of a song that the operator changed."""

    def setUp(self):
        super().setUp()
        self.song = self.library_song(1, "Song.flac", album="Album")
        self.image = picture()
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: self.song})
        self.edit(1, title="My name", cover=self.upload(self.image))

    def replace(self):
        candidate = write_song(self.root / "candidate.flac", title="Song 1", artist="Provider", album="Album", spotify_track_id=FIRST)
        replacement_apply.apply_candidate(candidate, self.song, self.trash / "Song.flac", FIRST, replacement_apply.audio_digest(candidate))

    def test_the_new_file_gets_the_changes(self):
        self.replace()
        self.assertEqual(self.tags(self.song, "title"), "Song 1")
        self.assertEqual(song_edit_worker.process_edits(self.config), 1)
        self.assertEqual(self.tags(self.song, "title", "artist"), ("My name", "Provider"))
        self.assertEqual(self.item(1, "title", "artist"), ("My name", "Artist"))
        self.assertEqual((song_details.front_cover(self.song), read_ids(self.song)[0]), (self.image, [FIRST]))
        self.assertEqual(state_store.load_library_songs()[1]["title"], "My name")
        self.assertEqual(song_edit_worker.process_edits(self.config), 0)

    def test_it_waits_until_the_replacement_is_finished(self):
        self.replace()
        with patch.object(song_edit_worker, "files_of_unfinished_changes", return_value={self.song}):
            self.assertEqual(song_edit_worker.process_edits(self.config), 0)
        self.assertEqual(self.tags(self.song, "title"), "Song 1")
        self.assertEqual((song_edit_worker.process_edits(self.config), self.tags(self.song, "title")), (1, "My name"))

    def test_a_restart_does_not_forget_it(self):
        self.replace()
        song_edit_worker.edits_due.set()
        self.assertEqual((song_edit_worker.process_edits(self.config), self.tags(self.song, "title")), (1, "My name"))

    def test_a_problem_is_tried_again_later(self):
        self.replace()
        with patch.object(song_edit_worker, "change_file", side_effect=OSError), self.assertLogs(song_edit_worker.LOG, "ERROR"):
            self.assertEqual(song_edit_worker.process_edits(self.config), 0)
        self.assertEqual(song_edit_worker.process_edits(self.config), 0)
        with patch.object(song_edit_worker, "due_again", 0.0):
            self.assertEqual(song_edit_worker.process_edits(self.config), 1)
        self.assertEqual(self.tags(self.song, "title"), "My name")

    def test_a_busy_library_does_not_forget_it(self):
        self.replace()
        with patch.object(song_edit_worker, "open_library", side_effect=sqlite3.OperationalError), self.assertRaises(sqlite3.OperationalError):
            song_edit_worker.process_edits(self.config)
        self.assertEqual((song_edit_worker.process_edits(self.config), self.tags(self.song, "title")), (1, "My name"))

    def test_another_song_is_not_touched(self):
        other = self.library_song(2, "Other.flac")
        before = other.read_bytes()
        self.replace()
        song_edit_worker.process_edits(self.config)
        self.assertEqual(other.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
