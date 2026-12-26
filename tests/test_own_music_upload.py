import errno
import io
import os
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from own_music_case import FIRST, OwnMusicCase

import own_music_archive
import own_music_upload
from own_music_upload import UploadProblem, WrongOffset


def listed(*names, size=10):
    return [{"name": name, "size": size, "modified": 1} for name in names]


class Disconnected(io.BytesIO):
    """A browser that goes away halfway."""

    def read(self, size=-1):
        if data := super().read(size):
            return data
        raise OSError("request data read error")


class UploadCase(OwnMusicCase):
    def setUp(self):
        super().setUp()
        self.requests = self.root / "requests"
        self.requests.mkdir(exist_ok=True)
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests)}))
        self.uploads = self.own / "uploads"

    def refused(self, files, goal=None, *, code):
        with self.assertRaises(UploadProblem) as caught:
            own_music_upload.start(files, goal)
        self.assertEqual(caught.exception.code, code)

    def send(self, upload, number, data, offset=0):
        return own_music_upload.receive(upload["id"], number, offset, io.BytesIO(data), len(data))

    def upload(self, files, goal=None):
        """Send whole files, given as names with their content, and finish."""
        upload = own_music_upload.start([{"name": name, "size": len(data), "modified": 1} for name, data in files.items()], goal)
        for number, data in enumerate(files.values(), 1):
            self.send(upload, number, data)
        own_music_upload.finish(upload["id"])
        return upload


