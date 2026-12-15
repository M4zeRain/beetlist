from pathlib import Path

from audio_formats import lyrics_sidecar_paths
from playlist_config import configured_playlist_id, load_playlists
from runtime_paths import MEDIA_DIR
from state_store import load_playlist_state, save_track_file_report


def publish_track_files(config_file: Path) -> None:
    paths = set()
    for playlist in load_playlists(config_file):
        state = load_playlist_state(configured_playlist_id(playlist)) or {}
        for track in state.get("resolved") or ():
            path = track.get("path")
            if isinstance(path, str) and path:
                paths.add(path)

    root = MEDIA_DIR.resolve()
    report = {}
    for saved_path in sorted(paths):
        path = root / saved_path if not Path(saved_path).is_absolute() else Path(saved_path)
        resolved = path.resolve()
        if not resolved.is_relative_to(root) or not path.is_file() or not path.suffix:
            continue
        report[saved_path] = {
            "format": path.suffix[1:].upper(),
            "lyrics": [sidecar.suffix[1:] for sidecar in lyrics_sidecar_paths(path) if sidecar.is_file()],
            "library_path": resolved.relative_to(root).as_posix(),
        }
    save_track_file_report(report)
