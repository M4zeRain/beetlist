import os
import shutil
import stat
import subprocess
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from own_music_case import OwnMusicCase, write_song

import own_music
import own_music_archive


class FindMusicTests(OwnMusicCase):
    def test_an_album_waits_until_it_stops_changing(self):
        folder = self.album()
        self.scanner.scan()
        self.assertEqual(own_music.load_imports(), [])
        self.assertEqual(own_music.load_status()["copying"], ["Some Album"])
        self.clock += 40
        write_song(folder / "03 Song 3.flac", title="Song 3", artist="Artist", album="Album", tracknumber=3)
        self.scanner.scan()
        self.clock += 40
        self.scanner.scan()
        self.assertEqual(own_music.load_imports(), [])
        self.clock += 40
        self.scanner.scan()
        [record] = own_music.load_imports()
        self.assertEqual((record["status"], record["source"], record["kind"]), ("waiting", "Some Album", "folder"))
        self.assertEqual(self.names(record), ["01 Song 1.flac", "02 Song 2.flac", "03 Song 3.flac"])
        self.assertEqual([song["title"] for song in record["songs"]], ["Song 1", "Song 2", "Song 3"])
        self.assertEqual({song["group"] for song in record["songs"]}, {"album-1"})
        song = record["songs"][0]
        self.assertEqual((song["format"], song["lossless"], song["track"], song["problem"]), ("FLAC", True, 1, None))
        self.assertGreater(song["length"], 0)
        self.assertEqual(own_music.load_status()["copying"], [])

    def test_unfinished_downloads_are_left_alone(self):
        folder = self.album()
        for name in ("04.flac.part", "05.flac.crdownload", ".~06.flac"):
            with self.subTest(name):
                (folder / name).write_bytes(b"half")
                self.assertEqual(self.scan(), [] if not name.startswith(".") else own_music.load_imports())
                (folder / name).unlink()
        self.assertEqual(len(self.scan()), 1)

    def test_discs_are_one_album_and_other_folders_are_not(self):
        for disc in ("CD1", "Disc 2"):
            self.album(f"Box/{disc}", songs=1, discnumber=disc[-1])
        self.album("Box/Artwork", songs=0)
        (self.inbox / "Box/Artwork").mkdir()
        (self.inbox / "Box/Artwork/front.jpg").write_bytes(b"image")
        self.album("Box/Bonus", songs=1, album="Other")
        records = {record["source"]: record for record in self.scan()}
        self.assertEqual(sorted(records), ["Box", "Box/Bonus"])
        self.assertEqual(self.names(records["Box"]), ["CD1/01 Song 1.flac", "Disc 2/01 Song 1.flac"])
        self.assertEqual({song["group"] for song in records["Box"]["songs"]}, {"album-1"})
        self.assertEqual([name for name, *_ in records["Box"]["signature"]],
                         ["Artwork/front.jpg", "CD1/01 Song 1.flac", "Disc 2/01 Song 1.flac"])

    def test_unrelated_songs_stay_single_songs(self):
        write_song(self.inbox / "loose.flac", title="Loose", artist="One", album="Album")
        write_song(self.inbox / "Mix/a.flac", title="A", artist="One", album="First")
        write_song(self.inbox / "Mix/b.flac", title="B", artist="Two", album="Second")
        write_song(self.inbox / "Mix/c.flac", title="C", artist="Two", album="Second")
        records = {record["source"]: record for record in self.scan()}
        self.assertEqual([song["group"] for song in records["loose.flac"]["songs"]], [None])
        self.assertEqual([song["group"] for song in records["Mix"]["songs"]], [None, "album-1", "album-1"])

    def test_a_compilation_is_one_album(self):
        for number, artist in enumerate(("One", "Two", "Three"), 1):
            write_song(self.inbox / "Hits" / f"{number}.flac", title=f"T{number}", artist=artist, album="Hits", tracknumber=number)
        [record] = self.scan()
        self.assertEqual({song["group"] for song in record["songs"]}, {"album-1"})

    def test_songs_without_names_and_other_files_are_reported(self):
        folder = self.album(songs=1)
        write_song(folder / "Track01.flac")
        (folder / "old.wma").write_bytes(b"windows")
        (folder / "broken.flac").write_bytes(b"not audio")
        (folder / "booklet.pdf").write_bytes(b"pdf")
        (folder / "rip.log").write_bytes(b"log")
        [record] = self.scan()
        problems = {song["name"]: song["problem"] for song in record["songs"]}
        self.assertEqual(problems, {"01 Song 1.flac": None, "Track01.flac": "names", "broken.flac": "unreadable", "old.wma": "format"})
        self.assertEqual(record["ignored"], ["booklet.pdf", "rip.log"])

    def test_a_whole_cd_in_one_file_is_not_offered_as_a_song(self):
        write_song(self.inbox / "Rip/album.flac", title="Album", artist="Artist")
        cue = self.inbox / "Rip/album.cue"
        cue.write_text('FILE "album.flac" WAVE\n  TRACK 01 AUDIO\n  TRACK 02 AUDIO\n')
        self.assertEqual([song["problem"] for song in self.scan()[0]["songs"]], ["cue"])
        cue.write_text('FILE "album.flac" WAVE\n  TRACK 01 AUDIO\nFILE "other.flac" WAVE\n  TRACK 02 AUDIO\n')
        os.utime(cue, (1, 1))
        self.assertEqual([song["problem"] for song in self.scan()[0]["songs"]], [None])

    def test_links_are_never_followed(self):
        outside = write_song(self.root / "outside/secret.flac", title="Secret", artist="Artist")
        (self.inbox / "link.flac").symlink_to(outside)
        (self.inbox / "folder").symlink_to(outside.parent)
        self.assertEqual(self.scan(), [])

    def test_a_changed_folder_is_read_again_and_a_removed_one_disappears(self):
        folder = self.album()
        [before] = self.scan()
        write_song(folder / "02 Song 2.flac", title="New name", artist="Artist", album="Album", tracknumber=2, comment="longer")
        self.scanner.scan()
        self.assertEqual([row["status"] for row in own_music.load_imports()], ["outdated"])
        self.clock += 61
        self.scanner.scan()
        [after] = own_music.load_imports()
        self.assertEqual(after["songs"][1]["title"], "New name")
        self.assertNotEqual(after["key"], before["key"])
        shutil.rmtree(folder)
        self.scanner.scan()
        self.assertEqual(own_music.load_imports(), [])
        self.assertEqual([path.name for path in (self.own / "work").iterdir()], ["status.json"])

    def test_an_approved_import_is_not_read_again(self):
        folder = self.album()
        [record] = self.scan()
        own_music.save_import({**record, "status": "approved"})
        shutil.rmtree(folder)
        self.scanner.scan()
        self.assertEqual([row["status"] for row in own_music.load_imports()], ["approved"])

    def test_an_unreadable_folder_names_the_problem(self):
        self.album()
        with patch.object(own_music, "read_song", side_effect=PermissionError(13, "Permission denied", "01 Song 1.flac")):
            [record] = self.scan()
        self.assertEqual((record["status"], record["problem"]), ("problem", "access"))
        # It is tried again once the files are readable, without another change to them.
        self.clock += own_music.RETRY_AFTER
        self.scanner.scan()
        self.assertEqual([row["status"] for row in own_music.load_imports()], ["waiting"])

    def test_a_folder_without_access_does_not_stop_the_others(self):
        self.album("Locked")
        self.album("Box/Inner")
        self.album("Listable")
        self.album("Open")
        for name, mode in (("Locked", 0), ("Box/Inner", 0), ("Listable", 0o444)):
            (self.inbox / name).chmod(mode)
            self.addCleanup((self.inbox / name).chmod, 0o755)
        found = {record["source"]: record for record in self.scan()}
        self.assertEqual({name: (record["status"], record["problem"], record["detail"]) for name, record in found.items()},
                         {"Locked": ("problem", "access", "Locked"), "Box/Inner": ("problem", "access", "Inner"),
                          "Listable": ("problem", "access", "Listable"), "Open": ("waiting", None, None)})
        (self.inbox / "Locked").chmod(0o755)
        self.scan()
        self.assertEqual({record["source"]: record["status"] for record in self.scan()}["Locked"], "waiting")

    def test_a_name_that_is_no_valid_text_is_read_like_any_other(self):
        folder = self.inbox / os.fsdecode(b"Caf\xe9")
        write_song(folder / os.fsdecode(b"\xe9.flac"), title="Song", artist="Artist")
        [record] = self.scan()
        self.assertEqual(record["status"], "waiting")
        self.assertTrue(own_music.song_path(record, record["songs"][0]).is_file())
        self.scanner.scan()
        self.assertEqual([row["key"] for row in own_music.load_imports()], [record["key"]])

    def test_an_unexpected_error_is_reported_once(self):
        self.album("A")
        self.album("B")
        real = own_music.read_song

        def read(path):
            if "A" in path.parts:
                raise RuntimeError("strange file")
            return real(path)

        with patch.object(own_music, "read_song", side_effect=read), self.assertLogs(own_music.LOG, "ERROR"):
            found = {record["source"]: record for record in self.scan()}
        self.assertEqual([(found[name]["status"], found[name]["problem"]) for name in "AB"], [("problem", "unknown"), ("waiting", None)])
        self.clock += own_music.RETRY_AFTER
        self.scanner.scan()
        self.assertEqual({record["key"] for record in own_music.load_imports()}, {record["key"] for record in found.values()})

    def test_a_record_that_cannot_be_saved_leaves_no_files(self):
        self.album()
        self.scanner.scan()
        self.clock += 61
        with patch.object(own_music, "save_import", side_effect=OSError(28, "No space left on device")), self.assertRaises(OSError):
            self.scanner.scan()
        self.assertEqual([path.name for path in (self.own / "work").iterdir()], ["status.json"])

    def test_folders_of_an_interrupted_reading_are_removed(self):
        self.album()
        [record] = self.scan()
        (self.own / "work" / ("a" * 32) / "unpacked").mkdir(parents=True)
        own_music.remove_unfinished()
        self.assertEqual(sorted(path.name for path in (self.own / "work").iterdir()), sorted([record["key"], "status.json"]))

    def test_nothing_happens_without_the_folder(self):
        with patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_DIR": ""}):
            self.assertIsNone(own_music.root())
            self.assertEqual(own_music.load_imports(), [])

    @unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
    def test_a_damaged_file_is_found_by_decoding_it(self):
        source = self.root / "tone.flac"
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", "sine=duration=20", "-metadata", "title=T",
                        "-metadata", "artist=A", source], check=True, timeout=30)
        whole, half = self.inbox / "whole.flac", self.inbox / "half.flac"
        shutil.copyfile(source, whole)
        half.write_bytes(source.read_bytes()[:source.stat().st_size // 2])
        with patch.object(own_music, "has_ffmpeg", return_value=True):
            records = {record["source"]: record["songs"][0]["problem"] for record in self.scan()}
        self.assertEqual(records, {"whole.flac": None, "half.flac": "damaged"})


class ArchiveTests(OwnMusicCase):
    def setUp(self):
        super().setUp()
        self.song = write_song(self.root / "song.flac", title="Song", artist="Artist", album="Album").read_bytes()

    def archive(self, *entries, name="album.zip", compression=zipfile.ZIP_DEFLATED):
        path = self.inbox / name
        with zipfile.ZipFile(path, "w", compression) as archive:
            for entry, data in entries:
                archive.writestr(entry, data)
        return path

    def problem(self, *entries):
        for path in self.inbox.iterdir():
            path.unlink()
        self.archive(*entries)
        [record] = self.scan()
        self.assertEqual((record["status"], record["songs"]), ("problem", []))
        self.assertFalse((own_music.work_folder(record["key"]) / "unpacked").exists())
        return record["problem"]

    def test_a_zip_is_unpacked_under_names_of_our_own(self):
        original = self.archive(("Album/01 Song.flac", self.song), ("../../escape.flac", self.song), ("/root.flac", self.song),
                                ("Album/01 Song.flac", self.song), ("Album/cover.jpg", b"image"), ("Album/notes.txt", b"text"),
                                ("__MACOSX/._01 Song.flac", b"mac"))
        [record] = self.scan()
        self.assertEqual((record["status"], record["kind"]), ("waiting", "zip"))
        self.assertEqual(self.names(record), ["../../escape.flac", "/root.flac", "Album/01 Song.flac", "Album/01 Song.flac"])
        unpacked = own_music.work_folder(record["key"]) / "unpacked"
        self.assertEqual(sorted(path.name for path in unpacked.iterdir()), ["1.flac", "2.flac", "3.flac", "4.flac", "5.jpg"])
        self.assertEqual({path.name for path in self.root.iterdir()}, {"own-music", "song.flac"})
        self.assertEqual(record["ignored"], ["Album/notes.txt"])
        self.assertEqual([Path(own_music.song_path(record, song)).parent for song in record["songs"]], [unpacked] * 4)
        self.assertTrue(original.exists())

    def test_names_from_other_systems_are_readable(self):
        path = self.archive(("Žemė.flac", self.song))
        data = bytearray(path.read_bytes())
        # Some tools save UTF-8 names without saying so.
        for header, offset in ((b"PK\x03\x04", 7), (b"PK\x01\x02", 9)):
            data[data.index(header) + offset] &= ~0x08
        path.write_bytes(data)
        with zipfile.ZipFile(path) as archive:
            self.assertNotEqual(archive.namelist(), ["Žemė.flac"])
        self.assertEqual(self.names(self.scan()[0]), ["Žemė.flac"])

    def test_harmful_and_broken_archives_are_refused(self):
        link = zipfile.ZipInfo("link.flac")
        link.external_attr = (stat.S_IFLNK | 0o777) << 16
        self.assertEqual(self.problem((link, "/etc/passwd")), "zip_link")
        self.assertEqual(self.problem(("song.flac", self.song), ("more.zip", b"PK")), "zip_nested")
        self.assertEqual(self.problem(("notes.txt", b"text")), "no_audio")
        with patch.object(own_music_archive, "MAX_FILES", 2):
            self.assertEqual(self.problem(*((f"{number}.flac", self.song) for number in range(3))), "too_many")
        with patch.object(own_music_archive, "MAX_FILE_BYTES", 1000):
            self.assertEqual(self.problem(("bomb.flac", bytes(2000))), "too_large")
        with patch.object(own_music_archive, "MAX_TOTAL_BYTES", 1500):
            self.assertEqual(self.problem(("a.flac", bytes(1000)), ("b.flac", bytes(1000))), "too_large")
        with patch.object(own_music_archive, "free_bytes", return_value=own_music_archive.KEEP_FREE + 10):
            self.assertEqual(self.problem(("song.flac", self.song)), "no_space")

    def test_sizes_are_counted_while_unpacking(self):
        path = self.archive(("bomb.flac", bytes(5000)))
        size = (5000).to_bytes(4, "little")
        path.write_bytes(path.read_bytes().replace(size, (10).to_bytes(4, "little")))
        [record] = self.scan()
        self.assertEqual(record["status"], "problem")
        self.assertIn(record["problem"], ("zip_damaged", "too_large"))

    def test_damaged_data_is_found_in_every_kind_of_compression(self):
        for compression in (zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2, zipfile.ZIP_LZMA):
            with self.subTest(compression=compression):
                path = self.archive(("song.flac", os.urandom(5000) + self.song), compression=compression)
                data = bytearray(path.read_bytes())
                data[60:3000] = bytes(2940)
                path.write_bytes(data)
                os.utime(path, (compression, compression))
                [record] = self.scan()
                self.assertEqual((record["status"], record["problem"]), ("problem", "zip_damaged"))

    def test_a_whole_cd_in_an_archive_is_found_too(self):
        cue = 'FILE "album.flac" WAVE\n  TRACK 01 AUDIO\n  TRACK 02 AUDIO\n'
        self.archive(("Rip/album.flac", self.song), ("Rip/album.cue", cue))
        [record] = self.scan()
        self.assertEqual([song["problem"] for song in record["songs"]], ["cue"])
        self.assertEqual(record["ignored"], ["Rip/album.cue"])

    def test_encrypted_and_cut_off_archives_are_refused(self):
        path = self.archive(("song.flac", self.song), compression=zipfile.ZIP_STORED)
        data = path.read_bytes()
        flagged = bytearray(data)
        flagged[data.index(b"PK\x01\x02") + 8] |= 1
        path.write_bytes(flagged)
        self.assertEqual(self.scan()[0]["problem"], "zip_encrypted")
        path.write_bytes(data[:len(data) // 2])
        self.assertEqual(self.scan()[0]["problem"], "zip_damaged")


if __name__ == "__main__":
    unittest.main()
