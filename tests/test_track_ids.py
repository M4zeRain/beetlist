import os
import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.id3 import ID3, TIT2, TSRC, TXXX

from stub_downloader import SILENCE_FLAC


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import beets_query
import replacement_apply
import track_ids
from audio_formats import AUDIO_EXTS
from audio_quality import LOSSY_FORMATS

with patch.dict(os.environ, {"SPOTIFY_CLIENT_ID": "fake", "SPOTIFY_CLIENT_SECRET": "fake"}):
    import sync_playlist


FIRST, SECOND, THIRD = "1" * 22, "2" * 22, "3" * 22


class TrackFileCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def flac(self, name="song.flac", **tags):
        path = self.root / name
        path.write_bytes(SILENCE_FLAC)
        audio = FLAC(path)
        audio.update({key: value if isinstance(value, list) else [value] for key, value in tags.items()})
        audio.save()
        return path


class TrackIdTests(TrackFileCase):
    def test_a_file_can_belong_to_several_tracks(self):
        path = self.flac(title="Song", isrc="OLD")
        track_ids.write_track_ids(path, [FIRST, SECOND, FIRST])
        self.assertEqual(track_ids.read_ids(path), ([FIRST, SECOND], "OLD"))
        self.assertEqual(beets_query.read_extra_ids_from_file(path), {"spotify_track_id": FIRST, "isrc": "OLD"})
        track_ids.write_track_ids(path, [])
        self.assertEqual(track_ids.read_ids(path), ([], "OLD"))
        self.assertEqual(FLAC(path)["title"], ["Song"])

    def test_ids_joined_by_older_mp3_tags_are_split(self):
        path = self.root / "song.mp3"
        path.write_bytes((b"\xff\xfb\x90\x64" + bytes(413)) * 20)
        tags = ID3()
        tags.add(TXXX(encoding=3, desc="SPOTIFY_TRACK_ID", text=[FIRST, SECOND]))
        tags.add(TSRC(encoding=3, text=["OLD"]))
        tags.save(path, v2_version=3)
        self.assertEqual(track_ids.read_ids(path), ([FIRST, SECOND], "OLD"))

    def test_files_that_cannot_be_read_have_no_ids(self):
        broken = self.root / "broken.flac"
        broken.write_bytes(b"not audio")
        for path in (broken, self.root / "missing.flac"):
            self.assertEqual(track_ids.read_ids(path), ([], ""))

    @unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
    def test_every_format_keeps_its_ids_and_tags(self):
        for name, codec in (("a.flac", "flac"), ("alac.m4a", "alac"), ("aac.m4a", "aac"), ("a.mp3", "libmp3lame"), ("a.ogg", "libvorbis"),
                            ("a.opus", "libopus"), ("a.wav", "pcm_s16le"), ("a.aiff", "pcm_s16be"), ("a.aif", "pcm_s16be")):
            with self.subTest(name):
                path = self.root / name
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", "sine=duration=1", "-c:a", codec,
                                "-metadata", "title=Song", *(["-write_id3v2", "1"] if name.startswith("a.ai") else []), path],
                               check=True, timeout=30)
                before = MutagenFile(path).info.length
                self.assertIn(path.suffix, AUDIO_EXTS)
                self.assertEqual(track_ids.read_ids(path), ([], ""))
                track_ids.write_track_ids(path, [FIRST, SECOND])
                self.assertEqual(track_ids.read_ids(path)[0], [FIRST, SECOND])
                self.assertAlmostEqual(MutagenFile(path).info.length, before, places=2)
                if path.suffix in (".aif", ".aiff"):
                    self.assertEqual(MutagenFile(path).tags["TIT2"], TIT2(encoding=3, text=["Song"]))
                track_ids.write_track_ids(path, [])
                self.assertEqual(track_ids.read_ids(path)[0], [])

    def test_ogg_vorbis_counts_as_lossy(self):
        self.assertIn("ogg", LOSSY_FORMATS)
        self.assertFalse({"flac", "alac", "aiff", "wave", "windows media"} & LOSSY_FORMATS)


class LibraryMatchTests(unittest.TestCase):
    """What the next check of a playlist finds."""

    def item(self, name, *ids, album="Album", declined=(), **values):
        return {"artist": "Artist", "albumartist": "Artist", "title": "Track", "album": album, "path": name, "isrc": "",
                "spotify_track_id": ids[0] if ids else "", "spotify_track_ids": list(ids), "declined_track_ids": list(declined), **values}

    def resolve(self, items, *tracks):
        with (patch.object(beets_query, "load_library_items", return_value=items),
              patch.object(beets_query, "beet_list", return_value=items)):
            found, missing, *_ = sync_playlist.resolve_and_missing(list(tracks), beets_query.build_library_index())
        return [row["path"] for row in found], [row["spotify_track_id"] for row in missing]

    def track(self, track_id, **values):
        return {"spotify_track_id": track_id, "title": "Track", "artists": ["Artist"], "album": "Album", **values}

    def test_every_id_of_a_file_finds_it(self):
        self.assertEqual(self.resolve([self.item("one", FIRST, SECOND), self.item("other", THIRD)], self.track(FIRST), self.track(SECOND)),
                         (["one", "one"], []))

    def test_a_declined_file_is_never_used_for_that_track(self):
        items = [self.item("current"), self.item("mine", isrc="SAME", declined=[FIRST])]
        self.assertEqual(self.resolve(items, self.track(FIRST, isrc="SAME")), (["current"], []))
        self.assertEqual(self.resolve(items[1:], self.track(FIRST, isrc="SAME")), ([], [FIRST]))
        # Other tracks can still use it.
        self.assertEqual(self.resolve(items, self.track(SECOND, isrc="SAME")), (["mine"], []))

    def test_beets_reports_the_declined_tracks(self):
        with TemporaryDirectory() as folder:
            paths = [Path(folder) / name for name in ("a.flac", "b.flac")]
            for path in paths:
                path.write_bytes(SILENCE_FLAC)
            lines = "".join(f"Artist\tArtist\tTrack\tAlbum\t{declined}\t{path}\n" for path, declined in
                            zip(paths, (f"{FIRST} {SECOND}", "$own_music_declined")))
            with patch.object(beets_query.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, stdout=lines)):
                items = beets_query.beet_list([])
        self.assertEqual([item["declined_track_ids"] for item in items], [[FIRST, SECOND], []])


class SharedIdentityTests(TrackFileCase):
    def test_a_better_copy_keeps_every_id_of_the_old_file(self):
        original, candidate = self.flac("old.flac", spotify_track_id=[FIRST, SECOND], isrc="OLD"), self.flac("new.flac", spotify_track_id=THIRD)
        prepared = self.root / "prepared.flac"
        self.assertEqual(replacement_apply.keep_identity(candidate, original, prepared), FIRST)
        self.assertEqual(track_ids.read_ids(prepared), ([FIRST, SECOND], "OLD"))
        self.assertEqual(replacement_apply.audio_details(prepared, FIRST)["format"], "FLAC")

    def test_a_file_can_be_left_to_one_of_its_tracks(self):
        path = self.flac(spotify_track_id=[SECOND, FIRST])
        replacement_apply.assign_track(path, SECOND)
        self.assertEqual(track_ids.read_ids(path)[0], [SECOND])


if __name__ == "__main__":
    unittest.main()
