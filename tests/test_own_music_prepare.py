import errno
import os
import shutil
import subprocess
import unittest
import zipfile
from pathlib import Path
from unittest.mock import patch

from mediafile import MediaFile
from mutagen import MutagenError
from mutagen.flac import FLAC

from own_music_case import FIRST, SECOND, OwnMusicCase, write_song

import own_music
import own_music_archive
import own_music_match
import own_music_prepare
import playlist_config
import song_source
import state_store
from track_ids import read_ids


class PrepareCase(OwnMusicCase):
    def setUp(self):
        super().setUp()
        self.requests = self.root / "requests"
        self.requests.mkdir()
        self.media = self.root / "media"
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests), "BEETLIST_MANAGE_TRASH": "1"}))
        self.enterContext(patch.object(own_music_match, "MEDIA_DIR", self.media))
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists: [{name: Road trip, playlist_id: road, m3u_name: road.m3u8}]")
        self.config = self.root / "settings.sqlite3"
        playlist_config.import_playlist_settings(yaml, self.config)

    def playlist(self, *names):
        tracks = [{"spotify_track_id": track_id, "title": name, "artists": ["Artist"], "album": "Album"} for track_id, name in names]
        state_store.save_playlist_state("road", {"name": "Road trip", "tracks": tracks, "resolved": [], "missing": tracks, "m3u_path": "x"})

    def ask(self, record, action, **values):
        self.assertTrue(own_music_prepare.request_action(record["key"], {"action": action, **values}))
        own_music_prepare.process_requests(self.config)
        return own_music.load_import(record["key"])

    def decide(self, record, **values):
        songs = {str(song["id"]): {"tracks": [], "choice": None, "replaces": []} for song in record["songs"] if not song["problem"]}
        songs.update(values.pop("songs", {}))
        return self.ask(record, "approve", songs=songs, **{"convert": False, "delete_originals": False, "upgrade": False, **values})

    def prepare(self, record):
        own_music_prepare.prepare_next(self.config)
        return own_music.load_import(record["key"])

    def ready(self, record):
        folder = own_music.work_folder(record["key"]) / "ready"
        return sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file())


class RequestTests(PrepareCase):
    def test_names_can_be_entered(self):
        folder = self.album(songs=1)
        original = write_song(folder / "Track02.flac")
        before = original.read_bytes()
        [record] = self.scan()
        untitled = next(song for song in record["songs"] if song["problem"])
        record = self.ask(record, "tags", songs={str(untitled["id"]): {"title": "Second", "artist": "Artist", "album": "Album", "track": 2}})
        self.assertEqual([(song["title"], song["problem"], song["group"]) for song in record["songs"]],
                         [("Song 1", None, "album-1"), ("Second", None, "album-1")])
        self.assertEqual(original.read_bytes(), before)
        self.decide(record)
        record = self.prepare(record)
        audio = FLAC(own_music.work_folder(record["key"]) / "ready" / record["songs"][1]["ready"])
        self.assertEqual((audio["title"], audio["artist"], audio["album"]), (["Second"], ["Artist"], ["Album"]))
        self.assertEqual(original.read_bytes(), before)

    def test_a_second_request_waits_for_the_first(self):
        self.album()
        [record] = self.scan()
        self.assertTrue(own_music_prepare.request_action(record["key"], {"action": "remove"}))
        self.assertFalse(own_music_prepare.request_action(record["key"], {"action": "remove"}))

    def test_removing_deletes_only_the_files_of_this_import(self):
        folder = self.album("Box/Album")
        write_song(self.inbox / "Box/Other/x.flac", title="X", artist="Y")
        records = {record["source"]: record for record in self.scan()}
        self.assertIsNone(self.ask(records["Box/Album"], "remove"))
        self.assertFalse(folder.exists())
        self.assertTrue((self.inbox / "Box/Other/x.flac").is_file())
        self.assertIsNone(self.ask(records["Box/Other"], "remove"))
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_files_added_after_the_page_was_opened_are_not_removed(self):
        folder = self.album()
        [record] = self.scan()
        new = write_song(folder / "03 New.flac", title="New", artist="Artist")
        record = self.ask(record, "remove")
        self.assertEqual(record["error"], "changed")
        self.assertTrue(new.is_file())
        self.assertTrue((folder / "01 Song 1.flac").is_file())

    def test_an_approval_can_be_taken_back_until_the_import_starts(self):
        self.album()
        [record] = self.scan()
        record = self.decide(record)
        self.assertEqual(record["status"], "approved")
        record = self.ask(self.prepare(record), "cancel")
        self.assertEqual((record["status"], record["decision"]), ("waiting", None))
        self.assertFalse((own_music.work_folder(record["key"]) / "ready").exists())
        own_music.save_import({**record, "status": "importing"})
        self.assertEqual(self.ask(record, "cancel")["status"], "importing")

    def test_files_that_cannot_be_deleted_do_not_block_the_other_requests(self):
        for name in ("A", "B"):
            self.album(name)
        first, second = self.scan()
        (self.inbox / first["source"]).chmod(0o555)
        self.addCleanup((self.inbox / first["source"]).chmod, 0o755)
        for record in (first, second):
            own_music_prepare.request_action(record["key"], {"action": "remove"})
        with self.assertLogs(own_music_prepare.LOG, "ERROR"):
            own_music_prepare.process_requests(self.config)
        self.assertEqual([(row["source"], row["error"]) for row in own_music.load_imports()], [(first["source"], "not_removed")])
        self.assertFalse((self.inbox / second["source"]).exists())
        self.assertFalse(own_music_prepare.request_file(first["key"]).exists())

    def test_names_can_have_wide_and_narrow_spaces(self):
        for name in ("Où ?".replace(" ", "\u00a0"), "日本\u3000語", "👩\u200d🎤"):
            self.assertEqual(own_music_prepare.valid_tags({"title": name})["title"], name)
        for name in ("a\nb", "a\0b", "a\u2028b", "a\ud800b"):
            with self.assertRaises(ValueError):
                own_music_prepare.valid_tags({"title": name})

    def test_damaged_requests_are_dropped(self):
        self.album()
        [record] = self.scan()
        file = own_music_prepare.request_file(record["key"])
        for text in ("{", "[]", '{"action": "unknown"}', '{"action": "approve", "songs": 4}'):
            file.write_text(text)
            own_music_prepare.process_requests(self.config)
            self.assertFalse(file.exists())
            self.assertEqual(own_music.load_import(record["key"])["status"], "waiting")


