import errno
import os
import time
import unittest
from io import BytesIO
from pathlib import Path
from unittest.mock import patch

from mediafile import Image, ImageType, MediaFile
from PIL import Image as Picture

from own_music_case import FIRST, SECOND, write_song
from test_own_music_prepare import PrepareCase
from test_own_music_upload import UploadCase

import own_music
import own_music_intake
import own_music_upload


def picture(kind="JPEG", size=(20, 20)):
    data = BytesIO()
    Picture.new("RGB", size, "red").save(data, format=kind)
    return data.getvalue()


class IntakeCase(UploadCase):
    def take(self):
        """Do what the monitor does, without the minute that copied files wait."""
        while own_music_intake.take_next(self.scanner):
            pass
        self.scanner.scan()
        return own_music.load_imports()

    def song(self, name="x.flac", **tags):
        return write_song(self.root / "source" / name, **{"title": "Song", "artist": "Artist", **tags}).read_bytes()

    def inbox_names(self):
        return sorted(str(path.relative_to(self.inbox)) for path in self.inbox.rglob("*") if path.is_file())


class IntakeTests(IntakeCase):
    def test_a_song_is_read_as_soon_as_it_arrived(self):
        self.upload({"Song.flac": self.song()})
        [record] = self.take()
        self.assertEqual((record["source"], record["kind"], record["status"], record["goal"]), ("Song.flac", "file", "waiting", None))
        self.assertEqual((list((self.own / "uploads").iterdir()), own_music_upload.load_uploads()), ([], []))
        self.assertEqual([path.name for path in (self.own / "work").iterdir() if path.name.startswith("incoming")], [])

    def test_unfinished_uploads_stay_where_they_are(self):
        own_music_upload.start([{"name": "Song.flac", "size": 5, "modified": 1}])
        self.assertEqual(self.take(), [])
        self.assertEqual(len(own_music_upload.load_uploads()), 1)

    def test_everything_goes_where_it_belongs(self):
        self.upload({"Album/CD1/1.flac": self.song(album="A"), "Album/cover.jpg": picture(), "Other/1.flac": self.song(album="B"), "Bought.zip": b"zip"})
        self.take()
        self.assertEqual(self.inbox_names(), ["Album/CD1/1.flac", "Album/cover.jpg", "Bought.zip", "Other/1.flac"])

    def test_loose_songs_share_a_folder(self):
        with patch.object(own_music_upload, "_timestamp", return_value="2026-12-26T20:15:30+00:00"), patch.dict(os.environ, {"TZ": "UTC"}):
            time.tzset()
            self.addCleanup(time.tzset)
            self.upload({"1.flac": self.song(title="One", album="A"), "2.flac": self.song(title="Two", album="A"), "Bought.zip": b"zip"})
            records = self.take()
        self.assertEqual(self.inbox_names(), ["Bought.zip", "Uploaded 2026-12-26 20.15/1.flac", "Uploaded 2026-12-26 20.15/2.flac"])
        [album] = [record for record in records if record["kind"] == "folder"]
        self.assertEqual([song["group"] for song in album["songs"]], ["album-1", "album-1"])

    def test_a_name_that_exists_gets_a_number(self):
        write_song(self.inbox / "Song.flac", title="Mine", artist="Artist")
        write_song(self.inbox / "Album.x/1.flac", title="Mine", artist="Artist")
        self.upload({"Song.flac": self.song(), "Album.x/1.flac": self.song()})
        self.take()
        self.assertEqual(self.inbox_names(), ["Album.x (2)/1.flac", "Album.x/1.flac", "Song (2).flac", "Song.flac"])

    def test_a_restart_at_any_point_loses_nothing(self):
        files = {"Album/1.flac": self.song(title="One"), "Album/2.flac": self.song(title="Two"), "Song.flac": self.song(title="Three")}
        real, calls = Path.rename, 0
        for stop in range(1, 9):
            with self.subTest(stop):
                for path in sorted(self.inbox.rglob("*"), reverse=True):
                    path.unlink() if path.is_file() else path.rmdir()
                self.upload(files, {"playlist": "road"})
                calls = 0

                def rename(path, target):
                    nonlocal calls
                    calls += 1
                    if calls == stop:
                        raise RuntimeError("The computer stopped.")
                    return real(path, target)

                with patch.object(Path, "rename", rename):
                    try:
                        while own_music_intake.take_next(self.scanner):
                            pass
                    except RuntimeError:
                        pass
                while own_music_intake.take_next(own_music.Scanner()):
                    pass
                self.assertEqual(self.inbox_names(), sorted(files))
                self.assertEqual(own_music.load_goals(), {"Album": {"playlist": "road"}, "Song.flac": {"playlist": "road"}})
        self.assertLess(calls, stop)

    def test_an_inbox_on_another_disk(self):
        real = Path.rename

        def rename(path, target):
            if Path(target).parent == self.inbox and path.parent != self.inbox:
                raise OSError(errno.EXDEV, "Invalid cross-device link")
            return real(path, target)

        self.upload({"Album/1.flac": self.song(), "Song.flac": self.song()})
        with patch.object(Path, "rename", rename):
            self.assertEqual(len(self.take()), 2)
        self.assertEqual(self.inbox_names(), ["Album/1.flac", "Song.flac"])

    def test_nothing_from_the_dashboard_is_trusted(self):
        secret = self.root / "secret"
        secret.write_text("secret")
        for number, manifest in enumerate(('{"files": [{"name": "../../x.flac", "size": 6, "modified": 1}], "goal": null, "started_at": "x"}',
                                           '{"files": [{"name": "x.flac", "size": 6, "modified": 1}], "goal": null, "started_at": "x"}', "{")):
            folder = self.uploads / (str(number) * 32)
            folder.mkdir()
            (folder / "upload.json").write_text(manifest)
            (folder / "1").symlink_to(secret)
            (folder / "finished").touch()
        with self.assertLogs(own_music_intake.LOG, "WARNING") as logs:
            self.assertEqual(self.take(), [])
        self.assertEqual((len(logs.records), self.inbox_names(), list(self.uploads.iterdir()), secret.read_text()), (3, [], [], "secret"))

    def test_forgotten_uploads_go_after_a_day(self):
        old = own_music_upload.start([{"name": "Old.flac", "size": 5, "modified": 1}])
        own_music_upload.start([{"name": "New.flac", "size": 5, "modified": 1}])
        (self.uploads / ("e" * 32)).mkdir()
        (self.uploads / "mine").mkdir()
        before = time.time() - 25 * 3600
        for folder in (self.uploads / old["id"], self.uploads / ("e" * 32), self.uploads / "mine"):
            for path in (*folder.iterdir(), folder):
                os.utime(path, (before, before))
        self.take()
        self.assertEqual([upload["name"] for upload in own_music_upload.load_uploads()], ["New.flac"])
        self.assertEqual(len(list(self.uploads.iterdir())), 2)

    def test_goals_last_as_long_as_the_files(self):
        self.upload({"Song.flac": self.song()}, {"track": FIRST})
        [record] = self.take()
        self.assertEqual(record["goal"], {"track": FIRST})
        write_song(self.inbox / "Song.flac", title="Changed", artist="Artist")
        [record] = self.scan()
        self.assertEqual((record["songs"][0]["title"], record["goal"]), ("Changed", {"track": FIRST}))
        (self.inbox / "Song.flac").unlink()
        self.scan()
        self.assertEqual(own_music.load_goals(), {})


