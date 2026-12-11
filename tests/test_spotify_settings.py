import os
import unittest
from contextlib import redirect_stdout
from io import BytesIO, StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from urllib.parse import parse_qs, urlparse

from app import spotify_auth, spotify_settings


class SpotifySettingsTests(unittest.TestCase):
    def setUp(self):
        temporary_directory = TemporaryDirectory()
        self.addCleanup(temporary_directory.cleanup)
        self.directory = Path(temporary_directory.name)
        self.env_file = self.directory / "spotify.env"
        self.secret_file = self.directory / "client-secret"

        dotenv_path = patch.object(spotify_settings, "SPOTIFY_ENV_FILE", self.env_file)
        isolated_environment = patch.dict(os.environ, {"SPOTIFY_CLIENT_ID": "fake-client-id"}, clear=True)
        for override in (dotenv_path, isolated_environment):
            override.start()
            self.addCleanup(override.stop)

    def test_existing_environment_overrides_dotenv_and_uses_default_token_path(self):
        self.env_file.write_text(
            "SPOTIFY_CLIENT_ID=dotenv-client-id\nSPOTIFY_CLIENT_SECRET=dotenv-client-secret\n",
            encoding="utf-8",
        )
        settings = spotify_settings.load_spotify_settings()

        self.assertEqual(settings.client_id, "fake-client-id")
        self.assertEqual(settings.client_secret, "dotenv-client-secret")
        self.assertEqual(settings.token_file, spotify_settings.DEFAULT_TOKEN_FILE)

    def test_mounted_secret_overrides_direct_secret_and_supports_custom_token_path(self):
        self.secret_file.write_text("mounted-secret\n", encoding="utf-8")
        token_file = self.directory / "state" / "token.json"
        os.environ.update(
            SPOTIFY_CLIENT_SECRET="direct-secret",
            SPOTIFY_CLIENT_SECRET_FILE=str(self.secret_file),
            SPOTIFY_TOKEN_FILE=str(token_file),
        )
        settings = spotify_settings.load_spotify_settings()

        self.assertEqual(settings.client_secret, "mounted-secret")
        self.assertNotIn("mounted-secret", repr(settings))
        self.assertEqual(settings.token_file, token_file)

    def test_invalid_mounted_secret_does_not_fall_back_to_direct_secret(self):
        os.environ.update(
            SPOTIFY_CLIENT_SECRET="direct-secret",
            SPOTIFY_CLIENT_SECRET_FILE=str(self.secret_file),
        )
        with self.assertRaisesRegex(ValueError, "SPOTIFY_CLIENT_SECRET_FILE.*readable"):
            spotify_settings.load_spotify_settings()

        self.secret_file.write_text("  \n", encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "SPOTIFY_CLIENT_SECRET_FILE.*contain a secret"):
            spotify_settings.load_spotify_settings()

    def test_reports_missing_credentials_by_name(self):
        with self.assertRaisesRegex(ValueError, "SPOTIFY_CLIENT_SECRET"):
            spotify_settings.load_spotify_settings()

        del os.environ["SPOTIFY_CLIENT_ID"]
        with self.assertRaisesRegex(ValueError, "SPOTIFY_CLIENT_ID"):
            spotify_settings.load_spotify_settings()

    def test_only_interactive_auth_requires_a_redirect_uri(self):
        os.environ["SPOTIFY_CLIENT_SECRET"] = "direct-secret"
        self.assertEqual(spotify_settings.load_spotify_settings().redirect_uri, "")
        with self.assertRaisesRegex(ValueError, "SPOTIFY_REDIRECT_URI"):
            spotify_settings.load_spotify_settings(require_redirect_uri=True)

        os.environ["SPOTIFY_REDIRECT_URI"] = "http://127.0.0.1:8080/callback"
        settings = spotify_settings.load_spotify_settings(require_redirect_uri=True)
        self.assertEqual(settings.redirect_uri, os.environ["SPOTIFY_REDIRECT_URI"])

    def test_oauth_bind_host_does_not_change_redirect_uri(self):
        os.environ.update(SPOTIFY_CLIENT_SECRET="direct-secret", SPOTIFY_REDIRECT_URI="http://127.0.0.1:8765/callback")
        settings = spotify_settings.load_spotify_settings(require_redirect_uri=True)
        output = StringIO()
        with patch.object(spotify_auth, "HTTPServer") as server_factory, redirect_stdout(output):
            server = server_factory.return_value.__enter__.return_value

            def authorize():
                url = next(line for line in output.getvalue().splitlines() if line.startswith("https://"))
                query = parse_qs(urlparse(url).query)
                self.assertEqual(query["redirect_uri"], [settings.redirect_uri])
                self.assertEqual(query["state"], [server.oauth_state])
                self.assertGreater(len(server.oauth_state), 30)
                server.authorization_result = "fixture-code"

            server.handle_request.side_effect = authorize
            self.assertEqual(spotify_auth.get_auth_code(settings, bind_host="0.0.0.0", open_browser=False), "fixture-code")
        server_factory.assert_called_once_with(("0.0.0.0", 8765), spotify_auth.CallbackHandler)

    def test_callback_requires_matching_oauth_state(self):
        for uri, status, result in (
            ("/callback?code=fixture-code", 400, None),
            ("/callback?code=fixture-code&state=wrong", 400, None),
            ("/callback?code=fixture-code&state=expected", 200, "fixture-code"),
            ("/callback?error=access_denied&state=expected", 200, False),
        ):
            with self.subTest(uri=uri):
                handler = spotify_auth.CallbackHandler.__new__(spotify_auth.CallbackHandler)
                handler.path = uri
                handler.server = Mock(oauth_state="expected", authorization_result=None)
                handler.wfile = BytesIO()
                for method in ("send_error", "send_response", "send_header", "end_headers"):
                    setattr(handler, method, Mock())
                handler.do_GET()
                if status == 400:
                    handler.send_error.assert_called_once()
                    self.assertEqual(handler.send_error.call_args.args[0], status)
                else:
                    handler.send_response.assert_called_once_with(status)
                self.assertEqual(handler.server.authorization_result, result)
