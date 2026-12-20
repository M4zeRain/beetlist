#!/usr/bin/env python3
"""Report embedded and local album artwork in a beets library."""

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
from library_artwork import has_ytptube_artwork
from runtime_paths import MEDIA_DIR


COVER_NAMES = {"album", "albumart", "art", "cover", "folder", "front"}
IMAGE_EXTENSIONS = {".avif", ".gif", ".jpeg", ".jpg", ".png", ".webp"}


def library_path(value: str | bytes, media_dir: Path) -> Path | None:
    if not value:
        return None
    try:
        path = (media_dir / os.fsdecode(value)).resolve()
    except (OSError, RuntimeError, ValueError):
        return None
    return path if path.is_relative_to(media_dir) else None


def folder_covers(folder: Path) -> list[str] | None:
    try:
        return sorted(path.name for path in folder.iterdir()
                      if path.stem.casefold() in COVER_NAMES and path.suffix.casefold() in IMAGE_EXTENSIONS
                      and not path.is_symlink() and path.is_file() and path.stat().st_size)
    except OSError:
        return None


def inspect_track(row: sqlite3.Row, media_dir: Path) -> dict:
    report = {"title": row["title"], "artist": row["artist"], "album": row["album"],
              "format": row["format"], "beets_album": row["album_id"] is not None}
    audio = library_path(row["path"], media_dir)
    try:
        if audio is None or not audio.is_file():
            return {**report, "status": "library file unavailable"}
    except OSError:
        return {**report, "status": "library file unavailable"}

    report["path"] = audio.relative_to(media_dir).as_posix()
    try:
        tagged = MediaFile(audio)
        images = [image for image in tagged.images or () if image.data]
        report.update(
            embedded_images=len(images),
            embedded_front=any(image.type == ImageType.front for image in images),
            embedded_ytptube_thumbnail=bool(images) and has_ytptube_artwork(tagged),
        )
    except (OSError, ValueError, UnreadableFileError):
        report.update(embedded_images=None, status="could not read audio tags")

    art = library_path(row["artpath"], media_dir)
    try:
        report["beets_album_art"] = bool(art and art.is_file() and art.stat().st_size)
    except OSError:
        report["beets_album_art"] = None
    report["folder_covers"] = folder_covers(audio.parent)
    if audio.suffix.casefold() == ".opus":
        try:
            sources = OggOpus(audio).get("BEETLIST_DOWNLOAD_SOURCE", [])
        except (OSError, MutagenError):
            pass
        else:
            report["ytptube_fallback"] = "ytptube" in sources
    return report


def library_rows(database: Path) -> list[sqlite3.Row]:
    with closing(sqlite3.connect(database.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        return connection.execute(
            "SELECT items.title, items.artist, items.album, items.format, items.path, items.album_id, albums.artpath "
            "FROM items LEFT JOIN albums ON albums.id = items.album_id ORDER BY items.id"
        ).fetchall()


def artwork_report(database: Path, media_dir: Path, tracks: list[tuple[str, str]]) -> list[dict]:
    selected = {(normalize(title), normalize(artist)): (title, artist) for title, artist in tracks}
    results = {key: [] for key in selected}
    for row in library_rows(database):
        key = normalize(row["title"]), normalize(row["artist"])
        if key in selected:
            results[key].append(inspect_track(row, media_dir))
    return [
        {"title": title, "artist": artist, "copies": results[key]}
        for key, (title, artist) in selected.items()
    ]


def coverage_report(database: Path, media_dir: Path) -> dict:
    summary = {"total": 0, "embedded_front": 0, "embedded_ytptube_thumbnail": 0,
               "embedded_without_front": 0, "no_embedded_artwork": 0, "unavailable": 0}
    tracks = []
    for row in library_rows(database):
        report = inspect_track(row, media_dir)
        count = report.get("embedded_images")
        if count is None:
            category = "unavailable"
        elif not count:
            category = "no_embedded_artwork"
        elif report["embedded_ytptube_thumbnail"]:
            category = "embedded_ytptube_thumbnail"
        else:
            category = "embedded_front" if report["embedded_front"] else "embedded_without_front"
        summary["total"] += 1
        summary[category] += 1
        if category != "embedded_front":
            tracks.append({**report, "coverage": category})
    return {"summary": summary, "tracks": tracks}


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    default = Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db"
    parser.add_argument("--library", type=Path, default=Path(os.environ.get("BEETLIST_BEETS_DB", str(default))))
    parser.add_argument("--media-dir", type=Path, default=MEDIA_DIR)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--track", nargs=2, metavar=("TITLE", "ARTIST"), action="append")
    mode.add_argument("--coverage", action="store_true", help="Audit embedded artwork across the whole library.")
    args = parser.parse_args()
    media_dir = args.media_dir.resolve()
    result = (coverage_report(args.library, media_dir) if args.coverage
              else artwork_report(args.library, media_dir, args.track))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
