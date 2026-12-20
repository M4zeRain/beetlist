#!/usr/bin/env python3
"""Report embedded and local album artwork for selected beets library tracks."""

import argparse
from contextlib import closing
import json
import os
from pathlib import Path
import sqlite3

from mediafile import ImageType, MediaFile, UnreadableFileError
from mutagen import MutagenError
from mutagen.oggopus import OggOpus

from beets_query import normalize
from runtime_paths import MEDIA_DIR


COVER_NAMES = {"album", "albumart", "art", "cover", "folder", "front"}
IMAGE_EXTENSIONS = {".avif", ".gif", ".jpeg", ".jpg", ".png", ".webp"}


def library_path(value: str | bytes, media_dir: Path) -> Path | None:
    if not value:
        return None
    path = (media_dir / os.fsdecode(value)).resolve()
    return path if path.is_relative_to(media_dir) else None


def folder_covers(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir()
                  if path.stem.casefold() in COVER_NAMES and path.suffix.casefold() in IMAGE_EXTENSIONS
                  and not path.is_symlink() and path.is_file() and path.stat().st_size)


def inspect_track(row: sqlite3.Row, media_dir: Path) -> dict:
    report = {"title": row["title"], "artist": row["artist"], "album": row["album"],
              "format": row["format"], "beets_album": row["album_id"] is not None}
    audio = library_path(row["path"], media_dir)
    if audio is None or not audio.is_file():
        return {**report, "status": "library file unavailable"}

    report["path"] = audio.relative_to(media_dir).as_posix()
    try:
        images = MediaFile(audio).images or []
        report.update(embedded_images=len(images), embedded_front=any(image.type == ImageType.front for image in images))
    except (OSError, ValueError, UnreadableFileError):
        report["embedded_images"] = None

    art = library_path(row["artpath"], media_dir)
    report["beets_album_art"] = bool(art and art.is_file() and art.stat().st_size)
    report["folder_covers"] = folder_covers(audio.parent)
    if audio.suffix.casefold() == ".opus":
        try:
            sources = OggOpus(audio).get("BEETLIST_DOWNLOAD_SOURCE", [])
        except (OSError, MutagenError):
            pass
        else:
            report["ytptube_fallback"] = "ytptube" in sources
    return report


def artwork_report(database: Path, media_dir: Path, tracks: list[tuple[str, str]]) -> list[dict]:
    selected = {(normalize(title), normalize(artist)): (title, artist) for title, artist in tracks}
    results = {key: [] for key in selected}
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute(
            "SELECT items.title, items.artist, items.album, items.format, items.path, items.album_id, albums.artpath "
            "FROM items LEFT JOIN albums ON items.album_id = albums.id ORDER BY items.id"
        )
        for row in rows:
            key = normalize(row["title"]), normalize(row["artist"])
            if key in selected:
                results[key].append(inspect_track(row, media_dir))
    return [
        {"title": title, "artist": artist, "copies": results[key]}
        for key, (title, artist) in selected.items()
    ]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    default = Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db"
    parser.add_argument("--library", type=Path, default=Path(os.environ.get("BEETLIST_BEETS_DB", str(default))))
    parser.add_argument("--media-dir", type=Path, default=MEDIA_DIR)
    parser.add_argument("--track", nargs=2, metavar=("TITLE", "ARTIST"), action="append", required=True)
    args = parser.parse_args()
    print(json.dumps(artwork_report(args.library, args.media_dir.resolve(), args.track), ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
