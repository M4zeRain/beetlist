import json
import os
import sqlite3
import sys
import unittest
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC
from mutagen.id3 import ID3, TXXX
from mutagen.oggopus import OggOpus

from stub_downloader import SILENCE_FLAC, SILENCE_OPUS


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import beets_query
import download_history
import replacement_apply
import state_store
import sync_playlist
import track_replacements


REPORTED, OTHER = "1" * 22, "2" * 22
COLUMNS = ("id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, album TEXT, albumartist TEXT, format TEXT, "
           "length REAL, bitrate INTEGER, bitdepth INTEGER, samplerate INTEGER, channels INTEGER, mtime REAL, added REAL")


class SharedReplacementTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state, self.media, self.exports, self.requests = (root / name for name in ("state", "media", "exports", "requests"))
        for folder in (self.media, self.exports, self.requests):
            folder.mkdir()
        self.original = self.media / "track.flac"
        self.write_flac(self.original, REPORTED, "Album")
        self.config = root / "playlists.yaml"
        self.config.write_text("playlists:\n  - {name: Example, playlist_id: example}\n")
        self.database = root / "library.db"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(f"CREATE TABLE items ({COLUMNS})")
            db.execute("INSERT INTO items (id, path, title, artist, album, format) VALUES (7, ?, 'Track', 'Artist', 'Album', 'FLAC')",
                       (os.fsencode(self.original.name),))
        self.enterContext(patch.object(state_store, "STATE_DIR", self.state / "playlists"))
        self.enterContext(patch.multiple(replacement_apply, MEDIA_DIR=self.media, PLAYLIST_DIR=self.exports))
        self.enterContext(patch.multiple(track_replacements, STATE_ROOT=self.state, MEDIA_DIR=self.media))
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_BEETS_DB": str(self.database), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests),
        }))
        track = {"title": "Track", "artists": ["Artist"], "duration_ms": 60}
        self.reported = {**track, "spotify_track_id": REPORTED, "album": "Album", "isrc": "A"}
        self.other = {**track, "spotify_track_id": OTHER, "album": "Definitive", "isrc": "B"}
        self.save_playlist("example", [self.other, self.reported, self.other])
        self.copy_id = track_replacements.library_copy_id(self.original)
        self.request = self.requests / f"replacement-{self.copy_id}.json"
        self.new = self.media / f"track [{REPORTED}].flac"

    def write_flac(self, path, track_id, album, title="Track"):
        path.write_bytes(SILENCE_FLAC)
        tags = FLAC(path)
        tags.update({"title": [title], "artist": ["Artist"], "album": [album], "albumartist": ["Artist"],
                     "spotify_track_id": [track_id]})
        tags.save()

    def save_playlist(self, name, tracks, path=None):
        path = path or self.original
        export = self.exports / f"{name}.m3u8"
        export.write_text("#EXTM3U\n" + f"../media/{path.name}\n" * len(tracks))
        state_store.save_playlist_state(name, {
            "tracks": tracks, "resolved": [{**track, "path": str(path)} for track in tracks], "m3u_path": str(export),
        })

    def stage(self, track_id=REPORTED, album="Album"):
        candidate = self.state / "track-replacements" / self.copy_id / track_id / "candidate.flac"
        candidate.parent.mkdir(parents=True)
        self.write_flac(candidate, track_id, album)
        tags = FLAC(candidate)
        tags["comment"] = ["new audio"]
        tags.save()
        self.request.write_text(json.dumps({
            "track_id": track_id, "status": "staged", "review_file": candidate.relative_to(self.state).as_posix(),
        }))
        return candidate.read_bytes()

    def approve_and_apply(self, track_id=REPORTED):
        self.assertEqual(track_replacements.approve_replacement(self.config, track_id, self.copy_id, None), "approved")
        track_replacements.apply_queued_replacement(self.config)
        return self.job()

    def job(self):
        return json.loads(self.request.read_text())

    def apply_with_upgrade_flag(self, wanted):
        import lossless_upgrades

        self.save_playlist("example", [self.reported])
        self.stage()
        self.request.write_text(json.dumps({**self.job(), "queue_upgrade": wanted}))
        with patch.object(lossless_upgrades, "STATE_ROOT", self.state):
            self.assertEqual(self.approve_and_apply()["status"], "applied")
        return (self.state / "lossless-upgrades" / REPORTED / "retry.json").exists()

    def test_a_lossy_replacement_made_during_a_pause_queues_its_upgrade(self):
        with patch.dict(os.environ, {"BEETLIST_STAGE_LOSSLESS_UPGRADES": "1"}):
            self.assertTrue(self.apply_with_upgrade_flag(True))

    def test_a_flagged_replacement_waits_for_a_request_without_automatic_upgrades(self):
        with patch.dict(os.environ, {"BEETLIST_STAGE_LOSSLESS_UPGRADES": "0"}):
            self.assertFalse(self.apply_with_upgrade_flag(True))

    def test_the_history_marks_the_attempt_that_was_applied(self):
        path = state_store.STATE_DIR / ".download-history.json"
        attempt = {"kind": "replacement", "track_id": REPORTED, "status": "staged"}
        others = [{**attempt, "track_id": OTHER}, {**attempt, "kind": "upgrade"}, {**attempt, "status": "failed"}]
        state_store._write_json(path, {"attempts": [*others, attempt, {**attempt, "title": "Rejected earlier"}]})
        self.assertFalse(self.apply_with_upgrade_flag(False))
        applied = {**attempt, "applied_at": self.job()["applied_at"]}
        self.assertEqual(json.loads(path.read_text())["attempts"], [*others, applied, {**attempt, "title": "Rejected earlier"}])
        # An interrupted job can report the same work twice.
        entry = download_history.success_entry("replacement", "again", self.reported, "2026-12-24T12:00:00+00:00")
        download_history.record_audio_successes([entry], self.config)
        self.assertEqual(json.loads(path.read_text())["attempts"][3], applied)
        self.assertNotIn("applied_at", json.loads(path.read_text())["attempts"][4])

    def test_an_ordinary_replacement_does_not_queue_an_upgrade(self):
        self.assertFalse(self.apply_with_upgrade_flag(False))

    def retry(self):
        self.request.write_text(json.dumps({**self.job(), "apply_retry_at": datetime(2026, 1, 1, tzinfo=timezone.utc).isoformat()}))
        track_replacements.apply_queued_replacement(self.config)

    def paths(self, name="example"):
        return [Path(row["path"]).name for row in state_store.load_playlist_state(name)["resolved"]]

    def items(self):
        with closing(sqlite3.connect(self.database)) as db:
            return db.execute("SELECT id, path, title, artist, album, format FROM items ORDER BY id").fetchall()

    def assert_split(self, reviewed):
        self.assertEqual(self.job()["status"], "applied")
        self.assertEqual(self.job()["replacement_path"], str(self.new))
        self.assertEqual(self.new.read_bytes(), reviewed)
        self.assertEqual(FLAC(self.original)["spotify_track_id"], [OTHER])
        self.assertEqual(FLAC(self.original).info.md5_signature, FLAC(self.new).info.md5_signature)
        self.assertEqual(self.paths(), ["track.flac", self.new.name, "track.flac"])
        self.assertEqual((self.exports / "example.m3u8").read_text(),
                         f"#EXTM3U\n../media/track.flac\n../media/{self.new.name}\n../media/track.flac\n")
        self.assertEqual(self.items(), [
            (7, b"track.flac", "Track", "Artist", "Album", "FLAC"),
            (8, os.fsencode(self.new.name), "Track", "Artist", "Album", "FLAC"),
        ])

    def test_only_the_reported_track_gets_the_new_file(self):
        reviewed = self.stage()
        self.save_playlist("elsewhere", [self.reported])
        self.approve_and_apply()
        self.assert_split(reviewed)
        self.assertEqual(self.paths("elsewhere"), [self.new.name])
        self.assertEqual(list((self.state / "replacement-originals").rglob("*.flac")), [])

    def test_both_tracks_keep_their_own_file_on_the_next_sync(self):
        self.stage()
        self.approve_and_apply()
        items = [{"artist": "Artist", "albumartist": "Artist", "title": "Track", "album": "Album", "path": str(path),
                  **beets_query.read_extra_ids_from_file(path)} for path in (self.original, self.new)]
        with patch.object(beets_query, "load_library_items", return_value=items):
            index = beets_query.build_library_index()
        resolved, missing, *_ = sync_playlist.resolve_and_missing([self.other, self.reported], index)
        self.assertEqual(missing, [])
        self.assertEqual([row["path"] for row in resolved], [str(self.original), str(self.new)])

    def test_other_track_can_be_replaced_afterwards(self):
        self.stage()
        self.approve_and_apply()
        self.assertEqual(track_replacements.queue_replacement(self.config, OTHER, self.copy_id, None), "queued")
        reviewed = self.stage(OTHER, "Definitive")
        self.assertEqual(self.approve_and_apply(OTHER)["status"], "applied")
        self.assertEqual(self.original.read_bytes(), reviewed)
        self.assertEqual(self.paths(), ["track.flac", self.new.name, "track.flac"])
        self.assertEqual(len(self.items()), 2)
        self.assertEqual(len(list((self.state / "replacement-originals").rglob("track.flac"))), 1)

    def test_interrupted_split_finishes_on_retry(self):
        actual_write, actual_save = replacement_apply.write_file, state_store._write_json

        def fail_file(name):
            def write(path, *args, **kwargs):
                if path.name == name:
                    raise OSError("interrupted")
                return actual_write(path, *args, **kwargs)
            return patch.object(replacement_apply, "write_file", side_effect=write)

        def fail_state(path, data):
            if path.name == "example.json":
                raise OSError("interrupted")
            actual_save(path, data)

        for name, failure in (
            ("new file", lambda: fail_file(self.new.name)),
            ("old file tag", lambda: fail_file("track.flac")),
            ("export", lambda: fail_file("example.m3u8")),
            ("playlist state", lambda: patch.object(state_store, "_write_json", side_effect=fail_state)),
            ("history", lambda: patch.object(track_replacements, "record_audio_successes", side_effect=OSError("interrupted"))),
        ):
            with self.subTest(name):
                self.new.unlink(missing_ok=True)
                self.write_flac(self.original, REPORTED, "Album")
                with closing(sqlite3.connect(self.database)) as db, db:
                    db.execute("DELETE FROM items WHERE id != 7")
                self.save_playlist("example", [self.other, self.reported, self.other])
                candidate = self.state / "track-replacements" / self.copy_id / REPORTED / "candidate.flac"
                candidate.unlink(missing_ok=True)
                if candidate.parent.exists():
                    candidate.parent.rmdir()
                reviewed = self.stage()
                info = self.original.stat()
                self.request.write_text(json.dumps({
                    **self.job(), "original_signature": [info.st_ino, info.st_size, info.st_mtime_ns]}))
                with failure(), self.assertLogs(track_replacements.LOG, "ERROR"):
                    self.assertEqual(self.approve_and_apply()["status"], "approved")
                self.retry()
                self.assert_split(reviewed)

    def test_file_used_by_more_than_two_tracks_is_left_alone(self):
        self.stage()
        self.save_playlist("third", [{**self.other, "spotify_track_id": "3" * 22}])
        before = self.original.read_bytes()
        with self.assertLogs(track_replacements.LOG, "ERROR"):
            job = self.approve_and_apply()
        self.assertEqual((job["status"], job["apply_error"]), ("approved", "shared_file"))
        self.assertEqual(self.original.read_bytes(), before)
        self.assertFalse(self.new.exists())
        self.assertEqual(len(self.items()), 1)

    def test_unrelated_file_at_the_new_path_is_not_overwritten(self):
        self.stage()
        self.new.write_bytes(b"unrelated")
        with self.assertLogs(track_replacements.LOG, "ERROR"):
            self.assertEqual(self.approve_and_apply()["status"], "approved")
        self.assertEqual(self.new.read_bytes(), b"unrelated")
        self.assertEqual(FLAC(self.original)["spotify_track_id"], [REPORTED])

    def test_long_names_stay_within_the_filesystem_limit(self):
        original = self.media / ("ж" * 120 + ".flac")
        self.assertEqual(replacement_apply.shared_copy_path(original, REPORTED, ".flac").name, f"{REPORTED}.flac")

    def test_old_file_tag_is_moved_in_every_supported_format(self):
        opus = self.media / "a.opus"
        opus.write_bytes(SILENCE_OPUS)
        tags = OggOpus(opus)
        tags["spotify_track_id"] = [REPORTED]
        tags.save()
        mp3 = self.media / "a.mp3"
        mp3.write_bytes((b"\xff\xfb\x90\x00" + bytes(413)) * 20)
        id3 = ID3()
        id3.add(TXXX(encoding=3, desc="SPOTIFY_TRACK_ID", text=[REPORTED]))
        id3.save(mp3)
        for path in (opus, mp3):
            with self.subTest(path.suffix):
                replacement_apply.assign_track(path, OTHER)
                self.assertEqual(beets_query.read_extra_ids_from_file(path)["spotify_track_id"], OTHER)

    def test_report_says_how_many_other_tracks_share_the_file(self):
        [copy] = track_replacements.replacement_status(self.config, REPORTED, None)
        self.assertEqual(copy["other_tracks"], 1)
        self.save_playlist("example", [self.reported])
        [copy] = track_replacements.replacement_status(self.config, REPORTED, None)
        self.assertEqual(copy["other_tracks"], 0)

    def test_the_report_warns_about_another_release(self):
        import release_details

        self.stage()
        [copy] = track_replacements.replacement_status(self.config, REPORTED, None)
        self.assertEqual((copy["review_available"], copy["release_warning"], copy["other_album"]), (True, None, None))
        album = {"expected": "Album", "received": "Greatest Hits"}
        candidate = self.state / json.loads(self.request.read_text())["review_file"]
        release_details.save(candidate, {"isrc": {"expected": "USABC0100001", "received": "USXYZ9900009"}, "album": album})
        [copy] = track_replacements.replacement_status(self.config, REPORTED, None)
        self.assertIn("USXYZ9900009", copy["release_warning"])
        self.assertEqual(copy["other_album"], {**album, "service": "Spotify"})

    def damaged_requests(self):
        """Put a request that can't be used ahead of the usable one, in each way a file can be damaged."""
        damaged = self.requests / ("replacement-" + "0" * 64 + ".json")
        for content in (b"", b'{"status": "que', b"\xff\xfe", b"[1]"):
            damaged.write_bytes(content)
            track_replacements._unreadable.clear()
            yield damaged
            self.assertEqual(damaged.read_bytes(), content)

    def test_a_damaged_request_does_not_hold_up_the_next_download(self):
        for _ in self.damaged_requests():
            self.request.write_text(json.dumps({"track_id": REPORTED, "status": "queued"}))
            with patch.object(track_replacements, "finish_replacement", return_value=True) as finish, \
                    self.assertLogs(track_replacements.LOG, "WARNING"):
                track_replacements.stage_queued_replacement(self.config)
            self.assertEqual([call.args[1] for call in finish.call_args_list], [self.request])

    def test_a_damaged_request_does_not_hold_up_an_approved_or_rejected_one(self):
        reviewed = self.stage()
        next(self.damaged_requests())
        with self.assertLogs(track_replacements.LOG, "WARNING"):
            self.approve_and_apply()
        self.assert_split(reviewed)
        self.request.write_text(json.dumps({"track_id": REPORTED, "status": "rejected"}))
        self.assertTrue(track_replacements.apply_rejected_replacements())
        self.assertEqual(self.job()["status"], "failed")

    def test_a_damaged_request_does_not_stop_the_history_limit(self):
        attempts = [{"status": "staged"}, {"status": "failed"}]
        for _ in self.damaged_requests():
            self.request.write_text(json.dumps({"track_id": REPORTED, "status": "failed", "attempts": attempts}))
            track_replacements.trim_replacement_history(1)
            self.assertEqual(self.job()["attempts"], attempts[:1])

    def test_a_damaged_request_does_not_hide_the_other_reviews(self):
        import audio_check_worker
        import audio_queue
        import orphan_status
        import status_api

        self.stage()
        review = f"replacement:{REPORTED}:{self.copy_id}"
        with patch.object(status_api, "MEDIA_DIR", self.media):
            for _ in self.damaged_requests():
                code, payload = status_api.review_queue_response(self.config)
                self.assertEqual((code, [row["id"] for row in payload.get("tracks", [])]), (200, [review]))
                self.assertEqual([row.id for row in audio_check_worker.staged_replacements(self.config)], [review])
                self.assertEqual(orphan_status.replacement_receipts(), {})
                self.assertEqual(track_replacements.reported_library_copies(), {REPORTED: {self.copy_id}})
                self.assertEqual(audio_queue.audio_queue_response(self.config)[0], 200)

    def test_a_damaged_request_is_logged_once_until_it_is_readable_again(self):
        damaged = next(self.damaged_requests())
        with self.assertLogs(track_replacements.LOG, "WARNING") as logged:
            track_replacements.stage_queued_replacement(self.config)
            track_replacements.stage_queued_replacement(self.config)
            self.assertEqual(len(logged.output), 1)
            self.assertIn(damaged.name, logged.output[0])
            damaged.write_text("{}")
            track_replacements.stage_queued_replacement(self.config)
            damaged.write_text("")
            track_replacements.stage_queued_replacement(self.config)
        self.assertEqual(len(logged.output), 2)

    def test_a_file_can_be_reported_again_when_its_request_is_damaged(self):
        self.request.write_text("")
        [copy] = track_replacements.replacement_status(self.config, REPORTED, None)
        self.assertEqual(copy["status"], "available")
        # Until then it may still be a known wrong recording, so it isn't upgraded.
        self.assertTrue(track_replacements.has_pending_replacement(self.original))
        self.assertEqual(track_replacements.approve_replacement(self.config, REPORTED, self.copy_id, None), "stale")
        self.assertEqual(track_replacements.queue_replacement(self.config, REPORTED, self.copy_id, None), "queued")
        self.assertEqual((self.job()["track_id"], self.job()["status"]), (REPORTED, "queued"))
        # The damaged request may have been a rejection, so the file stays protected if nothing better is found.
        self.request.write_text(json.dumps({**self.job(), "status": "failed"}))
        self.assertTrue(track_replacements.has_pending_replacement(self.original))
        self.assertEqual(track_replacements.queue_replacement(self.config, REPORTED, self.copy_id, None), "queued")
        self.assertTrue(self.job()["rejected"])

    def test_a_request_that_is_not_an_object_still_protects_its_file(self):
        self.assertFalse(track_replacements.has_pending_replacement(self.original))
        for content in ("[]", "false", "0", '""', "[1]", ""):
            self.request.write_text(content)
            self.assertTrue(track_replacements.has_pending_replacement(self.original), content)

    def test_a_request_that_cannot_be_opened_is_logged_once(self):
        def read(path):
            if path == self.request and blocked:
                raise PermissionError(path)
            return json.loads(path.read_text())

        blocked = True
        self.request.write_text(json.dumps({"track_id": REPORTED, "status": "queued"}))
        with patch.object(track_replacements, "_read_json", side_effect=read), \
                self.assertLogs(track_replacements.LOG, "WARNING") as logged:
            self.assertEqual([list(track_replacements.saved_requests()) for _ in range(3)], [[], [], []])
            self.assertEqual(len(logged.output), 1)
            blocked = False
            self.assertEqual(len(list(track_replacements.saved_requests())), 1)
            blocked = True
            self.assertEqual(list(track_replacements.saved_requests()), [])
        self.assertEqual(len(logged.output), 2)


if __name__ == "__main__":
    unittest.main()
