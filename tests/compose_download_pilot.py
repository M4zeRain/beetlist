"""Verify one live Mornye download and import in a disposable beets library."""

import hashlib
import json
import os
import subprocess
from pathlib import Path

from mutagen.flac import FLAC

from mornye_bundles import install_bundles


TRACK = {
    "spotify_track_id": "2vpkLvyod4DAhOe57yWmmb",
    "title": "Equinoxe, Pt. 1",
    "artists": ["Jean-Michel Jarre"],
    "album": "Equinoxe",
    "track_number": 1,
    "isrc": "FR14F7800180",
    "duration_ms": 143680,
}
REFERENCE_FINGERPRINT_SHA256 = "dbbf2f58c47f72a9ad7e1ca648ca637a0aef8d63e54b220a9ee49e28d1c00144"


def fingerprint_sha256(audio: Path) -> str:
    fingerprint = subprocess.check_output([
        "ffmpeg", "-nostdin", "-v", "error", "-i", str(audio),
        "-map", "0:a:0", "-c:a", "pcm_s16le", "-f", "chromaprint", "-",
    ])
    if not fingerprint:
        raise RuntimeError("FFmpeg produced an empty Chromaprint fingerprint")
    return hashlib.sha256(fingerprint).hexdigest()


def configure_library(
    root: Path, *, media: Path | None = None, playlist_dir: Path | None = None,
) -> Path:
    config = root / "beets.yaml"
    staging = root / "staging"
    media = media if media is not None else root / "media"
    playlist_dir = playlist_dir if playlist_dir is not None else root / "playlists"
    config.write_text(json.dumps({
        "library": str(root / "library.db"),
        "directory": str(media),
        "plugins": [],
        "paths": {"singleton": "$artist/$title"},
        "import": {"copy": True, "move": False, "quiet": True, "write": False},
    }), encoding="utf-8")
    os.environ.update({
        "BEETSDIR": str(root / "beets"),
        "BEETLIST_BEETS_CONFIG": str(config),
        "BEETLIST_DOWNLOAD_DIR": str(staging),
        "BEETLIST_MEDIA_DIR": str(media),
        "BEETLIST_PLAYLIST_DIR": str(playlist_dir),
        "BEETLIST_STATE_DIR": str(root / "state"),
    })
    return media


def verify_import(root: Path) -> None:
    media = configure_library(root)

    from beets_import import import_downloads
    from runtime_paths import BEET_CMD
    from spotiflac_download import download_track
    from tag_writer import write_track_metadata

    [audio] = download_track(TRACK["spotify_track_id"], duration_ms=TRACK["duration_ms"])
    if fingerprint_sha256(audio) != REFERENCE_FINGERPRINT_SHA256:
        raise RuntimeError("Staged audio fingerprint differs from the verified Lidarr reference")

    write_track_metadata(audio, TRACK)
    import_downloads([audio])

    output = subprocess.check_output([*BEET_CMD, "list", "-f", "$path"], text=True)
    records = output.splitlines()
    if len(records) != 1:
        raise RuntimeError(f"Expected one imported beets record, found {len(records)}")

    imported = Path(records[0]).resolve(strict=True)
    if not imported.is_relative_to(media):
        raise RuntimeError("Imported path is outside the pilot media directory")
    tags = FLAC(imported)
    for tag, expected in (("title", TRACK["title"]), ("spotify_track_id", TRACK["spotify_track_id"])):
        if tags.get(tag) != [expected]:
            raise RuntimeError(f"Imported FLAC has an unexpected {tag} tag")
    if fingerprint_sha256(imported) != REFERENCE_FINGERPRINT_SHA256:
        raise RuntimeError("Imported audio fingerprint differs from the verified Lidarr reference")
    print(f"Download pilot passed: fingerprint, retag, and beets import verified ({imported.name})")


if __name__ == "__main__":
    install_bundles(Path("/bundles"))
    verify_import(Path("/pilot"))
