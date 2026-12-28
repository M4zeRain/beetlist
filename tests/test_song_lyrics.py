import json
import os
import sqlite3
import struct
import unittest
from unittest.mock import patch

from mutagen.flac import FLAC

from own_music_case import write_song
from song_edit_case import EditCase

import local_playlist_tracks
import lyrics
import lyrics_settings
import replacement_apply
import song_edit_page
import song_edit_worker
import song_edits
import state_store
import track_files


SYNCED, PLAIN = "[00:01.00] First line", "First line"


class LyricsCase(EditCase):
    def keep(self, keep="beside", *, look_up=True, songs="playlists", plain=True):
        lyrics_settings.save_settings(self.config, {"keep": keep, "look_up": look_up, "songs": songs, "plain": plain})

    def found(self, song):
        return lyrics.read_beside(song), lyrics.read_inside(song)

    def embed(self, song, text):
        lyrics.write_inside(song, text)
        # Two changes can fall into the same tick of the clock.
        self.changed = getattr(self, "changed", song.stat().st_mtime) + 5
        os.utime(song, (self.changed, self.changed))
        song_edit_worker.publish_library_songs()


class ChosenLyricsTests(LyricsCase):
    def test_chosen_lyrics_go_where_the_settings_say(self):
        for number, (keep, expected) in enumerate({"beside": (SYNCED, None), "beside_only": (SYNCED, None), "inside_only": (None, SYNCED),
                                                   "both": (SYNCED, SYNCED), "none": (SYNCED, None)}.items(), 1):
            with self.subTest(keep=keep):
                self.keep(keep)
                song = self.library_song(number, f"Artist/{keep}.flac")
                self.assertEqual(self.edit(number, lyrics=SYNCED), 1)
                self.assertEqual((self.found(song), song_edits.saved_requests()), (expected, {}))
                self.assertEqual(self.item(number, "lyrics"), expected[1] or "")
                self.assertEqual(self.remembered(number)["lyrics"], {"text": SYNCED})

    def test_wrong_lyrics_are_replaced_everywhere(self):
        song = self.library_song(1, "Artist/Song.flac")
        self.embed(song, "Wrong")
        song.with_suffix(".txt").write_text("Wrong too")
        before = song_edit_worker.sound(song)
        self.edit(1, lyrics=SYNCED)
        self.assertEqual((self.found(song), song.with_suffix(".txt").exists(), song_edit_worker.sound(song)), ((SYNCED, SYNCED), False, before))
        self.assertEqual(self.tags(song, "title"), "Song 1")

    def test_removed_lyrics_are_gone_everywhere_and_remembered(self):
        song = self.library_song(1, "Artist/Song.flac")
        self.embed(song, PLAIN)
        song.with_suffix(".lrc").write_text(SYNCED)
        self.edit(1, lyrics="")
        self.assertEqual((self.found(song), self.item(1, "lyrics")), ((None, None), ""))
        self.assertEqual(self.remembered(1), {"lyrics": {"text": ""}})
        self.assertFalse(state_store.load_library_songs()[1].get("restorable"))

    def test_the_lyrics_of_another_song_stay(self):
        song = self.library_song(1, "Artist/Song.flac")
        write_song(self.media / "Artist/Song.mp3")
        self.embed(song, PLAIN)
        song.with_suffix(".lrc").write_text(SYNCED)
        self.edit(1, lyrics="")
        self.assertEqual((self.failure(1), self.found(song), self.remembered(1)), ("shared_lyrics", (SYNCED, PLAIN), {}))

    def test_chosen_lyrics_do_not_replace_those_of_another_song(self):
        song = self.library_song(1, "Artist/Song.flac")
        write_song(self.media / "Artist/Song.mp3")
        self.edit(1, lyrics=PLAIN)
        self.assertEqual(self.found(song), (PLAIN, None))
        self.edit(1, lyrics=SYNCED)
        self.assertEqual((self.failure(1), self.found(song)), ("shared_lyrics", (PLAIN, None)))

    def test_a_linked_lyrics_file_is_named_as_the_problem(self):
        song, other = self.library_song(1, "Artist/Song.flac"), self.root / "other.lrc"
        other.write_text("other")
        song.with_suffix(".lrc").symlink_to(other)
        self.edit(1, lyrics=PLAIN)
        self.assertEqual((self.failure(1), other.read_text(), self.remembered(1)), ("lyrics_link", "other", {}))

    def test_a_busy_library_is_told_later(self):
        song = self.library_song(1, "Artist/Song.flac")
        song.with_suffix(".lrc").write_text(SYNCED)
        with patch.object(song_edit_worker, "update_library", side_effect=sqlite3.OperationalError("database is locked")), self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.assertEqual(self.edit(1, lyrics=""), 0)
        self.assertEqual((song_edits.saved_requests()[1].get("failed"), self.found(song)), (None, (None, None)))
        song_edit_worker.process_edits(self.config)
        self.assertEqual((song_edits.saved_requests(), self.remembered(1)), ({}, {"lyrics": {"text": ""}}))

    def test_a_link_does_not_make_a_new_file_change_again_and_again(self):
        song = self.library_song(1, "Artist/Song.flac")
        self.edit(1, lyrics=SYNCED)
        song.with_suffix(".lrc").unlink()
        song.with_suffix(".lrc").symlink_to(self.root / "nowhere.lrc")
        with replacement_apply.open_library() as db:
            replacement_apply.ask_for_edits(db, 1)
        with self.assertLogs(song_edit_worker.LOG, "WARNING"):
            self.assertEqual(song_edit_worker.process_edits(self.config), 1)
        self.assertEqual(self.rows("SELECT count(*) FROM item_attributes WHERE key = 'beetlist_edits_due'"), [(0,)])

    def test_metadata_and_lyrics_do_not_undo_each_other(self):
        song = self.library_song(1, "Artist/Song.flac")
        self.edit(1, lyrics=SYNCED)
        self.edit(1, title="New")
        self.assertEqual((self.remembered(1)["lyrics"], self.remembered(1)["tags"]), ({"text": SYNCED}, {"title": "New"}))
        self.edit(1, lyrics="")
        self.assertEqual((self.tags(song, "title"), self.found(song)), ("New", (None, None)))
        self.edit(1, restore=True)
        self.assertEqual((self.tags(song, "title"), self.remembered(1)["lyrics"]), ("Song 1", {"text": ""}))

    def test_a_new_file_of_the_song_gets_the_chosen_lyrics(self):
        for number, (keep, chosen, downloaded, expected) in enumerate((
                ("beside", SYNCED, "Wrong", (SYNCED, SYNCED)), ("beside", SYNCED, None, (SYNCED, None)), ("inside_only", PLAIN, None, (None, PLAIN)),
                ("both", "", "Wrong", (None, None))), 1):
            with self.subTest(keep=keep, chosen=chosen, downloaded=downloaded):
                self.keep(keep)
                song = self.library_song(number, f"Artist/Song {number}.flac")
                self.edit(number, lyrics=chosen)
                write_song(song, title="Upgrade", **({"LYRICS": downloaded} if downloaded else {}))
                with replacement_apply.open_library() as db:
                    replacement_apply.ask_for_edits(db, number)
                song_edit_worker.process_edits(self.config)
                self.assertEqual(self.found(song), expected)

    def test_a_request_must_be_complete(self):
        self.library_song(1, "Artist/Song.flac")
        self.ask(1, lyrics=PLAIN)
        file = song_edits.request_file(1)
        for wrong in (5, None, ["a"], "x" * (lyrics.LONGEST + 1), "One\x00"):
            file.write_text(json.dumps({**json.loads(file.read_text()), "lyrics": wrong}))
            self.assertIsNone(song_edits.saved_request(file), repr(wrong)[:20])


