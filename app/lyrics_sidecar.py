from pathlib import Path
import argparse
import json
import time

import requests
from mutagen import File as MutagenFile

from audio_formats import AUDIO_EXTS, lyrics_sidecar_paths
from runtime_paths import MEDIA_DIR


LRCLIB_URL = "https://lrclib.net/api/get"
USER_AGENT = "music-sync/0.1 (local library lyrics fetcher)"


def audio_files(root: Path):
    for path in root.rglob("*"):
        if path.is_file() and path.suffix.lower() in AUDIO_EXTS:
            yield path


def has_sidecar(audio_path: Path) -> bool:
    return any(path.is_file() for path in lyrics_sidecar_paths(audio_path))


def read_tags(path: Path) -> dict:
    mf = MutagenFile(path)
    if mf is None:
        return {}

    def first(*keys):
        for key in keys:
            value = None
            if hasattr(mf, "tags") and mf.tags:
                value = mf.tags.get(key)
            if value:
                if isinstance(value, list):
                    return str(value[0]).strip()
                return str(value).strip()
        return ""

    title = first("TITLE", "title", "\xa9nam")
    artist = first("ARTIST", "artist", "\xa9ART")
    album = first("ALBUM", "album", "\xa9alb")
    length = int(getattr(getattr(mf, "info", None), "length", 0) or 0)

    return {
        "title": title,
        "artist": artist,
        "album": album,
        "duration": length,
    }


def fetch_lyrics(title: str, artist: str, album: str, duration: int) -> dict | None:
    params = {
        "track_name": title,
        "artist_name": artist,
        "album_name": album,
        "duration": duration,
    }
    headers = {"User-Agent": USER_AGENT}

    try:
        resp = requests.get(LRCLIB_URL, params=params, headers=headers, timeout=20)
        if resp.status_code == 404:
            return None
        resp.raise_for_status()
        return resp.json()
    except requests.RequestException:
        return None


def write_sidecar(audio_path: Path, payload: dict) -> Path | None:
    lrc_path, txt_path = lyrics_sidecar_paths(audio_path)

    synced = payload.get("syncedLyrics")
    plain = payload.get("plainLyrics")

    if synced:
        lrc_path.write_text(synced.strip() + "\n", encoding="utf-8")
        return lrc_path

    if plain:
        txt_path.write_text(plain.strip() + "\n", encoding="utf-8")
        return txt_path

    return None


def process_file(path: Path, dry_run: bool = False) -> tuple[str, str]:
    if has_sidecar(path):
        return "skip", f"sidecar exists for {path.name}"

    tags = read_tags(path)
    title = tags.get("title", "")
    artist = tags.get("artist", "")
    album = tags.get("album", "")
    duration = tags.get("duration", 0)

    if not title or not artist or duration <= 0:
        return "skip", f"insufficient tags for {path.name}"

    payload = fetch_lyrics(title, artist, album, duration)
    if not payload:
        return "miss", f"no lyrics found for {artist} - {title}"

    if dry_run:
        if payload.get("syncedLyrics"):
            return "dry", f"would write .lrc for {artist} - {title}"
        if payload.get("plainLyrics"):
            return "dry", f"would write .txt for {artist} - {title}"
        return "miss", f"lyrics payload empty for {artist} - {title}"

    out = write_sidecar(path, payload)
    if out:
        return "write", f"wrote {out.name}"
    return "miss", f"lyrics payload empty for {artist} - {title}"


def process_paths(paths: list[str | Path], dry_run: bool = False, delay: float = 0.1) -> dict:
    scanned = 0
    wrote = 0
    skipped = 0
    misses = 0

    for raw_path in paths:
        path = Path(raw_path)
        if not path.exists() or not path.is_file():
            continue
        if path.suffix.lower() not in AUDIO_EXTS:
            continue

        status, msg = process_file(path, dry_run=dry_run)
        print(msg)
        scanned += 1

        if status == "write":
            wrote += 1
        elif status == "skip":
            skipped += 1
        elif status == "miss":
            misses += 1

        time.sleep(delay)

    return {
        "scanned": scanned,
        "wrote": wrote,
        "skipped": skipped,
        "misses": misses,
        "dry_run": dry_run,
    }


def process_library(root: Path = MEDIA_DIR, dry_run: bool = False, limit: int = 0) -> dict:
    scanned = 0
    wrote = 0
    skipped = 0
    misses = 0

    for path in audio_files(root):
        status, msg = process_file(path, dry_run=dry_run)
        print(msg)
        scanned += 1

        if status == "write":
            wrote += 1
        elif status == "skip":
            skipped += 1
        elif status == "miss":
            misses += 1

        if limit and scanned >= limit:
            break

        time.sleep(0.1)

    return {
        "scanned": scanned,
        "wrote": wrote,
        "skipped": skipped,
        "misses": misses,
        "dry_run": dry_run,
    }

def process_resolved_tracks(resolved_tracks: list[dict], dry_run: bool = False, delay: float = 0.1) -> dict:
    scanned = 0
    wrote = 0
    skipped = 0
    misses = 0

    for track in resolved_tracks:
        path = Path(track["path"])
        if not path.exists() or not path.is_file():
            continue
        if path.suffix.lower() not in AUDIO_EXTS:
            continue

        if has_sidecar(path):
            print(f"sidecar exists for {path.name}")
            scanned += 1
            skipped += 1
            time.sleep(delay)
            continue

        title = track.get("title", "").strip()
        artists = track.get("artists", [])
        artist = ", ".join(artists).strip() if artists else ""
        album = track.get("album", "").strip()

        # fallback to file tags only if resolved metadata is missing
        if not title or not artist:
            tags = read_tags(path)
            title = title or tags.get("title", "")
            artist = artist or tags.get("artist", "")
            album = album or tags.get("album", "")
            duration = tags.get("duration", 0)
        else:
            tags = read_tags(path)
            duration = tags.get("duration", 0)

        if not title or not artist or duration <= 0:
            print(f"insufficient metadata for {path.name}")
            scanned += 1
            skipped += 1
            time.sleep(delay)
            continue

        payload = fetch_lyrics(title, artist, album, duration)
        if not payload:
            print(f"no lyrics found for {artist} - {title}")
            scanned += 1
            misses += 1
            time.sleep(delay)
            continue

        if dry_run:
            if payload.get("syncedLyrics"):
                print(f"would write .lrc for {artist} - {title}")
            elif payload.get("plainLyrics"):
                print(f"would write .txt for {artist} - {title}")
            else:
                print(f"lyrics payload empty for {artist} - {title}")
                misses += 1
            scanned += 1
            time.sleep(delay)
            continue

        out = write_sidecar(path, payload)
        if out:
            print(f"wrote {out.name}")
            wrote += 1
        else:
            print(f"lyrics payload empty for {artist} - {title}")
            misses += 1

        scanned += 1
        time.sleep(delay)

    return {
        "scanned": scanned,
        "wrote": wrote,
        "skipped": skipped,
        "misses": misses,
        "dry_run": dry_run,
    }

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--limit", type=int, default=0)
    args = parser.parse_args()

    stats = process_library(MEDIA_DIR, dry_run=args.dry_run, limit=args.limit)
    print()
    print(json.dumps(stats, indent=2))


if __name__ == "__main__":
    main()
