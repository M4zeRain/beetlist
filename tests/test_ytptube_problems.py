import os
import sys
import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, patch

import requests


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import service_problems
import state_store
import ytptube_fallback as connector
from spotiflac_download import DurationMismatch


YOUTUBE = "https://www.youtube.com/watch?v=abcdefghijk"


class YTPTubeProblemTests(unittest.TestCase):
    """When failed downloads become a notice about YTPTube."""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(state_store, "STATE_DIR", self.root / "playlists"))
        self.enterContext(patch.object(connector, "DOWNLOAD_DIR", self.root))
        self.enterContext(patch.object(connector, "connection_settings", return_value=("http://ytptube.invalid", "key")))
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_YTPTUBE_URL": "http://ytptube.invalid", "BEETLIST_YTPTUBE_API_KEY_FILE": "unused"}))
        os.environ.pop("BEETLIST_YTPTUBE_REMOVE_FINISHED", None)

    def count(self):
        return service_problems.load().get("ytptube", {}).get("count", 0)

    def search(self, track, *, bandcamp=None, soundcloud=None, youtube=None, download=None):
        """Each argument is what that step returns or raises."""
        def step(result):
            return MagicMock(side_effect=result) if isinstance(result, (Exception, list)) else MagicMock(return_value=result)
        with ExitStack() as patches:
            for name, result in (("discover_bandcamp_source", bandcamp), ("discover_soundcloud_source", soundcloud),
                                 ("discover_source", youtube), ("download_from_source", download)):
                patches.enter_context(patch.object(connector, name, step(result)))
            try:
                return connector.download_discovered_fallback({"spotify_track_id": track}, [], excluded=set())
            except (OSError, ValueError, RuntimeError):
                return None

    def test_each_search_is_one_entry_in_the_log(self):
        with self.assertLogs(connector.LOG, "INFO") as logged:
            self.search("track1", bandcamp=requests.ConnectionError(), youtube=YOUTUBE, download=connector.YTPTubeHTTPError(502))
        record, = logged.records
        self.assertEqual(record.getMessage(), "track1 · Bandcamp: failed · SoundCloud: no match · YouTube: HTTP error 502")

    def test_failed_downloads_of_three_tracks_count(self):
        for number, error in enumerate((RuntimeError("job failed"), TimeoutError(), connector.YTPTubeHTTPError(502)), 1):
            self.search(f"track{number}", youtube=YOUTUBE, download=error)
            self.assertEqual(self.count(), number)

    def test_one_track_counts_once_however_often_it_fails(self):
        for _ in range(4):
            self.search("same", soundcloud=requests.ConnectionError(), youtube=YOUTUBE, download=RuntimeError())
        self.assertEqual(self.count(), 1)

    def test_a_track_delivered_later_does_not_count(self):
        # The job took longer than BeetList waits, and the next try found its file.
        for track in ("one", "two", "three"):
            self.search(track, youtube=YOUTUBE, download=TimeoutError())
            with patch.object(connector, "embedded_artwork", return_value=None):
                self.search(track, youtube=YOUTUBE, download=self.root / "track.opus")
        self.assertEqual(self.count(), 0)

    def test_no_match_says_nothing(self):
        self.search("one", youtube=requests.ConnectionError())
        self.search("two")
        self.assertEqual(self.count(), 1)

    def test_bandcamp_can_fail_by_itself(self):
        self.search("one", bandcamp=requests.ConnectionError())
        self.search("two", bandcamp="https://artist.bandcamp.com/track/title", download=RuntimeError())
        self.assertEqual(self.count(), 0)

    def test_a_delivered_file_is_no_failure_of_ytptube(self):
        for result in (DurationMismatch(180, 90), connector.YTPTubeValidationError()):
            self.search("one", youtube=YOUTUBE, download=result)
        self.search("two", soundcloud=requests.ConnectionError(), youtube=YOUTUBE, download=self.root / "missing.opus")
        self.assertEqual(self.count(), 0)

    def download(self, jobs, *, source=YOUTUBE, stage=None):
        """Let YTPTube's history show these jobs one after the other, starting with the state before the download."""
        self.sent = sent = []

        def request(_session, method, url, **kwargs):
            sent.append((method, url, kwargs.get("json")))
            if method == "DELETE" and self.delete_error:
                raise self.delete_error
            return MagicMock()
        with (
            patch.object(connector, "matching_jobs", side_effect=jobs) as matching, patch.object(connector, "queue_fallback"),
            patch.object(connector, "stage_job", side_effect=[stage or self.root / "track.opus"]),
            patch.object(connector, "request", side_effect=request),
        ):
            try:
                return connector.download_from_source({"spotify_track_id": "one"}, source)
            finally:
                self.presets = {call.args[3] for call in matching.call_args_list}

    delete_error = None
    finished = {"_id": "job-1", "status": "finished"}

    def test_only_a_new_job_shows_that_ytptube_works(self):
        service_problems.failed("ytptube", about="other")
        self.download([[self.finished]])
        self.assertEqual(self.count(), 1)
        self.download([[], [], [self.finished]])
        self.assertEqual(self.count(), 0)

    def test_the_isolated_instance_says_nothing_about_this_one(self):
        service_problems.failed("ytptube", about="other")
        with patch.dict(os.environ, {"BEETLIST_YTPTUBE_ALLOW_WEB_URLS": "1"}):
            self.download([[], [], [self.finished]], source="https://audio.example.net/track")
        self.assertEqual(self.count(), 1)

    def test_a_staged_file_leaves_ytptube_only_when_asked_to(self):
        self.download([[self.finished]])
        self.assertEqual(self.sent, [])
        with patch.dict(os.environ, {"BEETLIST_YTPTUBE_REMOVE_FINISHED": "1"}):
            self.download([[self.finished]])
            self.assertEqual(self.sent, [("DELETE", "http://ytptube.invalid/api/history/",
                                          {"type": "done", "ids": ["job-1"], "remove_file": True})])
            self.delete_error = requests.ConnectionError()
            self.assertEqual(self.download([[self.finished]]), self.root / "track.opus")
            self.delete_error = None
            with self.assertRaises(DurationMismatch):
                self.download([[self.finished]], stage=DurationMismatch(180, 90))
            self.assertEqual(self.sent, [])

    def test_the_isolated_instance_keeps_its_files(self):
        with patch.dict(os.environ, {"BEETLIST_YTPTUBE_ALLOW_WEB_URLS": "1", "BEETLIST_YTPTUBE_REMOVE_FINISHED": "1"}):
            self.download([[self.finished]], source="https://audio.example.net/track")
        self.assertEqual(self.sent, [])

    def test_an_empty_preset_name_means_the_usual_one(self):
        with patch.dict(os.environ, {"BEETLIST_YTPTUBE_PRESET": "", "BEETLIST_YTPTUBE_WEB_PRESET": "",
                                     "BEETLIST_YTPTUBE_ALLOW_WEB_URLS": "1"}):
            for source in (YOUTUBE, "https://audio.example.net/track"):
                self.download([[self.finished]], source=source)
                self.assertEqual(self.presets, {"beetlist-opus"})


if __name__ == "__main__":
    unittest.main()