class MissingDatabaseTests(LyricsCase):
    def test_a_library_without_a_beets_database_is_named_once(self):
        self.database.unlink()
        self.enterContext(patch.object(local_playlist_tracks, "missing_named", False))
        with self.assertNoLogs(song_edit_worker.LOG, "ERROR"):
            self.assertEqual(song_edit_worker.process_edits(self.config), 0)
        with self.assertLogs(local_playlist_tracks.LOG, "WARNING") as log:
            local_playlist_tracks.publish_library_songs()
            local_playlist_tracks.publish_library_songs()
        self.assertEqual((len(log.output), "BEETLIST_BEETS_DB" in log.output[0]), (1, True))


class ReportTests(LyricsCase):
    def details(self, song):
        track_files.publish_track_files(self.config)
        return state_store.load_track_file_report()[str(song)]

    def test_the_report_names_the_lyrics_inside_a_file(self):
        song = self.library_song(1, "Artist/Song.flac")
        self.assertIsNone(self.details(song)["metadata"]["lyrics"])
        self.embed(song, PLAIN)
        self.assertEqual(self.details(song)["metadata"]["lyrics"], "plain")
        self.embed(song, SYNCED)
        self.assertEqual(self.details(song)["metadata"]["lyrics"], "synced")

    def test_details_from_an_earlier_version_are_completed(self):
        song = self.library_song(1, "Artist/Song.flac")
        self.embed(song, PLAIN)
        report = {str(song): self.details(song)}
        del report[str(song)]["metadata"]["lyrics"]
        state_store.save_track_file_report(report)
        self.assertEqual(self.details(song)["metadata"]["lyrics"], "plain")


