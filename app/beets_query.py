import os
import subprocess
from pathlib import Path
from typing import Any

from own_music import IMPORT_PREFIX, files_in_doubt
from runtime_paths import BEET_CMD, MEDIA_DIR
from track_ids import read_ids, split_ids

DELIM = "\t"
# Tracks for which the user chose to keep another file. Beets saves this with the song.
DECLINED = "own_music_declined"


def normalize(value: str | None) -> str:
    if not value:
        return ""
    return " ".join(str(value).casefold().strip().split())


def read_extra_ids_from_file(path: str | Path) -> dict[str, str]:
    track_ids, isrc = read_ids(path)
    return {"spotify_track_id": track_ids[0] if track_ids else "", "isrc": isrc}


def _excluded_paths() -> set[Path]:
    exclusion_file = os.environ.get("BEETLIST_EXCLUDED_PATHS_FILE")
    if not exclusion_file:
        return set()

    paths = Path(exclusion_file).read_text(encoding="utf-8").splitlines()
    return {Path(os.path.abspath(MEDIA_DIR / line.strip())) for line in paths if line.strip()}


def beet_list(query_parts: list[str]) -> list[dict[str, Any]]:
    excluded_paths = _excluded_paths() | files_in_doubt()
    fmt = f"$artist{DELIM}$albumartist{DELIM}$title{DELIM}$album{DELIM}${DECLINED}{DELIM}$path"
    cmd = BEET_CMD + ["ls", "-f", fmt] + query_parts
    result = subprocess.run(cmd, stdout=subprocess.PIPE, text=True, check=True)

    items: list[dict[str, Any]] = []
    for line in result.stdout.splitlines():
        line = line.strip()
        if not line:
            continue

        parts = line.split(DELIM)
        if len(parts) != 6:
            continue

        artist, albumartist, title, album, declined, path = parts
        path_obj = Path(path)
        if excluded_paths and Path(os.path.abspath(path_obj)) in excluded_paths:
            continue
        if not path_obj.exists() or any(part.startswith(IMPORT_PREFIX) for part in path_obj.parts):
            continue

        track_ids, isrc = read_ids(path_obj)

        items.append({
            "artist": artist,
            "albumartist": albumartist,
            "title": title,
            "album": album,
            "spotify_track_id": track_ids[0] if track_ids else "",
            "spotify_track_ids": track_ids,
            # Beets prints the name of a field that a song doesn't have.
            "declined_track_ids": [] if declined.startswith("$") else split_ids(declined),
            "isrc": isrc,
            "path": path,
        })

    return items


def load_library_items() -> list[dict[str, Any]]:
    return beet_list([])


def build_library_index() -> dict[str, Any]:
    items = load_library_items()

    by_spotify_track_id: dict[str, list[dict[str, Any]]] = {}
    by_isrc: dict[str, list[dict[str, Any]]] = {}
    by_artist_title: dict[tuple[str, str], list[dict[str, Any]]] = {}

    for item in items:
        spotify_keys = {normalize(track_id) for track_id in item.get("spotify_track_ids") or [item.get("spotify_track_id")]}
        isrc_key = normalize(item.get("isrc"))
        artist_key = normalize(item["artist"])
        title_key = normalize(item["title"])

        for spotify_key in spotify_keys - {""}:
            by_spotify_track_id.setdefault(spotify_key, []).append(item)

        if isrc_key:
            by_isrc.setdefault(isrc_key, []).append(item)

        by_artist_title.setdefault((artist_key, title_key), []).append(item)

    return {
        "items": items,
        "by_spotify_track_id": by_spotify_track_id,
        "by_isrc": by_isrc,
        "by_artist_title": by_artist_title,
    }


def usable(items: list[dict[str, Any]], spotify_track_id: str | None) -> list[dict[str, Any]]:
    """Leave out the files the user doesn't want for this track."""
    key = normalize(spotify_track_id)
    return [item for item in items if key not in map(normalize, item.get("declined_track_ids") or [])] if key else items


def slow_find_track(artist: str, title: str) -> list[dict[str, Any]]:
    artist_key = normalize(artist)
    title_key = normalize(title)
    if not artist_key or not title_key:
        return []
    primary_credit_prefixes = (f"{artist_key}, ", f"{artist_key} feat. ", f"{artist_key} featuring ")
    # Beets search is a substring filter. Verify the title and primary credit before resolving.
    return [
        item for item in beet_list([f"artist:{artist}", f"title:{title}"])
        if normalize(item["title"]) == title_key
        and (normalize(item["artist"]) == artist_key or normalize(item["artist"]).startswith(primary_credit_prefixes))
    ]


def find_track(
    library_index: dict[str, Any],
    artist: str,
    title: str,
    album: str | None = None,
    isrc: str | None = None,
    spotify_track_id: str | None = None,
) -> list[dict[str, Any]]:
    spotify_key = normalize(spotify_track_id)
    if spotify_key:
        matches = library_index["by_spotify_track_id"].get(spotify_key, [])
        if matches:
            return matches

    isrc_key = normalize(isrc)
    if isrc_key:
        matches = usable(library_index["by_isrc"].get(isrc_key, []), spotify_track_id)
        if matches:
            return matches

    artist_key = normalize(artist)
    title_key = normalize(title)
    album_key = normalize(album)

    matches = usable(library_index["by_artist_title"].get((artist_key, title_key), []), spotify_track_id)
    if album_key:
        on_album = [item for item in matches if normalize(item["album"]) == album_key]
        if on_album:
            return on_album

    return matches or usable(slow_find_track(artist, title), spotify_track_id)
