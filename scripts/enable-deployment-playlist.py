"""Check a live playlist for rollout or capture its missing tracks for rehearsal."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path
from tempfile import NamedTemporaryFile


DEFAULT_CONTAINER = "beetlist-beetlist-1"
CONTAINER_CONFIG = "/opt/appdata/music-sync/config"
DEFAULT_REHEARSAL_LIMIT = 6
MAX_REHEARSAL_LIMIT = 12

# Run with the deployed versions of the Spotify and beets clients.
CHECK = """
import json
import os
import shutil
import sys
from contextlib import redirect_stdout
from pathlib import Path
from tempfile import TemporaryDirectory

from yaml import safe_load
from spotify_settings import DEFAULT_TOKEN_FILE

data = safe_load(sys.stdin)
name = sys.argv[1]
if sys.argv[2] == "library-only":
    try:
        from playlist_config import playlist_library_only
    except ImportError:
        raise SystemExit("Deploy the runtime with per-playlist library-only support first.")
    if not playlist_library_only({"library_only": True}):
        raise SystemExit("The running runtime did not recognize library-only mode.")
matches = [row for row in data["playlists"] if row["name"] == name and row.get("enabled", True)]
if len(matches) != 1:
    raise SystemExit(f"Expected one enabled source playlist named {name!r}")
source = matches[0]
token = Path(os.environ.get("SPOTIFY_TOKEN_FILE") or DEFAULT_TOKEN_FILE)
with TemporaryDirectory() as temporary:
    token_copy = Path(temporary) / "spotify_token.json"
    shutil.copyfile(token, token_copy)
    os.environ["SPOTIFY_TOKEN_FILE"] = str(token_copy)

    from beets_query import build_library_index
    from playlist_config import configured_playlist_id
    from spotify_api import get_all_playlist_items, get_playlist_snapshot
    from sync_playlist import resolve_and_missing
    try:
        from spotify_playlists import spotify_items_to_tracks
    except ImportError:
        # The deployed version can be an older one.
        from sync_playlist import spotify_items_to_tracks

    playlist_id = configured_playlist_id(source)
    snapshot = get_playlist_snapshot(playlist_id)
    items = get_all_playlist_items(playlist_id)
    available = [
        row for row in items
        if (item := row.get("item")) and item.get("id") and not item.get("is_local")
    ]
    tracks = spotify_items_to_tracks(available)
    if not tracks:
        raise SystemExit("Playlist contains no available Spotify tracks")
    with redirect_stdout(sys.stderr):
        resolved, missing, *_ = resolve_and_missing(tracks, build_library_index())
    if get_playlist_snapshot(playlist_id) != snapshot:
        raise SystemExit("The Spotify playlist changed during the check. Run it again.")

missing_by_id = {track["spotify_track_id"]: track for track in missing}
candidates = {}
for row in available:
    track_id = row["item"]["id"]
    if track_id in missing_by_id and track_id not in candidates:
        track = missing_by_id[track_id]
        candidates[track_id] = {"item": row, "label": f"{', '.join(track['artists'])} - {track['title']}"}

