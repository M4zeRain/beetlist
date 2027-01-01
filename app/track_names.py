"""Keep the other names that an operator knows for a track or artist, for searches by name."""

import unicodedata
from pathlib import Path

from better_copies import saved_rows
from playlist_config import configured_playlist_id, is_settings_database, load_enabled_playlists, open_settings
from soulseek_match import VERSIONS, names, search_text, words
from state_store import load_playlist_state
from track_replacements import library_copy_id


NAME_LIMIT = 200


def first_artist(track: dict) -> str:
    return (track.get("artists") or [""])[0]


def artist_key(track: dict) -> str:
    """One saved artist name applies to every track by that artist."""
    return words(first_artist(track)) or first_artist(track).casefold()


def load_names(config_file: Path, track: dict) -> dict[str, str | None]:
    return {
        "title": dict(saved_rows(config_file, "track_names", "track_id, title")).get(track["spotify_track_id"]),
        "artist": dict(saved_rows(config_file, "artist_names", "artist, name")).get(artist_key(track)),
    }


def clean_name(value: object) -> str:
    if not isinstance(value, str):
        raise TypeError("A name must be text.")
    # Text copied from a page can carry invisible marks, such as one for the writing direction.
    name = " ".join("".join(char for char in value if unicodedata.category(char) != "Cf").split())
    if len(name) > NAME_LIMIT:
        raise ValueError(f"A name can have up to {NAME_LIMIT} characters.")
    if name and (not words(name) or not name.isprintable()):
        raise ValueError("A name needs at least one letter or number.")
    return name


def save_names(config_file: Path, track: dict, *, title: object, artist: object) -> None:
    """Save both names. An empty name removes the saved one."""
    title, artist = clean_name(title), clean_name(artist)
    if not is_settings_database(config_file):
        raise ValueError("Other names need the settings database.")
    with open_settings(config_file, mode="rw") as db, db:
        for table, key_column, column, key, name in (
            ("track_names", "track_id", "title", track["spotify_track_id"], title),
            ("artist_names", "artist", "name", artist_key(track), artist),
        ):
            db.execute(f"CREATE TABLE IF NOT EXISTS {table} ({key_column} TEXT PRIMARY KEY, {column} TEXT NOT NULL)")
            if name:
                db.execute(f"INSERT OR REPLACE INTO {table} VALUES (?, ?)", (key, name))
            else:
                db.execute(f"DELETE FROM {table} WHERE {key_column} = ?", (key,))


def search_names(track: dict, added: dict[str, str | None]) -> list[dict]:
    """Return the names to search for, the ones from the playlist first."""
    title, artists = track.get("title") or "", track.get("artists") or []
    found, known = [], set()
    for new_title, new_artist in ((None, None), (added["title"], added["artist"]), (added["title"], None), (None, added["artist"])):
        # The other artists stay, because a file can name them too.
        row = {"title": new_title or title, "artists": [new_artist, *artists] if new_artist else artists,
               "kind": "added" if new_title or new_artist else "spotify"}
        versions = VERSIONS & set(words(title).split()) - set(words(new_title).split()) if new_title else None
        if versions:
            row["versions"] = sorted(versions)
        if search_text(row) and names(row) not in known:
            known.add(names(row))
            found.append(row)
    return found


def saved_track(config_file: Path, track_id: str, copy_id: str) -> dict | None:
    """Return the track of an enabled playlist that uses this library copy."""
    for playlist in load_enabled_playlists(config_file):
        for track in (load_playlist_state(configured_playlist_id(playlist)) or {}).get("resolved", []):
            path = track.get("path")
            if track.get("spotify_track_id") == track_id and isinstance(path, str) and path and library_copy_id(Path(path)) == copy_id:
                return track
    return None
