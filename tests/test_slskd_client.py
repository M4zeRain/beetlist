import importlib
import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import uuid4

from fake_slskd import KEY, FakeSlskd


APP_DIR = Path(__file__).resolve().parents[1] / "app"
PICK = {"username": "peer/one", "filename": "Artist\\Track.flac", "size": 1234}


class SlskdClientTests(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.client = importlib.import_module("slskd_client")
        self.fake = self.enterContext(FakeSlskd(Path(self.enterContext(TemporaryDirectory()))))
        self.enterContext(patch.dict(os.environ, self.fake.environment()))
        self.search, self.batch = str(uuid4()), str(uuid4())

    def test_needs_all_three_settings(self):
        self.assertTrue(self.client.configured())
        for name in self.fake.environment():
            with self.subTest(name=name), patch.dict(os.environ, {name: ""}):
                self.assertFalse(self.client.configured())

    def test_a_search_uses_our_id_and_is_removed(self):
        self.client.start_search(self.search, "artist track")
        self.assertEqual(self.fake.bodies, [{"id": self.search, "searchText": "artist track"}])
        self.fake.search_running = True
        self.assertIsNone(self.client.search_results(self.search))
        self.fake.search_running = False
        self.fake.responses = [{"username": "peer"}]
        self.assertEqual(self.client.search_results(self.search), [{"username": "peer"}])
        self.client.delete_search(self.search)
        self.client.delete_search(self.search)
        self.assertEqual(self.fake.searches, {})
        with self.assertRaises(KeyError):
            self.client.search_results(self.search)

    def test_only_a_finished_search_can_stay(self):
        for state, kept in (("Completed, TimedOut", True), ("Completed, Errored", False), ("InProgress", False)):
            self.fake.searches = {self.search: {"id": self.search, "searchText": "text", "state": state}}
            self.client.delete_search(self.search, keep_finished=True)
            self.assertEqual(self.search in self.fake.searches, kept, state)
        self.client.delete_search(self.search, keep_finished=True)

    def test_a_download_uses_our_id_and_folder_and_is_removed(self):
        self.client.request_download(self.batch, PICK, "attempt-1")
        self.assertEqual(self.fake.bodies, [{
            "id": self.batch, "username": "peer/one", "files": [{"filename": "Artist\\Track.flac", "size": 1234}],
            "options": {"destination": "beetlist/attempt-1"},
        }])
        self.fake.progress(600)
        transfer = self.client.transfer(self.batch)
        self.assertEqual((transfer["state"], transfer["bytes"]), ("InProgress", 600))
        saved = self.fake.current()["transfers"][0]
        self.client.end_transfer(transfer["username"], transfer["id"], keep=True)
        self.assertEqual((saved["state"], saved["removed"]), ("Completed, Cancelled", False))
        self.client.end_transfer(transfer["username"], transfer["id"], keep=False)
        self.assertIsNone(self.client.transfer(self.batch))
        self.assertEqual((saved["state"], saved["removed"]), ("Completed, Cancelled", True))
        self.client.end_transfer("peer", "unknown", keep=False)
        self.assertIsNone(self.client.transfer(str(uuid4())))

    def test_the_destination_folder_can_be_changed(self):
        with patch.dict(os.environ, {"BEETLIST_SLSKD_DESTINATION": "music/upgrades/"}):
            self.client.request_download(self.batch, PICK, "attempt-1")
        self.assertEqual(self.fake.bodies[0]["options"], {"destination": "music/upgrades/attempt-1"})

    def test_busy_or_logged_out_is_temporary(self):
        for code in (401, 403, 409, 429, 500, 503):
            self.fake.status_for = {("POST", "/searches"): code}
            with self.subTest(code=code), self.assertRaises(self.client.SlskdUnavailable):
                self.client.start_search(self.search, "text")
        with patch.dict(os.environ, {"BEETLIST_SLSKD_URL": "http://127.0.0.1:9"}):
            with self.assertRaises(self.client.SlskdUnavailable):
                self.client.start_search(self.search, "text")
            with self.assertRaises(self.client.SlskdUnavailable):
                self.client.request_download(self.batch, PICK, "attempt-1")

    def test_a_missing_key_file_or_bad_address_is_temporary(self):
        for name, value in (("BEETLIST_SLSKD_API_KEY_FILE", "/nonexistent"), ("BEETLIST_SLSKD_URL", "gluetun:5030")):
            with self.subTest(name=name), patch.dict(os.environ, {name: value}):
                with self.assertRaises(self.client.SlskdUnavailable):
                    self.client.start_search(self.search, "text")

    def test_offline_or_refusing_peer_is_the_peers_problem(self):
        self.fake.offline = {"peer/one"}
        with self.assertRaises(self.client.PeerUnavailable):
            self.client.request_download(self.batch, PICK, "attempt-1")
        self.fake.offline, self.fake.refusing = set(), {"peer/one"}
        with self.assertRaises(self.client.PeerUnavailable):
            self.client.request_download(self.batch, PICK, "attempt-1")

    def test_a_peer_that_cannot_be_reached_is_the_peers_problem_only_while_logged_in(self):
        self.fake.unreachable = {"peer/one"}
        with self.assertRaises(self.client.PeerUnavailable):
            self.client.request_download(self.batch, PICK, "attempt-1")
        self.fake.logged_in = False
        with self.assertRaises(self.client.SlskdUnavailable):
            self.client.request_download(str(uuid4()), PICK, "attempt-1")

    def test_a_failed_search_is_not_an_empty_result(self):
        self.fake.logged_in = False
        with self.assertRaises(self.client.SlskdUnavailable):
            self.client.start_search(self.search, "text")
        with self.assertRaises(self.client.SearchFailed):
            self.client.search_results(self.search)

    def test_a_repeated_batch_id_counts_as_requested(self):
        self.client.request_download(self.batch, PICK, "attempt-1")
        self.client.request_download(self.batch, PICK, "attempt-1")
        self.assertEqual(len(self.fake.batches), 1)

    def test_a_peer_that_answers_slowly_does_not_hold_up_the_request(self):
        self.fake.slow = {"peer/one"}
        with patch.object(self.client, "TIMEOUT", (1, 0.1)):
            self.client.request_download(self.batch, PICK, "attempt-1")
        self.assertEqual(self.client.transfer(self.batch)["state"], "Queued, Remotely")

    def test_the_key_never_appears_in_errors_and_redirects_are_refused(self):
        self.fake.status_for = {("POST", "/searches"): 302}
        with self.assertRaises(self.client.SlskdUnavailable) as caught:
            self.client.start_search(self.search, "text")
        self.assertNotIn(KEY, str(caught.exception))
        self.assertEqual(len(self.fake.requests), 1)


if __name__ == "__main__":
    unittest.main()
