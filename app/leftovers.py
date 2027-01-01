"""Keep the best refused file of an attempt until every source had its turn."""

import logging
import shutil
import subprocess
from pathlib import Path

from mutagen import MutagenError

from music_services import TRACK_ID
import state_store
from rejected_audio import content_digest
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)
AUDIO, RECORD = "leftover.flac", "leftover.json"


def upgrades_root() -> Path:
    return state_store.STATE_DIR.parent / "lossless-upgrades"


def load(track_id: str) -> dict | None:
    """Return what is known about the kept file, if it is still the same file."""
    folder = upgrades_root() / track_id
    if folder.is_symlink() or (folder / AUDIO).is_symlink():
        return None
    try:
        record = _read_json(folder / RECORD)
        if isinstance(record, dict) and record.get("digest") == content_digest(folder / AUDIO):
            return record
    except (OSError, ValueError, MutagenError, subprocess.SubprocessError):
        pass
    return None


def keep(track_id: str, audio: Path, rank: tuple, details: dict) -> None:
    """Keep this file instead of a less interesting one. A full disk only costs the operator this choice."""
    folder = upgrades_root() / track_id
    known = load(track_id)
    if folder.is_symlink() or (known and known["rank"] >= list(rank)):
        return
    try:
        folder.mkdir(parents=True, exist_ok=True)
        drop(track_id)
        shutil.copyfile(audio, folder / AUDIO)
        _write_json(folder / RECORD, {**details, "rank": list(rank), "digest": content_digest(audio)})
    except (OSError, ValueError, MutagenError, subprocess.SubprocessError) as error:
        LOG.warning("Could not keep a refused file for %s (%s)", track_id, type(error).__name__)


def drop(track_id: str) -> None:
    for name in (RECORD, AUDIO):
        (upgrades_root() / track_id / name).unlink(missing_ok=True)


def kept() -> list[str]:
    root = upgrades_root()
    return sorted({path.parent.name for path in root.glob("*/leftover.*")
                   if TRACK_ID.fullmatch(path.parent.name) and not path.parent.is_symlink()})
