import shutil
import subprocess
import sys
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory

from mediafile import Image, ImageType, MediaFile
from mutagen.flac import FLAC
from PIL import Image as Picture

from own_music_case import write_song

import own_music_details
import track_files
import track_ids


LINK = "https://soundcloud.com/someone/some-song"


def picture(color="red"):
    data = BytesIO()
    Picture.new("RGB", (20, 20), color).save(data, format="JPEG")
    return data.getvalue()


class PageTests(unittest.TestCase):
    def found(self, **page):
        details = own_music_details.from_page(page)
        return details["title"], details["artist"], details["artist_from"]

    def test_names_that_the_site_gives_apart_are_used(self):
        page = {"title": "Ben Prunty - Lanius (Battle)", "track": "Lanius (Battle)", "artist": "Ben Prunty", "artists": ["Ben Prunty"],
                "album_artist": "Ben Prunty", "uploader": "Someone", "album": "FTL", "track_number": 1, "release_date": "20140403",
                "release_year": 2014, "upload_date": "20200101", "genre": None}
        self.assertEqual(own_music_details.from_page(page), {
            "title": "Lanius (Battle)", "artist": "Ben Prunty", "album": "FTL", "albumartist": "Ben Prunty", "track": 1, "year": 2014,
            "genre": "", "artist_from": "page"})
        self.assertEqual(self.found(title="x", track="Song", artists=["One", "Two"]), ("Song", "One, Two", "page"))
        self.assertEqual(self.found(title="Forss - Flickermood", track="Forss - Flickermood", artist="Forss"), ("Flickermood", "Forss", "page"))

    def test_the_day_of_the_upload_is_not_the_year_of_the_song(self):
        self.assertIsNone(own_music_details.from_page({"title": "Song", "upload_date": "20091025"})["year"])
        self.assertEqual(own_music_details.from_page({"title": "Song", "release_date": "20030602"})["year"], 2003)

    def test_a_track_number_needs_an_album(self):
        self.assertIsNone(own_music_details.from_page({"title": "Song", "track_number": 3})["track"])

    def test_a_title_can_hold_the_artist(self):
        for title, expected in {
            "Artist - Song": ("Song", "Artist"), "Artist – Song": ("Song", "Artist"), "Jay-Z - 99 Problems": ("99 Problems", "Jay-Z"),
            "Lostin Powers - She so Heavy (SneakPreview) Adrian Ackers Blueprint 1": ("She so Heavy (SneakPreview) Adrian Ackers Blueprint 1", "Lostin Powers"),
            "Artist - Song - Live": ("Song - Live", "Artist"), "03 - Artist - Song": ("Song", "Artist"),
        }.items():
            with self.subTest(title):
                self.assertEqual(self.found(title=title, uploader="A label"), (*expected, "title"))

    def test_an_uploader_at_the_end_of_the_title_is_the_artist(self):
        self.assertEqual(self.found(title="Song - Artist", uploader="artist"), ("Song", "Artist", "title"))
        self.assertEqual(self.found(title="Artist - Artist", uploader="Artist"), ("Artist", "Artist", "title"))

    def test_otherwise_the_uploader_counts_as_the_artist(self):
        self.assertEqual(self.found(title="Bus Brakes", track="Bus Brakes", uploader="oddsamples"), ("Bus Brakes", "oddsamples", "uploader"))
        self.assertEqual(self.found(title="03 - Song", uploader="Artist - Topic"), ("Song", "Artist", "uploader"))
        self.assertEqual(self.found(title="Song", channel="ArtistVEVO"), ("Song", "Artist", "uploader"))
        self.assertEqual(self.found(title="Song"), ("Song", "", None))
        self.assertEqual(self.found(), ("", "", None))

    def test_a_file_name_as_the_title_loses_its_ending(self):
        for title, expected in {"The Cure - The Dragon Hunter Song (HD).mp3": "The Dragon Hunter Song", "A - Song.WAV": "Song", "A - Song.flac (Official Audio)": "Song",
                                "A - Track No.1": "Track No.1", "A - .mp3": ".mp3", "A - The mp3": "The mp3"}.items():
            with self.subTest(title):
                self.assertEqual(self.found(title=title)[0], expected)

    def test_notes_about_the_video_are_left_out(self):
        for title, expected in {
            "Rick Astley - Never Gonna Give You Up (Official Video) (4K Remaster)": "Never Gonna Give You Up",
            "A - Song [Official Music Video] [HD]": "Song", "A - Song (Lyrics)": "Song", "A - Song [FREE DOWNLOAD]": "Song", "A - Song (M/V)": "Song",
            "A - Song (Remastered 2009)": "Song (Remastered 2009)", "A - Song (Live)": "Song (Live)", "A - Song (Someone Remix)": "Song (Someone Remix)",
            "A - (Official Video)": "(Official Video)", "A - Free (Download Festival)": "Free (Download Festival)",
        }.items():
            with self.subTest(title):
                self.assertEqual(self.found(title=title)[0], expected)
        # A name that the site gives apart is no guess.
        self.assertEqual(self.found(track="Song (Audio)", artist="A")[0], "Song (Audio)")

    def test_strange_values_do_no_harm(self):
        details = own_music_details.from_page({"title": "So\nng\u2028 \x00x" + "y" * 900, "artist": 5, "artists": "no", "uploader": ["x"], "album": {}, "track_number": "4",
                                               "release_year": "2014", "release_date": 20140101, "genre": 7, "genres": [None]})
        self.assertTrue(details["title"].startswith("So ng xyy"))
        self.assertLessEqual(len(details["title"]), 500)
        self.assertEqual({**details, "title": ""}, {"title": "", "artist": "", "album": "", "albumartist": "", "track": None, "year": None, "genre": "", "artist_from": None})


