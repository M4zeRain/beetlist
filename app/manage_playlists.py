import sys
import urllib.parse
import yaml

from runtime_paths import PLAYLIST_CONFIG as CONFIG_FILE


def load_config():
    if not CONFIG_FILE.exists():
        return {"playlists": []}
    data = yaml.safe_load(CONFIG_FILE.read_text(encoding="utf-8"))
    return data or {"playlists": []}


def save_config(data):
    CONFIG_FILE.write_text(
        yaml.safe_dump(data, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )


def extract_playlist_id(spotify_url: str) -> str:
    parsed = urllib.parse.urlparse(spotify_url)
    parts = parsed.path.strip("/").split("/")
    if len(parts) >= 2 and parts[0] == "playlist":
        return parts[1]
    raise ValueError(f"Unsupported Spotify playlist URL: {spotify_url}")


def add_playlist(url: str, name: str, m3u_name: str):
    data = load_config()
    playlist_id = extract_playlist_id(url)

    for playlist in data["playlists"]:
        if playlist.get("playlist_id") == playlist_id:
            raise ValueError(f"Playlist ID already exists: {playlist_id}")
        if playlist.get("name") == name:
            raise ValueError(f"Playlist name already exists: {name}")

    data["playlists"].append({
        "name": name,
        "playlist_id": playlist_id,
        "enabled": True,
        "m3u_name": m3u_name,
        "spotify_url_comment": url,
    })
    save_config(data)
    print(f"Added playlist: {name} ({playlist_id})")


def list_playlists():
    data = load_config()
    for playlist in data["playlists"]:
        status = "enabled" if playlist.get("enabled", True) else "disabled"
        print(
            f"{playlist['name']} | "
            f"{playlist['playlist_id']} | "
            f"{status} | "
            f"{playlist['m3u_name']}"
        )


def set_enabled(name: str, enabled: bool):
    data = load_config()
    for playlist in data["playlists"]:
        if playlist["name"] == name:
            playlist["enabled"] = enabled
            save_config(data)
            print(f"{name}: enabled={enabled}")
            return
    raise ValueError(f"Playlist not found: {name}")


def remove_playlist(name: str):
    data = load_config()
    before = len(data["playlists"])
    data["playlists"] = [p for p in data["playlists"] if p["name"] != name]
    after = len(data["playlists"])

    if before == after:
        raise ValueError(f"Playlist not found: {name}")

    save_config(data)
    print(f"Removed playlist: {name}")


def main():
    if len(sys.argv) < 2:
        print("Usage:")
        print("  python manage_playlists.py list")
        print('  python manage_playlists.py add "<spotify_url>" "<name>" "<m3u_name>"')
        print('  python manage_playlists.py enable "<name>"')
        print('  python manage_playlists.py disable "<name>"')
        print('  python manage_playlists.py remove "<name>"')
        sys.exit(1)

    cmd = sys.argv[1]

    if cmd == "list":
        list_playlists()
    elif cmd == "add" and len(sys.argv) == 5:
        add_playlist(sys.argv[2], sys.argv[3], sys.argv[4])
    elif cmd == "enable" and len(sys.argv) == 3:
        set_enabled(sys.argv[2], True)
    elif cmd == "disable" and len(sys.argv) == 3:
        set_enabled(sys.argv[2], False)
    elif cmd == "remove" and len(sys.argv) == 3:
        remove_playlist(sys.argv[2])
    else:
        raise ValueError("Invalid command")


if __name__ == "__main__":
    main()