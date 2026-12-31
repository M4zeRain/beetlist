import argparse
import json
import re
import sqlite3
from contextlib import closing, contextmanager
from itertools import count
from threading import Lock
from tempfile import TemporaryDirectory
from pathlib import Path
from urllib.parse import urlparse

import yaml

from runtime_paths import PLAYLIST_CONFIG as CONFIG_FILE


DEFAULT_POLL_INTERVAL = 1800
SPOTIFY_PLAYLIST_PAGE_SIZE = 50
IMPORTED_IDS = Lock()
MANUAL_POLL_MIN_INTERVAL = 300
QUALITIES = ("lossless", "lossy")
# What a lossy playlist does with a lossless file: make it lossy, take it as it is, or not download it.
LOSSLESS_DOWNLOADS = ("convert", "keep", "skip")


def next_playlist_check(last_checked: float, interval: int, *, manual: bool = False) -> float | None:
    if manual:
        return last_checked + min(interval or MANUAL_POLL_MIN_INTERVAL, MANUAL_POLL_MIN_INTERVAL)
    return last_checked + interval if interval else None


def load_yaml_playlists(path: Path) -> list[dict]:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    if data is None:
        return []
    playlists = data.get("playlists", []) if isinstance(data, dict) else None
    if not isinstance(playlists, list) or not all(isinstance(playlist, dict) for playlist in playlists):
        raise ValueError("Expected a mapping containing a list of playlists")
    return playlists


def playlist_poll_interval(playlist_cfg: dict, default: int | None = None) -> int | None:
    interval = playlist_cfg.get("poll_interval_seconds", default)
    if "poll_interval_seconds" in playlist_cfg and (type(interval) is not int or interval < 0):
        raise ValueError("poll_interval_seconds must be a nonnegative integer")
    return interval


def playlist_library_only(playlist_cfg: dict) -> bool:
    library_only = playlist_cfg.get("library_only", False)
    if not isinstance(library_only, bool):
        raise ValueError("library_only must be true or false")
    return library_only


def playlist_quality(playlist_cfg: dict) -> str:
    quality = playlist_cfg.get("quality", "lossless")
    if quality not in QUALITIES:
        raise ValueError("quality must be lossless or lossy")
    return quality


def lossless_downloads(playlist_cfg: dict) -> str | None:
    """Return what a lossy playlist does with lossless files, or None for a lossless playlist."""
    choice = playlist_cfg.get("lossless_downloads", "convert")
    if choice not in LOSSLESS_DOWNLOADS:
        raise ValueError("lossless_downloads must be convert, keep or skip")
    return choice if playlist_quality(playlist_cfg) == "lossy" else None


def starts_downloads(before: dict, after: dict) -> bool:
    """Return whether changed settings let BeetList download something that it wouldn't have looked for yet."""
    def synced(playlist: dict) -> bool:
        return playlist.get("enabled", True) and not playlist_library_only(playlist)

    if not synced(after):
        return False
    return not synced(before) or lossless_downloads(after) not in (None, lossless_downloads(before))


def configured_playlist_id(playlist_cfg: dict) -> str:
    playlist_id = playlist_cfg.get("playlist_id")
    if playlist_id:
        return playlist_id

    return extract_playlist_id(playlist_cfg["spotify_url"])


def extract_playlist_id(spotify_url: str) -> str:
    parsed = urlparse(spotify_url)
    parts = parsed.path.strip("/").split("/")
    if len(parts) >= 2 and parts[0] == "playlist":
        return parts[1]
    raise ValueError(f"Unsupported Spotify playlist URL: {spotify_url}")


MAX_INTERVAL_SECONDS = 2**31 - 1


def is_settings_database(path: Path) -> bool:
    return path.suffix == ".sqlite3"


@contextmanager
def open_settings(path: Path, *, mode: str = "ro"):
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=" + mode)) as connection:
            yield connection
    except sqlite3.Error as error:
        raise OSError("Could not access the BeetList settings database") from error


def imported_ids() -> dict[int, int]:
    """Return the library entries of songs that were in a playlist before they were imported, by their earlier number."""
    import state_store

    try:
        saved = state_store._read_json(state_store.STATE_DIR / ".imported-songs.json") or {}
        return {int(number): item for number, item in saved.items() if type(item) is int}
    except (OSError, ValueError, AttributeError):
        return {}