class PreparationTests(PrepareCase):
    def test_copies_get_the_ids_and_the_originals_stay(self):
        folder = self.album()
        (folder / "cover.jpg").write_bytes(b"cover")
        (folder / "back.jpg").write_bytes(b"back")
        self.playlist((FIRST, "Song 1"))
        [record] = self.scan()
        before = {path: path.read_bytes() for path in folder.iterdir()}
        record = self.prepare(self.decide(record, songs={"1": {"tracks": [FIRST], "choice": None, "replaces": []}}))
        self.assertEqual(record["status"], "ready")
        self.assertEqual(self.ready(record), ["album-1/1.flac", "album-1/2.flac", "album-1/cover.jpg"])
        self.assertEqual([song["plan"] for song in record["songs"]],
                         [{"track_ids": [FIRST], "replaces": [], "declined": []}, {"track_ids": [], "replaces": [], "declined": []}])
        copies = [own_music.work_folder(record["key"]) / "ready" / song["ready"] for song in record["songs"]]
        self.assertEqual([read_ids(path)[0] for path in copies], [[FIRST], []])
        self.assertEqual([song_source.read_source(path)["name"] for path in copies], ["Your own file"] * 2)
        self.assertEqual({path: path.read_bytes() for path in folder.iterdir()}, before)

    def imported_source(self, link=None, **choices):
        [record] = self.scan()
        if link:
            record = own_music.save_import({**record, "goal": {"link": link}})
        record = self.prepare(self.decide(record, **choices))
        self.assertEqual(record["status"], "ready")
        return song_source.read_source(own_music.work_folder(record["key"]) / "ready" / record["songs"][0]["ready"])

    def test_a_download_from_a_link_keeps_its_source(self):
        path = write_song(self.inbox / "song.flac", title="A", artist="One")
        song_source.write_source(path, "SoundCloud", "https://soundcloud.com/one/a")
        before = song_source.read_source(path)
        self.assertEqual(self.imported_source(link={"url": "https://soundcloud.com/one/a", "site": "SoundCloud"}), before)

    def test_a_file_from_somebody_else_is_the_users_own(self):
        path = write_song(self.inbox / "song.flac", title="A", artist="One")
        song_source.write_source(path, "Soulseek", "https://soundcloud.com/one/a")
        source = self.imported_source()
        self.assertEqual((source["name"], "url" in source), ("Your own file", False))

    @unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
    def test_a_converted_download_keeps_its_source(self):
        path = self.inbox / "song.wav"
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-f", "lavfi", "-i", "sine=duration=1", path], check=True, timeout=30)
        audio = MediaFile(path)
        audio.title, audio.artist = "A", "One"
        audio.save()
        song_source.write_source(path, "example.org", "https://example.org/song")
        before = song_source.read_source(path)
        self.assertEqual(self.imported_source(link={"url": "https://example.org/song", "site": "example.org"}, convert=True), before)

    def test_an_import_whose_tags_cannot_be_written_waits_again(self):
        write_song(self.inbox / "song.flac", title="A", artist="One")
        [record] = self.scan()
        with patch.object(own_music_prepare, "write_source", side_effect=MutagenError("broken")), self.assertLogs(own_music_prepare.LOG, "ERROR"):
            record = self.prepare(self.decide(record))
        self.assertEqual((record["status"], record["error"]), ("waiting", "failed"))

    def test_skipped_songs_and_single_songs(self):
        write_song(self.inbox / "Mix/a.flac", title="A", artist="One")
        write_song(self.inbox / "Mix/b.flac", title="B", artist="Two")
        [record] = self.scan()
        record = self.prepare(self.decide(record, songs={"1": {"tracks": [], "choice": "skip", "replaces": []}}))
        self.assertEqual(self.ready(record), ["songs/2.flac"])
        self.assertEqual([song["plan"] is None for song in record["songs"]], [True, False])

    def test_an_approval_that_no_longer_fits_waits_again(self):
        self.album(songs=1)
        self.playlist((FIRST, "Song 1"))
        [record] = self.scan()
        decision = {"1": {"tracks": [FIRST], "choice": "use", "replaces": ["/gone.flac"]}}
        record = self.prepare(self.decide(record, songs=decision))
        self.assertEqual((record["status"], record["error"]), ("waiting", "library_changed"))
        record = self.prepare(self.decide(record, songs={"1": {"tracks": [SECOND], "choice": None, "replaces": []}}))
        self.assertEqual((record["status"], record["error"]), ("waiting", "library_changed"))

    def test_a_changed_original_is_read_again(self):
        folder = self.album()
        [record] = self.scan()
        record = self.decide(record)
        write_song(folder / "01 Song 1.flac", title="Other", artist="Artist", album="Album", comment="longer than before")
        record = self.prepare(record)
        self.assertEqual((record["status"], record["error"]), ("waiting", "changed"))
        [after] = self.scan()
        self.assertEqual((after["error"], after["songs"][0]["title"]), ("changed", "Other"))

    def test_a_file_that_changes_while_it_is_copied_is_read_again(self):
        folder = self.album()
        [record] = self.scan()
        record, copy = self.decide(record), shutil.copyfile

        def slow_copy(source, target):
            copy(source, target)
            write_song(folder / "01 Song 1.flac", title="Newer", artist="Artist", comment="longer than before")

        with patch.object(own_music_prepare.shutil, "copyfile", side_effect=slow_copy):
            record = self.prepare(record)
        self.assertEqual((record["status"], record["error"]), ("waiting", "changed"))

    def test_a_full_disk_stops_before_copying(self):
        self.album()
        [record] = self.scan()
        with patch.object(own_music_archive, "free_bytes", return_value=own_music_archive.KEEP_FREE):
            record = self.prepare(self.decide(record))
        self.assertEqual((record["status"], record["error"]), ("waiting", "no_space"))
        self.assertEqual(self.ready(record), [])

    def test_an_interrupted_preparation_starts_over(self):
        self.album()
        [record] = self.scan()
        record = self.decide(record)
        with patch.object(own_music_prepare, "write_track_ids", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.playlist((FIRST, "Song 1"))
            own_music.save_import({**record, "decision": {**record["decision"], "songs": {
                **record["decision"]["songs"], "1": {"tracks": [FIRST], "choice": None, "replaces": []}}}})
            own_music_prepare.prepare_next(self.config)
        self.assertEqual(own_music.load_import(record["key"])["status"], "approved")
        record = self.prepare(record)
        self.assertEqual((record["status"], self.ready(record)), ("ready", ["album-1/1.flac", "album-1/2.flac"]))

    @unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
    def test_wav_and_aiff_can_become_flac(self):
        for name, codec in (("a.wav", "pcm_s16le"), ("b.aiff", "pcm_s24be"), ("c.wav", "pcm_f32le")):
            path = self.inbox / name
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", "-f", "lavfi", "-i", "sine=duration=1", "-af", "volume=0.7", "-c:a", codec, path],
                           check=True, timeout=30)
            from mediafile import MediaFile
            audio = MediaFile(path)
            audio.title, audio.artist, audio.track = name, "Artist", 4
            audio.save()
        with patch.object(own_music, "has_ffmpeg", return_value=True):
            records = self.scan()
            found = {}
            for record in records:
                songs = {"1": {"tracks": [], "choice": None, "replaces": []}}
                self.ask(record, "approve", songs=songs, convert=True, delete_originals=False, upgrade=False)
                record = self.prepare(record)
                found[record["source"]] = record
        self.assertEqual({name: self.ready(record) for name, record in found.items()},
                         {"a.wav": ["songs/1.flac"], "b.aiff": ["songs/1.flac"], "c.wav": ["songs/1.wav"]})
        self.assertEqual([found[name]["songs"][0]["converted"] for name in ("a.wav", "b.aiff", "c.wav")], [True, True, False])
        audio = FLAC(own_music.work_folder(found["b.aiff"]["key"]) / "ready/songs/1.flac")
        self.assertEqual((audio["title"], audio["artist"], audio["tracknumber"], audio.info.bits_per_sample), (["b.aiff"], ["Artist"], ["4"], 24))


