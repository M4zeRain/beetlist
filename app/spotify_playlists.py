"""Read playlists from Spotify, in the form that `playlist_services` describes."""

from collections.abc import Iterator


# The module for Spotify's API needs the credentials as soon as it is loaded, so this waits until they are used.
def load_settings() -> None:
    import spotify_api  # noqa: F401


def get_playlist(playlist_id: str) -> dict:
    from spotify_api import get_playlist as fetch

    return fetch(playlist_id)


def get_all_playlist_items(playlist_id: str) -> list[dict]:
    from spotify_api import get_all_playlist_items as fetch

    return fetch(playlist_id)


def check(playlist_id: str) -> dict:
    from spotify_api import get_playlist_check

    return get_playlist_check(playlist_id)


def details(playlist_id: str) -> dict:
    playlist = get_playlist(playlist_id)
    tracks = playlist.get("tracks")
    return {**{name: playlist[name] for name in ("id", "name", "snapshot_id", "images") if name in playlist},
            "total": tracks.get("total") if isinstance(tracks, dict) else None}


def songs(playlist_id: str) -> list[dict]:
    return spotify_items_to_tracks(get_all_playlist_items(playlist_id))


def probe(playlist_id: str) -> Iterator[str]:
    from spotify_api import get_playlist_items_page, get_playlist_snapshot

    yield "snapshot"
    get_playlist_snapshot(playlist_id)
    yield "items"
    if not isinstance(get_playlist_items_page(playlist_id, limit=1).get("items"), list):
        raise ValueError("Expected a playlist items page")


def spotify_items_to_tracks(items):
    tracks = []
    for item in items:
        track = item.get("item")
        if not track or track.get("is_local"):
            continue

        album = track.get("album", {})
        release_date = album.get("release_date", "") or ""
        year = release_date[:4] if release_date else ""

        tracks.append({
            "spotify_track_id": track["id"],
            "title": track["name"],
            "artists": [a["name"] for a in track["artists"]],
            "album": album.get("name", ""),
            "isrc": (track.get("external_ids") or {}).get("isrc"),
            "duration_ms": track.get("duration_ms"),
            "date": release_date,
            "year": year,
            "track_number": track.get("track_number"),
            "disc_number": track.get("disc_number"),
        })
    return tracks
