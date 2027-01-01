import importlib
import os
import sys
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, call, patch

from requests import HTTPError, Response

from music_service_case import with_made_up_service


APP_DIR = Path(__file__).resolve().parents[1] / "app"


def http_error(status: int) -> HTTPError:
    response = Response()
    response.status_code = status
    if status == 429:
        response.headers["Retry-After"] = "23"
    return HTTPError(response=response)


class PlaylistAccessTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)

        with patch.object(sys, "path", [str(APP_DIR), *sys.path]):
            self.probe = importlib.import_module("check_playlist_access")
            settings = importlib.import_module("spotify_settings")
            with patch.dict(os.environ, {
                "SPOTIFY_CLIENT_ID": "fixture",
                "SPOTIFY_CLIENT_SECRET": "fake-secret",
            }, clear=True):
                with patch.object(settings, "SPOTIFY_ENV_FILE", root / "unused.env"):
                    self.spotify = importlib.import_module("spotify_api")

        self.config = root / "playlists.yaml"
        self.config.write_text(
            """playlists:
  - name: First
    playlist_id: first
  - name: Disabled
    playlist_id: disabled
    enabled: false
  - name: Second
    spotify_url: https://open.spotify.com/playlist/second
""",
            encoding="utf-8",
        )

    def test_checks_snapshot_and_one_page_for_each_enabled_playlist(self):
        with patch.object(self.spotify, "get_playlist_snapshot") as snapshot:
            with patch.object(self.spotify, "get_playlist_items_page", return_value={"items": []}) as page:
                with self.assertLogs(self.probe.LOG, "INFO"):
                    self.assertTrue(self.probe.check_access(self.config))

        self.assertEqual(snapshot.call_args_list, [call("first"), call("second")])
        self.assertEqual(page.call_args_list, [call("first", limit=1), call("second", limit=1)])

    def test_reports_items_permission_failure_and_checks_other_playlists(self):
        with patch.object(self.spotify, "get_playlist_snapshot"):
            with patch.object(self.spotify, "get_playlist_items_page") as page:
                page.side_effect = [http_error(403), {"items": []}]
                with self.assertLogs(self.probe.LOG, "INFO") as logs:
                    self.assertFalse(self.probe.check_access(self.config))

        self.assertIn("First: items check failed (HTTP 403)", logs.output[0])
        self.assertIn("Second: snapshot and items accessible", logs.output[1])

    def test_rate_limit_stops_before_checking_another_playlist(self):
        with patch.object(self.spotify, "get_playlist_snapshot", side_effect=http_error(429)) as snapshot:
            with patch.object(self.spotify, "get_playlist_items_page") as page:
                with self.assertLogs(self.probe.LOG, "ERROR") as logs:
                    self.assertFalse(self.probe.check_access(self.config))

        snapshot.assert_called_once_with("first")
        page.assert_not_called()
        self.assertIn("Retry-After is 23 seconds", logs.output[-1])

    def test_a_service_that_is_not_set_up_does_not_hide_the_others(self):
        with_made_up_service(self, {"load_settings": Mock(side_effect=ValueError("No sign-in"))})
        self.config.write_text("playlists: [{name: Tunes, playlist_id: a, service: tunes}, {name: First, playlist_id: first}]")
        with patch.object(self.spotify, "get_playlist_snapshot"), patch.object(self.spotify, "get_playlist_items_page", return_value={"items": []}):
            with self.assertLogs(self.probe.LOG, "INFO") as logs:
                self.assertFalse(self.probe.check_access(self.config))
        self.assertEqual([line.split(":", 2)[2] for line in logs.output],
                         ["Could not load Made-up Tunes settings: No sign-in", "First: snapshot and items accessible"])

    def test_spotify_request_count_includes_429_and_skips_failed_token_lookup(self):
        state_store = importlib.import_module("state_store")
        ok = Response()
        ok.status_code = 200
        ok._content = b'{"snapshot_id":"fixture"}'
        limited = http_error(429).response
        with (
            patch.object(state_store, "STATE_DIR", self.config.parent / "usage"),
            patch.object(self.spotify.time, "time", return_value=100000),
            patch.object(self.spotify, "get_valid_access_token", return_value="fixture") as token,
            patch.object(self.spotify.requests, "get", side_effect=[ok, limited, ok, ok]) as get,
        ):
            self.assertEqual(self.spotify.get_playlist_snapshot("first"), "fixture")
            with self.assertRaises(HTTPError) as error:
                self.spotify.get_playlist_snapshot("first")
            self.assertEqual(error.exception.response.status_code, 429)
            self.spotify.get_playlist_items_page("second", limit=1)
            self.spotify.spotify_get(self.spotify.API_BASE + "/me")
            token.side_effect = ValueError("fixture token error")
            with self.assertRaises(ValueError):
                self.spotify.get_playlist_snapshot("first")
            self.assertEqual(get.call_count, 4)
            self.assertEqual(state_store.load_spotify_request_usage(100000), {
                "count": 4, "started_at": 100000,
                "playlist_tracking_started_at": 100000, "by_playlist": {"first": 2, "second": 1},
            })

    def token_request(self, status: int):
        response = Response()
        response.status_code = status
        response._content = b'{"access_token":"new"}'
        return patch.object(self.spotify.requests, "post", return_value=response)

    def saved_token(self, text: str | None):
        file = self.config.parent / "token.json"
        if text is not None:
            file.write_text(text)
        return patch.object(self.spotify, "SETTINGS", replace(self.spotify.SETTINGS, token_file=file))

    def test_a_refused_or_missing_sign_in_is_told_apart_from_an_outage(self):
        for saved in (None, "{}", '{"access_token":"old"}', '{"refresh_token":""}'):
            with self.subTest(saved=saved), self.saved_token(saved), self.token_request(200) as post:
                with self.assertRaises(self.spotify.SignInNeeded):
                    self.spotify.get_valid_access_token()
                post.assert_not_called()
        for status in (400, 401):
            with self.subTest(status=status), self.saved_token('{"refresh_token":"fake"}'), self.token_request(status):
                with self.assertRaises(self.spotify.SignInNeeded) as error:
                    self.spotify.get_valid_access_token()
                self.assertNotIn("fake", str(error.exception))
        for status in (429, 500, 503):
            with self.subTest(status=status), self.saved_token('{"refresh_token":"fake"}'), self.token_request(status):
                with self.assertRaises(HTTPError):
                    self.spotify.get_valid_access_token()
        with self.saved_token('{"refresh_token":"fake"}'), self.token_request(200):
            self.assertEqual(self.spotify.get_valid_access_token(), "new")

    def test_the_access_check_reports_a_refused_sign_in(self):
        with patch.object(self.spotify, "get_playlist_snapshot", side_effect=self.spotify.SignInNeeded("Sign in again.")):
            with self.assertLogs(self.probe.LOG, "ERROR") as logs:
                self.assertFalse(self.probe.check_access(self.config))
        self.assertIn("First: snapshot check failed (SignInNeeded)", logs.output[0])

    def test_full_sync_paginates_with_the_supported_page_size(self):
        pages = [
            {"items": ["first-page"], "next": "next-page"},
            {"items": ["last-page"], "next": None},
        ]
        with patch.object(self.spotify, "spotify_get", side_effect=pages) as get:
            self.assertEqual(self.spotify.get_all_playlist_items("first"), ["first-page", "last-page"])

        self.assertEqual(
            [(request.kwargs["params"]["offset"], request.kwargs["params"]["limit"])
             for request in get.call_args_list],
            [(0, 50), (50, 50)],
        )