class OriginalTests(PrepareCase):
    def finish(self, record, *, delete=False, **changes):
        decision = {"songs": {}, "convert": False, "delete_originals": delete, "upgrade": False}
        songs = [{**song, "plan": {"track_ids": [], "replaces": [], "declined": []}, "item_id": song["id"]} for song in record["songs"]]
        own_music.save_import({**record, "status": "imported", "decision": decision, "songs": songs, **changes})
        own_music_prepare.finish_next()
        return own_music.load_import(record["key"])

    def files(self, folder):
        return sorted(str(path.relative_to(folder)) for path in folder.rglob("*") if path.is_file())

    def test_originals_move_out_of_the_inbox(self):
        folder = self.album("Box/Album")
        (folder / "booklet.pdf").write_bytes(b"pdf")
        write_song(self.own / "imported/Box/Album/old.flac", title="Earlier")
        [record] = self.scan()
        record = self.finish(record)
        self.assertEqual((record["status"], record["originals"]), ("done", "kept"))
        self.assertEqual(self.files(self.inbox), [])
        self.assertEqual(self.files(self.own / "imported"), [
            "Box/Album (2)/01 Song 1.flac", "Box/Album (2)/02 Song 2.flac", "Box/Album (2)/booklet.pdf", "Box/Album/old.flac"])
        self.assertEqual([path.name for path in own_music.work_folder(record["key"]).iterdir()], ["import.json"])
        self.scanner.scan()
        self.assertEqual(len(own_music.load_imports()), 1)

    def test_originals_can_be_deleted_but_other_files_stay(self):
        folder = self.album()
        (folder / "booklet.pdf").write_bytes(b"pdf")
        [record] = self.scan()
        self.assertEqual(self.finish(record, delete=True)["originals"], "deleted")
        self.assertEqual((self.files(self.inbox), self.files(self.own / "imported")), ([], ["Some Album/booklet.pdf"]))

    def test_a_download_from_a_link_is_not_kept_twice(self):
        """The library has the song and its page, so the download has no use after the import."""
        for name in ("Wanted", "Left out"):
            write_song(self.inbox / f"{name}.flac", title=name, artist="Artist")
        link = {"url": "https://soundcloud.com/x/y", "site": "SoundCloud", "artist_from": "page"}
        left_out, wanted = sorted(self.scan(), key=lambda record: record["source"])
        self.assertEqual(self.finish(wanted, goal={"link": link})["originals"], "deleted")
        songs = [{**left_out["songs"][0], "plan": None}]
        self.assertEqual(self.finish(left_out, goal={"link": link}, songs=songs)["originals"], "kept")
        self.assertEqual((self.files(self.inbox), self.files(self.own / "imported")), ([], ["Left out.flac"]))

    def test_images_that_are_not_in_the_library_stay(self):
        folder = self.album()
        (folder / "cover.jpg").write_bytes(b"cover")
        (folder / "back.jpg").write_bytes(b"back")
        [record] = self.scan()
        record = self.prepare(self.decide(record))
        self.finish(record, delete=True)
        self.assertEqual(self.files(self.own / "imported"), ["Some Album/back.jpg"])

    def test_a_zip_file_with_a_booklet_is_kept(self):
        for name, extra in (("plain", {}), ("booklet", {"booklet.pdf": b"pdf"})):
            song = write_song(self.root / name / "song.flac", title=name, artist="Artist")
            with zipfile.ZipFile(self.inbox / f"{name}.zip", "w") as archive:
                archive.write(song, "song.flac")
                for file, content in extra.items():
                    archive.writestr(file, content)
        self.assertEqual({record["source"]: self.finish(record, delete=True)["originals"] for record in self.scan()},
                         {"plain.zip": "deleted", "booklet.zip": "kept"})
        self.assertEqual((self.files(self.inbox), self.files(self.own / "imported")), ([], ["booklet.zip"]))

    def test_nothing_is_deleted_if_a_song_was_left_out(self):
        self.album()
        [record] = self.scan()
        songs = [{**record["songs"][0], "plan": None}, {**record["songs"][1], "plan": {}, "item_id": 5}]
        self.assertEqual(self.finish(record, delete=True, songs=songs)["originals"], "kept")
        self.assertEqual(len(self.files(self.own / "imported")), 2)

    def test_a_file_that_changed_meanwhile_stays_in_the_inbox(self):
        folder = self.album()
        [record] = self.scan()
        write_song(folder / "02 Song 2.flac", title="Newer", artist="Artist", comment="longer than before")
        write_song(folder / "03 Song 3.flac", title="Song 3", artist="Artist")
        self.finish(record, delete=True)
        self.assertEqual(self.files(self.inbox), ["Some Album/02 Song 2.flac", "Some Album/03 Song 3.flac"])

    def test_originals_that_cannot_be_moved_do_not_block_the_other_imports(self):
        self.enterContext(patch.dict(own_music_prepare.later, clear=True))
        clock = self.enterContext(patch.object(own_music_prepare, "monotonic", return_value=1000))
        for name in ("A", "B"):
            self.album(name)
        first, second = self.scan()
        locked = self.inbox / first["source"]
        locked.chmod(0o555)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o755))
        own_music.save_import({**second, "status": "imported", "decision": {"delete_originals": False}})
        with self.assertLogs(own_music_prepare.LOG, "ERROR"):
            first = self.finish(first)
        self.assertEqual((first["status"], first["error"]), ("imported", "not_moved"))
        self.assertEqual(own_music.load_import(second["key"])["status"], "done")
        self.assertEqual([path for path in (self.own / "imported").rglob("*.flac") if "A" in path.parts], [])
        self.assertFalse(own_music_prepare.finish_next())
        locked.chmod(0o755)
        clock.return_value += own_music_prepare.FINISH_AGAIN
        self.assertTrue(own_music_prepare.finish_next())
        self.assertEqual([own_music.load_import(first["key"])[name] for name in ("status", "error")], ["done", None])

    def test_originals_can_go_to_another_disk(self):
        self.album()
        [record] = self.scan()
        with patch.object(Path, "rename", side_effect=OSError(errno.EXDEV, "Invalid cross-device link")):
            self.assertEqual(self.finish(record)["status"], "done")
        self.assertEqual(len(self.files(self.own / "imported")), 2)

    def test_kept_originals_that_cannot_be_deleted_are_reported(self):
        locked = self.own / "imported/Album"
        write_song(locked / "a.flac")
        (self.own / "imported/b.zip").write_bytes(b"zip")
        locked.chmod(0o555)
        self.addCleanup(lambda: locked.exists() and locked.chmod(0o755))
        own_music_prepare.request_originals_deletion()
        with self.assertLogs(own_music_prepare.LOG, "ERROR"):
            own_music_prepare.process_requests(self.config)
        self.assertFalse(own_music_prepare.originals_request().exists())
        self.assertTrue(own_music_prepare.originals_failed().exists())
        self.assertEqual(self.files(self.own / "imported"), ["Album/a.flac"])
        locked.chmod(0o755)
        own_music_prepare.request_originals_deletion()
        own_music_prepare.process_requests(self.config)
        self.assertFalse(own_music_prepare.originals_failed().exists())

    def test_kept_originals_can_be_deleted_later(self):
        self.album()
        self.finish(self.scan()[0])
        outside = write_song(self.root / "outside.flac")
        (self.own / "imported/link.flac").symlink_to(outside)
        self.assertTrue(own_music_prepare.request_originals_deletion())
        own_music_prepare.process_requests(self.config)
        self.assertEqual(list((self.own / "imported").iterdir()), [])
        self.assertTrue(outside.is_file())

    def test_a_restart_between_moving_and_saving_goes_on(self):
        self.album()
        [record] = self.scan()
        with patch.object(own_music_prepare, "clean_up", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.finish(record)
        self.assertEqual(own_music.load_import(record["key"])["status"], "imported")
        own_music_prepare.finish_next()
        self.assertEqual(own_music.load_import(record["key"])["status"], "done")
        self.assertEqual(self.files(self.own / "imported"), ["Some Album/01 Song 1.flac", "Some Album/02 Song 2.flac"])


if __name__ == "__main__":
    unittest.main()
