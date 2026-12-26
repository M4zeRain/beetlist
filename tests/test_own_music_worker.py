import os
import unittest
from io import BytesIO
from unittest.mock import patch

from own_music_case import FIRST, SECOND, write_song
from test_own_music_prepare import PrepareCase

import own_music
import own_music_prepare
import own_music_upload
import own_music_worker
import state_store


class WorkerTests(PrepareCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.dict(own_music_worker.resting, clear=True))

    def test_an_upload_becomes_an_import_that_is_compared(self):
        path = str(write_song(self.media / "other.flac", title="Other", artist="Someone"))
        self.playlist((SECOND, "Other"))
        state = state_store.load_playlist_state("road")
        state_store.save_playlist_state("road", {**state, "resolved": [{**state["tracks"][0], "path": path}], "missing": []})
        data = write_song(self.root / "source/x.flac", title="Song", artist="Artist").read_bytes()
        upload = own_music_upload.start([{"name": "Song.flac", "size": len(data), "modified": 1}], {"track": SECOND})
        own_music_upload.receive(upload["id"], 1, 0, BytesIO(data), len(data))
        own_music_upload.finish(upload["id"])
        while own_music_worker.step(self.scanner, self.config):
            pass
        [record] = own_music.load_imports()
        self.assertEqual((record["status"], record["goal"]), ("waiting", {"track": SECOND}))
        # The file of the wanted track is compared, though its names don't fit.
        self.assertEqual(record["songs"][0]["current_file"], path)

    def test_a_problem_with_links_doesnt_stop_the_imports(self):
        with patch.object(own_music_worker.own_music_fetch, "start", side_effect=OSError(28, "full")), \
                patch.object(own_music_worker.threading, "Thread") as thread:
            self.assertIs(own_music_worker.start(self.config), thread.return_value)
        thread.return_value.start.assert_called_once()

    def test_without_the_folder_nothing_starts(self):
        with patch.dict(os.environ):
            del os.environ["BEETLIST_OWN_MUSIC_DIR"]
            self.assertIsNone(own_music_worker.start(self.config))

    def test_a_folder_that_cannot_be_written_does_not_stop_the_monitor(self):
        with patch.object(own_music, "create_folders", side_effect=PermissionError(13, "Permission denied")), \
                self.assertLogs(own_music_worker.LOG, "WARNING"):
            self.assertIsNone(own_music_worker.start(self.config))

    def test_the_same_audio_in_the_library_is_noticed(self):
        self.playlist((FIRST, "Song 1"))
        copy = write_song(self.media / "copy.flac", title="Song 1", artist="Artist")
        state = state_store.load_playlist_state("road")
        track = {**state["tracks"][0], "path": str(copy)}
        state_store.save_playlist_state("road", {**state, "resolved": [track], "missing": []})
        self.album()
        [record] = self.scan()
        self.assertTrue(own_music_worker.compare_next(self.config))
        [first, second] = own_music.load_imports()[0]["songs"]
        self.assertEqual((first["same_audio"], second["same_audio"]), ([str(copy)], []))
        self.assertFalse(own_music_worker.compare_next(self.config))

    def test_new_names_are_compared_again(self):
        self.album()
        [record] = self.scan()
        own_music_worker.compare_next(self.config)
        record = self.ask(record, "tags", songs={"1": {"title": "Other"}})
        self.assertTrue(own_music_worker.compare_next(self.config))

    def test_requests_are_handled_between_two_imports(self):
        for number in range(3):
            self.album(f"Album {number}")
        self.scanner.scan()
        self.clock += 61
        self.assertTrue(own_music_worker.step(self.scanner, self.config))
        [record] = own_music.load_imports()
        own_music_prepare.request_action(record["key"], {"action": "remove"})
        own_music_worker.step(self.scanner, self.config)
        self.assertFalse((self.inbox / record["source"]).exists())

    def test_one_failing_part_does_not_stop_the_others(self):
        self.album()
        with patch.object(own_music_prepare, "process_requests", side_effect=OSError("broken")), \
                self.assertLogs(own_music_worker.LOG, "ERROR"):
            self.scanner.scan()
            self.clock += 61
            own_music_worker.step(self.scanner, self.config)
        self.assertEqual(len(own_music.load_imports()), 1)

    def test_a_failing_part_rests_before_it_tries_again(self):
        with patch.object(own_music_prepare, "finish_next", side_effect=OSError("read-only")) as finish, \
                patch.object(own_music_worker, "monotonic", side_effect=lambda: self.clock), self.assertLogs(own_music_worker.LOG, "ERROR"):
            own_music_worker.step(self.scanner, self.config)
            own_music_worker.step(self.scanner, self.config)
            self.assertEqual(finish.call_count, 1)
            self.clock += own_music_worker.REST
            own_music_worker.step(self.scanner, self.config)
            self.assertEqual(finish.call_count, 2)


if __name__ == "__main__":
    unittest.main()
