import json
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import better_copies
import download_sources
import fallback_reviews
import library_checks
import notices
import service_problems
import state_store
from playlist_config import import_playlist_settings


NOW = datetime(2026, 12, 25, 14, 0, tzinfo=timezone.utc)


def track_id(number):
    return f"{number:022d}"


class NoticeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.media, self.accounts = self.root / "media", self.root / "accounts"
        self.accounts.mkdir()
        self.configure("{name: One, playlist_id: one, m3u_name: One.m3u8}",
                       "{name: Two, playlist_id: two, m3u_name: Two.m3u8}",
                       "{name: Paused, playlist_id: paused, m3u_name: Paused.m3u8, enabled: false}",
                       "{name: Matched, playlist_id: matched, m3u_name: Matched.m3u8, library_only: true}")
        self.enterContext(patch.object(state_store, "STATE_DIR", self.root / "state" / "playlists"))
        self.enterContext(patch.object(notices, "MEDIA_DIR", self.media))
        self.now = NOW
        for module in (notices, service_problems):
            self.enterContext(patch.object(module, "now_utc", side_effect=lambda: self.now))
        self.checked = {}
        self.dismissed = self.accounts / ".dismissed-notices.json"

    def configure(self, *playlists):
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists: [" + ", ".join(playlists) + "]")
        self.config = self.root / f"settings-{len(playlists)}.sqlite3"
        import_playlist_settings(yaml, self.config)

    def missing(self, playlist, counts):
        tracks = [{"spotify_track_id": track_id(number), "title": f"Song {number}", "artists": ["Artist"]} for number in counts]
        state_store.save_playlist_state(playlist, {"tracks": tracks, "missing": tracks, "failures": {
            track_id(number): {"count": count, "last_attempt": NOW.isoformat()} for number, count in counts.items()}})

    def flag(self, file, *, vinyl=None, cutoff=16000, complete=True):
        self.checked[file] = {"title": Path(file).stem, "artist": "Checked", "digest": f"flac:{file}", "signature": [1, 1],
                              "cutoff_hz": cutoff, "content_up_to_hz": cutoff, "vinyl_tag": vinyl, "tag_rule": library_checks.TAG_RULE}
        state_store._write_json(library_checks.report_path(), {"files": self.checked, "total": 9, "checked": 9, "complete": complete})

    def ask(self):
        code, report = notices.notices_response(self.config, self.accounts)
        self.assertEqual(code, 200)
        return report

    def kinds(self):
        return {row["kind"]: row for row in self.ask()["notices"]}

    def dismiss(self, *keys):
        return notices.dismiss(self.config, self.accounts, list(keys))

    # Services

    def outage(self, *names):
        for later in (0, 15, 15):
            self.now += timedelta(minutes=later)
            for name in names:
                service_problems.failed(name)

    def test_service_problems_come_first_and_say_since_when(self):
        self.missing("one", {1: 3})
        service_problems.failed("spotify_sign_in")
        self.outage("library", "slskd", "downloader")
        self.assertEqual([row["kind"] for row in self.ask()["notices"]],
                         ["spotify_sign_in", "slskd", "library", "downloader", "hard_to_find"])
        first = self.ask()["notices"][0]
        self.assertEqual(first, {"id": f"service:spotify_sign_in:{NOW.isoformat()}", "kind": "spotify_sign_in", "count": 1,
                                 "since": NOW.isoformat(), "keys": [f"service:spotify_sign_in:{NOW.isoformat()}"]})

    def test_a_dismissed_outage_returns_with_the_next_one(self):
        self.outage("slskd")
        code, report = self.dismiss(*self.kinds()["slskd"]["keys"])
        self.assertEqual((code, report["notices"]), (200, []))
        service_problems.failed("slskd")
        self.assertEqual(self.kinds(), {})
        service_problems.worked("slskd")
        self.outage("slskd")
        self.assertEqual(set(self.kinds()), {"slskd"})

    def test_a_sign_in_nobody_needs_is_not_mentioned(self):
        service_problems.failed("spotify_sign_in")
        self.assertEqual(set(self.kinds()), {"spotify_sign_in"})
        self.configure("{name: Paused, playlist_id: paused, m3u_name: Paused.m3u8, enabled: false}")
        self.assertEqual(self.kinds(), {})

    # Tracks

    def test_a_track_is_hard_to_find_after_three_failures(self):
        self.missing("one", {1: 2, 2: 3, 3: 7})
        self.missing("two", {3: 4})
        row = self.kinds()["hard_to_find"]
        self.assertEqual((row["id"], row["count"], row["since"]), ("hard_to_find", 2, None))
        self.assertEqual(row["keys"], [f"track:{track_id(2)}", f"track:{track_id(3)}"])

    def test_only_playlists_that_download_count(self):
        self.missing("paused", {1: 9})
        self.missing("matched", {2: 9})
        self.assertEqual(self.kinds(), {})
        self.missing("one", {3: 9})
        with patch.dict(os.environ, {"BEETLIST_LIBRARY_ONLY": "1"}):
            self.assertEqual(self.kinds(), {})
        self.assertEqual(self.kinds()["hard_to_find"]["count"], 1)

    def test_a_track_with_a_file_to_review_is_left_out(self):
        self.missing("one", {1: 3})
        folder = fallback_reviews.review_folder(track_id(1))
        folder.mkdir(parents=True)
        (folder / "candidate.opus").touch()
        state_store._write_json(folder / "record.json", {"sha256": "x"})
        self.assertEqual(self.kinds(), {})
        (folder / "candidate.opus").unlink()
        self.assertEqual(self.kinds()["hard_to_find"]["count"], 1)

    def test_a_dismissal_covers_only_the_tracks_it_showed(self):
        self.missing("one", {1: 3, 2: 3})
        self.dismiss(*self.kinds()["hard_to_find"]["keys"])
        self.assertEqual(self.kinds(), {})
        self.missing("one", {1: 4, 2: 3, 3: 3})
        self.assertEqual(self.kinds()["hard_to_find"]["keys"], [f"track:{track_id(3)}"])

    def test_a_track_that_goes_missing_again_brings_a_new_notice(self):
        self.missing("one", {1: 3, 2: 3})
        self.dismiss(f"track:{track_id(1)}", f"track:{track_id(2)}")
        self.missing("one", {2: 3})
        self.dismiss(f"track:{track_id(2)}")
        self.missing("one", {1: 3, 2: 3})
        self.assertEqual(self.kinds()["hard_to_find"]["keys"], [f"track:{track_id(1)}"])

    # Library check

    def test_the_first_request_counts_the_present_findings_as_seen(self):
        self.flag("old.flac")
        self.assertEqual(self.ask(), {"notices": [], "incomplete": False})
        self.flag("new.flac")
        self.flag("record.flac", cutoff=None, vinyl="Vinyl")
        row = self.kinds()["library_check"]
        self.assertEqual((row["count"], row["transcodes"], row["vinyl"], row["since"]), (2, 1, 1, None))
        self.assertEqual(set(row["keys"]), {f"file:{library_checks.finding_id(file, f'flac:{file}')}" for file in ("new.flac", "record.flac")})

    def test_a_new_installation_hears_about_its_first_check(self):
        self.ask()
        self.flag("one.flac", complete=False)
        self.assertEqual(self.kinds(), {})
        self.flag("two.flac")
        self.assertEqual(self.kinds()["library_check"]["count"], 2)

    def test_handled_findings_are_left_out(self):
        self.ask()
        for file in ("fine.flac", "wanted.flac", "open.flac"):
            self.flag(file)
        better_copies.accept(self.config, self.media / "fine.flac", "flac:fine.flac", track_id=None)
        better_copies.mark(self.config, track_id(1), self.media / "wanted.flac", "flac:wanted.flac")
        better_copies.accept(self.config, self.media / "open.flac", "flac:older audio", track_id=None)
        self.assertEqual(self.kinds()["library_check"]["keys"], [f"file:{library_checks.finding_id('open.flac', 'flac:open.flac')}"])

    def test_seen_findings_survive_a_running_check_and_a_missing_report(self):
        self.flag("old.flac")
        self.ask()
        self.missing("one", {1: 3})
        self.flag("old.flac", complete=False)
        self.dismiss(f"track:{track_id(1)}")
        self.flag("old.flac")
        self.assertEqual(self.kinds(), {})
        library_checks.report_path().unlink()
        self.dismiss(f"track:{track_id(1)}")
        self.flag("old.flac")
        self.assertEqual(self.kinds(), {})

    def test_the_report_is_read_again_only_after_a_change(self):
        self.ask()
        self.flag("one.flac")
        with patch.object(library_checks, "findings", wraps=library_checks.findings) as read:
            self.assertEqual(self.kinds()["library_check"]["count"], 1)
            self.kinds()
            self.assertEqual(read.call_count, 1)
            self.flag("two.flac")
            self.assertEqual(self.kinds()["library_check"]["count"], 2)

    # Damage

    def test_a_damaged_source_hides_only_its_own_notices(self):
        self.ask()
        service_problems.failed("spotify_sign_in")
        self.missing("one", {1: 3})
        self.missing("two", {2: 3})
        self.flag("new.flac")
        everything = {"spotify_sign_in", "hard_to_find", "library_check"}
        self.assertEqual(set(self.kinds()), everything)
        for path, lost in ((service_problems.problems_path(), {"spotify_sign_in"}), (library_checks.report_path(), {"library_check"}),
                           (state_store.STATE_DIR / "one.json", set())):
            saved = path.read_text()
            for damaged in ("{", "[]", '{"files": {"a": 5}, "missing": 7}'):
                with self.subTest(path=path.name, damaged=damaged):
                    path.write_text(damaged)
                    if lost == {"spotify_sign_in"} and "files" in damaged:
                        continue
                    report = self.ask()
                    self.assertEqual({row["kind"] for row in report["notices"]}, everything - lost)
                    self.assertTrue(report["incomplete"])
            path.write_text(saved)
        self.assertEqual((set(self.kinds()), self.ask()["incomplete"]), (everything, False))

    def test_a_damaged_source_does_not_forget_dismissals(self):
        self.missing("one", {1: 3})
        self.missing("two", {2: 3})
        self.dismiss(f"track:{track_id(1)}", f"track:{track_id(2)}")
        file = state_store.STATE_DIR / "one.json"
        saved = file.read_text()
        file.write_text("{")
        self.dismiss(f"track:{track_id(2)}")
        file.write_text(saved)
        self.assertEqual(self.kinds(), {})

    def test_an_unreadable_configuration_still_shows_service_problems(self):
        service_problems.failed("spotify_sign_in")
        self.config.write_text("not a database")
        report = self.ask()
        self.assertEqual(([row["kind"] for row in report["notices"]], report["incomplete"]), (["spotify_sign_in"], True))

    def test_a_damaged_list_of_dismissals_starts_over(self):
        self.flag("old.flac")
        self.missing("one", {1: 3})
        self.dismiss(f"track:{track_id(1)}")
        for damaged in ("{", "[]", '{"keys": 5}'):
            with self.subTest(damaged=damaged):
                self.dismissed.write_text(damaged)
                self.assertEqual(set(self.kinds()), {"hard_to_find"})
                self.assertEqual(self.ask()["incomplete"], False)

    def test_findings_wait_until_the_seen_ones_can_be_saved(self):
        self.flag("old.flac")
        with patch.object(state_store, "_write_json", side_effect=OSError):
            self.assertEqual(self.ask(), {"notices": [], "incomplete": True})
        saved = library_checks.report_path().read_text()
        library_checks.report_path().write_text("{")
        self.assertEqual(self.ask(), {"notices": [], "incomplete": True})
        self.assertEqual(self.dismiss()[0], 503)
        library_checks.report_path().write_text(saved)
        self.assertEqual(self.ask(), {"notices": [], "incomplete": False})

    # Requests

    def test_only_a_list_of_keys_can_be_dismissed(self):
        for keys in (None, "track:1", {"a": 1}, [1], [["x"]], ["x"] * 5001):
            with self.subTest(keys=str(keys)[:20]):
                self.assertEqual(notices.dismiss(self.config, self.accounts, keys)[0], 400)
        self.assertFalse(self.dismissed.exists())
        self.assertEqual(self.dismiss("track:unknown", "../../etc/passwd")[0], 200)
        self.assertEqual(json.loads(self.dismissed.read_text()), {"keys": []})

    def test_a_dismissal_that_cannot_be_saved_says_so(self):
        self.missing("one", {1: 3})
        self.ask()
        with patch.object(state_store, "_write_json", side_effect=OSError):
            self.assertEqual(self.dismiss(f"track:{track_id(1)}"), (503, {"error": "Could not save the change."}))

    def test_a_large_library_gives_one_notice_quickly(self):
        self.ask()
        self.missing("one", {number: 3 for number in range(500)})
        self.checked = {f"{number}.flac": {
            "title": "Song", "artist": "Artist", "digest": f"flac:{number}", "signature": [1, 1], "cutoff_hz": 16000,
            "content_up_to_hz": 16000, "vinyl_tag": None, "tag_rule": library_checks.TAG_RULE, "levels": [-30.0] * 90}
            for number in range(1299)}
        self.flag("last.flac")
        started = time.monotonic()
        found = self.kinds()
        self.assertLess(time.monotonic() - started, 1)
        self.assertEqual((found["hard_to_find"]["count"], found["library_check"]["count"]), (500, 1300))

    def choose(self, mode="automatic", **enabled):
        """Save the upgrade mode, and which sources are on for some kinds. The others keep all of theirs."""
        steps = {kind: [{"source": source, "enabled": source in enabled.get(kind, sources)} for source in sources]
                 for kind, sources in download_sources.SOURCES.items()}
        download_sources.save_settings(self.config, {"steps": steps, "upgrades": mode, "import_web": False})

    def test_nothing_is_hard_to_find_while_nothing_looks_for_it(self):
        self.missing("one", {1: 3})
        self.choose(missing=())
        self.assertEqual(self.kinds(), {})
        self.choose(missing=("web",))
        self.assertEqual(set(self.kinds()), {"hard_to_find"})

    def test_a_downloader_nobody_uses_is_not_mentioned(self):
        self.outage("downloader")
        self.assertEqual(set(self.kinds()), {"downloader"})
        state_store._write_json(state_store.STATE_DIR / ".download-sources.json", {"lossless": False})
        self.assertEqual(self.kinds(), {})

    def test_a_mornye_version_that_does_not_fit_is_mentioned_while_lossless_providers_are_wanted(self):
        service_problems.failed("mornye_version")
        state_store._write_json(state_store.STATE_DIR / ".download-sources.json", {"lossless": False})
        self.assertEqual(set(self.kinds()), {"mornye_version"})
        settings = download_sources.load_settings(self.config).public()
        for steps in settings["steps"].values():
            for step in steps:
                step["enabled"] = step["enabled"] and step["source"] != "lossless"
        download_sources.save_settings(self.config, settings)
        self.assertEqual(self.kinds(), {})

    def test_failing_ytptube_downloads_are_mentioned_while_it_is_used(self):
        for track in ("one", "two", "three"):
            service_problems.failed("ytptube", about=track)
            self.now += timedelta(minutes=15)
        self.assertEqual(set(self.kinds()), {"ytptube"})
        state_store._write_json(state_store.STATE_DIR / ".download-sources.json", {"web": False})
        self.assertEqual(self.kinds(), {})



if __name__ == "__main__":
    unittest.main()
