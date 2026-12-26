"""Audio files, folders and settings shared by the tests for imported music."""

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC

from stub_downloader import SILENCE_FLAC


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import own_music
import own_music_archive
import state_store


FIRST, SECOND, THIRD = "1" * 22, "2" * 22, "3" * 22


def write_song(path: Path, **tags) -> Path:
    """Save a short FLAC. The number makes the audio of two songs differ."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(SILENCE_FLAC)
    audio = FLAC(path)
    audio.update({name: [str(value)] for name, value in tags.items()})
    audio.save()
    return path


class OwnMusicCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.own = self.root / "own-music"
        self.own.mkdir()
        self.enterContext(patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_DIR": str(self.own)}))
        self.enterContext(patch.object(state_store, "STATE_DIR", self.root / "state"))
        self.enterContext(patch.object(own_music, "has_ffmpeg", return_value=False))
        # The tests must not depend on how full this computer is.
        self.enterContext(patch.object(own_music_archive, "free_bytes", return_value=100 * 1024 ** 3))
        self.clock = 1000.0
        self.enterContext(patch.object(own_music, "monotonic", side_effect=lambda: self.clock))
        self.inbox = self.own / "inbox"
        self.scanner = own_music.Scanner()
        own_music.create_folders()

    def album(self, folder="Some Album", songs=2, **tags):
        for number in range(1, songs + 1):
            write_song(self.inbox / folder / f"{number:02} Song {number}.flac", **{
                "title": f"Song {number}", "artist": "Artist", "album": "Album", "tracknumber": number, **tags})
        return self.inbox / folder

    def scan(self, *, wait=61):
        """Look twice, like the monitor does when nothing changed for a minute."""
        self.scanner.scan()
        self.clock += wait
        self.scanner.scan()
        return own_music.load_imports()

    def names(self, record):
        return [song["name"] for song in record["songs"]]