def save_imported_ids(new: dict[int, int]) -> None:
    """Add numbers that now stand for other songs. The import folder and the import itself both do that."""
    import state_store

    with IMPORTED_IDS:
        state_store._write_json(state_store.STATE_DIR / ".imported-songs.json", {str(number): item for number, item in (imported_ids() | new).items()})


def find_imported(playlist: dict) -> dict:
    """Give the places of imported songs the numbers that the library uses."""
    entries = playlist.get("local_entries") or []
    known = imported_ids() if entries else {}
    for entry in entries if known else ():
        seen = set()
        while entry["beets_id"] in known and entry["beets_id"] not in seen:
            seen.add(entry["beets_id"])
            entry["beets_id"] = known[entry["beets_id"]]
    return playlist


def load_playlists(path: Path) -> list[dict]:
    if not is_settings_database(path):
        return load_yaml_playlists(path)
    with open_settings(path) as connection:
        rows = connection.execute(
            "SELECT config, poll_interval_seconds FROM playlists ORDER BY position"
        ).fetchall()
    playlists = []
    for data, interval in rows:
        playlist = json.loads(data)
        if interval is not None:
            playlist["poll_interval_seconds"] = interval
        playlists.append(find_imported(playlist))
    return playlists


def load_enabled_playlists(path: Path) -> list[dict]:
    return [playlist for playlist in load_playlists(path) if playlist.get("enabled", True)]


def load_enabled_sqlite_playlist(path: Path, playlist_id: str) -> dict | None:
    with open_settings(path) as connection:
        row = connection.execute(
            """SELECT config, poll_interval_seconds FROM playlists
               WHERE spotify_id = ? AND COALESCE(json_extract(config, '$.enabled'), 1) = 1""",
            (playlist_id,),
        ).fetchone()
    if row is None:
        return None
    data, interval = row
    playlist = json.loads(data)
    if interval is not None:
        playlist["poll_interval_seconds"] = interval
    return find_imported(playlist)


def load_default_interval(path: Path) -> int | None:
    if not is_settings_database(path):
        return None
    with open_settings(path) as connection:
        row = connection.execute("SELECT spotify_interval_seconds FROM defaults WHERE id = 1").fetchone()
    return row[0]


def save_default_interval(path: Path, seconds: int) -> None:
    if type(seconds) is not int or not 1 <= seconds <= MAX_INTERVAL_SECONDS:
        raise ValueError("Invalid default Spotify interval")
    with open_settings(path, mode="rw") as connection, connection:
        connection.execute("UPDATE defaults SET spotify_interval_seconds = ? WHERE id = 1", (seconds,))


class PlaylistAliasConflict(ValueError):
    """The requested CLI alias is already in use."""

    def __init__(self, message: str, alias: str, used: set[str]):
        super().__init__(message)
        for number in count(2):
            suffix = f"-{number}"
            suggestion = alias[:128 - len(suffix)].rstrip() + suffix
            if suggestion not in used:
                self.suggested_alias = suggestion
                break


class PlaylistRegistrationConflict(ValueError):
    """The source or export is already in use."""


def parse_spotify_playlist_source(source: str) -> str:
    if not isinstance(source, str):
        raise ValueError("Enter a Spotify playlist link or ID.")
    source = source.strip()
    if source.startswith("spotify:playlist:"):
        playlist_id = source.removeprefix("spotify:playlist:")
    elif "://" in source:
        url = urlparse(source)
        match = re.fullmatch(r"/(?:intl-[A-Za-z-]+/)?playlist/([A-Za-z0-9]{22})/?", url.path)
        if url.scheme != "https" or url.netloc.lower() != "open.spotify.com" or match is None:
            raise ValueError("Enter a Spotify playlist link or ID.")
        playlist_id = match[1]
    else:
        playlist_id = source
    if not re.fullmatch(r"[A-Za-z0-9]{22}", playlist_id):
        raise ValueError("Enter a Spotify playlist link or ID.")
    return playlist_id


