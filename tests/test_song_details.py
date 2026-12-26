import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from mediafile import MediaFile
from mutagen.flac import FLAC

from own_music_case import write_song


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import song_details
from rejected_audio import content_digest


NAMES = {"title": "Song", "artist": "The Cure", "album": "Album", "albumartist": "The Cure"}
HIDDEN = {"artists": ["The Cure"], "artist_sort": "Cure, The", "artist_credit": "Cure", "mb_artistid": "a-1", "mb_artistids": ["a-1"],
          "albumartists": ["The Cure"], "albumartist_sort": "Cure, The", "mb_albumartistid": "a-1", "mb_albumid": "r-1", "mb_releasegroupid": "g-1",
          "mb_trackid": "t-1", "genres": ["Rock", "Pop"], "track": 3, "tracktotal": 9, "disc": 1, "year": 1999, "month": 5, "day": 2}


class SongDetailTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def song(self, path=None, **tags):
        path = path or write_song(self.root / "song.flac")
        audio = MediaFile(path)
        for name, value in {**NAMES, **HIDDEN, **tags}.items():
            setattr(audio, name, value)
        audio.save()
        return path

    def read(self, path, *names):
        audio = MediaFile(path)
        return {name: getattr(audio, name) or None for name in names}

    def test_only_the_named_fields_change(self):
        path = self.song()
        song_details.edit_tags(path, {"title": "Better", "track": 4, "genre": "Goth"})
        self.assertEqual(self.read(path, "title", "track", "tracktotal", "genres", "artists", "mb_trackid", "year"),
                         {"title": "Better", "track": 4, "tracktotal": 9, "genres": ["Goth"], "artists": ["The Cure"], "mb_trackid": "t-1", "year": 1999})

    def test_another_artist_takes_the_hidden_names_away(self):
        path = self.song()
        song_details.edit_tags(path, {"artist": "Someone"})
        self.assertEqual(self.read(path, "artist", "artists", "artist_sort", "artist_credit", "mb_artistid", "mb_artistids"),
                         {"artist": "Someone", **dict.fromkeys(("artists", "artist_sort", "artist_credit", "mb_artistid", "mb_artistids"))})
        self.assertEqual(self.read(path, "albumartists", "mb_albumartistid", "mb_albumid"),
                         {"albumartists": ["The Cure"], "mb_albumartistid": "a-1", "mb_albumid": "r-1"})
        song_details.edit_tags(path, {"albumartist": "Someone", "album": "Other"})
        self.assertEqual(set(self.read(path, "albumartists", "albumartist_sort", "mb_albumartistid", "mb_albumid", "mb_releasegroupid").values()), {None})

    def test_a_spelling_keeps_the_ids(self):
        path = self.song()
        song_details.edit_tags(path, {"artist": "the cure", "album": "ALBUM", "albumartist": "The Cure"})
        self.assertEqual(self.read(path, "artist", "artists", "artist_sort", "mb_artistid", "mb_albumid", "albumartists"),
                         {"artist": "the cure", "artists": None, "artist_sort": None, "mb_artistid": "a-1", "mb_albumid": "r-1", "albumartists": ["The Cure"]})

    def test_everything_can_be_brought_back(self):
        path = self.song()
        every = [*NAMES, *HIDDEN]
        before = self.read(path, *every)
        changes = {"title": "x", "artist": "x", "album": "", "albumartist": "", "genre": "", "track": None, "disc": 2, "year": None}
        earlier = song_details.earlier_tags(path, changes)
        song_details.edit_tags(path, changes)
        self.assertEqual(self.read(path, "album", "albumartist", "genres", "track", "year", "month"), dict.fromkeys(("album", "albumartist", "genres", "track", "year", "month")))
        song_details.write_tags(path, earlier)
        self.assertEqual(self.read(path, *every), before)

    def test_only_what_changes_is_noted(self):
        self.assertEqual(song_details.earlier_tags(self.song(), {"title": "x"}), {"title": "Song"})
        self.assertEqual(song_details.earlier_tags(self.song(), {"genre": "x", "year": 2000}),
                         {"genres": ["Rock", "Pop"], "year": 1999, "month": 5, "day": 2})

    def test_values_for_beets(self):
        path = self.song(albumartist=None, track=None)
        self.assertEqual(song_details.library_values(path, ("title", "genres", "albumartist", "track", "year")),
                         {"title": "Song", "genres": "Rock\\␀Pop", "albumartist": "", "track": 0, "year": 1999})

    @unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
    def test_every_format_keeps_its_sound(self):
        source = write_song(self.root / "source.flac")
        for suffix, codec in (("flac", "flac"), ("mp3", "libmp3lame"), ("m4a", "aac"), ("m4a", "alac"), ("opus", "libopus"), ("ogg", "libvorbis"),
                              ("wav", "pcm_s16le"), ("aiff", "pcm_s16be")):
            with self.subTest(suffix=suffix, codec=codec):
                path = self.root / f"{codec}.{suffix}"
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-i", source, "-c:a", codec, path], check=True, timeout=30)
                self.song(path)
                digest, changes = content_digest(path), {"title": "Žąsis", "artist": "x", "album": "y", "albumartist": "z", "genre": "g", "track": 7, "disc": 2, "year": 2001}
                before, earlier = self.read(path, *NAMES, *HIDDEN), song_details.earlier_tags(path, changes)
                song_details.edit_tags(path, changes)
                self.assertEqual(self.read(path, *changes), changes)
                self.assertEqual(content_digest(path), digest)
                song_details.write_tags(path, earlier)
                self.assertEqual(self.read(path, *NAMES, *HIDDEN), before)

    def test_an_import_uses_it_too(self):
        import own_music_prepare
        self.assertIs(own_music_prepare.edit_tags, song_details.edit_tags)
        path = self.song()
        FLAC(path)
        own_music_prepare.edit_tags(path, {"artist": "New"})
        self.assertEqual(self.read(path, "artist", "artists"), {"artist": "New", "artists": None})