class PageTests(LyricsCase):
    def setUp(self):
        super().setUp()
        self.song = self.library_song(1, "Artist/Song.flac")
        self.embed(self.song, PLAIN)
        self.song.with_suffix(".lrc").write_text(SYNCED)
        track_files.publish_track_files(self.config)

    def test_the_lyrics_of_a_song(self):
        self.assertEqual(song_edit_page.lyrics_response(self.config, "1"), (200, {
            "beside": {"text": SYNCED, "synced": True}, "inside": {"text": PLAIN, "synced": False}, "removed": False, "instrumental": False}))
        self.edit(1, lyrics="")
        self.assertEqual(song_edit_page.lyrics_response(self.config, "1"), (200, {"beside": None, "inside": None, "removed": True, "instrumental": False}))

    def test_unknown_songs_and_a_missing_library(self):
        for identifier in ("2", "x", "", "9" * 30):
            self.assertEqual(song_edit_page.lyrics_response(self.config, identifier)[0], 404, identifier)
        with patch.object(song_edit_page, "MEDIA_DIR", self.root / "nowhere"):
            self.assertEqual(song_edit_page.lyrics_response(self.config, "1")[0], 409)

    def test_a_damaged_song_and_an_odd_encoding(self):
        self.song.with_suffix(".lrc").write_bytes("[00:01.00] Žemė".encode("cp1257"))
        with patch.object(song_edit_page, "MutagenFile", side_effect=struct.error("damaged")):
            code, found = song_edit_page.lyrics_response(self.config, "1")
        self.assertEqual((code, found["inside"], found["beside"]["synced"]), (200, None, True))

    def test_a_link_out_of_the_library_is_not_followed(self):
        outside = self.root / "secret.lrc"
        outside.write_text("secret")
        self.song.with_suffix(".lrc").unlink()
        self.song.with_suffix(".lrc").symlink_to(outside)
        self.assertIsNone(song_edit_page.lyrics_response(self.config, "1")[1]["beside"])

    def test_saving_and_removing(self):
        self.assertEqual(song_edit_page.save_lyrics(self.config, {"id": 1, "lyrics": "\r\n" + SYNCED + "\r\n"}), (200, {"saved": True}))
        self.assertEqual(song_edits.saved_requests()[1]["lyrics"], SYNCED)
        self.assertEqual(song_edit_page.save_lyrics(self.config, {"id": 1, "lyrics": ""})[0], 409)
        for wrong in (None, {}, {"id": 1}, {"id": "1", "lyrics": PLAIN}, {"id": 1, "lyrics": 5}, {"id": True, "lyrics": PLAIN},
                      {"id": 1, "lyrics": "x" * (lyrics.LONGEST + 1)}, {"id": 1, "lyrics": " \n"}):
            self.assertEqual(song_edit_page.save_lyrics(self.config, wrong)[0], 400, repr(wrong)[:40])
        self.assertEqual(song_edit_page.save_lyrics(self.config, {"id": 2, "lyrics": PLAIN})[0], 404)


if __name__ == "__main__":
    unittest.main()
