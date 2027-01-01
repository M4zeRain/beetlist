"""Inventory lossy audio in beets for a future lossless replacement."""

import argparse
import os
import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

from runtime_paths import MEDIA_DIR
from state_store import save_audio_quality_report


LOSSY_FORMATS = frozenset({
    "aac", "ac3", "eac3", "mp2", "mp3", "musepack", "ogg", "ogg opus", "ogg vorbis", "opus", "vorbis",
})
# What is in neither list, such as Windows Media, can be both.
LOSSLESS_FORMATS = frozenset({"aif", "aiff", "alac", "ape", "dsd stream file", "flac", "wav", "wave", "wavpack", "wv"})


def read_lossy_tracks(database: Path | None = None) -> list[dict]:
    if database is None:
        default = Path(os.environ.get("BEETSDIR", "/opt/appdata/beets")) / "library.db"
        database = Path(os.environ.get("BEETLIST_BEETS_DB") or default)
    uri = database.resolve().as_uri() + "?mode=ro"
    tracks = []
    with closing(sqlite3.connect(uri, uri=True, timeout=5)) as connection:
        connection.row_factory = sqlite3.Row
        rows = connection.execute("SELECT id, path, title, artist, format, bitdepth, samplerate FROM items ORDER BY id")
        for row in rows:
            if row["path"] and (row["format"] or "").strip().casefold() in LOSSY_FORMATS:
                tracks.append({
                    "id": row["id"], "path": os.fsdecode(row["path"]), "title": row["title"],
                    "artist": row["artist"], "format": row["format"],
                    "bit_depth": row["bitdepth"], "sample_rate_hz": row["samplerate"],
                })
    return tracks


def publish_audio_quality(database: Path | None = None) -> dict:
    tracks = [
        track for track in read_lossy_tracks(database)
        if (MEDIA_DIR / track["path"]).is_file()
    ]
    report = {"generated_at": datetime.now(timezone.utc).isoformat(), "tracks": tracks}
    save_audio_quality_report(report)
    return report


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--library", type=Path)
    args = parser.parse_args()
    report = publish_audio_quality(args.library)
    print(f"Published {len(report['tracks'])} lossy tracks from the beets library.")


if __name__ == "__main__":
    main()
