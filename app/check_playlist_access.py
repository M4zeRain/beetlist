import argparse
import logging
from pathlib import Path

from requests import HTTPError, RequestException
from yaml import YAMLError

import playlist_services
from music_services import of_playlist
from playlist_config import CONFIG_FILE, configured_playlist_id, load_enabled_playlists
from playlist_services import AskLater, SignInNeeded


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

    succeeded = True
    # The services whose other playlists need no try.
    waiting = set()
    for service in {service.key: service for service in map(of_playlist, playlists) if service.key}.values():
        try:
            playlist_services.reader(service).load_settings()
        except ValueError as error:
            LOG.error("Could not load %s settings: %s", service.name, error)
            succeeded = False
            waiting.add(service.key)
    for playlist in playlists:
        service = of_playlist(playlist)
        if service.key in waiting:
            continue
        name = playlist.get("name", "<unnamed>")
        step = "configuration"
        try:
            for step in playlist_services.reader(service).probe(configured_playlist_id(playlist)):
                pass
        except (AskLater, HTTPError) as error:
            succeeded = False
            response = getattr(error, "response", None)
            LOG.error("%s: %s check failed (%s)", name, step, "HTTP error" if response is None else f"HTTP {response.status_code}")
            if pause := playlist_services.asked_to_wait(error):
                waiting.add(service.key)
                if pause.seconds is not None:
                    LOG.error("%s rate limit. Retry-After is %s seconds.", service.name, pause.seconds)
        except (KeyError, OSError, SignInNeeded, ValueError, RequestException) as error:
            LOG.error("%s: %s check failed (%s)", name, step, type(error).__name__)
            succeeded = False
        else:
            LOG.info("%s: snapshot and items accessible", name)

    return succeeded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Check access to the enabled playlists.")
    parser.add_argument("--config", type=Path, default=CONFIG_FILE, help="Path to playlists.yaml")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    return 0 if check_access(args.config) else 1


if __name__ == "__main__":
    raise SystemExit(main())