class UploadTests(UploadCase):
    def test_uploads_need_a_folder_that_the_dashboard_can_change(self):
        self.assertTrue(own_music_upload.is_enabled())
        self.uploads.chmod(0o555)
        self.assertFalse(own_music_upload.is_enabled())
        self.uploads.chmod(0o755)
        with patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": ""}):
            self.assertFalse(own_music_upload.is_enabled())
        self.uploads.rmdir()
        self.assertFalse(own_music_upload.is_enabled())

    def test_a_file_arrives_in_pieces(self):
        upload = own_music_upload.start([{"name": "Song.flac", "size": 8, "modified": 1}])
        self.assertEqual((upload["received"], upload["size"], upload["finished"]), ([0], 8, False))
        self.assertEqual(self.send(upload, 1, b"abcde"), 5)
        self.assertEqual(self.send(upload, 1, b"fgh", 5), 8)
        [row] = own_music_upload.load_uploads()
        self.assertEqual((row["received"], row["name"]), ([8], "Song.flac"))
        own_music_upload.finish(upload["id"])
        self.assertTrue(own_music_upload.load_uploads()[0]["finished"])
        self.assertEqual((self.uploads / upload["id"] / "1").read_bytes(), b"abcdefgh")

    def test_a_lost_connection_keeps_what_arrived(self):
        upload = own_music_upload.start([{"name": "Song.flac", "size": 8, "modified": 1}])
        with self.assertRaises(OSError):
            own_music_upload.receive(upload["id"], 1, 0, Disconnected(b"abc"), 8)
        with self.assertRaises(WrongOffset) as caught:
            self.send(upload, 1, b"abcdefgh")
        self.assertEqual(caught.exception.received, 3)
        self.assertEqual(self.send(upload, 1, b"defgh", 3), 8)

    def test_the_same_files_continue_the_same_upload(self):
        files = [{"name": "Song.flac", "size": 8, "modified": 1}]
        upload = own_music_upload.start(files)
        self.send(upload, 1, b"abc")
        again = own_music_upload.start(files)
        self.assertEqual((again["id"], again["received"]), (upload["id"], [3]))
        self.assertNotEqual(own_music_upload.start([{**files[0], "modified": 2}])["id"], upload["id"])
        wanted = own_music_upload.start(files, {"track": FIRST})
        self.assertNotEqual(wanted["id"], upload["id"])

    def test_the_same_files_continue_an_upload_that_was_for_something(self):
        files = [{"name": "Song.flac", "size": 8, "modified": 1}]
        upload = own_music_upload.start(files, {"track": FIRST})
        again = own_music_upload.start(files)
        self.assertEqual((again["id"], again["goal"]), (upload["id"], {"track": FIRST}))

    def test_more_than_was_announced_is_refused(self):
        upload = own_music_upload.start([{"name": "Song.flac", "size": 4, "modified": 1}])
        with self.assertRaises(ValueError):
            self.send(upload, 1, b"abcde")
        for number in (0, 2):
            with self.assertRaises(LookupError):
                self.send(upload, number, b"a")
        self.assertEqual(own_music_upload.load_uploads()[0]["received"], [0])

    def test_two_windows_cannot_write_at_once(self):
        upload = own_music_upload.start([{"name": "Song.flac", "size": 4, "modified": 1}])

        class Other(io.BytesIO):
            def read(inner, size=-1):
                with self.assertRaises(UploadProblem) as caught:
                    self.send(upload, 1, b"xxxx")
                self.assertEqual(caught.exception.code, "busy")
                return super().read(size)

        self.assertEqual(own_music_upload.receive(upload["id"], 1, 0, Other(b"abcd"), 4), 4)
        self.assertEqual((self.uploads / upload["id"] / "1").read_bytes(), b"abcd")

    def test_only_a_complete_upload_can_be_finished(self):
        upload = own_music_upload.start(listed("1.flac", "2.flac", size=3))
        self.send(upload, 1, b"abc")
        with self.assertRaises(UploadProblem) as caught:
            own_music_upload.finish(upload["id"])
        self.assertEqual(caught.exception.code, "incomplete")
        self.send(upload, 2, b"abc")
        own_music_upload.finish(upload["id"])
        own_music_upload.finish(upload["id"])
        with self.assertRaises(UploadProblem):
            self.send(upload, 2, b"")
        with self.assertRaises(UploadProblem) as caught:
            own_music_upload.cancel(upload["id"])
        self.assertEqual(caught.exception.code, "finished")

    def test_an_upload_can_be_finished_again_while_the_monitor_takes_it(self):
        upload = self.upload({"1.flac": b"abc"})
        folder = self.uploads / upload["id"]
        (folder / "1").unlink()
        own_music_upload.finish(upload["id"])
        (folder / "taken").touch()
        own_music_upload.finish(upload["id"])
        self.assertEqual(own_music_upload.load_uploads(), [])

    def test_an_upload_that_the_monitor_cannot_take_can_be_discarded(self):
        upload = self.upload({"1.flac": b"abc"})
        folder = self.uploads / upload["id"]
        (folder / "problem.json").write_text('{"code": "name"}')
        self.assertEqual(own_music_upload.load_uploads()[0]["problem"], "name")
        own_music_upload.cancel(upload["id"])
        # Some of its files can be where only the monitor can delete them.
        self.assertEqual((own_music_upload.load_uploads(), (folder / "cancelled").exists()), ([], True))
        with self.assertRaises(LookupError):
            own_music_upload.finish(upload["id"])

    def test_a_complete_upload_that_cannot_be_read_is_still_listed(self):
        upload = self.upload({"1.flac": b"abc"})
        folder = self.uploads / upload["id"]
        (folder / "upload.json").write_text("[" * 100_000)
        (folder / "problem.json").write_text('{"code": "damaged"}')
        [row] = own_music_upload.load_uploads()
        self.assertEqual((row["id"], row["name"], row["problem"], row["finished"]), (upload["id"], None, "damaged", True))
        own_music_upload.cancel(upload["id"])
        self.assertEqual(own_music_upload.load_uploads(), [])

    def test_a_lower_limit_does_not_hide_an_upload(self):
        self.upload({"1.flac": b"abc"})
        with patch.object(own_music_archive, "MAX_FILE_BYTES", 2):
            self.assertEqual(len(own_music_upload.load_uploads()), 1)

    def test_a_cancelled_upload_is_gone(self):
        upload = own_music_upload.start(listed("1.flac"))
        self.send(upload, 1, b"abc")
        own_music_upload.cancel(upload["id"])
        self.assertEqual((own_music_upload.load_uploads(), list(self.uploads.iterdir())), ([], []))
        # A piece that arrives just now can't bring it back.
        half = own_music_upload.start(listed("2.flac"))
        with patch.object(own_music_upload.shutil, "rmtree"):
            own_music_upload.cancel(half["id"])
        with self.assertRaises(LookupError):
            self.send(half, 1, b"abc")
        for call in (lambda: self.send(upload, 1, b"d", 3), lambda: own_music_upload.finish(upload["id"]), lambda: own_music_upload.cancel(upload["id"])):
            with self.assertRaises(LookupError):
                call()
        with self.assertRaises(LookupError):
            own_music_upload.cancel("../inbox")

    def test_names_that_could_leave_the_folder_are_refused(self):
        for name in ("../a.flac", "/a.flac", "a/../b.flac", "a//b.flac", "./a.flac", "a/", "", ".a.flac", "a/.b/c.flac", "a\\b.flac", "a\nb.flac", "a\0.flac",
                     "a\u2028.flac", "\ud800.flac", " a.flac", "a /b.flac", "é" * 126 + ".flac", "/".join("a" * 9) + ".flac", 5, None):
            with self.subTest(name):
                self.refused([{"name": name, "size": 1, "modified": 1}], code="name")
        for names in (("a.flac", "A.flac"), ("a.flac", "a.flac/b.flac"), ("\u00e9.flac", "e\u0301.flac")):
            with self.subTest(names):
                self.refused(listed(*names), code="twice")
        self.assertEqual(own_music_upload.start(listed("Sigur Rós/( )/01 – Untitled #1.flac"))["name"], "Sigur Rós")

    def test_only_music_and_what_belongs_to_it_can_be_uploaded(self):
        for name in ("a.pdf", "a.exe", "a", "a.wma"):
            with self.subTest(name):
                self.refused(listed("b.flac", name), code="kind")
        self.refused(listed("cover.jpg", "a.cue"), code="no_music")
        own_music_upload.start(listed("a.zip"))
        own_music_upload.start(listed("A/a.FLAC", "A/cover.JPG", "A/a.cue"))

    def test_damaged_requests_are_refused(self):
        for files in (None, [], {}, ["a.flac"], [{"name": "a.flac"}], [{"name": "a.flac", "size": 0, "modified": 1}], [{"name": "a.flac", "size": True, "modified": 1}],
                      [{"name": "a.flac", "size": 1, "modified": "x"}]):
            with self.subTest(files), self.assertRaises(ValueError):
                own_music_upload.start(files)
        for goal in ("x", {}, {"track": "x"}, {"playlist": 5}, {"playlist": "../x"}, {"cover": "x", "songs": [1]}, {"cover": "a" * 32, "songs": []},
                     {"cover": "a" * 32, "songs": ["1"]}, {"track": FIRST, "playlist": "road"}):
            with self.subTest(goal), self.assertRaises(ValueError):
                own_music_upload.start(listed("a.flac"), goal)
        self.refused(listed("a.flac", "b.flac"), {"track": FIRST}, code="one_song")
        self.refused(listed("a.zip"), {"track": FIRST}, code="one_song")
        for names in (("a.flac",), ("a.webp",), ("a.jpg", "b.jpg")):
            self.refused(listed(*names), {"cover": "a" * 32, "songs": [1]}, code="cover")
        self.refused(listed("a.jpg", size=30 * 1024 ** 2), {"cover": "a" * 32, "songs": [1]}, code="cover")
        self.assertEqual(own_music_upload.start(listed("a.jpg"), {"cover": "a" * 32, "songs": [1]})["goal"], {"cover": "a" * 32, "songs": [1]})

    def test_the_limits_count_before_anything_is_sent(self):
        with patch.multiple(own_music_archive, MAX_FILE_BYTES=100, MAX_TOTAL_BYTES=150, MAX_FILES=3):
            self.refused(listed("a.flac", size=101), code="too_large")
            self.refused(listed("a.flac", "b.flac", size=80), code="too_large")
            self.refused(listed("a.flac", "b.flac", "c.flac", "d.flac"), code="too_many")
        self.assertEqual(list(self.uploads.iterdir()), [])

    def test_the_disk_never_fills_up(self):
        with patch.object(own_music_archive, "free_bytes", return_value=own_music_archive.KEEP_FREE + 100):
            self.refused(listed("a.flac", size=101), code="no_space")
            upload = own_music_upload.start(listed("a.flac", size=60))
            # The other upload still needs its space.
            self.refused(listed("b.flac", size=60), code="no_space")
            self.send(upload, 1, b"a" * 30)
            own_music_upload.start(listed("b.flac", size=60))
        with patch.object(own_music_archive, "free_bytes", return_value=own_music_archive.KEEP_FREE):
            with self.assertRaises(UploadProblem) as caught:
                self.send(upload, 1, b"a", 30)
            self.assertEqual(caught.exception.code, "no_space")

    def test_a_disk_that_fills_up_keeps_what_arrived(self):
        upload = own_music_upload.start(listed("a.flac", size=6))
        written = []

        class Small(io.FileIO):
            """A disk that takes two bytes at a time, and four in all."""

            def write(self, data):
                if len(written) == 2:
                    raise OSError(errno.ENOSPC, "No space left on device")
                written.append(1)
                return super().write(bytes(data)[:2])

        real = open
        with patch.object(own_music_upload, "open", lambda descriptor, mode, **values: Small(descriptor, mode) if mode == "ab" else real(descriptor, mode, **values),
                          create=True):
            with self.assertRaises(UploadProblem) as caught:
                self.send(upload, 1, b"abcdef")
        self.assertEqual((caught.exception.code, (self.uploads / upload["id"] / "1").read_bytes()), ("no_space", b"abcd"))
        self.assertEqual(self.send(upload, 1, b"ef", 4), 6)

    def test_there_is_a_limit_for_unfinished_uploads(self):
        for number in range(own_music_upload.MAX_OPEN):
            own_music_upload.start(listed(f"{number}.flac"))
        self.refused(listed("more.flac"), code="too_many_open")
        self.assertEqual(own_music_upload.start(listed("0.flac"))["received"], [0])

    def test_the_list_says_which_uploads_were_left(self):
        upload = own_music_upload.start(listed("Album/1.flac", "Album/2.flac"))
        self.send(upload, 1, b"abc")
        self.assertTrue(own_music_upload.load_uploads()[0]["active"])
        old = time.time() - 120
        for path in (*(self.uploads / upload["id"]).iterdir(), self.uploads / upload["id"]):
            os.utime(path, (old, old))
        self.assertFalse(own_music_upload.load_uploads()[0]["active"])
        (self.uploads / "notes").mkdir()
        (self.uploads / ("b" * 32)).mkdir()
        self.assertEqual(len(own_music_upload.load_uploads()), 1)

    def test_links_in_the_folder_are_not_followed(self):
        upload = own_music_upload.start(listed("a.flac"))
        outside = self.root / "outside"
        outside.write_bytes(b"")
        (self.uploads / upload["id"] / "1").symlink_to(outside)
        with self.assertRaises(OSError):
            self.send(upload, 1, b"abc")
        self.assertEqual(outside.read_bytes(), b"")
        (self.uploads / ("c" * 32)).symlink_to(self.uploads / upload["id"])
        self.assertEqual(len(own_music_upload.load_uploads()), 1)


class LimitTests(unittest.TestCase):
    def test_limits_from_the_environment(self):
        for value, wanted in (("4", 4), ("0.5", 0.5), ("", 2), ("-1", 2), ("0", 2), ("much", 2), ("nan", 2), ("inf", 2)):
            with self.subTest(value), patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_MAX_FILE_GB": value}):
                self.assertEqual(own_music_archive.limit("BEETLIST_OWN_MUSIC_MAX_FILE_GB", 2), int(wanted * 1024 ** 3))


if __name__ == "__main__":
    unittest.main()
