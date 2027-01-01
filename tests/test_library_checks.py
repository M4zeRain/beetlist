import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC

from stub_downloader import SILENCE_FLAC


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import audio_check_worker as worker
import better_copies
import library_checks
import possible_transcodes
import state_store
from playlist_config import import_playlist_settings


TRACKS = {"a.flac": "1" + "A" * 21, "b.flac": "1" + "B" * 21, "c.flac": "1" + "C" * 21}
CLEAN = {"codec": "FLAC", "bands": {12000: -50.0, 12500: -51.5}, "cutoff_hz": None, "content_up_to_hz": 21000, "vinyl_tag": None}


def flac(path, number):
    """Write a FLAC whose saved audio checksum depends on the number."""
    path.write_bytes(SILENCE_FLAC)
    data = bytearray(path.read_bytes())
    data[26:42] = number.to_bytes(16)
    path.write_bytes(data)
    # Two writes can fall in one clock tick, so give each version its own time.
    os.utime(path, (number, number))


class LibraryCheckTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.media, self.requests = self.root / "media", self.root / "requests"
        self.media.mkdir()
        self.requests.mkdir()
        self.database = self.root / "library.db"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, format TEXT)")
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists:\n  - {name: One, playlist_id: one, m3u_name: One.m3u8}\n"
                        "  - {name: Two, playlist_id: two, m3u_name: Two.m3u8}\n"
                        "  - {name: Paused, playlist_id: paused, m3u_name: Paused.m3u8, enabled: false}\n")
        self.yaml, self.config = yaml, self.root / "settings.sqlite3"
        import_playlist_settings(yaml, self.config)
        self.enterContext(patch.object(state_store, "STATE_DIR", self.root / "state" / "playlists"))
        for module in (library_checks, possible_transcodes):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_BEETS_DB": str(self.database), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests),
            "BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader"}))
        self.measured = {}
        self.measure = self.enterContext(patch.object(library_checks, "measure", side_effect=self.fake_measure))
        self.draw = self.enterContext(patch.object(library_checks, "draw_spectrum",
                                                   side_effect=lambda _path, picture, _deadline: picture.write_bytes(b"\x89PNG")))
        library_checks.rescan.clear()
        for number, name in enumerate(TRACKS, 1):
            self.add(name, number)
        self.save_playlist("one", *TRACKS)
        library_checks.save_enabled(self.config, True)
        self.check = library_checks.LibraryCheck()

    def fake_measure(self, path):
        result = self.measured.get(path.name, CLEAN)
        if isinstance(result, Exception):
            raise result
        return dict(result)

    def add(self, name, number, fmt="FLAC"):
        flac(self.media / name, number)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO items (path, title, artist, format) VALUES (?, ?, 'Artist', ?)", (os.fsencode(name), name[0].upper(), fmt))

    def save_playlist(self, playlist, *names, **ids):
        state_store.save_playlist_state(playlist, {"resolved": [
            {"spotify_track_id": ids.get(name[0], TRACKS.get(name)), "title": name, "path": str(self.media / name), "duration_ms": 60000}
            for name in names]})

    def flag(self, *names):
        self.measured.update({name: {**CLEAN, "cutoff_hz": 16000, "content_up_to_hz": 16000} for name in names})

    def run_all(self, check=None):
        done = 0
        while (check or self.check).check_next_file(self.config):
            done += 1
            self.assertLess(done, 20)
        return done

    def listed(self):
        code, report = possible_transcodes.possible_transcodes_response(self.config)
        self.assertEqual(code, 200)
        return report

    def rows(self):
        return {row["file"]: row for row in self.listed()["tracks"]}

    def decide(self, action, *names):
        rows = self.rows()
        return possible_transcodes.decide(self.config, action, [rows[name]["id"] for name in names])

    # The check

    def test_lists_only_files_with_a_warning(self):
        self.flag("b.flac")
        self.assertEqual(self.run_all(), 3)
        report = self.listed()
        self.assertEqual((report["checked"], report["total"], report["complete"], report["enabled"]), (3, 3, True, True))
        [row] = report["tracks"]
        self.assertEqual((row["title"], row["artist"], row["file"], row["status"]), ("B", "Artist", "b.flac", "open"))
        self.assertEqual(row["warnings"], ["Possible transcode: content stops at 16 kHz."])
        self.assertEqual(library_checks.spectrum_file(row["id"]).read_bytes(), b"\x89PNG")
        self.assertEqual(self.draw.call_count, 1)
        self.assertNotIn(str(self.root), json.dumps(report))
        self.assertEqual(self.run_all(), 0)

    def test_does_nothing_while_it_is_off(self):
        library_checks.save_enabled(self.config, False)
        self.assertEqual(self.run_all(), 0)
        self.assertEqual((self.listed()["enabled"], self.listed()["total"]), (False, 0))
        library_checks.save_enabled(self.config, True)
        self.assertEqual(self.run_all(), 3)
        library_checks.save_enabled(self.config, False)
        self.assertEqual(self.listed()["checked"], 3)

    def test_a_yaml_configuration_never_checks(self):
        self.assertEqual(library_checks.LibraryCheck().check_next_file(self.yaml), False)
        code, report = possible_transcodes.possible_transcodes_response(self.yaml)
        self.assertEqual((code, report["editable"], report["tracks"]), (200, False, []))

    def test_says_when_the_dashboard_was_not_given_the_results(self):
        import track_manager

        for given in (False, True):
            if given:
                library_checks.checks_root().parent.mkdir(parents=True, exist_ok=True)
            self.assertIs(self.listed()["readable"], given)
            self.assertIs(track_manager.manager_response(self.config, {})[1]["library_check"]["readable"], given)

    def test_continues_after_a_restart(self):
        self.flag("a.flac")
        self.check.check_next_file(self.config)
        self.assertEqual((self.listed()["checked"], self.listed()["complete"]), (1, False))
        self.assertEqual(self.run_all(library_checks.LibraryCheck()), 2)
        self.assertEqual(self.measure.call_count, 3)

    def test_checks_changed_audio_first_and_drops_removed_files(self):
        self.flag("c.flac")
        self.run_all()
        self.add("d.flac", 4)
        flac(self.media / "c.flac", 9)
        self.measured.clear()
        (self.media / "a.flac").unlink()
        library_checks.rescan.set()
        self.measure.reset_mock()
        self.assertEqual(self.run_all(), 2)
        self.assertEqual([call.args[0].name for call in self.measure.call_args_list], ["c.flac", "d.flac"])
        self.assertEqual((self.listed()["total"], self.listed()["tracks"]), (3, []))
        self.assertEqual(list(library_checks.checks_root().glob("*.png")), [])

    def test_new_tags_do_not_measure_the_audio_again(self):
        self.flag("a.flac")
        self.run_all()
        self.measure.reset_mock()
        tags = FLAC(self.media / "b.flac")
        tags["comment"] = ["Vinyl"]
        tags.save()
        library_checks.rescan.set()
        self.assertEqual(self.run_all(), 1)
        self.measure.assert_not_called()
        self.assertEqual(self.rows()["b.flac"]["warnings"], ["Possible vinyl: the file's tags say “Vinyl”."])

    def test_an_earlier_vinyl_finding_is_read_again(self):
        # Earlier versions counted record labels and release formats.
        self.flag("a.flac")
        self.run_all()
        tags = FLAC(self.media / "c.flac")
        tags["comment"] = ["vinyl rip"]
        tags.save()
        report = library_checks.load_report()
        for name, tag in (("a.flac", None), ("b.flac", '12" Vinyl'), ("c.flac", "vinyl rip")):
            row = report["files"][name]
            row.pop("tag_rule", None)
            row.update(vinyl_tag=tag, signature=library_checks.signature(self.media / name))
        report["files"]["c.flac"]["digest"] = library_checks.content_digest(self.media / "c.flac")
        library_checks.save_report(report)
        self.assertEqual(set(self.rows()), {"a.flac"})
        self.measure.reset_mock()
        self.assertEqual(self.run_all(library_checks.LibraryCheck()), 2)
        self.measure.assert_not_called()
        self.assertEqual(set(self.rows()), {"a.flac", "c.flac"})
        self.assertEqual(self.run_all(library_checks.LibraryCheck()), 0)
        self.assertEqual(len(list(library_checks.checks_root().glob("*.png"))), 2)

    def age(self, *names):
        """Make saved results look like those of a version with an earlier cutoff rule."""
        report = library_checks.load_report()
        for name in names or report["files"]:
            for field in ("cutoff_rule", "levels"):
                report["files"][name].pop(field, None)
        library_checks.save_report(report)
        self.measure.reset_mock()

    def test_a_new_cutoff_rule_measures_every_file_again_once(self):
        self.flag("a.flac")
        self.run_all()
        self.age()
        self.measured["a.flac"] = CLEAN
        self.flag("b.flac")
        check = library_checks.LibraryCheck()
        self.assertTrue(check.check_next_file(self.config))
        # Files that still wait keep their earlier result.
        self.assertEqual(self.listed()["total"], 3)
        self.assertFalse(self.listed()["complete"])
        self.assertEqual(self.run_all(check), 2)
        self.assertEqual(set(self.rows()), {"b.flac"})
        self.assertEqual(self.measure.call_count, 3)
        self.assertEqual(self.run_all(library_checks.LibraryCheck()), 0)

    def test_warnings_stay_listed_until_a_file_is_measured_again(self):
        self.flag(*TRACKS)
        self.run_all()
        self.age()
        check = library_checks.LibraryCheck()
        check.list_files()
        self.assertEqual(set(self.rows()), set(TRACKS))
        self.assertEqual((self.listed()["checked"], self.listed()["total"]), (0, 3))
        self.decide("fine", "b.flac")
        self.run_all(check)
        self.assertEqual(self.rows()["b.flac"]["status"], "fine")

    def test_a_restart_continues_the_new_pass(self):
        self.flag("a.flac")
        self.run_all()
        self.age("b.flac", "c.flac")
        self.assertEqual(self.run_all(library_checks.LibraryCheck()), 2)
        self.assertEqual([call.args[0].name for call in self.measure.call_args_list], ["b.flac", "c.flac"])

    def test_new_files_go_before_the_new_pass(self):
        self.run_all()
        self.age()
        self.add("d.flac", 4)
        self.assertEqual(self.run_all(library_checks.LibraryCheck()), 4)
        self.assertEqual(self.measure.call_args_list[0].args[0].name, "d.flac")

    def test_an_unreadable_file_keeps_its_earlier_result(self):
        self.flag("a.flac")
        self.run_all()
        self.age()
        self.measured["a.flac"] = subprocess.CalledProcessError(1, "ffmpeg")
        with self.assertLogs("library_checks", "WARNING"):
            self.assertEqual(self.run_all(library_checks.LibraryCheck()), 3)
        self.assertEqual(self.rows()["a.flac"]["warnings"], ["Possible transcode: content stops at 16 kHz."])
        self.assertEqual(self.listed()["unreadable"], 0)
        # It isn't tried again and again, but a day later.
        self.assertEqual(self.run_all(library_checks.LibraryCheck()), 0)
        later = library_checks.now_utc() + timedelta(days=1, minutes=1)
        self.measured["a.flac"] = CLEAN
        with patch.object(library_checks, "now_utc", return_value=later):
            self.assertEqual(self.run_all(library_checks.LibraryCheck()), 1)
        self.assertEqual(self.rows(), {})

    def test_new_tags_and_a_failed_measurement_keep_the_earlier_result(self):
        self.flag("a.flac")
        self.run_all()
        self.age("a.flac")
        os.utime(self.media / "a.flac", (50, 50))
        self.measured["a.flac"] = subprocess.CalledProcessError(1, "ffmpeg")
        with self.assertLogs("library_checks", "WARNING"):
            self.assertEqual(self.run_all(library_checks.LibraryCheck()), 1)
        self.assertEqual((set(self.rows()), self.listed()["unreadable"]), ({"a.flac"}, 0))

    def test_an_earlier_result_never_moves_to_other_audio(self):
        self.flag("a.flac")
        self.run_all()
        self.age("a.flac")
        # Other audio with the same size and time, as after restoring a backup.
        flac(self.media / "a.flac", 9)
        os.utime(self.media / "a.flac", (1, 1))
        self.measured["a.flac"] = subprocess.CalledProcessError(1, "ffmpeg")
        with self.assertLogs("library_checks", "WARNING"):
            self.assertEqual(self.run_all(library_checks.LibraryCheck()), 1)
        self.assertEqual((self.rows(), self.listed()["unreadable"]), ({}, 1))

    def test_a_file_added_by_hand_does_not_wait_for_a_long_pass(self):
        self.run_all()
        self.age()
        check = library_checks.LibraryCheck()
        check.check_next_file(self.config)
        self.add("d.flac", 4)
        check.next_listing = 0.0
        self.assertEqual(self.run_all(check), 3)
        self.assertEqual([call.args[0].name for call in self.measure.call_args_list], ["a.flac", "d.flac", "b.flac", "c.flac"])

    def test_changed_audio_that_is_unreadable_loses_its_earlier_result(self):
        self.flag("a.flac")
        self.run_all()
        flac(self.media / "a.flac", 9)
        self.measured["a.flac"] = subprocess.CalledProcessError(1, "ffmpeg")
        with self.assertLogs("library_checks", "WARNING"):
            self.run_all(library_checks.LibraryCheck())
        self.assertEqual((self.rows(), self.listed()["unreadable"]), ({}, 1))

    def test_band_levels_are_saved_for_later_rules(self):
        self.flag("a.flac")
        self.run_all()
        self.assertEqual(library_checks.load_report()["files"]["a.flac"]["levels"], [-50.0, -51.5])
        self.assertNotIn("levels", json.dumps(self.listed()))
        # A new tag doesn't need another measurement, and the levels stay.
        self.measure.reset_mock()
        os.utime(self.media / "a.flac", (50, 50))
        self.assertEqual(self.run_all(library_checks.LibraryCheck()), 1)
        self.measure.assert_not_called()
        self.assertEqual(library_checks.load_report()["files"]["a.flac"]["levels"], [-50.0, -51.5])

    def test_a_damaged_file_is_noted_once(self):
        self.measured["a.flac"] = subprocess.CalledProcessError(1, "ffmpeg")
        (self.media / "b.flac").write_bytes(b"not audio")
        self.assertEqual(self.run_all(), 3)
        self.assertEqual((self.listed()["unreadable"], self.listed()["checked"]), (2, 3))
        library_checks.rescan.set()
        self.assertEqual(self.run_all(), 0)

    def test_an_unreadable_file_is_tried_again_after_a_day(self):
        # The disk can fail for a while, so an error says little about the file.
        self.flag("b.flac")
        with patch.object(library_checks, "content_digest", side_effect=OSError(5, "Input/output error")):
            self.assertEqual(self.run_all(), 3)
        self.assertEqual(self.listed()["unreadable"], 3)
        later = library_checks.now_utc() + timedelta(days=1, minutes=1)
        with patch.object(library_checks, "now_utc", return_value=later):
            self.assertEqual(self.run_all(library_checks.LibraryCheck()), 3)
        self.assertEqual((self.listed()["unreadable"], list(self.rows())), (0, ["b.flac"]))

    def test_a_replaced_file_leaves_the_list_while_the_check_is_off(self):
        self.flag("a.flac", "b.flac", "c.flac")
        self.run_all()
        library_checks.save_enabled(self.config, False)
        flac(self.media / "a.flac", 9)
        tags = FLAC(self.media / "b.flac")
        tags["title"] = ["Renamed"]
        tags.save()
        self.measure.reset_mock()
        for check in (self.check, library_checks.LibraryCheck()):
            library_checks.rescan.set()
            self.assertEqual(self.run_all(check), 0)
            self.assertEqual(list(self.rows()), ["b.flac", "c.flac"])
            self.assertEqual((self.listed()["checked"], self.listed()["total"]), (2, 2))
        self.measure.assert_not_called()
        self.assertEqual(len(list(library_checks.checks_root().glob("*.png"))), 2)
        self.media.rename(self.root / "away")
        self.media.mkdir()
        library_checks.rescan.set()
        self.run_all()
        self.assertEqual(list(self.rows()), ["b.flac", "c.flac"])

    def test_an_unavailable_library_keeps_the_findings(self):
        self.flag("a.flac")
        self.run_all()
        for hide, show in (
            (lambda: self.media.rename(self.root / "away") and self.media.mkdir(),
             lambda: (self.media.rmdir(), (self.root / "away").rename(self.media))),
            (lambda: self.database.rename(self.root / "away.db"), lambda: (self.root / "away.db").rename(self.database)),
        ):
            hide()
            if not self.media.exists():
                self.media.mkdir()
            library_checks.rescan.set()
            with self.assertLogs(library_checks.LOG, "WARNING"):
                self.assertEqual(self.run_all(library_checks.LibraryCheck()), 0)
            self.assertEqual(list(self.rows()), ["a.flac"])
            show()

    def test_ignores_lossy_files(self):
        self.add("lossy.mp3", 7, "MP3")
        self.assertEqual(self.run_all(), 3)

    def test_staged_reviews_go_first(self):
        order = []
        with (patch.object(worker, "check_next", side_effect=[True, False, False]),
              patch.object(self.check, "check_next_file", side_effect=lambda _config: order.append("library") or False)):
            self.assertTrue(worker.check_anything(self.config, self.check))
            self.assertEqual(order, [])
            self.assertFalse(worker.check_anything(self.config, self.check))
        self.assertEqual(order, ["library"])

    def test_the_dashboard_can_read_the_results_and_review_cleanup_keeps_them(self):
        self.flag("a.flac")
        self.run_all()
        self.assertTrue(library_checks.checks_root().is_relative_to(worker.checks_root()))
        worker.prune([])
        self.assertEqual(list(self.rows()), ["a.flac"])
        self.assertIsNotNone(library_checks.spectrum_file(self.rows()["a.flac"]["id"]))
        for path in (library_checks.checks_root(), *library_checks.checks_root().iterdir()):
            self.assertEqual(path.stat().st_mode & 0o044, 0o044, path.name)

    # Decisions

    def test_looking_stopping_and_accepting(self):
        self.flag("a.flac", "b.flac")
        self.run_all()
        ids = {name: row["id"] for name, row in self.rows().items()}
        self.assertEqual(self.decide("look", "a.flac"), {ids["a.flac"]: "looking"})
        path, digest = better_copies.saved_marks(self.config)["1" + "A" * 21]
        self.assertEqual((path, digest), (self.media / "a.flac", f"flac:{1:032x}"))
        self.assertEqual(self.rows()["a.flac"]["status"], "looking")
        self.assertEqual(self.decide("reset", "a.flac"), {ids["a.flac"]: "open"})
        self.assertEqual(better_copies.saved_marks(self.config), {})
        self.decide("look", "a.flac")
        self.decide("fine", "a.flac")
        self.assertEqual({name: row["status"] for name, row in self.rows().items()}, {"a.flac": "fine", "b.flac": "open"})
        self.assertEqual(better_copies.saved_marks(self.config), {})
        self.decide("look", "a.flac")
        self.assertEqual(self.rows()["a.flac"]["status"], "looking")
        self.assertEqual(better_copies.accepted_copies(self.config), {})
        self.decide("fine", "a.flac")
        self.decide("reset", "a.flac")
        self.assertEqual(self.rows()["a.flac"]["status"], "open")

    def test_a_decision_ends_when_the_audio_changes(self):
        self.flag("a.flac", "b.flac")
        self.run_all()
        old = self.rows()["a.flac"]["id"]
        self.decide("look", "a.flac")
        self.decide("fine", "b.flac")
        flac(self.media / "a.flac", 8)
        flac(self.media / "b.flac", 9)
        library_checks.rescan.set()
        self.run_all()
        self.assertEqual({row["status"] for row in self.rows().values()}, {"open"})
        self.assertEqual(possible_transcodes.decide(self.config, "look", [old]), {})

    def test_says_why_a_file_cannot_be_looked_for(self):
        self.flag("a.flac", "b.flac", "c.flac")
        self.run_all()
        self.save_playlist("one", "b.flac")
        self.save_playlist("two", "b.flac", b="1" + "D" * 21)
        self.save_playlist("paused", "c.flac")
        rows = self.rows()
        self.assertEqual({name: (row["status"], row["reason"]) for name, row in rows.items()}, {
            "a.flac": ("unavailable", "no_playlist"), "b.flac": ("open", None), "c.flac": ("unavailable", "no_playlist")})
        # Without a chosen song, a shared file isn't looked for.
        self.assertEqual(self.decide("look", "a.flac", "b.flac", "c.flac"), {row["id"]: row["status"] for row in rows.values()})
        self.assertEqual(better_copies.saved_marks(self.config), {})
        self.decide("fine", "a.flac")
        self.assertEqual(self.rows()["a.flac"]["status"], "fine")

    def queue(self, *names):
        copy_id = importlib.import_module("track_replacements").library_copy_id
        state_store._write_json(state_store.STATE_DIR / ".audio-upgrade-queue.json", {"tracks": [
            {"track_id": TRACKS[name], "copy_id": copy_id(self.media / name), "title": name[0].upper(), "artists": ["Artist"]}
            for name in names]})

    def test_a_search_without_a_finding_can_be_stopped(self):
        # The check can be off, or a corrected tag can end the warning while the search goes on.
        library_checks.save_enabled(self.config, False)
        for name in ("a.flac", "b.flac"):
            better_copies.mark(self.config, TRACKS[name], self.media / name, "flac:1")
        self.assertEqual(self.rows(), {})
        self.queue("a.flac")
        [row] = self.listed()["tracks"]
        self.assertEqual((row["title"], row["artist"], row["file"], row["status"], row["warnings"], row["spectrum_url"]),
                         ("A", "Artist", "a.flac", "looking", [], None))
        self.assertIsNotNone(row["retry_url"])
        self.assertEqual(self.decide("reset", "a.flac"), {row["id"]: "stopped"})
        self.assertEqual((self.rows(), list(better_copies.saved_marks(self.config))), ({}, [TRACKS["b.flac"]]))

    def test_a_search_appears_once_beside_its_finding(self):
        self.flag("a.flac")
        self.run_all()
        self.decide("look", "a.flac")
        self.queue("a.flac")
        self.assertEqual(len(self.listed()["tracks"]), 1)

    def requested(self):
        return sorted(path.name for path in self.requests.glob("retry-lossless-*"))

    def test_looking_for_one_file_starts_its_search_and_stopping_takes_it_back(self):
        self.flag("a.flac", "b.flac")
        self.run_all()
        copy_id = importlib.import_module("track_replacements").library_copy_id(self.media / "a.flac")
        for action in ("reset", "fine"):
            with self.subTest(action):
                self.decide("look", "a.flac")
                self.assertEqual(self.requested(), [f"retry-lossless-{'1' + 'A' * 21}-{copy_id}"])
                self.assertTrue(self.rows()["a.flac"]["retry_queued"])
                self.decide(action, "a.flac")
                self.assertEqual(self.requested(), [])

    def test_looking_for_several_files_leaves_them_to_the_automatic_checks(self):
        self.flag("a.flac", "b.flac")
        self.run_all()
        self.decide("look", "a.flac", "b.flac")
        self.assertEqual((len(better_copies.saved_marks(self.config)), self.requested()), (2, []))

    def test_a_mark_is_saved_even_when_requests_are_unavailable(self):
        self.flag("a.flac")
        self.run_all()
        with patch.dict(os.environ):
            del os.environ["BEETLIST_SNAPSHOT_REQUEST_DIR"]
            self.decide("look", "a.flac")
        self.assertEqual(list(better_copies.saved_marks(self.config)), ["1" + "A" * 21])

    def test_allowing_refused_files_again_also_starts_a_search(self):
        self.flag("a.flac", "b.flac")
        self.run_all()
        self.assertFalse(self.listed()["review_refused"])
        better_copies.save_review_refused(self.config, True)
        self.assertTrue(self.listed()["review_refused"])
        self.decide("look", "a.flac", "b.flac")
        self.decide("again", "a.flac")
        self.assertEqual([name[:37] for name in self.requested()], ["retry-lossless-" + "1" + "A" * 21])
        self.assertTrue((self.requests / f"forget-refused-{'1' + 'A' * 21}").is_file())
        self.decide("reset", "b.flac")
        self.decide("again", "b.flac")
        self.assertFalse((self.requests / f"forget-refused-{'1' + 'B' * 21}").exists())

    def audio_queue(self):
        code, report = importlib.import_module("audio_queue").audio_queue_response(self.config)
        self.assertEqual(code, 200)
        return {row["title"]: row["status"] for row in report["tracks"]}

    def test_the_queue_follows_marks_before_the_monitor_reports_them(self):
        self.flag("a.flac", "b.flac")
        self.run_all()
        self.save_playlist("paused", "a.flac", "c.flac")
        upgrades = importlib.import_module("lossless_upgrades")
        better_copies.mark(self.config, TRACKS["c.flac"], self.media / "c.flac", "flac:3")
        self.save_playlist("one", "a.flac", "b.flac")
        self.decide("look", "a.flac", "b.flac")
        self.assertEqual(self.audio_queue(), {"a.flac": "next_pass", "b.flac": "next_pass"})
        self.decide("reset", "b.flac")
        self.decide("look", "b.flac")
        self.assertEqual(self.audio_queue(), {"a.flac": "next_pass", "b.flac": "queued"})
        with patch.multiple(upgrades, MEDIA_DIR=self.media, STATE_ROOT=self.root / "state"):
            upgrades.publish_upgrade_queue(self.config, True)
        self.assertEqual(self.audio_queue(), {"a.flac": "next_pass", "b.flac": "queued"})
        self.decide("reset", "a.flac", "b.flac")
        self.assertEqual(self.audio_queue(), {})

    def test_a_running_search_leaves_the_queue_when_it_is_stopped(self):
        self.flag("a.flac")
        self.run_all()
        upgrades = importlib.import_module("lossless_upgrades")
        for reported in (False, True):
            with self.subTest(reported=reported):
                self.decide("look", "a.flac")
                [name] = self.requested()
                (self.requests / name).rename(self.requests / f"{name}.running")
                if reported:
                    with patch.multiple(upgrades, MEDIA_DIR=self.media, STATE_ROOT=self.root / "state"):
                        upgrades.publish_upgrade_queue(self.config, True)
                self.assertEqual(self.audio_queue(), {"a.flac": "queued"})
                self.decide("reset", "a.flac")
                self.assertEqual(self.audio_queue(), {})
                (self.requests / f"{name}.running").unlink()

    def test_the_queue_leaves_an_old_mark_to_the_monitor(self):
        # Only the monitor can see that the file changed after it was marked.
        better_copies.mark(self.config, TRACKS["a.flac"], self.media / "a.flac", "flac:99")
        with patch.multiple(importlib.import_module("lossless_upgrades"), MEDIA_DIR=self.media, STATE_ROOT=self.root / "state"):
            importlib.import_module("lossless_upgrades").publish_upgrade_queue(self.config, True)
        self.assertEqual(self.audio_queue(), {})

    def test_the_queue_keeps_a_review_whose_mark_ended(self):
        folder = state_store.STATE_DIR.parent / "lossless-upgrades" / ("1" + "A" * 21)
        folder.mkdir(parents=True)
        self.queue("a.flac")
        path = state_store.STATE_DIR / ".audio-upgrade-queue.json"
        report = json.loads(path.read_text())
        for status, expected in (("staged", {"A": "staged"}), ("retry_wait", {})):
            report["tracks"][0].update(status=status, playlist_refs=[], kind="upgrade")
            path.write_text(json.dumps(report))
            self.assertEqual(self.audio_queue(), expected)

    def test_two_playlists_with_one_track_give_one_mark(self):
        self.flag("a.flac")
        self.save_playlist("two", "a.flac")
        self.run_all()
        self.decide("look", "a.flac")
        self.assertEqual(list(better_copies.saved_marks(self.config)), ["1" + "A" * 21])

    def test_a_file_reported_as_the_wrong_track_waits_for_its_replacement(self):
        self.flag("a.flac")
        self.run_all()
        replacements = importlib.import_module("track_replacements")
        copy_id = replacements.library_copy_id(self.media / "a.flac")
        (self.requests / f"replacement-{copy_id}.json").write_text(json.dumps({"status": "queued"}))
        self.assertEqual((self.rows()["a.flac"]["status"], self.rows()["a.flac"]["reason"]), ("unavailable", "replacement"))

    def test_a_marked_file_offers_a_retry_until_a_review_waits(self):
        self.flag("a.flac")
        self.run_all()
        self.decide("look", "a.flac")
        row = self.rows()["a.flac"]
        self.assertRegex(row["retry_url"], r"^/api/tracks/1A{21}/upgrade-retry/[a-f0-9]{64}$")
        folder = state_store.STATE_DIR.parent / "lossless-upgrades" / ("1" + "A" * 21)
        folder.mkdir(parents=True)
        (folder / "candidate.flac").write_bytes(SILENCE_FLAC)
        (folder / "retry.json").write_text(json.dumps({
            "status": "staged", "spotify_track_id": "1" + "A" * 21, "candidate": "candidate.flac", "current_path": str(self.media / "a.flac")}))
        row = self.rows()["a.flac"]
        self.assertEqual((row["status"], row["retry_url"]), ("review", None))
        better_copies.unmark(self.config, "1" + "A" * 21)
        self.assertEqual(self.rows()["a.flac"]["status"], "review")


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class MeasuredLibraryTests(unittest.TestCase):
    def test_finds_a_flac_made_from_an_mp3(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        media = root / "media"
        media.mkdir()

        def ffmpeg(*options):
            subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *map(str, options)], check=True, timeout=30)

        ffmpeg("-f", "lavfi", "-i", "anoisesrc=d=12:c=pink:r=44100:a=0.5:s=7,aformat=s16:44100:stereo", media / "real.flac")
        ffmpeg("-i", media / "real.flac", "-b:a", "128k", root / "lossy.mp3")
        ffmpeg("-i", root / "lossy.mp3", "-sample_fmt", "s16", media / "fake.flac")
        before = {path.name: path.read_bytes() for path in media.iterdir()}
        with closing(sqlite3.connect(root / "library.db")) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, format TEXT)")
            db.executemany("INSERT INTO items (path, format) VALUES (?, 'FLAC')", [(os.fsencode(name),) for name in before])
        with (patch.object(library_checks, "MEDIA_DIR", media), patch.object(state_store, "STATE_DIR", root / "state" / "playlists"),
              patch.object(library_checks, "is_enabled", return_value=True),
              patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(root / "library.db")})):
            library_checks.rescan.clear()
            check = library_checks.LibraryCheck()
            while check.check_next_file(root / "settings.sqlite3"):
                pass
            [(key, row)] = library_checks.findings(library_checks.load_report()).items()
            self.assertEqual(row["file"], "fake.flac")
            self.assertTrue(library_checks.spectrum_file(key).read_bytes().startswith(b"\x89PNG"))
        self.assertEqual({path.name: path.read_bytes() for path in media.iterdir()}, before)


if __name__ == "__main__":
    unittest.main()
