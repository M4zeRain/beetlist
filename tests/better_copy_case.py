import importlib
import os
import shutil
import subprocess
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fake_slskd import FakeSlskd


APP_DIR = Path(__file__).resolve().parents[1] / "app"
TRACK_ID, LOSSY_ID = "1" * 22, "2" * 22
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
NOISE = "anoisesrc=d=15:c=pink:r=44100:a=0.5:s={},volume='0.3+0.7*lt(mod(t,0.5),0.2)':eval=frame,aformat=s16:44100:stereo"
UNLIKE = "sine=f=440:r=44100:d=15,tremolo=f=3,aformat=s16:44100:stereo[a];anoisesrc=d=15:c=white:r=44100:a=0.1:s=9,aformat=s16:44100:stereo[b];[a][b]amix"


def ffmpeg(*options):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *map(str, options)], check=True, timeout=30)


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class BetterCopyCase(unittest.TestCase):
    """A library with one FLAC that was made from an MP3."""

    @classmethod
    def setUpClass(cls):
        cls.audio = Path(cls.enterClassContext(TemporaryDirectory()))
        ffmpeg("-f", "lavfi", "-i", NOISE.format(7), cls.audio / "genuine.flac")
        ffmpeg("-f", "lavfi", "-i", UNLIKE, "-sample_fmt", "s16", cls.audio / "unlike.flac")
        for name, rate in (("fake", "128k"), ("other-fake", "160k")):
            ffmpeg("-i", cls.audio / "genuine.flac", "-b:a", rate, cls.audio / f"{name}.mp3")
            ffmpeg("-i", cls.audio / f"{name}.mp3", "-sample_fmt", "s16", cls.audio / f"{name}.flac")

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        load = importlib.import_module
        self.better, self.upgrades, self.state = load("better_copies"), load("lossless_upgrades"), load("state_store")
        self.rejected, self.history = load("rejected_audio"), load("download_history")
        self.state_root, self.media, self.downloads = self.root / "state", self.root / "media", self.root / "downloads"
        self.media.mkdir()
        self.current = self.media / "track.flac"
        shutil.copyfile(self.audio / "fake.flac", self.current)
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists: [{name: Example, playlist_id: example, m3u_name: Example.m3u8, library_only: true}]")
        self.config = self.root / "settings.sqlite3"
        load("playlist_config").import_playlist_settings(yaml, self.config)
        self.yaml = yaml
        self.enterContext(patch.multiple(self.upgrades, STATE_ROOT=self.state_root, MEDIA_DIR=self.media,
                                         DOWNLOAD_DIR=self.downloads, TRASH_DIR=self.root / "trash"))
        self.enterContext(patch.object(self.state, "STATE_DIR", self.state_root / "playlists"))
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_BEETS_DB": str(self.root / "library.db"), "BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader"}))
        self.save_tracks(self.track())
        self.review = self.state_root / "lossless-upgrades" / TRACK_ID

    def track(self, track_id=TRACK_ID, path=None):
        return {"spotify_track_id": track_id, "title": "Track", "artists": ["Artist"], "album": "Album",
                "duration_ms": 15000, "path": str(path or self.current), "isrc": "USABC0100001"}

    def save_tracks(self, *tracks, **extra):
        self.state.save_playlist_state("example", {"resolved": list(tracks), **extra})

    def mark(self):
        self.better.mark(self.config, TRACK_ID, self.current, self.rejected.content_digest(self.current))

    def candidates(self):
        return [track["spotify_track_id"] for track, _, _ in
                self.upgrades.upgrade_candidates(self.config, None, NOW, False)]

    def providers(self, *names):
        """Answer like the downloader: each provider returns its file until it is excluded."""
        self.asked = []

        def download(*_args, provider_outcomes, excluded_providers, **_kwargs):
            for number, name in enumerate(names):
                if f"p{number}" not in excluded_providers:
                    self.asked.append(name)
                    provider_outcomes.append({"provider": f"p{number}", "outcome": "downloaded"})
                    ready = self.downloads / f"attempt-{len(self.asked)}-ready"
                    ready.mkdir(parents=True)
                    return [Path(shutil.copyfile(self.audio / f"{name}.flac", ready / "track.flac"))]
            raise RuntimeError("No provider is left")
        return patch.object(self.upgrades, "download_track", side_effect=download)

    def attempt(self, now=NOW, **options):
        return self.upgrades.stage_due_upgrade(self.config, now=now, **options)

    def attempts(self):
        return self.history.download_history_response(self.config)[1]["attempts"]

    def outcomes(self):
        return [row["outcome"] for row in self.attempts()[0]["providers"]]

    def reasons(self):
        return [row.get("reason") for row in self.attempts()[0]["providers"]]

    def soulseek(self, *names):
        self.fake = self.enterContext(FakeSlskd(self.root))
        self.enterContext(patch.dict(os.environ, self.fake.environment()))
        self.steps, self.queue = importlib.import_module("soulseek_upgrades"), importlib.import_module("soulseek_queue")
        self.enterContext(patch.object(self.steps, "_outage", False))
        self.now = NOW
        for module in ("failure_backoff", "soulseek_queue", "soulseek_upgrades", "lossless_upgrades"):
            self.enterContext(patch.object(importlib.import_module(module), "now_utc", side_effect=lambda: self.now))
        self.files = [(self.audio / f"{name}.flac").read_bytes() for name in names]
        self.fake.responses = [{"username": f"peer-{number}", "queueLength": number, "files": [{
            "filename": f"Music\\Artist\\{number}\\Track.flac", "size": len(data), "length": 15,
            "sampleRate": 44100, "bitDepth": 16}]} for number, data in enumerate(self.files)]
        copy_id = importlib.import_module("track_replacements").library_copy_id
        self.assertTrue(self.queue.add(TRACK_ID, copy_id(self.current), timedelta(days=7)))

    def step(self):
        self.now += timedelta(seconds=15)
        return self.steps.step(self.config, automatic_upgrades=True)