def register_playlist(path: Path, settings: dict, export_dir: Path) -> str:
    if not isinstance(settings, dict) or settings.keys() - {
            "source", "alias", "export_name", "library_only", "quality", "lossless_downloads"}:
        raise ValueError("Enter a playlist source, export name, and optional CLI alias.")
    playlist_id = parse_spotify_playlist_source(settings.get("source"))
    alias = settings.get("alias", "")
    export_name = settings.get("export_name", "")
    if not isinstance(alias, str) or not isinstance(export_name, str):
        raise ValueError("Enter a valid export name and CLI alias.")
    library_only = settings.get("library_only", True)
    if not isinstance(library_only, bool):
        raise ValueError("Choose a valid sync mode.")
    quality = {name: settings[name] for name in ("quality", "lossless_downloads") if name in settings}
    lossless_downloads(quality)
    alias = alias.strip() or playlist_id
    export_name = export_name.strip() or playlist_id
    if len(alias) > 128 or not alias.isprintable():
        raise ValueError("Enter a printable CLI alias of up to 128 characters.")
    if export_name.lower().endswith(".m3u8"):
        export_name = export_name[:-5].rstrip()
    if (not export_name or len(export_name.encode("utf-8", errors="surrogatepass")) > 200
            or export_name.startswith(".") or export_name.endswith(".")
            or not export_name.isprintable() or re.search(r'[<>:"/\\|?*]', export_name)):
        raise ValueError("Enter an export name without path separators or reserved characters.")
    m3u_name = export_name + ".m3u8"
    playlist = {"playlist_id": playlist_id, "name": alias, "m3u_name": m3u_name,
                "display_name": export_name, "library_only": library_only, **quality}
    with open_settings(path, mode="rw") as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        used_aliases = set()
        for existing_id, raw in connection.execute("SELECT spotify_id, config FROM playlists"):
            if existing_id == playlist_id:
                raise PlaylistRegistrationConflict("This playlist is already configured.")
            row = json.loads(raw)
            used_aliases.add(row["name"])
            existing_name = row.get("m3u_name")
            if isinstance(existing_name, str) and existing_name.casefold() == m3u_name.casefold():
                raise PlaylistRegistrationConflict("This export filename is already in use.")
        if alias in used_aliases:
            raise PlaylistAliasConflict("This CLI alias is already in use.", alias, used_aliases)
        if export_dir.is_dir() and any(
            file.name.casefold() in {m3u_name.casefold(), (export_name + ".jpg").casefold()}
            for file in export_dir.iterdir()
        ):
            raise PlaylistRegistrationConflict("An export or cover with this name already exists.")
        connection.execute("INSERT INTO playlists (spotify_id, config) VALUES (?, ?)",
                           (playlist_id, json.dumps(playlist, ensure_ascii=False)))
    return playlist_id


def save_playlist_settings(path: Path, playlist_id: str, changes: dict) -> bool:
    if not isinstance(changes, dict) or not changes or changes.keys() - {
            "alias", "interval_seconds", "library_only", "enabled", "quality", "lossless_downloads"}:
        raise ValueError("Invalid playlist settings")
    alias = changes.get("alias")
    if "alias" in changes and (not isinstance(alias, str) or not alias.strip()):
        raise ValueError("Enter a playlist alias")
    if alias is not None:
        alias = alias.strip()
    if "library_only" in changes and not isinstance(changes["library_only"], bool):
        raise ValueError("Invalid playlist sync mode")
    if "enabled" in changes and not isinstance(changes["enabled"], bool):
        raise ValueError("Invalid playlist enabled setting")
    quality = {name: changes[name] for name in ("quality", "lossless_downloads") if name in changes}
    lossless_downloads(quality)
    seconds = changes.get("interval_seconds")
    if seconds is not None and (type(seconds) is not int or not 0 <= seconds <= MAX_INTERVAL_SECONDS):
        raise ValueError("Invalid playlist Spotify interval")

    with open_settings(path, mode="rw") as connection, connection:
        connection.execute("BEGIN IMMEDIATE")
        row = connection.execute(
            "SELECT config, poll_interval_seconds FROM playlists WHERE spotify_id = ?",
            (playlist_id,),
        ).fetchone()
        if row is None:
            return False
        config = json.loads(row[0])
        if alias is not None and alias != config["name"]:
            used_aliases = {name for (name,) in connection.execute(
                "SELECT json_extract(config, '$.name') FROM playlists WHERE spotify_id != ?",
                (playlist_id,),
            )}
            if alias in used_aliases:
                raise PlaylistAliasConflict("This playlist alias is already in use.", alias, used_aliases)
            config["name"] = alias
        if changes.get("enabled") is True:
            export_name = config.get("m3u_name")
            if not isinstance(export_name, str) or not export_name.strip():
                raise ValueError("Playlist needs an M3U filename before it can be enabled")
        if "enabled" in changes:
            config["enabled"] = changes["enabled"]
        if "library_only" in changes:
            config["library_only"] = changes["library_only"]
        config.update(quality)
        interval = changes.get("interval_seconds", row[1])
        connection.execute(
            "UPDATE playlists SET config = ?, poll_interval_seconds = ? WHERE spotify_id = ?",
            (json.dumps(config, allow_nan=False), interval, playlist_id),
        )
        return True