print(json.dumps({
    "playlist": {"name": name, "playlist_id": playlist_id, "m3u_name": source["m3u_name"], "enabled": True},
    "source_snapshot_id": snapshot,
    "resolved": len(resolved),
    "unavailable": len(items) - len(tracks),
    "missing": [f"{', '.join(track['artists'])} - {track['title']}" for track in missing],
    "candidates": list(candidates.values()),
}))
"""


def check_playlist(
    name: str, config: Path, *, access_config: Path, container: str, library_only: bool = False,
) -> dict:
    mounts = json.loads(subprocess.check_output([
        "docker", "inspect", "--format", "{{json .Mounts}}", container,
    ], text=True))
    configured = [mount["Source"] for mount in mounts if mount["Destination"] == CONTAINER_CONFIG]
    if configured != [str(config.parent.resolve())]:
        raise RuntimeError("The live container does not use this deployment configuration directory")

    output = subprocess.run(
        ["docker", "exec", "-i", container, "python", "-c", CHECK, name, "library-only" if library_only else "full"],
        input=access_config.read_text(encoding="utf-8"), stdout=subprocess.PIPE,
        text=True, check=True,
    )
    return json.loads(output.stdout)


def enable(
    name: str, config: Path, *, access_config: Path, container: str, library_only: bool = False,
) -> None:
    original = config.read_bytes()
    data = json.loads(original)
    check = check_playlist(name, config, access_config=access_config, container=container, library_only=library_only)
    missing = check["missing"]
    print(f"{name}: {check['resolved']} resolved, {len(missing)} missing", file=sys.stderr)
    if check["unavailable"]:
        message = f"Playlist has {check['unavailable']} unavailable or local entries"
        if not library_only:
            raise RuntimeError(message)
        print(message, file=sys.stderr)
    if missing:
        for track in missing:
            print(f"  MISSING: {track}", file=sys.stderr)
        if not library_only:
            raise RuntimeError("Resolve the missing tracks before enabling downloads for this playlist")

    candidate = dict(check["playlist"])
    if library_only:
        candidate["library_only"] = True
    if not re.fullmatch(r"[A-Za-z0-9]{22}", candidate["playlist_id"]):
        raise ValueError("Invalid Spotify playlist ID")
    filename = candidate["m3u_name"]
    if Path(filename).name != filename or not filename.endswith(".m3u8"):
        raise ValueError("The source playlist does not have a safe M3U8 filename")
    keys = ("name", "playlist_id", "m3u_name")
    for index, entry in enumerate(data["playlists"]):
        if all(entry.get(key) == candidate[key] for key in keys):
            updated = {**entry, "enabled": True}
            if library_only:
                updated["library_only"] = True
            else:
                updated.pop("library_only", None)
            if entry == updated:
                print(f"{name} is already enabled in this mode.", file=sys.stderr)
                return
            data["playlists"][index] = updated
            break
        if any(entry.get(key) == candidate[key] for key in keys):
            raise RuntimeError("The candidate conflicts with an existing live playlist entry")
    else:
        data["playlists"].append(candidate)

    current = config.stat()
    with NamedTemporaryFile(mode="w", encoding="utf-8", dir=config.parent, delete=False) as pending:
        temporary = Path(pending.name)
        try:
            json.dump(data, pending, indent=2, ensure_ascii=False)
            pending.write("\n")
            pending.flush()
            staged = os.fstat(pending.fileno())
            if (staged.st_uid, staged.st_gid) != (current.st_uid, current.st_gid):
                os.fchown(pending.fileno(), current.st_uid, current.st_gid)
            os.fchmod(pending.fileno(), stat.S_IMODE(current.st_mode))
            if config.read_bytes() != original:
                raise RuntimeError("The live config changed during the check. Run it again.")
            temporary.replace(config)
        finally:
            temporary.unlink(missing_ok=True)
    mode = " in library-only mode" if library_only else ""
    print(f"Enabled {name}{mode}. The running monitor will pick it up on its next poll.", file=sys.stderr)


def capture_missing(
    name: str, config: Path, destination: Path, *, access_config: Path, container: str,
    limit: int, excluded_ids: set[str],
) -> None:
    check = check_playlist(name, config, access_config=access_config, container=container)
    candidates = [
        candidate for candidate in check["candidates"]
        if candidate["item"]["item"]["id"] not in excluded_ids
    ]
    selected = candidates[:limit]
    print(
        f"{name}: {check['resolved']} resolved, {len(check['missing'])} missing, "
        f"{check['unavailable']} unavailable or local",
        file=sys.stderr,
    )
    if not selected:
        raise RuntimeError("There are no downloadable missing tracks to rehearse")
    items = [candidate["item"] for candidate in selected]
    source_snapshot = check["source_snapshot_id"]
    digest = hashlib.sha256(json.dumps(items, sort_keys=True).encode()).hexdigest()[:16]
    payload = {
        "playlist": {
            "id": check["playlist"]["playlist_id"],
            "name": f"{check['playlist']['name']} missing-track rehearsal",
            "snapshot_id": f"{source_snapshot}:{digest}",
        },
        "source_snapshot_id": source_snapshot,
        "items": items,
    }
    fd = os.open(destination, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as output:
        json.dump(payload, output, ensure_ascii=False)
        output.write("\n")
    print(f"Saved {len(selected)} of {len(candidates)} distinct missing tracks to {destination}", file=sys.stderr)
    for candidate in selected:
        print(f"  {candidate['label']}", file=sys.stderr)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("cutover", type=Path, help="directory used by the running deployment")
    parser.add_argument("playlist", help="enabled playlist name from the Spotify access test config")
    parser.add_argument("--access-config", type=Path, required=True, help="source playlists.yaml")
    parser.add_argument("--container", default=DEFAULT_CONTAINER, help="running BeetList monitor container")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--capture-missing", type=Path, help="save a rehearsal snapshot without enabling the playlist")
    mode.add_argument("--library-only", action="store_true", help="publish matching tracks without downloading")
    parser.add_argument("--limit", type=int, choices=range(1, MAX_REHEARSAL_LIMIT + 1),
                        help=f"maximum tracks to capture (default: {DEFAULT_REHEARSAL_LIMIT})")
    parser.add_argument("--exclude-track-id", action="append", default=[], metavar="ID",
                        help="skip a Spotify track ID during capture (repeatable)")
    args = parser.parse_args()
    if args.capture_missing is None and (args.limit is not None or args.exclude_track_id):
        parser.error("--limit and --exclude-track-id require --capture-missing")
    if any(not re.fullmatch(r"[A-Za-z0-9]{22}", track_id) for track_id in args.exclude_track_id):
        parser.error("--exclude-track-id expects a Spotify track ID")
    config = args.cutover / "config" / "playlists.yaml"
    try:
        if args.capture_missing is not None:
            capture_missing(
                args.playlist, config, args.capture_missing, access_config=args.access_config, container=args.container,
                limit=args.limit or DEFAULT_REHEARSAL_LIMIT, excluded_ids=set(args.exclude_track_id),
            )
        else:
            with (config.parent / ".playlist-rollout.lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                enable(
                    args.playlist, config, access_config=args.access_config,
                    container=args.container, library_only=args.library_only,
                )
    except BlockingIOError:
        parser.exit(1, "Another playlist rollout is already running.\n")
    except (KeyError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        action = "capture missing tracks" if args.capture_missing is not None else "enable playlist"
        parser.exit(1, f"Could not {action}: {error}\n")


if __name__ == "__main__":
    main()
