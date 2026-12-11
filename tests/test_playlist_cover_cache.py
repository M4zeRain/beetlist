from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

import playlist_cover_cache as cache
import playlist_writer
import state_store


class PlaylistCoverCacheTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(state_store, "STATE_DIR", root / "state"))
        self.enterContext(patch.object(playlist_writer, "PLAYLIST_DIR", root))
        self.enterContext(patch.object(playlist_writer, "PLAYLIST_COVER_DIR", root / "supplied"))
        self.now = datetime(2026, 12, 9, tzinfo=timezone.utc)
        self.clock = self.enterContext(patch.object(cache, "now_utc", return_value=self.now))
        self.sidecar = root / "Something.jpg"
        self.export = root / "Something.m3u8"
        self.export.write_bytes(b"#EXTM3U\n")
        self.original = b"\xff\xd8\xfforiginal"
        self.changed = b"\xff\xd8\xffupdated"
        self.download = self.enterContext(patch.object(cache, "download_cover", return_value=self.original))

    def refresh(self, name):
        reference = {"url": f"https://i.scdn.co/image/{name}"} if name else None
        cache.refresh_spotify_cover("something", self.export.name, reference)

    def test_same_file_survives_link_expiry_and_is_replaced_on_metadata_change(self):
        self.refresh("original")
        self.assertEqual(self.sidecar.read_bytes(), self.original)
        self.assertTrue(cache.cover_details("something", self.export.name)[1])
        self.assertEqual(cache.read_playlist_cover(self.export.name), self.original)

        self.clock.return_value += timedelta(hours=1)
        self.refresh("original")
        self.download.assert_called_once()
        self.clock.return_value += timedelta(hours=13)
        self.assertEqual(cache.read_playlist_cover(self.export.name), self.original)

        self.download.return_value = self.changed
        self.refresh("updated")
        self.assertEqual(self.sidecar.read_bytes(), self.changed)
        self.assertEqual(cache.read_playlist_cover(self.export.name), self.changed)
        self.assertEqual(self.export.read_bytes(), b"#EXTM3U\n")

        self.refresh(None)
        self.assertFalse(self.sidecar.exists())

    def test_failed_image_request_leaves_last_good_cover_beyond_old_expiry(self):
        self.refresh("original")
        record_path = cache.cache_record_path("something")
        record = state_store._read_json(record_path)
        state_store._write_json(record_path, {
            **record, "expires_at": (self.now + timedelta(hours=48)).isoformat(),
        })
        self.download.side_effect = ValueError("Invalid image")
        self.clock.return_value += timedelta(days=14)
        self.refresh("unavailable")
        self.assertEqual(cache.read_playlist_cover(self.export.name), self.original)
        self.assertTrue(cache.cover_details("something", self.export.name)[1])

    def test_sync_preserves_manually_replaced_sidecar(self):
        self.refresh("original")
        self.sidecar.write_bytes(self.changed)
        self.refresh("spotify-update")
        self.download.assert_called_once()
        self.assertEqual(cache.read_playlist_cover(self.export.name), self.changed)
        self.assertFalse(cache.cover_details("something", self.export.name)[1])

    def test_retries_after_a_new_sidecar_could_not_be_written(self):
        self.refresh("original")
        self.download.return_value = self.changed
        with patch.object(playlist_writer, "write_cover_jpeg", side_effect=OSError("Disk unavailable")):
            self.refresh("new")
        self.assertEqual(self.sidecar.read_bytes(), self.original)
        self.refresh("new")
        self.assertEqual(self.sidecar.read_bytes(), self.changed)

    def test_does_not_read_arbitrary_paths(self):
        self.sidecar.symlink_to(self.export)
        self.assertIsNone(cache.read_playlist_cover(self.export.name))
        self.assertIsNone(cache.read_playlist_cover(str(self.export)))
