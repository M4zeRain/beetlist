import json
import os
import unittest
from io import BytesIO
from unittest.mock import patch

from own_music_case import FIRST, write_song
from song_edit_case import EditCase
from test_own_music_intake import picture

import song_deletion
import song_edit_page
import song_edit_worker
import song_edits
import song_search
import state_store
import track_files
import track_manager


class PageTests(EditCase):
    def setUp(self):
        super().setUp()
        self.song = self.library_song(1, "Artist/Song 1.flac", album="Album", track=3, year=1999, genres=["Rock"])
        self.publish()

    def publish(self):
        track_files.publish_track_files(self.config)

    def details(self, *ids):
        code, data = song_edit_page.edit_response(self.config, list(map(str, ids)))
        self.assertEqual(code, 200)
        return data["songs"]

    def save(self, songs, **options):
        return song_edit_page.save_edits(self.config, {"songs": songs, **options})

    def test_the_form_shows_what_the_file_has(self):
        [song] = self.details(1)
        self.assertEqual(song, {"id": 1, "restorable": False, "renamed": False, "reason": None, "failed": None, "name": "Artist/Song 1.flac", "song": "Song 1", "title": "Song 1",
                                "artist": "Artist", "album": "Album", "albumartist": None, "genre": "Rock", "track": 3, "disc": None, "year": 1999,
                                "cover_url": None, "spotify": None, "length": song["length"]})
        self.assertGreater(song["length"], 0)

    def test_what_spotify_says_about_a_playlist_track(self):
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: self.song})
        state = state_store.load_playlist_state("road")
        state["resolved"][0].update(title="On Spotify", artists=["One", "Two"], year="2003", track_number=7, disc_number=1)
        state_store.save_playlist_state("road", state)
        self.assertEqual(self.details(1)[0]["spotify"], {"title": "On Spotify", "artist": "One, Two", "album": "Album", "year": 2003, "track": 7, "disc": 1,
                                                         "service": "Spotify", "link": f"https://open.spotify.com/track/{FIRST}"})
        self.assertEqual(song_search.linked_song(self.details(1)[0]["spotify"]["link"]), ("spotify", FIRST))

    def test_a_change_from_the_form_to_the_file_and_back(self):
        code, uploaded = song_edit_page.receive_cover(BytesIO(data := picture()), len(data))
        self.assertEqual(code, 200)
        self.assertEqual(self.save({"1": {"title": "Better"}}, cover=uploaded["cover"]), (200, {"done": 1, "skipped": {}}))
        self.assertEqual((self.details(1)[0]["reason"], self.save({"1": {"title": "Best"}})), ("editing", (200, {"done": 0, "skipped": {1: "editing"}})))
        self.assertEqual(song_edit_worker.process_edits(self.config), 1)
        [song] = self.details(1)
        self.assertEqual((song["title"], song["reason"], song["restorable"], bool(song["cover_url"])), ("Better", None, True, True))
        self.assertEqual(self.save({"1": {}}, restore=True), (200, {"done": 1, "skipped": {}}))
        song_edit_worker.process_edits(self.config)
        [song] = self.details(1)
        self.assertEqual((song["title"], song["restorable"], song["cover_url"]), ("Song 1", False, None))
        self.assertEqual(self.save({"1": {}}, restore=True), (200, {"done": 0, "skipped": {1: "nothing"}}))

    def test_a_song_that_has_to_wait_does_not_stop_the_others(self):
        self.library_song(2, "Second.flac")
        self.library_song(3, "Third.flac")
        song_deletion.request_deletion(3, state_store.load_library_songs()[3], permanent=False)
        self.library_song(4, "Fourth.flac")
        with patch.object(song_edit_page, "files_in_review", return_value={self.song}):
            self.assertEqual([song["reason"] for song in self.details(1, 2, 3)], ["review", "unread", "deleting"])
            self.publish()
            self.assertEqual(self.save({str(number): {"album": "New"} for number in (1, 2, 3, 4, 9)}),
                             (200, {"done": 2, "skipped": {1: "review", 3: "deleting", 9: "gone"}}))
        self.assertEqual(list(song_edits.saved_requests()), [2, 4])

    def test_only_a_renamed_file(self):
        self.assertEqual(self.save({"1": {}}, rename=True), (200, {"done": 1, "skipped": {}}))

    def test_refused_requests(self):
        for body in (None, [], {}, {"songs": {}}, {"songs": {"1": {}}}, {"songs": {"x": {"title": "a"}}}, {"songs": {"1": {"title": ""}}},
                     {"songs": {"1": {"artist": "  "}}}, {"songs": {"1": {"title": "a\0"}}}, {"songs": {"1": {"year": 10000}}}, {"songs": {"1": {"year": True}}},
                     {"songs": {"1": {"title": "a"}}, "rename": 1}, {"songs": {"1": {"title": "a"}}, "restore": True}, {"songs": {"1": {}}, "cover": 5},
                     {"songs": {str(number): {"title": "a"} for number in range(101)}}):
            with self.subTest(body):
                self.assertEqual(song_edit_page.save_edits(self.config, body)[0], 400)
        for cover in ("0" * 64, "../../x", "."):
            self.assertEqual(self.save({"1": {}}, cover=cover)[0], 409)
        self.assertEqual(song_edits.saved_requests(), {})
        for ids in ([""], ["x"], ["-1"], ["1"] * 101):
            self.assertEqual(song_edit_page.edit_response(self.config, ids)[0], 400)

    def test_refused_covers(self):
        for data, length in ((b"text", 4), (b"", 0), (picture(), 5 * 1024 * 1024 + 1), (picture(), 10 ** 6)):
            self.assertEqual(song_edit_page.receive_cover(BytesIO(data), length)[0], 400)
        self.assertEqual(list(self.requests.iterdir()), [])

    def test_covers_that_the_monitor_would_refuse(self):
        for data in (picture(size=(4001, 10)), picture() + bytes(5 * 1024 * 1024)):
            code, answer = song_edit_page.receive_cover(BytesIO(data), len(data))
            self.assertEqual((code, "4000" in answer["error"]), (400, True))

    def test_a_song_cannot_be_deleted_during_a_change(self):
        with patch.object(track_manager.song_deletion, "snapshot_request_file", song_edits.snapshot_request_file):
            [row], *_ = track_manager.track_rows(track_manager.Library(self.config))
            self.assertIn("delete", row["actions"])
            self.ask(1, title="Better")
            [row], *_ = track_manager.track_rows(track_manager.Library(self.config))
        self.assertEqual((row["edit"], {"delete", "edit"} & row["actions"]), ("editing", set()))

    def test_a_dashboard_that_cannot_ask_the_monitor(self):
        with patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": ""}):
            self.assertEqual((song_edit_page.edit_response(self.config, ["1"])[0], self.save({"1": {"title": "a"}})[0],
                              song_edit_page.receive_cover(BytesIO(b"x"), 1)[0], song_edit_page.file_state(self.config, "Artist/Song 1.flac")), (503, 503, 503, None))
            self.assertNotIn("edit", self.row()["actions"])

    def test_file_details_know_the_song(self):
        self.assertEqual(song_edit_page.file_state(self.config, "Artist/Song 1.flac"), {"id": 1, "restorable": False, "renamed": False, "reason": None, "failed": None})
        self.assertIsNone(song_edit_page.file_state(self.config, "Other.flac"))

    def row(self):
        code, page = track_manager.manager_response(self.config, {})
        self.assertEqual(code, 200)
        return page["tracks"][0]

    def test_the_track_list_follows_a_change(self):
        self.assertEqual((self.row()["song_id"], "edit" in self.row()["actions"], "edit" in self.row()), (1, True, False))
        self.save({"1": {"title": "Better"}})
        self.assertEqual((self.row()["edit"], "edit" in self.row()["actions"]), ("editing", False))
        with patch.object(song_edit_worker, "sound", side_effect=["a", "b"]), self.assertLogs(song_edit_worker.LOG, "WARNING"):
            song_edit_worker.process_edits(self.config)
        self.assertEqual((self.row()["edit"], "edit" in self.row()["actions"], self.details(1)[0]["failed"]), ("sound", True, "sound"))
        code, page = track_manager.manager_response(self.config, {"ids_only": "1"})
        self.assertEqual((page["songs"], "edit" in page["actions"][self.row()["id"]]), ({self.row()["id"]: 1}, True))
        self.save({"1": {"title": "Better"}})
        song_edit_worker.process_edits(self.config)
        self.assertNotIn("edit", self.row())
        self.assertEqual(self.row()["title"], "Better")

    def test_a_request_for_an_earlier_song_with_this_number_is_not_shown(self):
        self.save({"1": {"title": "Better"}})
        file = song_edits.request_file(1)
        file.write_text(json.dumps({**json.loads(file.read_text()), "path": str(write_song(self.media / "Old.flac"))}))
        self.assertEqual((self.details(1)[0]["reason"], "edit" in self.row()), (None, False))


if __name__ == "__main__":
    unittest.main()
