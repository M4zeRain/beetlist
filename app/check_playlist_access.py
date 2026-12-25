import argparse
import logging
from pathlib import Path

from requests import HTTPError, RequestException
from yaml import YAMLError

from playlist_config import CONFIG_FILE, configured_playlist_id, load_enabled_playlists


LOG = logging.getLogger(__name__)


def check_access(config_file: Path) -> bool:
    try:
        playlists = load_enabled_playlists(config_file)
    except (OSError, ValueError, YAMLError) as error:
        LOG.error("Could not load playlist configuration (%s)", type(error).__name__)
        return False

    if not playlists:
        LOG.error("No enabled playlists to check")
        return False

    try:
        from spotify_api import SignInNeeded, get_playlist_items_page, get_playlist_snapshot
    except ValueError as error:
        LOG.error("Could not load Spotify settings: %s", error)
        return False

    succeeded = True
    for playlist in playlists:
        name = playlist.get("name", "<unnamed>")
        step = "configuration"
        try:
            playlist_id = configured_playlist_id(playlist)
            step = "snapshot"
            get_playlist_snapshot(playlist_id)
            step = "items"
            page = get_playlist_items_page(playlist_id, limit=1)
            if not isinstance(page.get("items"), list):
                raise ValueError("Expected a playlist items page")
        except HTTPError as error:
            response = error.response
            if response is None:
                LOG.error("%s: %s check failed (HTTP error)", name, step)
            else:
                LOG.error("%s: %s check failed (HTTP %s)", name, step, response.status_code)
                if response.status_code == 429:
                    retry_after = response.headers.get("Retry-After", "")
                    if retry_after.isascii() and retry_after.isdecimal():
                        LOG.error("Spotify rate limit. Retry-After is %s seconds.", retry_after)
                    return False
            succeeded = False
        except (KeyError, OSError, SignInNeeded, ValueError, RequestException) as error:
            LOG.error("%s: %s check failed (%s)", name, step, type(error).__name__)
            succeeded = False
        else:
            LOG.info("%s: snapshot and items accessible", name)

    return succeeded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check Spotify access for enabled playlists.")
    parser.add_argument("--config", type=Path, default=CONFIG_FILE, help="Path to playlists.yaml")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return 0 if check_access(args.config) else 1


if __name__ == "__main__":
    raise SystemExit(main())
