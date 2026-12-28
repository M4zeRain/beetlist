import json
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import requests
from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.id3 import ID3, SYLT, TXXX, USLT

from stub_downloader import SILENCE_FLAC


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import lrclib
import lyrics
import lyrics_settings
import playlist_config
import tag_writer
from audio_formats import AUDIO_EXTS
from search_service import Unavailable


NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
SYNCED, PLAIN = "[00:01.50] First line\n[00:04.00] Second line", "First line\nSecond line"


def answer(status=200, body=None, **headers):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode() if not isinstance(body, bytes) else body
    response._content_consumed = True
    response.headers.update(headers)
    return response


def record(**more):
    return {"id": 5, "trackName": "Song", "artistName": "Artist", "albumName": "Album", "duration": 200.0, "instrumental": False,
            "plainLyrics": PLAIN, "syncedLyrics": SYNCED, **more}


class FileCase(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()

    def flac(self, name="Song.flac", **tags):
        path = self.root / name
        path.write_bytes(SILENCE_FLAC)
        audio = FLAC(path)
        audio.update({key: [value] for key, value in tags.items()})
        audio.save()
        return path


class SettingsTests(FileCase):
    def setUp(self):
        super().setUp()
        self.config = self.root / "settings.sqlite3"
        playlist_config._write_playlist_settings([], self.config)

    def test_without_a_choice_everything_stays_as_it_was(self):
        settings = lyrics_settings.load_settings(self.config)
        self.assertEqual(settings.public(), {"keep": "beside", "look_up": True, "songs": "playlists", "plain": True})
        self.assertEqual((settings.beside, settings.inside, settings.leave_inside), (True, False, True))
        self.assertEqual(lyrics_settings.load_settings(self.root / "playlists.yaml"), settings)

    def test_choices_are_saved(self):
        for keep, beside, inside, leave_inside in (("beside_only", True, False, False), ("inside_only", False, True, True),
                                                   ("both", True, True, True), ("none", False, False, False)):
            with self.subTest(keep=keep):
                wanted = {"keep": keep, "look_up": True, "songs": "all", "plain": False}
                self.assertEqual(lyrics_settings.save_settings(self.config, wanted).public(), wanted)
                saved = lyrics_settings.load_settings(self.config)
                self.assertEqual((saved.public(), saved.beside, saved.inside, saved.leave_inside), (wanted, beside, inside, leave_inside))
                self.assertEqual(saved.searches, keep != "none")

    def test_nothing_else_is_saved(self):
        valid = {"keep": "both", "look_up": True, "songs": "all", "plain": True}
        for wrong in (None, [], {}, {**valid, "keep": "everywhere"}, {**valid, "keep": ["both"]}, {**valid, "songs": 1}, {**valid, "look_up": 1},
                      {**valid, "plain": None}, {**valid, "more": True}, {name: valid[name] for name in ("keep", "songs")}):
            with self.subTest(wrong=wrong), self.assertRaises(ValueError):
                lyrics_settings.save_settings(self.config, wrong)
        with self.assertRaises(ValueError):
            lyrics_settings.save_settings(self.root / "playlists.yaml", valid)
        self.assertEqual(lyrics_settings.load_settings(self.config).keep, "beside")

    def test_a_choice_from_a_later_version_counts_as_the_usual_one(self):
        lyrics_settings.save_settings(self.config, {"keep": "both", "look_up": False, "songs": "all", "plain": True})
        with closing(sqlite3.connect(self.config)) as db, db:
            db.execute("UPDATE lyrics_settings SET keep = 'cloud', songs = 'some'")
        saved = lyrics_settings.load_settings(self.config)
        self.assertEqual((saved.keep, saved.songs, saved.look_up), ("beside", "playlists", False))


class LyricsFileTests(FileCase):
    def test_synced_and_plain_lyrics_have_their_own_files(self):
        song = self.flac("Vol. 1.flac")
        self.assertEqual(lyrics.read_beside(song), None)
        lyrics.write_beside(song, SYNCED)
        self.assertEqual((self.root / "Vol. 1.lrc").read_text(encoding="utf-8"), SYNCED + "\n")
        self.assertEqual(lyrics.read_beside(song), SYNCED)
        # The other kind would show old lyrics in some players.
        lyrics.write_beside(song, PLAIN)
        self.assertEqual(sorted(path.name for path in self.root.iterdir()), ["Vol. 1.flac", "Vol. 1.txt"])
        lyrics.remove_beside(song)
        self.assertEqual([path.name for path in self.root.iterdir()], ["Vol. 1.flac"])

    def test_a_new_file_can_be_read_by_whoever_can_read_the_song(self):
        song = self.flac()
        song.chmod(0o664)
        self.assertEqual(lyrics.write_beside(song, PLAIN).stat().st_mode & 0o777, 0o664)

    def test_links_are_left_alone(self):
        song, other = self.flac(), self.root / "other.lrc"
        other.write_text("other")
        song.with_suffix(".lrc").symlink_to(other)
        for change in (lambda: lyrics.write_beside(song, SYNCED), lambda: lyrics.remove_beside(song)):
            with self.assertRaises(ValueError):
                change()
        self.assertEqual((other.read_text(), song.with_suffix(".lrc").is_symlink()), ("other", True))

    def test_lyrics_of_another_song_with_the_same_name_stay(self):
        song = self.flac()
        self.flac("Song.mp3")
        song.with_suffix(".lrc").write_text(SYNCED)
        with self.assertRaises(lyrics.SharedLyrics):
            lyrics.remove_beside(song)
        self.assertTrue(song.with_suffix(".lrc").is_file())

    def test_other_encodings(self):
        song = self.flac()
        file = song.with_suffix(".lrc")
        for data, expected in ((SYNCED.encode("utf-16"), SYNCED), (b"\xef\xbb\xbf" + SYNCED.encode(), SYNCED), ("[00:01.00] Žemė".encode("cp1257"), None), (b"", None)):
            file.write_bytes(data)
            self.assertEqual(lyrics.read_beside(song), expected)
        # Something readable is better than nothing on the page.
        self.assertIn("[00:01.00]", lyrics.decode("[00:01.00] Žemė".encode("cp1257"), guess=True))

    def test_what_counts_as_synced(self):
        for text in (SYNCED, "[ar: Artist]\n[ti: Song]\n[0:01]Line", "\n[01:02:33] Line", "[100:00.1]Line"):
            self.assertTrue(lyrics.is_synced(text), text)
        for text in ("", PLAIN, "[Chorus]\nLine", "[ar: Artist]\nLine", "At 10:30 we left", "Line [00:01.00] in the middle"):
            self.assertFalse(lyrics.is_synced(text), text)

    def test_text_is_cleaned(self):
        self.assertEqual(lyrics.clean("\ufeff\r\n One\r\nTwo\x00\rThree\x07 \n\n"), "One\nTwo\nThree")
        self.assertEqual(lyrics.clean("\tOne\n\n\nTwo\u200b"), "One\n\n\nTwo\u200b")
        for odd in ("\ufeff\ufeffOne", " \ufeff One \ufeff ", "\x00\ufeff\x00 One\ufeff\n"):
            self.assertEqual((lyrics.clean(odd), lyrics.clean(lyrics.clean(odd))), ("One", "One"))
        for nothing in (None, 5, "", " \n ", "\x00", "x" * (lyrics.LONGEST + 1)):
            self.assertEqual(lyrics.clean(nothing), "", repr(nothing)[:20])


class TagTests(FileCase):
    def test_a_flac_with_every_tag_that_other_programs_use(self):
        for names, expected in ((("LYRICS",), PLAIN), (("UNSYNCEDLYRICS",), PLAIN), (("SYNCEDLYRICS",), SYNCED), (("UNSYNCED LYRICS",), PLAIN),
                                (("UNSYNCEDLYRICS", "LYRICS", "SYNCEDLYRICS"), SYNCED)):
            with self.subTest(names=names):
                song = self.flac(title="Song", **{name: SYNCED if name.startswith("SYNCED") else PLAIN for name in names})
                self.assertEqual(lyrics.read_inside(song), expected)
                lyrics.write_inside(song, "New")
                self.assertEqual((lyrics.read_inside(song), FLAC(song)["title"]), ("New", ["Song"]))
                self.assertEqual({name.upper() for name in FLAC(song).keys()}, {"ENCODER", "TITLE", "LYRICS"})
                lyrics.write_inside(song, "")
                self.assertEqual((lyrics.read_inside(song), sorted(name.upper() for name, _ in FLAC(song).tags)), (None, ["ENCODER", "TITLE"]))

    def test_an_mp3(self):
        song = self.root / "Song.mp3"
        tags = ID3()
        tags.add(USLT(encoding=3, lang="eng", desc="", text=PLAIN))
        tags.add(TXXX(encoding=3, desc="LYRICS", text=["other"]))
        tags.add(SYLT(encoding=3, lang="eng", format=2, type=1, desc="", text=[("Line", 1000)]))
        self.assertEqual(lyrics.inside(tags), PLAIN)
        lyrics.remove(tags)
        self.assertEqual((lyrics.inside(tags), list(tags.keys())), (None, []))
        self.assertFalse(song.exists())

    @unittest.skipUnless(shutil.which("ffmpeg"), "FFmpeg is not installed")
    def test_every_format(self):
        for suffix in sorted(AUDIO_EXTS - {".aac"}):
            with self.subTest(suffix=suffix):
                song = self.root / ("Song" + suffix)
                subprocess.run(["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i", "sine=440:d=0.3", song], check=True)
                self.assertIsNone(lyrics.read_inside(song))
                lyrics.write_inside(song, SYNCED)
                self.assertEqual(lyrics.read_inside(song), SYNCED)
                lyrics.write_inside(song, "")
                self.assertIsNone(lyrics.read_inside(song))
                self.assertGreater(MutagenFile(song).info.length, 0.2)

    def test_a_tag_without_text_is_no_lyrics(self):
        for text, kind in (("", None), (" \n", None), ("x" * (lyrics.LONGEST + 1), "plain")):
            song = self.flac(LYRICS=text)
            self.assertEqual((lyrics.read_inside(song), lyrics.kind_inside(FLAC(song).tags), lyrics.has_any_inside(song)), (None, kind, kind is not None))

    def test_a_file_that_cannot_be_read_has_none(self):
        song = self.root / "Song.flac"
        song.write_bytes(b"no audio")
        self.assertIsNone(lyrics.read_inside(song))


class DownloadTests(FileCase):
    """The tags of a download are written before it goes to the library or a review."""

    TRACK = {"title": "Song", "artists": ["Artist"], "album": "Album", "spotify_track_id": "1" * 22}

    def setUp(self):
        super().setUp()
        self.config = self.root / "settings.sqlite3"
        playlist_config._write_playlist_settings([], self.config)
        self.enterContext(patch.object(lyrics_settings, "CONFIG_FILE", self.config))
        self.enterContext(patch.object(lyrics.state_store, "STATE_DIR", self.root / "state"))
        self.enterContext(patch.object(lyrics, "now_utc", side_effect=lambda: self.now))
        self.now = NOW

    def downloaded(self, keep, text=SYNCED):
        lyrics_settings.save_settings(self.config, {"keep": keep, "look_up": True, "songs": "playlists", "plain": True})
        song = self.flac(**({"LYRICS": text} if text else {}))
        tag_writer.write_track_metadata(song, self.TRACK)
        return lyrics.read_inside(song)

    def test_lyrics_of_a_download_stay_unless_the_file_must_not_have_any(self):
        self.assertEqual([self.downloaded(keep) for keep in ("beside", "inside_only", "both", "beside_only", "none")], [SYNCED, SYNCED, SYNCED, None, None])

    def test_they_are_kept_for_the_file_beside_the_song(self):
        self.downloaded("none")
        self.assertIsNone(lyrics.from_download("1" * 22))
        self.downloaded("beside_only")
        self.assertEqual(lyrics.from_download("1" * 22), SYNCED)
        self.downloaded("beside_only", text=None)
        self.assertEqual(lyrics.from_download("1" * 22), SYNCED)
        # A download that nobody approved is forgotten some day.
        self.now += timedelta(days=91)
        self.assertIsNone(lyrics.from_download("1" * 22))
        lyrics.forget_download("1" * 22)
        lyrics.forget_download("2" * 22)
        self.assertEqual(json.loads(lyrics.downloads_file().read_text()), {})

    def test_a_download_goes_on_without_the_settings(self):
        lyrics_settings.CONFIG_FILE.write_bytes(b"damaged")
        song = self.flac(LYRICS=PLAIN)
        with self.assertLogs(tag_writer.LOG, "WARNING"):
            tag_writer.write_track_metadata(song, self.TRACK)
        self.assertEqual((lyrics.read_inside(song), FLAC(song)["title"]), (PLAIN, ["Song"]))


class LrclibTests(unittest.TestCase):
    def setUp(self):
        self.get = self.enterContext(patch.object(lrclib.requests.Session, "get", autospec=True))
        self.clock, self.time = [100.0], [NOW]
        self.enterContext(patch.object(lrclib, "monotonic", side_effect=lambda: self.clock[0]))
        self.sleep = self.enterContext(patch.object(lrclib, "sleep", side_effect=lambda seconds: self.clock.__setitem__(0, self.clock[0] + seconds)))
        self.enterContext(patch.object(lrclib, "now_utc", side_effect=lambda: self.time[0]))
        self.enterContext(patch.multiple(lrclib, next_request=0.0, waits_until=None))

    def asked(self):
        return [(call.args[1], call.kwargs["params"]) for call in self.get.call_args_list]

    def test_a_song_with_its_names_and_length(self):
        self.get.return_value = answer(body=record())
        self.assertEqual(lrclib.find("Song", "Artist", "Album", 200.4), {"synced": SYNCED, "plain": PLAIN, "instrumental": False})
        self.assertEqual(self.asked(), [("https://lrclib.net/api/get", {"track_name": "Song", "artist_name": "Artist", "album_name": "Album", "duration": 200})])
        lrclib.find("Song", "Artist", "", 200)
        self.assertNotIn("album_name", self.asked()[1][1])

    def test_no_match_and_no_lyrics(self):
        for reply in (answer(404, {"code": 404}), answer(400, {}), answer(body=record(plainLyrics=None, syncedLyrics=None)),
                      answer(body=record(plainLyrics=" ", syncedLyrics=5)), answer(body=[])):
            with self.subTest(reply=reply.status_code):
                self.get.return_value = reply
                self.assertIsNone(lrclib.find("Song", "Artist", "Album", 200))
        self.get.return_value = answer(body=record(syncedLyrics=None))
        self.assertEqual(lrclib.find("Song", "Artist", "Album", 200), {"synced": "", "plain": PLAIN, "instrumental": False})
        self.get.return_value = answer(body=record(plainLyrics=None, syncedLyrics=None, instrumental=True))
        self.assertEqual(lrclib.find("Song", "Artist", "Album", 200), {"synced": "", "plain": "", "instrumental": True})
        # Someone may have marked a song with lyrics by mistake.
        self.get.return_value = answer(body=record(instrumental=True))
        self.assertFalse(lrclib.find("Song", "Artist", "Album", 200)["instrumental"])

    def test_requests_name_beetlist_and_keep_their_distance(self):
        self.get.return_value = answer(404, {})
        for _ in range(3):
            lrclib.find("Song", "Artist", "", 200)
        self.assertEqual([round(call.args[0], 2) for call in self.sleep.call_args_list], [0.5, 0.5])
        self.assertIn("github.com/M4zeRain/beetlist", self.get.call_args.args[0].headers["User-Agent"])

    def test_a_requested_pause_counts_for_everyone(self):
        self.get.return_value = answer(429, {}, **{"Retry-After": "120"})
        until = (NOW + timedelta(seconds=120)).isoformat()
        for ask in (lambda: lrclib.find("Song", "Artist", "", 200), lambda: lrclib.search("song")):
            with self.assertRaises(Unavailable) as error:
                ask()
            self.assertEqual((error.exception.code, error.exception.until), ("waiting", until))
        self.assertEqual(self.get.call_count, 1)
        self.time[0] += timedelta(seconds=121)
        self.get.return_value = answer(body=record())
        self.assertIsNotNone(lrclib.find("Song", "Artist", "", 200))

    def test_a_pause_is_never_missing_or_endless(self):
        for header in ({}, {"Retry-After": "soon"}, {"Retry-After": "0"}, {"Retry-After": "9" * 30}):
            with self.subTest(header=header), patch.object(lrclib, "waits_until", None), self.assertRaises(Unavailable) as error:
                self.get.return_value = answer(429, {}, **header)
                lrclib.find("Song", "Artist", "", 200)
            self.assertTrue(timedelta(minutes=1) <= datetime.fromisoformat(error.exception.until) - NOW <= timedelta(days=1))

    def test_an_answer_that_is_none_is_no_missing_song(self):
        for reply in (answer(500, {}), answer(503, b"<html>"), answer(200, b"<html>"), answer(302, {}), requests.ConnectionError("secret words"), answer(200, b"[" * 200_000)):
            with self.subTest(reply=reply), self.assertRaises(Unavailable) as error:
                self.get.side_effect = [reply]
                lrclib.find("Song", "Artist", "", 200)
            self.assertEqual(error.exception.code, "unreachable")

    def test_a_search_shows_songs_with_their_lyrics(self):
        self.get.return_value = answer(body=[record(), record(id=6, syncedLyrics=None), record(id=7, plainLyrics=None, syncedLyrics=None),
                                             record(id="8"), record(id=9, trackName=None), None])
        first, second = lrclib.search("song artist")
        self.assertEqual(self.asked(), [("https://lrclib.net/api/search", {"q": "song artist"})])
        self.assertEqual({name: first[name] for name in ("id", "title", "artist", "album", "length", "lyrics", "synced")},
                         {"id": "lrclib:5", "title": "Song", "artist": "Artist", "album": "Album", "length": 200.0, "lyrics": SYNCED, "synced": True})
        self.assertEqual((second["lyrics"], second["synced"]), (PLAIN, False))
        self.get.return_value = answer(body={"message": "no list"})
        with self.assertRaises(Unavailable):
            lrclib.search("song")


if __name__ == "__main__":
    unittest.main()