class CoverTests(IntakeCase, PrepareCase):
    def waiting(self, files):
        self.upload(files)
        [record] = self.take()
        return record

    def cover(self, record, *songs, data=None, name="mine.jpg"):
        self.upload({name: data or picture()}, {"cover": record["key"], "songs": list(songs)})
        self.take()
        return own_music.load_import(record["key"])

    def test_a_cover_belongs_to_the_chosen_songs(self):
        record = self.waiting({"A/1.flac": self.song(title="One", album="A"), "A/2.flac": self.song(title="Two", album="A")})
        after = self.cover(record, 2)
        self.assertNotIn("cover", after["songs"][0])
        file = own_music.work_folder(record["key"]) / "covers" / after["songs"][1]["cover"]
        self.assertEqual((file.read_bytes(), file.suffix), (picture(), ".jpg"))
        self.assertNotEqual(after["updated_at"], record["updated_at"])
        again = self.cover(after, 1, 2, data=picture("PNG"), name="other.png")
        self.assertEqual([path.name for path in file.parent.iterdir()], [again["songs"][0]["cover"]])
        self.assertEqual(self.inbox_names(), ["A/1.flac", "A/2.flac"])

    def test_an_image_that_cannot_be_used_is_reported(self):
        record = self.waiting({"Song.flac": self.song()})
        for data in (b"no image", picture(size=(4001, 10))):
            after = self.cover(record, 1, data=data)
            self.assertEqual((after["error"], after["status"], after["songs"][0].get("cover")), ("cover", "waiting", None))
        self.assertIsNone(self.cover(record, 1)["error"])

    def test_a_cover_that_comes_too_late_changes_nothing(self):
        record = self.waiting({"Song.flac": self.song()})
        approved = own_music.save_import({**record, "status": "approved"})
        self.assertEqual(self.cover(record, 1), approved)
        own_music.save_import(record)
        self.assertNotIn("cover", self.cover(record, 7)["songs"][0])
        own_music.forget_import(record["key"])
        (self.inbox / "Song.flac").unlink()
        self.assertIsNone(self.cover(record, 1))

    def prepared(self, record, **options):
        self.ask(record, "approve", songs={str(song["id"]): {"tracks": [], "choice": None, "replaces": []} for song in record["songs"]},
                 **{"convert": False, "delete_originals": False, "upgrade": False, **options})
        return self.prepare(record)

    def test_the_library_copy_gets_the_cover(self):
        path = write_song(self.root / "source/own.flac", title="Song", artist="Artist")
        audio = MediaFile(path)
        audio.images = [Image(picture(size=(5, 5)), type=ImageType.front), Image(picture(size=(6, 6)), type=ImageType.back)]
        audio.save()
        record = self.waiting({"Song.flac": path.read_bytes()})
        self.assertTrue(record["songs"][0]["has_cover"])
        after = self.prepared(self.cover(record, 1))
        images = MediaFile(own_music.work_folder(record["key"]) / "ready" / after["songs"][0]["ready"]).images
        self.assertEqual([(image.type, image.data) for image in images],
                         [(ImageType.front, picture()), (ImageType.back, picture(size=(6, 6)))])
        self.assertEqual(MediaFile(self.inbox / "Song.flac").images[0].data, picture(size=(5, 5)))

    def test_the_cover_of_an_album_replaces_its_picture(self):
        record = self.waiting({"A/1.flac": self.song(title="One", album="A"), "A/2.flac": self.song(title="Two", album="A"), "A/cover.png": picture("PNG")})
        self.assertFalse(record["songs"][0]["has_cover"])
        after = self.prepared(self.cover(record, 1, 2))
        ready = own_music.work_folder(record["key"]) / "ready" / Path(after["songs"][0]["ready"]).parent
        self.assertEqual({path.name: path.read_bytes() for path in ready.glob("cover.*")}, {"cover.jpg": picture()})
        # The picture isn't in the library, so it never goes with the originals.
        self.assertEqual(after["covers"], [])


if __name__ == "__main__":
    unittest.main()
