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
import lyrics_settings
import music_services
import replacement_apply
import song_links
import tag_writer
import track_ids
from audio_formats import AUDIO_EXTS
from audio_quality import LOSSY_FORMATS
from music_service_case import MADE_UP, with_made_up_service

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


class OtherServiceTests(TrackFileCase):
    """Programs that know SPOTIFY_TRACK_ID must only find IDs of Spotify in it."""

    def setUp(self):
        super().setUp()
        with_made_up_service(self)
        self.song, self.another = MADE_UP.saved_id("XZXLFaGcy-Y"), MADE_UP.saved_id("_second")

    def test_their_ids_have_their_own_tag(self):
        path = self.flac()
        track_ids.write_track_ids(path, [self.song, FIRST, self.another, SECOND])
        audio = FLAC(path)
        self.assertEqual((audio["SPOTIFY_TRACK_ID"], audio["BEETLIST_TRACK_ID"]), ([FIRST, SECOND], [self.song, self.another]))
        self.assertEqual(track_ids.read_ids(path)[0], [FIRST, SECOND, self.song, self.another])
        track_ids.write_track_ids(path, [self.song])
        self.assertNotIn("SPOTIFY_TRACK_ID", FLAC(path))
        track_ids.write_track_ids(path, [FIRST])
        self.assertNotIn("BEETLIST_TRACK_ID", FLAC(path))

    @unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
    def test_every_format_keeps_them(self):
        source = self.flac()
        for suffix in ("mp3", "m4a", "opus", "ogg", "wav", "aiff"):
            with self.subTest(suffix):
                path = self.root / f"a.{suffix}"
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", source, "-t", "1", path], check=True, timeout=30)
                track_ids.write_track_ids(path, [FIRST, self.song])
                self.assertEqual(track_ids.read_ids(path)[0], [FIRST, self.song])

    def test_a_better_copy_keeps_both_kinds(self):
        original = self.flac("old.flac", spotify_track_id=FIRST, beetlist_track_id=self.song, isrc="OLD")
        candidate, prepared = self.flac("new.flac", spotify_track_id=THIRD, beetlist_track_id=self.another), self.root / "prepared.flac"
        self.assertEqual(replacement_apply.keep_identity(candidate, original, prepared), FIRST)
        self.assertEqual(track_ids.read_ids(prepared), ([FIRST, self.song], "OLD"))
        only = self.flac("only.flac", beetlist_track_id=self.song)
        self.assertEqual(replacement_apply.keep_identity(self.flac("new.flac", spotify_track_id=THIRD), only, prepared), self.song)
        self.assertEqual(track_ids.read_ids(prepared)[0], [self.song])

    def downloaded(self, name, track_id, **tags):
        path = self.flac("download.flac", **tags) if name.endswith(".flac") else self.root / name
        if name.endswith(".mp3"):
            path.write_bytes((b"\xff\xfb\x90\x64" + bytes(413)) * 20)
        with patch.object(lyrics_settings, "load_settings", side_effect=OSError), self.assertLogs(tag_writer.LOG, "WARNING"):
            tag_writer.write_track_metadata(path, {"title": "Song", "artists": ["Artist"], "spotify_track_id": track_id})
        return path

    def test_a_download_is_tagged_for_its_service(self):
        for name in ("a.flac", "a.mp3"):
            with self.subTest(name):
                path = self.downloaded(name, self.song)
                tags = MutagenFile(path).tags
                self.assertEqual((track_ids.tag_values(tags, "SPOTIFY_TRACK_ID"), track_ids.tag_values(tags, "BEETLIST_TRACK_ID")), ([], [self.song]))
                address = tags["URL"][0] if name.endswith("flac") else tags["WXXX:Made-up Tunes"].url
                self.assertEqual(address, "https://tunes.example/song/XZXLFaGcy-Y")
                path = self.downloaded(name, FIRST)
                tags = MutagenFile(path).tags
                self.assertEqual((track_ids.tag_values(tags, "SPOTIFY_TRACK_ID"), track_ids.tag_values(tags, "BEETLIST_TRACK_ID")), ([FIRST], []))
                address = tags["URL"][0] if name.endswith("flac") else tags["WXXX:Spotify"].url
                self.assertEqual(address, "https://open.spotify.com/track/" + FIRST)

    def test_a_download_loses_the_ids_that_others_gave_it(self):
        found = {"spotify_track_id": THIRD, "beetlist_track_id": self.another}
        self.assertEqual(track_ids.read_ids(self.downloaded("a.flac", self.song, **found))[0], [self.song])
        self.assertEqual(track_ids.read_ids(self.downloaded("a.flac", FIRST, **found))[0], [FIRST])
        # A song without an ID keeps what the file has.
        self.assertEqual(track_ids.read_ids(self.downloaded("a.flac", "", **found))[0], [THIRD, self.another])

    def test_after_a_rollback_their_ids_keep_their_tag(self):
        del music_services.SERVICES[MADE_UP.key]
        path = self.flac(spotify_track_id=FIRST, beetlist_track_id=self.song)
        track_ids.write_track_ids(path, track_ids.read_ids(path)[0])
        audio = FLAC(path)
        self.assertEqual((audio["SPOTIFY_TRACK_ID"], audio["BEETLIST_TRACK_ID"]), ([FIRST], [self.song]))

    def test_a_song_links_to_its_service(self):
        path = self.flac(spotify_track_id=FIRST, beetlist_track_id=[self.song, "../x"])
        links = song_links.in_file(FLAC(path))
        self.assertEqual(links, {"tracks": [FIRST, self.song], "chosen": {}})
        self.assertEqual([(link["name"], link["url"], link["album"]) for link in song_links.shown({"links": links}, {self.another: {"album": "Album"}})],
                         [("Made-up Tunes", "https://tunes.example/song/_second", "Album"), ("Spotify", "https://open.spotify.com/track/" + FIRST, ""),
                          ("Made-up Tunes", "https://tunes.example/song/XZXLFaGcy-Y", "")])


if __name__ == "__main__":
    unittest.main()
