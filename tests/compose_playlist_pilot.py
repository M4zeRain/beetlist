"""Capture one small Spotify playlist and reconcile it in isolated storage."""

import argparse
import fcntl
import json
import os
import re
import shutil
import sys
from pathlib import Path
from unittest.mock import patch


MAX_TRACKS = 5
MAX_REHEARSAL_TRACKS = 12
MIGRATION_MEDIA = Path("/mnt/media/library/music/beets/media")


def capture(name: str) -> dict:
    from playlist_config import CONFIG_FILE, configured_playlist_id, load_enabled_playlists
    from spotify_api import get_playlist, get_playlist_items_page, get_playlist_snapshot

    matches = [playlist for playlist in load_enabled_playlists(CONFIG_FILE) if playlist["name"] == name]
    if len(matches) != 1:
        raise RuntimeError(f"Expected one enabled playlist named {name!r}")

    playlist_id = configured_playlist_id(matches[0])
    metadata = get_playlist(playlist_id)
    page = get_playlist_items_page(playlist_id, limit=MAX_TRACKS + 1)
    items = page["items"]
    if page.get("next") or not 1 <= len(items) <= MAX_TRACKS:
        raise RuntimeError(f"Choose a playlist with one to {MAX_TRACKS} entries")
    if get_playlist_snapshot(playlist_id) != metadata["snapshot_id"]:
        raise RuntimeError("The playlist changed during capture. Capture it again.")

    return {
        "playlist": {field: metadata[field] for field in ("id", "name", "snapshot_id")},
        "items": items,
    }


def reconcile(payload: dict, root: Path, *, existing_media: Path | None = None) -> int:
    from compose_download_pilot import configure_library

    metadata = payload["playlist"]
    items = payload["items"]
    limit = MAX_REHEARSAL_TRACKS if "source_snapshot_id" in payload else MAX_TRACKS
    if not 1 <= len(items) <= limit:
        raise RuntimeError(f"Expected one to {limit} captured entries")

    library_only = existing_media is not None
    playlist_dir = existing_media.with_name("playlists") if library_only else root / "playlists"
    media = configure_library(root, media=existing_media, playlist_dir=playlist_dir)
    with patch.dict(os.environ, {"SPOTIFY_CLIENT_ID": "playlist-pilot", "SPOTIFY_CLIENT_SECRET": "playlist-pilot"}):
        import sync_playlist
        from monitor import needs_reconciliation
        from state_store import load_playlist_state

    tracks = sync_playlist.spotify_items_to_tracks(items)
    if len(tracks) != len(items) or any(not track["spotify_track_id"] for track in tracks):
        raise RuntimeError("The playlist contains unavailable or local tracks")

    playlist_id = metadata["id"]
    if not re.fullmatch(r"[A-Za-z0-9]{22}", playlist_id):
        raise RuntimeError("The capture does not contain a valid Spotify playlist ID")
    m3u_name = f"{playlist_id}.m3u8"
    playlist = playlist_dir / m3u_name
    state = load_playlist_state(playlist_id)
    if library_only or needs_reconciliation(metadata["snapshot_id"], state) or not playlist.is_file():
        with (
            patch.object(sync_playlist, "get_playlist", return_value=metadata),
            patch.object(sync_playlist, "get_all_playlist_items", return_value=items),
            patch.object(sync_playlist, "process_lyrics_for_tracks", return_value={}),
        ):
            sync_playlist.sync_playlist(
                playlist_id, m3u_name, lyrics_dry_run=True, library_only=library_only,
            )
        state = load_playlist_state(playlist_id)
    else:
        print("Playlist pilot: unchanged snapshot, no reconciliation due")
    paths = [Path(track["path"]).resolve() for track in state["resolved"]]
    if any(not path.is_relative_to(media) or not path.is_file() for path in paths):
        raise RuntimeError("A resolved track is missing from the pilot media directory")
    entries = [os.path.relpath(path, playlist.parent) for path in paths]
    header, *lines = playlist.read_text(encoding="utf-8").splitlines()
    if header != "#EXTM3U" or [line for line in lines if line and not line.startswith("#")] != entries:
        raise RuntimeError("The generated playlist does not match the reconciled files")

    print(f"Playlist pilot: {len(paths)}/{len(tracks)} resolved, {len(state['missing'])} missing")
    if state["missing"]:
        return 1
    if state["last_reconciled_snapshot_id"] != metadata["snapshot_id"]:
        raise RuntimeError("The completed reconciliation did not confirm the snapshot")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("capture", "install", "reconcile", "migration"))
    parser.add_argument("--snapshot-file", type=Path)
    args = parser.parse_args()
    if args.step == "capture":
        playlist = os.environ.get("BEETLIST_PILOT_PLAYLIST", "").strip()
        if not playlist:
            parser.error("Set BEETLIST_PILOT_PLAYLIST to an enabled playlist name in the access configuration.")
        snapshot = json.dumps(capture(playlist))
        if args.snapshot_file is None:
            print(snapshot)
        else:
            pending = args.snapshot_file.with_suffix(".tmp")
            pending.write_text(snapshot + "\n", encoding="utf-8")
            pending.replace(args.snapshot_file)
            print(f"Spotify capture saved to {args.snapshot_file}", file=sys.stderr)
        return 0
    if args.step == "install":
        from compose_download_pilot import install_bundles

        install_bundles(Path("/bundles"))
        return 0
    if args.snapshot_file is None:
        payload = json.load(sys.stdin)
    else:
        payload = json.loads(args.snapshot_file.read_text(encoding="utf-8"))
    root = Path(os.environ.get("BEETLIST_PLAYLIST_PILOT_ROOT", "/pilot"))
    with (root / ".reconcile.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SystemExit("Another reconciliation is using this pilot library") from None
        if args.step == "migration":
            shutil.copyfile("/backup/library.db", root / "library.db")
            return reconcile(payload, root, existing_media=MIGRATION_MEDIA)
        return reconcile(payload, root)


if __name__ == "__main__":
    raise SystemExit(main())
