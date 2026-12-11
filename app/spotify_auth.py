import argparse
import base64
import secrets
import time
import urllib.parse
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer

import requests

from spotify_settings import SpotifySettings, load_spotify_settings
from state_store import _write_json

AUTH_URL = "https://accounts.spotify.com/authorize"
TOKEN_URL = "https://accounts.spotify.com/api/token"

SCOPES = [
    "playlist-read-private",
    "playlist-read-collaborative",
]


class CallbackHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        parsed = urllib.parse.urlparse(self.path)
        params = urllib.parse.parse_qs(parsed.query)

        submitted_state = params.get("state", [])
        if (parsed.path != "/callback" or len(submitted_state) != 1
                or not secrets.compare_digest(submitted_state[0].encode(), self.server.oauth_state.encode())):
            self.send_error(400, "Invalid Spotify callback")
            return
        codes = params.get("code", [])
        if len(codes) == 1 and "error" not in params:
            self.server.authorization_result = codes[0]
            message = b"Spotify authorization received. Return to the terminal."
        elif "error" in params:
            self.server.authorization_result = False
            message = b"Spotify authorization was declined. Return to the terminal."
        else:
            self.send_error(400, "Missing Spotify authorization code")
            return

        self.send_response(200)
        self.send_header("Content-Type", "text/plain")
        self.end_headers()
        self.wfile.write(message)

    def log_message(self, *args):
        return


def get_auth_code(settings: SpotifySettings, *, bind_host: str | None = None, open_browser: bool = True) -> str:
    state = secrets.token_urlsafe(32)
    parsed = urllib.parse.urlparse(settings.redirect_uri)
    query = urllib.parse.urlencode({
        "client_id": settings.client_id,
        "response_type": "code",
        "redirect_uri": settings.redirect_uri,
        "scope": " ".join(SCOPES),
        "state": state,
    })

    url = f"{AUTH_URL}?{query}"
    with HTTPServer((bind_host or parsed.hostname, parsed.port), CallbackHandler) as server:
        server.oauth_state = state
        server.authorization_result = None
        print(f"\nOpen this URL in your browser:\n\n{url}\n", flush=True)
        if open_browser:
            try:
                webbrowser.open(url)
            except (OSError, webbrowser.Error):
                pass
        while server.authorization_result is None:
            server.handle_request()
        if server.authorization_result is False:
            raise SystemExit("Spotify authorization was declined.")
        return server.authorization_result


def exchange_code(settings: SpotifySettings, code: str) -> dict:
    basic = base64.b64encode(f"{settings.client_id}:{settings.client_secret}".encode()).decode()

    response = requests.post(
        TOKEN_URL,
        headers={
            "Authorization": f"Basic {basic}",
            "Content-Type": "application/x-www-form-urlencoded",
        },
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": settings.redirect_uri,
        },
        timeout=20,
    )

    response.raise_for_status()
    data = response.json()
    data["obtained_at"] = int(time.time())
    return data


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="Authorize BeetList to read Spotify playlists.")
    parser.add_argument("--bind-host", help="Callback listener address. Defaults to the redirect URI host.")
    parser.add_argument("--no-browser", action="store_true", help="Print the authorization URL without opening a browser.")
    args = parser.parse_args(argv)
    settings = load_spotify_settings(require_redirect_uri=True)
    code = get_auth_code(settings, bind_host=args.bind_host, open_browser=not args.no_browser)
    _write_json(settings.token_file, exchange_code(settings, code))
    print(f"\nSaved token to {settings.token_file}\n")


if __name__ == "__main__":
    main()
