"""A dashboard with two playlists and saved reports, for the tests of the Tracks page."""

import os
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import library_checks
import possible_transcodes
import state_store
import status_api
import track_manager
import upgrade_review
from playlist_config import import_playlist_settings


def track_id(letter):
    return "1" + letter * 21


class TrackManagerCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.media, self.requests = self.root / "media", self.root / "requests"
        self.requests.mkdir()
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists:\n  - {name: One, playlist_id: one, m3u_name: One.m3u8}\n"
                        "  - {name: Two, playlist_id: two, m3u_name: Two.m3u8}\n"
                        "  - {name: Paused, playlist_id: paused, m3u_name: Paused.m3u8, enabled: false}\n")
        self.config = self.root / "settings.sqlite3"
        import_playlist_settings(yaml, self.config)
        self.enterContext(patch.object(state_store, "STATE_DIR", self.root / "state" / "playlists"))
        for module in (possible_transcodes, status_api, track_manager, upgrade_review):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests)}))
        state_store.save_library_songs({})
        self.checked, self.inventory, self.files = {}, [], {}

    # Saved reports

    def track(self, letter, file=None, **extra):
        return {"spotify_track_id": track_id(letter), "title": f"Song {letter}", "artists": [f"Artist {letter}"], "album": "Album",
                "duration_ms": 60000, **({"path": str(self.media / file)} if file else {}), **extra}

    def save(self, playlist, *resolved, missing=(), **extra):
        state_store.save_playlist_state(playlist, {"resolved": list(resolved), "missing": list(missing),
                                                   "tracks": [*resolved, *missing], **extra})

    def flag(self, file, cutoff=16000, vinyl=None):
        self.checked[file] = {"title": Path(file).stem, "artist": "Checked", "digest": f"flac:{file}", "signature": [1, 1],
                              "cutoff_hz": cutoff, "content_up_to_hz": cutoff, "vinyl_tag": vinyl, "tag_rule": library_checks.TAG_RULE}
        state_store._write_json(library_checks.report_path(), {"files": self.checked, "total": 9, "checked": 9, "complete": True})

    def lossy(self, file):
        self.inventory.append({"path": file, "title": Path(file).stem, "artist": "Lossy", "format": "MP3"})
        state_store._write_json(state_store.STATE_DIR / ".audio-quality.json", {"tracks": self.inventory})

    def details(self, file, kind="FLAC", bitrate=None):
        self.files[str(self.media / file)] = {"format": kind, "lyrics": ["lrc"], "library_path": file,
                                              "metadata": {"codec": kind, "bitrate_bps": bitrate}}
        state_store.save_track_file_report(self.files)

    def ask(self, **params):
        code, report = track_manager.manager_response(self.config, params)
        self.assertEqual(code, 200, report)
        return report

    def rows(self, **params):
        return {row["title"]: row for row in self.ask(**params)["tracks"]}

    def titles(self, **params):
        return [row["title"] for row in self.ask(**params)["tracks"]]
