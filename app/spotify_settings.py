import os
from dataclasses import dataclass, field
from pathlib import Path

from dotenv import load_dotenv


SPOTIFY_ENV_FILE = Path("/opt/appdata/music-sync/config/spotify.env")
DEFAULT_TOKEN_FILE = Path("/opt/appdata/music-sync/state/spotify_token.json")


@dataclass(frozen=True)
class SpotifySettings:
    client_id: str
    client_secret: str = field(repr=False)
    redirect_uri: str
    token_file: Path


def _required_setting(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        raise ValueError(f"{name} must be set")
    return value


def load_spotify_settings(*, require_redirect_uri: bool = False) -> SpotifySettings:
    load_dotenv(SPOTIFY_ENV_FILE)

    client_id = _required_setting("SPOTIFY_CLIENT_ID")
    secret_file = os.environ.get("SPOTIFY_CLIENT_SECRET_FILE")
    if secret_file:
        try:
            client_secret = Path(secret_file).read_text(encoding="utf-8").strip()
        except (OSError, UnicodeError):
            raise ValueError("SPOTIFY_CLIENT_SECRET_FILE must name a readable UTF-8 file") from None
        if not client_secret:
            raise ValueError("SPOTIFY_CLIENT_SECRET_FILE must contain a secret")
    else:
        client_secret = _required_setting("SPOTIFY_CLIENT_SECRET")

    redirect_uri = os.environ.get("SPOTIFY_REDIRECT_URI", "")
    if require_redirect_uri and not redirect_uri:
        raise ValueError("SPOTIFY_REDIRECT_URI must be set")

    token_file = os.environ.get("SPOTIFY_TOKEN_FILE")
    return SpotifySettings(
        client_id=client_id,
        client_secret=client_secret,
        redirect_uri=redirect_uri,
        token_file=Path(token_file) if token_file else DEFAULT_TOKEN_FILE,
    )
