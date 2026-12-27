import shutil
import subprocess
import sys
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from mutagen import File as MutagenFile
from mutagen.flac import FLAC


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import own_music
import replacement_apply
import song_source
import track_ids
from test_track_ids import FIRST, SECOND, TrackFileCase


NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
LINK = "https://soundcloud.com/artist/song"


class SourceTests(TrackFileCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(song_source, "now_utc", return_value=NOW))

    @unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
    def test_every_format_says_where_it_came_from(self):
        names = (("a.flac", "flac"), ("alac.m4a", "alac"), ("aac.m4a", "aac"), ("a.mp3", "libmp3lame"), ("a.ogg", "libvorbis"),
                 ("a.opus", "libopus"), ("a.wav", "pcm_s16le"), ("a.aiff", "pcm_s16be"), ("a.aif", "pcm_s16be"))
        self.assertEqual({Path(name).suffix for name, _ in names}, own_music.AUDIO)
        for name, codec in names:
            with self.subTest(name):
                path = self.root / name
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", "sine=duration=1", "-c:a", codec, path],
                               check=True, timeout=30)
                before = MutagenFile(path).info.length
                self.assertIsNone(song_source.read_source(path))
                song_source.write_source(path, "SoundCloud", LINK)
                track_ids.write_track_ids(path, [FIRST])
                self.assertEqual(song_source.read_source(path), {"name": "SoundCloud", "date": NOW.isoformat(), "url": LINK})
                # A better copy brings its own source, and nothing of the earlier one stays.
                song_source.write_source(path, "TIDAL")
                self.assertEqual(song_source.read_source(path), {"name": "TIDAL", "date": NOW.isoformat()})
                self.assertEqual(track_ids.read_ids(path)[0], [FIRST])
                self.assertAlmostEqual(MutagenFile(path).info.length, before, places=2)

    def test_files_from_before_this_say_what_they_know(self):
        self.assertEqual(song_source.read_source(self.flac(BEETLIST_DOWNLOAD_SOURCE="ytptube")), {"name": "YTPTube"})
        for link, name in ((LINK, "SoundCloud"), ("https://www.youtube.com/watch?v=abcdefghijk", "YouTube"), ("https://music.youtube.com/watch?v=x", "YouTube"),
                           ("https://someone.bandcamp.com/track/song", "Bandcamp"), ("https://www.example.org/song", "example.org")):
            self.assertEqual(song_source.read_source(self.flac(BEETLIST_DOWNLOAD_SOURCE="ytptube", BEETLIST_SOURCE_URL=link)), {"name": name, "url": link})

    def test_tags_of_unknown_files_are_checked(self):
        for tags in ({"BEETLIST_SOURCE": " \u200b "}, {"BEETLIST_SOURCE_URL": "javascript:alert(1)"}, {"BEETLIST_SOURCE_URL": "https://[broken"},
                     {"BEETLIST_DOWNLOAD_SOURCE": "other"}, {"BEETLIST_SOURCE_DATE": NOW.isoformat()}, {}):
            self.assertIsNone(song_source.read_source(self.flac(**tags)), tags)
        path = self.flac(BEETLIST_SOURCE="a\nb" + "c" * 500, BEETLIST_SOURCE_DATE="yesterday", BEETLIST_SOURCE_URL="https://a b")
        self.assertEqual(song_source.read_source(path), {"name": "a b" + "c" * 97})
        self.assertNotIn("date", song_source.read_source(self.flac(BEETLIST_SOURCE="TIDAL", BEETLIST_SOURCE_DATE="2026-12-27T12:00:00")))
        # The page sorts and shows these, so they all use the same time zone.
        for date, saved in (("2026-12-27T14:00:00+02:00", NOW.isoformat()), ("0001-01-01T00:00:00+05:00", None)):
            self.assertEqual(song_source.read_source(self.flac(BEETLIST_SOURCE="TIDAL", BEETLIST_SOURCE_DATE=date)).get("date"), saved)
        broken = self.root / "broken.flac"
        broken.write_bytes(b"not audio")
        for path in (broken, self.root / "missing.flac"):
            self.assertIsNone(song_source.read_source(path))

    def test_the_provider_that_delivered_a_file(self):
        def rows(*providers):
            return [{"provider": "ext:deezer", "outcome": "not_found"}, *({"provider": provider, "outcome": "downloaded"} for provider in providers)]
        self.assertEqual(song_source.delivered_by(rows("ext:qobuz-web")), "Qobuz")
        self.assertEqual(song_source.delivered_by(rows("ext:qobuz-web", "slskd")), "Soulseek")
        self.assertEqual(song_source.delivered_by(rows("ext:new-one")), "ext:new-one")
        for unknown in (rows(), [], None, [5]):
            self.assertIsNone(song_source.delivered_by(unknown))

    def test_a_better_copy_keeps_its_own_source_with_the_old_ids(self):
        original, candidate, prepared = self.flac("old.flac", spotify_track_id=[FIRST, SECOND]), self.flac("new.flac"), self.root / "prepared.flac"
        song_source.write_source(original, "YouTube", LINK)
        song_source.write_source(candidate, "Qobuz")
        replacement_apply.keep_identity(candidate, original, prepared)
        self.assertEqual(song_source.read_source(prepared)["name"], "Qobuz")
        self.assertNotIn("url", song_source.read_source(prepared))
        # Only for this song
        replacement_apply.assign_track(prepared, SECOND)
        self.assertEqual((song_source.read_source(prepared)["name"], FLAC(prepared)["spotify_track_id"]), ("Qobuz", [SECOND]))


if __name__ == "__main__":
    unittest.main()