class FileNameTests(unittest.TestCase):
    def test_names_work_on_every_disk(self):
        name = own_music_details.file_name
        self.assertEqual(name({"artist": "AC/DC", "title": "What?: \\ \"x\""}, ".m4a"), "AC_DC - What__ _ _x_.m4a")
        self.assertEqual(name({"artist": "", "title": "...hidden."}, ".mp3"), "hidden.mp3")
        self.assertEqual(name({"artist": "", "title": ""}, ".opus"), "Song.opus")
        long = name({"artist": "ū" * 300, "title": "Song"}, ".flac")
        self.assertLessEqual(len(long.encode()), 200)
        self.assertTrue(long.endswith(".flac"))


class TagTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.details = {"title": "Song", "artist": "Artist", "album": "", "albumartist": "", "track": None, "year": 2003, "genre": "Electronic", "artist_from": "page"}

    def check(self, path):
        audio = MediaFile(path)
        audio.update({"title": "Wrong", "artist": "Wrong", "album": "Wrong", "track": 4, "date": None, "year": 1999, "comments": "Visit us", "genre": "a, b, c"})
        audio.images = [Image(picture(), type=ImageType.front), Image(picture("blue"), desc="Back", type=ImageType.back)]
        audio.save()
        own_music_details.write_tags(path, self.details, LINK)
        audio = MediaFile(path)
        self.assertEqual([audio.title, audio.artist, audio.album, audio.albumartist, audio.track, audio.year, audio.genre, audio.comments],
                         ["Song", "Artist", None, None, None, 2003, "Electronic", None])
        self.assertEqual([bytes(image.data) for image in audio.images], [picture()])
        self.assertIn(audio.images[0].type, (ImageType.front, None))  # MP4 files don't say what a picture shows.
        self.assertEqual(track_ids.read_link(path), LINK)

    def test_only_clean_tags_are_left(self):
        path = write_song(self.root / "song.flac", description="A long text", synopsis="A long text", purl="x", encoder="Lavf")
        self.check(path)
        self.assertEqual(sorted(name for name, _ in FLAC(path).tags), ["ARTIST", "BEETLIST_SOURCE_URL", "DATE", "GENRE", "TITLE", "YEAR"])

    @unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
    def test_every_format_that_a_site_can_give(self):
        source = write_song(self.root / "source.flac")
        for kind, codec in {"m4a": "aac", "mp3": "libmp3lame", "opus": "libopus", "ogg": "libvorbis"}.items():
            with self.subTest(kind):
                path = self.root / f"song.{kind}"
                subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-i", source, "-c:a", codec, path], check=True, timeout=30)
                self.check(path)

    def test_a_file_without_a_picture_stays_without(self):
        path = write_song(self.root / "song.flac")
        own_music_details.write_tags(path, self.details, LINK)
        self.assertFalse(MediaFile(path).images)

    def test_file_details_show_where_a_song_came_from(self):
        path = write_song(self.root / "song.flac")
        self.assertNotIn("source_url", track_files.audio_metadata(path))
        own_music_details.write_tags(path, self.details, LINK)
        self.assertEqual(track_files.audio_metadata(path)["source_url"], LINK)
        for wrong in ("javascript:alert(1)", "file:///etc/passwd", "https://" + "x" * 3000):
            own_music_details.write_tags(path, self.details, wrong)
            self.assertNotIn("source_url", track_files.audio_metadata(path))


if __name__ == "__main__":
    unittest.main()
