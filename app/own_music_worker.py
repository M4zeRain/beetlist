"""Look after the import folder beside the monitor's normal work."""

import logging
import subprocess
import threading
import time
from pathlib import Path
from time import monotonic

from mutagen import MutagenError

import own_music
import own_music_fetch
import own_music_intake
import own_music_prepare
import wanted_arrivals
from own_music_match import Catalog, wanted_track
from rejected_audio import content_digest


LOG = logging.getLogger(__name__)
STEP_INTERVAL = 5
REST = 60
# When a part that failed may run again, so that a lasting problem doesn't fill the log.
resting: dict[str, float] = {}


def digest(path: Path) -> str | None:
    """Return None for audio that can't be identified, for example without FFmpeg."""
    try:
        return content_digest(path)
    except (OSError, ValueError, MutagenError, subprocess.SubprocessError):
        return None


def compare_next(config_file: Path) -> bool:
    """Find out which songs of one waiting import are in the library with exactly the same audio."""
    record = next((record for record in own_music.load_imports() if record["status"] == "waiting"
                   and any("same_audio" not in song for song in record["songs"])), None)
    if record is None:
        return False
    catalog, songs = Catalog(config_file), []
    for song in record["songs"]:
        same, found = [], []
        if song["problem"] is None:
            found = [file["path"] for file in catalog.propose(song, wanted=wanted_track(record))["current"]]
            own = found and (song["digest"] or digest(own_music.song_path(record, song)))
            same = [path for path in found if own and digest(Path(path)) == own]
        songs.append({**song, "same_audio": same, "current_file": next(iter(same or found), None)})
    own_music.save_import({**record, "songs": songs})
    return True


def step(scanner: own_music.Scanner, config_file: Path) -> bool:
    """Do a little of everything, and return True if there could be more to do at once."""
    parts = {
        "requests": lambda: own_music_prepare.process_requests(config_file), "originals": own_music_prepare.finish_next,
        "preparation": lambda: own_music_prepare.prepare_next(config_file), "uploads": lambda: own_music_intake.take_next(scanner),
        "links": lambda: own_music_fetch.deliver_next(scanner), "wanted songs": lambda: wanted_arrivals.hand_over_next(scanner),
        "search": lambda: scanner.scan(limit=1), "comparison": lambda: compare_next(config_file)}
    busy = False
    for name, part in parts.items():
        if monotonic() < resting.get(name, 0):
            continue
        try:
            busy = bool(part()) or busy
        except Exception:
            LOG.exception("The import folder has a problem (%s)", name)
            resting[name] = monotonic() + REST
    return busy


def run(config_file: Path) -> None:
    scanner = own_music.Scanner()
    while True:
        if not step(scanner, config_file):
            time.sleep(STEP_INTERVAL)


def start(config_file: Path) -> threading.Thread | None:
    if own_music.root() is None:
        return None
    try:
        own_music.create_folders()
        own_music.remove_unfinished()
    except OSError as error:
        LOG.warning("The import folder %s can't be used: %s", own_music.root(), error.strerror)
        return None
    try:
        own_music_fetch.start()
    except OSError as error:
        LOG.warning("Songs from links are off, because the import folder can't be written: %s", error.strerror)
    thread = threading.Thread(target=run, args=(config_file,), name="own-music", daemon=True)
    thread.start()
    return thread
