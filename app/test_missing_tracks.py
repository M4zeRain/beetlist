from pathlib import Path

import yaml

from beets_query import build_library_index, find_track
from playlist_config import extract_playlist_id
from spotify_api import get_all_playlist_items, get_playlist
from state_store import load_playlist_state, save_playlist_state

CONFIG_FILE = Path("/opt/appdata/music-sync/config/playlists.yaml")


def spotify_items_to_tracks(items):
    tracks = []
    for item in items:
        track = item.get("item")
        if not track or track.get("is_local"):
            continue

        tracks.append({
            "spotify_track_id": track["id"],
            "title": track["name"],
            "artists": [a["name"] for a in track["artists"]],
            "album": track["album"]["name"],
            "isrc": (track.get("external_ids") or {}).get("isrc"),
        })
    return tracks


def main() -> None:
    data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))

    for playlist in data["playlists"]:
        if not playlist.get("enabled", True):
            continue

        playlist_id = playlist.get("playlist_id") or extract_playlist_id(playlist["spotify_url"])
        meta = get_playlist(playlist_id)

        old_state = load_playlist_state(playlist_id)
        old_snapshot = old_state["snapshot_id"] if old_state else None

        print(f"\nPlaylist: {meta['name']}")
        print(f"Snapshot: {meta['snapshot_id']}")
        print(f"Previous snapshot: {old_snapshot}")

        cached_tracks = old_state.get("tracks") if old_state else None

        if old_state is None or old_snapshot != meta["snapshot_id"] or not cached_tracks:
            items = get_all_playlist_items(playlist_id)
            playlist_tracks = spotify_items_to_tracks(items)
            print(f"Playlist changed, not cached yet, or cache incomplete. Loaded {len(playlist_tracks)} tracks from Spotify.")
        else:
            playlist_tracks = cached_tracks
            print(f"Playlist unchanged. Using {len(playlist_tracks)} cached tracks from state.")
        
        library_index = build_library_index()

        resolved = []
        missing = []

        for track in playlist_tracks:
            primary_artist = track["artists"][0]
            title = track["title"]

            matches = find_track(library_index, primary_artist, title, track["album"], track.get("isrc"))

            if matches:
                resolved.append({
                    **track,
                    "path": matches[0]["path"],
                })
            else:
                missing.append(track)

        print(f"Resolved in beets: {len(resolved)}")
        print(f"Missing: {len(missing)}")

        for track in missing[:10]:
            print(f"  MISSING: {', '.join(track['artists'])} - {track['title']}")

        save_playlist_state(playlist_id, {
            "playlist_id": meta["id"],
            "name": meta["name"],
            "snapshot_id": meta["snapshot_id"],
            "tracks": playlist_tracks,
            "resolved": resolved,
            "missing": missing,
        })


if __name__ == "__main__":
    main()