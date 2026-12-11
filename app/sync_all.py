import subprocess
import sys

from playlist_config import CONFIG_FILE, load_enabled_playlists

PYTHON = "/opt/appdata/music-sync/venv/bin/python"
SYNC_SCRIPT = "/opt/appdata/music-sync/app/sync_playlist.py"


def load_enabled_playlist_names() -> list[str]:
    return [playlist["name"] for playlist in load_enabled_playlists(CONFIG_FILE)]


def main() -> None:
    flags = sys.argv[1:]
    playlist_names = load_enabled_playlist_names()

    if not playlist_names:
        print("No enabled playlists found.")
        return

    print(f"Found {len(playlist_names)} enabled playlists.")

    failures = 0

    for name in playlist_names:
        print(f"\n=== Syncing playlist: {name} ===")
        cmd = [PYTHON, SYNC_SCRIPT, name, *flags]
        result = subprocess.run(cmd)

        if result.returncode != 0:
            failures += 1
            print(f"Playlist failed: {name} (exit {result.returncode})")
        else:
            print(f"Playlist finished: {name}")

    print(f"\nDone. Failed playlists: {failures}")
    sys.exit(1 if failures else 0)


if __name__ == "__main__":
    main()