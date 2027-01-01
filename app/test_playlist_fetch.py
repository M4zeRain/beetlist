from pathlib import Path

import yaml

from playlist_config import extract_playlist_id
from spotify_api import get_all_playlist_items, get_playlist

CONFIG_FILE = Path("/opt/appdata/music-sync/config/playlists.yaml")


def main() -> None:
    data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))

    for playlist in data["playlists"]:
        if not playlist.get("enabled", True):
            continue

        playlist_id = playlist.get("playlist_id") or extract_playlist_id(playlist["spotify_url"])
        meta = get_playlist(playlist_id)
        items = get_all_playlist_items(playlist_id)

        print(f"\nPlaylist: {meta['name']}")
        print(f"ID: {meta['id']}")
        print(f"Snapshot: {meta['snapshot_id']}")
        print(f"Track count: {len(items)}")
        print()

        shown = 0
        for item in items:
            track = item.get("item")
            if not track or track.get("is_local"):
                continue
            artists = ", ".join(a["name"] for a in track["artists"])
            print(f"- {artists} - {track['name']}")
            shown += 1
            if shown >= 10:
                break


if __name__ == "__main__":
    main()