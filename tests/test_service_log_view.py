import json
import logging
import os
import sys
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import service_log_view
import service_logs


SONG, OTHER, PLAYLIST = "7JvJgOihD7NlCslxjqE4Cb", "6DyIzQg64Rg8qHntWY7cke", "37i9dQZF1DXcBWIGoYBM5M"
NAMES = {SONG: {"kind": "track", "name": "Lucy – Telepathic Humans", "title": "Telepathic Humans"},
         PLAYLIST: {"kind": "playlist", "name": "Road trip"}}


class ServiceLogViewTests(TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.state, self.accounts = self.root / "state", self.root / "accounts"
        self.enterContext(patch("service_log_view.state_store.STATE_DIR", self.state))
        self.names = self.enterContext(patch("service_log_view.saved_names", return_value=NAMES))
        self.monitor, self.dashboard = self.log(self.state, "monitor"), self.log(self.accounts, "dashboard_auth.service_events")

    def log(self, directory, name, **options):
        logger = logging.Logger(name, logging.DEBUG)
        logger.addHandler(service_logs.LogFile(directory, **options))
        return logger

    def as_part(self, module, text, level=logging.INFO, **options):
        self.log(self.state, module).log(level, "%s", text, **options)

    def get(self, **params):
        code, data = service_log_view.service_logs_response(Path("config"), self.accounts, params)
        self.assertEqual(code, 200)
        return data

    def texts(self, **params):
        return ["".join(piece if isinstance(piece, str) else piece["name"] for piece in row["text"]) for row in self.get(**params)["entries"]]

    def test_both_files_are_merged_newest_first(self):
        self.monitor.info("one")
        self.dashboard.error("two")
        self.monitor.info("three")
        self.assertEqual(self.texts(), ["three", "two", "one"])
        self.assertEqual([row["part"] for row in self.get()["entries"]], ["monitor", "dashboard", "monitor"])

    def test_without_any_log_the_answer_is_empty_and_complete(self):
        self.assertEqual(self.get(), {"entries": [], "older": None, "latest": 0, "unavailable": False})

    def test_filters(self):
        self.monitor.debug("routine")
        self.as_part("soulseek_upgrades", "searching")
        self.as_part("soulseek_upgrades", "refused", logging.WARNING)
        self.monitor.error("broken")
        self.assertEqual(self.texts(), ["broken", "refused", "searching"])
        self.assertEqual(self.texts(level="routine"), ["broken", "refused", "searching", "routine"])
        self.assertEqual(self.texts(level="warning"), ["broken", "refused"])
        self.assertEqual(self.texts(level="error"), ["broken"])
        self.assertEqual(self.texts(part="soulseek"), ["refused", "searching"])
        self.assertEqual(self.texts(part="soulseek", level="warning"), ["refused"])

    def test_unknown_filters_are_refused(self):
        for params in ({"part": "kitchen"}, {"level": "loud"}, {"before": "x"}, {"after": "-1"}, {"before": "9" * 40}, {"search": "x" * 201}):
            with self.subTest(params):
                self.assertEqual(service_log_view.service_logs_response(Path("config"), self.accounts, params)[0], 400)

    def test_ids_become_names_that_the_dashboard_can_link(self):
        self.monitor.info("Searching Soulseek for %s in %s", SONG, PLAYLIST)
        self.assertEqual(self.get()["entries"][0]["text"], [
            "Searching Soulseek for ", {"kind": "track", "id": SONG, "name": "Lucy – Telepathic Humans", "title": "Telepathic Humans"},
            " in ", {"kind": "playlist", "id": PLAYLIST, "name": "Road trip"}])

    def test_unknown_ids_and_ids_inside_a_path_stay_as_they_are(self):
        self.monitor.info("Asked for %s", OTHER)
        self.monitor.info("GET /api/tracks/%s/names failed", SONG)
        self.assertEqual([row["text"] for row in self.get()["entries"]], [[f"GET /api/tracks/{SONG}/names failed"], [f"Asked for {OTHER}"]])

    def test_search_finds_names_ids_and_details_in_the_whole_log(self):
        self.monitor.info("Searching for %s", SONG)
        self.monitor.info("Failed", extra={"details": "HTTP 503 from Qobuz"})
        for number in range(250):
            self.monitor.info("Entry %d", number)
        self.assertEqual(self.texts(search="lucy HUMANS"), ["Searching for Lucy – Telepathic Humans"])
        self.assertEqual(self.texts(search=SONG), ["Searching for Lucy – Telepathic Humans"])
        self.assertEqual(self.texts(search="qobuz 503"), ["Failed"])
        self.assertEqual(self.texts(search="qobuz lucy"), [])

    def test_older_entries_follow_without_gaps_or_repeats(self):
        for number in range(450):
            (self.monitor if number % 3 else self.dashboard).info("Entry %d", number)
        seen, before = [], ""
        for expected in (200, 200, 50):
            page = self.get(before=before)
            self.assertEqual(len(page["entries"]), expected)
            seen += [row["text"][0] for row in page["entries"]]
            before = page["older"]
        self.assertIsNone(before)
        self.assertEqual(seen, [f"Entry {number}" for number in reversed(range(450))])

    def test_counting_new_entries_uses_the_same_filters(self):
        self.monitor.info("old")
        latest = self.get()["latest"]
        self.assertEqual(service_log_view.service_logs_response(Path("c"), self.accounts, {"after": latest}), (200, {"new": 0}))
        self.monitor.info("new")
        self.monitor.debug("routine")
        self.dashboard.error("also new")
        for params, new in (({}, 2), ({"level": "routine"}, 3), ({"level": "error"}, 1), ({"search": "also"}, 1)):
            with self.subTest(params):
                self.assertEqual(self.get(after=latest, **params), {"new": new})

    def test_the_latest_entry_is_known_also_if_the_filter_hides_it(self):
        self.monitor.info("shown")
        self.monitor.debug("hidden")
        self.assertEqual(self.get(after=self.get(level="info")["latest"], level="routine"), {"new": 0})

    def test_older_files_are_read_too(self):
        log = self.log(self.state, "monitor", file_bytes=2000, older_files=3)
        for number in range(40):
            log.info("Entry %d", number)
        self.assertGreater(len(list(self.state.glob(".service-log*.jsonl"))), 2)
        texts = self.texts()
        self.assertEqual(texts, [f"Entry {number}" for number in reversed(range(40 - len(texts), 40))])

    def test_a_file_that_is_replaced_while_reading_is_not_read_twice(self):
        self.monitor.info("Only once")
        real, path = os.open, self.state / service_logs.LOG_FILE

        def rotate(name, *args, **options):
            file = real(name, *args, **options)
            if Path(name) == path and path.exists():
                path.rename(self.state / ".service-log.1.jsonl")
            return file
        with patch("service_log_view.os.open", side_effect=rotate):
            self.assertEqual(self.texts(), ["Only once"])

    def test_damaged_lines_are_skipped(self):
        self.monitor.info("good")
        good = json.loads((self.state / service_logs.LOG_FILE).read_text())
        rows = ["not json", "[]", "null", *(json.dumps({**good, **change}) for change in (
            {"id": "1"}, {"id": True}, {"at": 5}, {"at": "yesterday"}, {"level": "loud"}, {"part": "kitchen"}, {"text": None}, {"details": 5}))]
        with (self.state / service_logs.LOG_FILE).open("a") as file:
            file.write("\n".join(rows) + '\n{"id": 5, "at"')
        self.assertEqual(self.texts(), ["good"])
        self.assertFalse(self.get()["unavailable"])

    def test_one_unreadable_log_does_not_hide_the_other(self):
        self.dashboard.error("Still here")
        (self.state / service_logs.LOG_FILE).mkdir()
        page = self.get()
        self.assertTrue(page["unavailable"])
        self.assertEqual(len(page["entries"]), 1)

    def test_a_link_is_not_followed(self):
        (self.root / "other").write_text("{}\n")
        (self.state / service_logs.LOG_FILE).symlink_to(self.root / "other")
        self.assertTrue(self.get()["unavailable"])

    def test_the_log_still_opens_if_the_playlists_cannot_be_read(self):
        self.monitor.info("Asked for %s", SONG)
        self.names.side_effect = OSError
        self.assertEqual(self.texts(), [f"Asked for {SONG}"])

    def test_the_text_file_has_every_matching_entry_oldest_first(self):
        for number in range(250):
            self.monitor.info("Entry %d", number)
        self.monitor.error("Asked for %s", SONG, extra={"details": "First\nSecond"})
        text = "".join(service_log_view.log_text(Path("config"), self.accounts, {}))
        lines = text.splitlines()
        self.assertIn("track names and folder paths", lines[0])
        self.assertEqual(sum("Entry" in line for line in lines), 250)
        self.assertRegex(lines[-3], r"^\d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC  error    monitor     Asked for Lucy – Telepathic Humans \(" + SONG + r"\)$")
        self.assertEqual(lines[-2:], ["    First", "    Second"])

    def test_full_logs_answer_quickly(self):
        entry = {"at": "2026-12-25T20:00:00.000000+00:00", "part": "monitor", "level": "routine",
                 "text": f"No missing downloads due for {SONG} in the playlist with a fairly ordinary name"}
        identifier = 0
        for number in (3, 2, 1, 0):
            rows, size = [], 0
            while size < service_logs.FILE_BYTES - 500:
                identifier += 1
                rows.append(json.dumps({"id": identifier, **entry}))
                size += len(rows[-1]) + 1
            self.state.joinpath(f".service-log.{number}.jsonl" if number else service_logs.LOG_FILE).write_text("\n".join(rows) + "\n")
        started = time.perf_counter()
        self.assertEqual(self.get(search="nothing like this")["entries"], [])
        self.assertLess(time.perf_counter() - started, 5)
        started = time.perf_counter()
        self.assertEqual(len(self.get(level="routine")["entries"]), 200)
        self.assertLess(time.perf_counter() - started, 1)
