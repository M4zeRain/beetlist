import importlib
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC

from stub_downloader import SILENCE_FLAC


APP_DIR = Path(__file__).resolve().parents[1] / "app"
TRACK = {"title": "Track", "artists": ["Artist"], "album": "Album", "isrc": "USABC0100001"}


class ReleaseDetailsTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.details = importlib.import_module("release_details")

    def audio(self, name="candidate.flac", **tags):
        path = self.folder / name
        path.write_bytes(SILENCE_FLAC)
        audio = FLAC(path)
        audio.update(tags)
        audio.save()
        return path

    def test_only_real_differences_are_reported(self):
        for tags, expected in (
            ({}, {}),
            ({"isrc": ["us-abc-01-00001"], "album": ["ALBUM"]}, {}),
            ({"isrc": ["USXYZ9900009; USABC0100001"]}, {}),
            ({"isrc": ["unknown"], "album": [" "]}, {}),
            ({"isrc": ["usxyz9900009"]}, {"isrc": {"expected": "USABC0100001", "received": "USXYZ9900009"}}),
            ({"album": ["Greatest\nHits"]}, {"album": {"expected": "Album", "received": "Greatest Hits"}}),
        ):
            with self.subTest(tags=tags):
                self.assertEqual(self.details.release_details(TRACK, self.audio(**tags)), expected)
        self.assertEqual(self.details.release_details({**TRACK, "isrc": None, "album": None},
                                                      self.audio(isrc=["USXYZ9900009"], album=["Other"])), {})

    def test_saved_details_belong_to_one_file(self):
        candidate, details = self.audio(), {"isrc": {"expected": "A", "received": "B"}}
        self.assertEqual(self.details.load(candidate), {})
        self.details.save(candidate, details)
        self.assertEqual(self.details.load(candidate), details)
        self.audio(comment=["x" * 5000])
        self.assertEqual(self.details.load(candidate), {})
        self.details.save(candidate, {})
        self.assertEqual([path.name for path in self.folder.iterdir()], ["candidate.flac"])
        candidate.with_name("candidate.release.json").write_text("{")
        self.assertEqual(self.details.load(candidate), {})


if __name__ == "__main__":
    unittest.main()