def save_playlist_interval(path: Path, playlist_id: str, seconds: int | None) -> bool:
    return save_playlist_settings(path, playlist_id, {"interval_seconds": seconds})


def import_playlist_settings(source: Path, target: Path) -> int:
    return _write_playlist_settings(load_yaml_playlists(source), target)


def _write_playlist_settings(playlists: list[dict], target: Path) -> int:
    if not is_settings_database(target):
        raise ValueError("The settings database must have a .sqlite3 suffix")
    rows = []
    names = set()
    ids = set()
    for position, playlist in enumerate(playlists):
        name = playlist.get("name")
        playlist_id = configured_playlist_id(playlist)
        if not isinstance(name, str) or not name.strip():
            raise ValueError("Every playlist needs a name")
        if not isinstance(playlist_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]+", playlist_id):
            raise ValueError(f"{name} has an invalid Spotify playlist ID")
        if name in names or playlist_id in ids:
            raise ValueError(f"Duplicate playlist name or Spotify ID for {name}")
        names.add(name)
        ids.add(playlist_id)
        if type(playlist.get("enabled", True)) is not bool:
            raise ValueError(f"{name} must set enabled to true or false")
        playlist_library_only(playlist)
        lossless_downloads(playlist)
        interval = playlist_poll_interval(playlist)
        if interval is not None and interval > MAX_INTERVAL_SECONDS:
            raise ValueError(f"{name} has a polling interval outside the supported range")
        m3u_name = playlist.get("m3u_name")
        if playlist.get("enabled", True) and (not isinstance(m3u_name, str) or not m3u_name.strip()):
            raise ValueError(f"{name} needs an M3U filename")
        config = {key: value for key, value in playlist.items() if key != "poll_interval_seconds"}
        rows.append((position, playlist_id, json.dumps(config, allow_nan=False), interval))

    # Publish only a complete database and refuse to overwrite an existing one.
    with TemporaryDirectory(dir=target.parent) as temp:
        candidate = Path(temp) / "settings.sqlite3"
        with open_settings(candidate, mode="rwc") as connection:
            connection.executescript(f"""
                CREATE TABLE defaults (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    spotify_interval_seconds INTEGER CHECK (
                        spotify_interval_seconds BETWEEN 1 AND {MAX_INTERVAL_SECONDS}
                    )
                );
                CREATE TABLE playlists (
                    position INTEGER PRIMARY KEY,
                    spotify_id TEXT NOT NULL UNIQUE,
                    config TEXT NOT NULL CHECK (json_valid(config)),
                    poll_interval_seconds INTEGER CHECK (
                        poll_interval_seconds BETWEEN 0 AND {MAX_INTERVAL_SECONDS}
                    )
                );
            """)
            with connection:
                connection.execute("INSERT INTO defaults (id) VALUES (1)")
                connection.executemany("INSERT INTO playlists VALUES (?, ?, ?, ?)", rows)
        if load_playlists(candidate) != playlists:
            raise ValueError("The saved settings did not match the supplied playlists")
        candidate.chmod(0o600)
        target.hardlink_to(candidate)
    return len(rows)


def main() -> None:
    parser = argparse.ArgumentParser(description="Create a new BeetList settings database.")
    initial = parser.add_mutually_exclusive_group(required=True)
    initial.add_argument("source", nargs="?", type=Path, help="Existing playlists.yaml")
    initial.add_argument("--empty", action="store_true", help="Start with no playlists")
    parser.add_argument("target", type=Path, help="New settings.sqlite3")
    args = parser.parse_args()
    try:
        if args.empty:
            _write_playlist_settings([], args.target)
            print(f"Created an empty playlist settings database at {args.target}")
        else:
            count = import_playlist_settings(args.source, args.target)
            print(f"Imported {count} playlists into {args.target}")
    except (OSError, ValueError, KeyError, TypeError, yaml.YAMLError) as error:
        parser.exit(1, f"Could not create playlist settings: {error}\n")


if __name__ == "__main__":
    main()
