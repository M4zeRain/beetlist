import json
import logging
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import service_logs


class ServiceLogCase(TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ))
        for name in list(os.environ):
            if name.startswith(("BEETLIST_", "SPOTIFY_")) and name != "BEETLIST_STATE_DIR":
                del os.environ[name]

    def log(self, name="monitor", **options):
        logger = logging.Logger(name, logging.DEBUG)
        logger.addHandler(service_logs.LogFile(self.folder, **options))
        return logger

    def entries(self, name=service_logs.LOG_FILE):
        return [json.loads(line) for line in (self.folder / name).read_text(encoding="utf-8").splitlines()]


class WritingTests(ServiceLogCase):
    def test_an_entry_has_its_time_part_level_and_text(self):
        self.log("soulseek_upgrades").warning("Soulseek has %d files", 3)
        entry, = self.entries()
        self.assertEqual((entry["part"], entry["level"], entry["text"]), ("soulseek", "warning", "Soulseek has 3 files"))
        self.assertRegex(entry["at"], r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d+\+00:00$")
        self.assertIs(type(entry["id"]), int)
        self.assertNotIn("details", entry)

    def test_every_module_belongs_to_a_part_that_the_dashboard_shows(self):
        for name, part in {"__main__": "monitor", "sync_playlist": "monitor", "ytptube_fallback": "ytptube", "library_checks": "checks",
                           "audio_check_worker": "checks", "spotiflac_download": "downloader", "slskd_client": "soulseek",
                           "dashboard_auth.service_events": "dashboard", "django.request": "dashboard", "urllib3": "monitor"}.items():
            with self.subTest(name):
                self.assertEqual(service_logs.part_of(name), part)
                self.assertIn(part, service_logs.PARTS)

    def test_debug_lines_are_routine(self):
        self.log().debug("Nothing to do")
        self.assertEqual(self.entries()[0]["level"], "routine")

    def test_an_error_keeps_its_traceback_as_details(self):
        try:
            raise ValueError("broken file")
        except ValueError:
            self.log().exception("Could not read the playlist")
        entry, = self.entries()
        self.assertEqual((entry["level"], entry["text"]), ("error", "Could not read the playlist"))
        self.assertIn("Traceback", entry["details"])
        self.assertIn("ValueError: broken file", entry["details"])

    def test_details_and_further_lines_stay_out_of_the_text(self):
        self.log().info("Road trip: 2 missing\nsecond line", extra={"details": "First\nSecond"})
        entry, = self.entries()
        self.assertEqual(entry["text"], "Road trip: 2 missing")
        self.assertEqual(entry["details"], "second line\nFirst\nSecond")

    def test_long_entries_are_cut(self):
        self.log().info("x" * 50_000, extra={"details": "y" * 200_000})
        entry, = self.entries()
        self.assertLessEqual(len(entry["text"]), service_logs.TEXT_LIMIT + 1)
        self.assertLessEqual(len(entry["details"]), service_logs.DETAILS_LIMIT + 1)

    def test_terminal_colours_and_control_characters_are_removed(self):
        self.log().info("\x1b[31mred\x1b[0m\x07 text\x00")
        self.assertEqual(self.entries()[0]["text"], "red text")

    def test_text_that_is_not_valid_unicode_is_kept_readable(self):
        self.log().info("Name \udcff.flac")
        self.assertIn("Name", self.entries()[0]["text"])

    def test_the_oldest_file_goes_first(self):
        log = self.log(file_bytes=1500, older_files=2)
        for number in range(60):
            log.info("Entry %03d", number)
        files = sorted(path.name for path in self.folder.glob(".service-log*.jsonl"))
        self.assertEqual(files, [".service-log.1.jsonl", ".service-log.2.jsonl", ".service-log.jsonl"])
        self.assertTrue(all((self.folder / name).stat().st_size <= 1500 for name in files))
        kept = [entry["text"] for name in (".service-log.2.jsonl", ".service-log.1.jsonl", ".service-log.jsonl") for entry in self.entries(name)]
        self.assertEqual(kept, [f"Entry {number:03}" for number in range(60 - len(kept), 60)])

    def test_two_writers_lose_nothing(self):
        logs = [self.log(file_bytes=4000, older_files=50) for _ in range(2)]

        def write(log, name):
            for number in range(100):
                log.info("%s %d", name, number)
        threads = [threading.Thread(target=write, args=(log, name)) for log, name in zip(logs, "ab")]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        texts = {entry["text"] for path in self.folder.glob(".service-log*.jsonl") for entry in self.entries(path.name)}
        self.assertEqual(texts, {f"{name} {number}" for name in "ab" for number in range(100)})

    def test_a_line_that_was_cut_off_does_not_damage_the_next_one(self):
        (self.folder / service_logs.LOG_FILE).write_text('{"id": 1, "te')
        self.log().info("After a crash")
        lines = (self.folder / service_logs.LOG_FILE).read_text().splitlines()
        self.assertEqual(json.loads(lines[-1])["text"], "After a crash")

    def test_ids_grow_even_if_the_clock_goes_back(self):
        log = self.log()
        for text, now in (("a", 2_000), ("b", 1_000), ("c", 3_000)):
            with patch("service_logs.time", Mock(time_ns=lambda now=now: now)):
                log.info(text)
        ids = [entry["id"] for entry in self.entries()]
        self.assertEqual(ids, sorted(set(ids)))

    def test_a_full_disk_never_stops_the_work_and_is_reported_later(self):
        log = self.log()
        with patch("service_logs.os.write", side_effect=OSError(28, "No space left on device")):
            log.info("Lost")
            log.info("Lost too")
        log.info("Back")
        log.info("Next")
        self.assertEqual([entry["text"] for entry in self.entries()], ["2 log entries could not be saved.", "Back", "Next"])

    def test_a_removed_folder_is_not_created_again(self):
        log = self.log()
        self.folder.rmdir()
        log.info("Nobody reads this")
        self.assertFalse(self.folder.exists())
        self.folder.mkdir()

    def test_a_message_that_cannot_be_formatted_is_not_raised(self):
        self.log().info("%d files", "many")
        self.assertIn("%d files", self.entries()[0]["text"])

    def test_the_same_error_again_and_again_is_saved_once_a_minute(self):
        log = self.log(quiet_repeats=60)
        with patch.object(service_logs, "time", Mock(time_ns=Mock(side_effect=[seconds * 10**9 for seconds in (1000, 1005, 1010, 1011, 1070)]))):
            log.error("GET /api/status failed")
            log.error("GET /api/status failed")
            log.error("GET /api/status failed")
            log.error("Something else")
            log.error("GET /api/status failed")
        self.assertEqual([entry["text"] for entry in self.entries()],
                         ["GET /api/status failed", "Something else", "GET /api/status failed (2 more since the last entry)"])

    def test_the_monitor_keeps_every_result_but_not_every_repeated_problem(self):
        with patch("sys.stderr"), service_logs.kept(self.folder):
            for _ in range(3):
                logging.getLogger("sync_playlist").info("Road trip: 2 tracks, 2 found")
                logging.getLogger("monitor").error("Could not load playlists")
            logging.getLogger("monitor").error("Could not load playlists", extra={"details": "Another reason"})
        self.assertEqual([entry["text"] for entry in self.entries()].count("Road trip: 2 tracks, 2 found"), 3)
        self.assertEqual([entry["text"] for entry in self.entries()].count("Could not load playlists"), 2)

    def test_two_processes_lose_nothing_when_the_file_is_replaced(self):
        code = ("import logging, sys, service_logs\n"
                "log = service_logs.LogFile(sys.argv[1], file_bytes=3000, older_files=200)\n"
                "for n in range(300): log.handle(logging.LogRecord('monitor', 20, '', 0, f'{sys.argv[2]} {n}', (), None))\n")
        writers = [subprocess.Popen([sys.executable, "-c", code, str(self.folder), name],
                                    env={**os.environ, "PYTHONPATH": str(Path(service_logs.__file__).parent)}) for name in "ab"]
        self.assertEqual([writer.wait(30) for writer in writers], [0, 0])
        texts = [json.loads(line)["text"] for path in self.folder.glob(".service-log*.jsonl") for line in path.read_text().splitlines()]
        self.assertEqual(sorted(texts), sorted(f"{name} {n}" for name in "ab" for n in range(300)))

    def test_only_this_user_can_read_the_file(self):
        self.log().info("Private")
        self.assertEqual((self.folder / service_logs.LOG_FILE).stat().st_mode & 0o777, 0o600)


class SecretTests(ServiceLogCase):
    def saved(self, text, **options):
        self.log().info("%s", text, **options)
        return (self.folder / service_logs.LOG_FILE).read_text(encoding="utf-8")

    def test_patterns(self):
        secret = "s3cr3tValue99"
        for text in (
            f"https://user:{secret}@example.org/path", f"GET https://example.org/a?key={secret}&b=2", f"https://example.org/#access_token={secret}",
            f"Max retries exceeded with url: /api/v0/searches?token={secret} (Caused by x)",
            f"Authorization: Basic {secret}", f"{{'Authorization': 'Bearer {secret}'}}", f"Cookie: a=1; session={secret}",
            f"api_key={secret}", f"apiKey: {secret}", f'{{"access_token": "{secret}", "x": 1}}', f"X-API-Key: {secret}", f"password={secret}",
            f"client_secret = '{secret}'", f"refresh-token:{secret}", f"signature={secret}", f"Bearer {secret}",
            f"eyJhbGciOi.eyJ{secret}.abc{secret}",
            f'"{{\\"access_token\\":\\"{secret}\\"}}"', f'{{"token":"{secret}', f"X-Api-Key {secret}", f"('X-API-Key', '{secret}')",
            f"{{b'x-api-key': b'{secret}'}}", f"https://user:p@{secret}@host/", f"https://user:pa/{secret}@host/", f"https://{secret}@host/",
            f"Authorization Basic {secret}", f"--password {secret}", f"password is {secret}", f"code={secret}", f"sp_dc={secret}",
            f"PHPSESSID={secret}", f"session={secret}", f"auth={secret}", f"pwd={secret}", f"sig={secret}", f"private_key={secret}",
            f"SECRET_KEY = '{secret}'", f"token%3D{secret}", f"Location%20https%3A%2F%2Fx%2F%3Faccess_token%3D{secret}",
            f"'/api/x?sig={secret}'", f"(/api/x?sig={secret})", f"password: \"it's {secret}\"", f"https://www.youtube.com/watch?v=dQw4w9WgXcQ&key={secret}",
        ):
            with self.subTest(text):
                self.assertNotIn(secret, service_logs.redact(text))
                self.assertNotIn(secret, self.saved(text))
                self.assertNotIn(secret, self.saved("x", extra={"details": text}))

    def test_ordinary_text_is_untouched(self):
        for text in (
            "INFO: [ext:qobuz-web] Trying: Artist — Track", "Imported https://artist.bandcamp.com/track/song",
            "[signed_session:qobuz] no new verification for 5 min", "Could not read /music/What? No.flac", "Could not read /music/Pixies/Why?.flac",
            "Spotify authorization failed for Road trip", "The x-api-key header was refused", "Artist - Key: Song", "['Token', 'Second Artist']",
            "Artist - Token: Reprise", "X - Cookie: The Song", "My Secret: Part 2", "Invalid token: 401", "bearer token expired", "exit code=3",
            "https://www.youtube.com/@channel", "Searching https://www.youtube.com/watch?v=dQw4w9WgXcQ",
            "Road trip: 312 tracks, 311 found, 1 missing", "Searching Soulseek for 7JvJgOihD7NlCslxjqE4Cb",
            "Tokens of Love by The Secret Sisters",
        ):
            with self.subTest(text):
                self.assertEqual(service_logs.redact(text), text)

    def test_long_text_without_spaces_is_quick(self):
        for text in ("https://", "eyJ-", "a:b@", "/a?", "token=", "\\\"", "x-api-key"):
            with self.subTest(text):
                started = time.perf_counter()
                service_logs.redact(text * (service_logs.RAW_LIMIT // len(text)))
                self.assertLess(time.perf_counter() - started, 3)

    def test_configured_secrets_are_removed_wherever_they_appear(self):
        key, client, token, shown = "slskdKey12345678", "clientSecret1234", "refreshValue1234", "dashboardSecret1234"
        (self.folder / "key").write_text(key + "\n")
        (self.folder / "env").write_text(f"# note\nSPOTIFY_CLIENT_SECRET='{client}'\nSPOTIFY_REDIRECT_URI=http://127.0.0.1:8888/callback\n")
        (self.folder / "token").write_text(json.dumps({"refresh_token": token, "scope": "playlist-read-private", "expires_at": 5}))
        os.environ.update(BEETLIST_SLSKD_API_KEY_FILE=str(self.folder / "key"), SPOTIFY_ENV_FILE=str(self.folder / "env"),
                          SPOTIFY_TOKEN_FILE=str(self.folder / "token"), BEETLIST_DASHBOARD_SECRET=shown,
                          BEETLIST_PIA_PASSWORD_FILE=str(self.folder / "missing"))
        try:
            raise RuntimeError(f"refused {client}")
        except RuntimeError:
            saved = self.saved(f"sent {key} and {token} and {shown}, playlist-read-private", exc_info=True)
        for secret in (key, client, token, shown):
            self.assertNotIn(secret, saved)
        self.assertIn("playlist-read-private", saved)

    def test_a_renewed_secret_is_removed_too(self):
        path = self.folder / "key"
        path.write_text("firstSecret1234")
        os.environ["BEETLIST_SLSKD_API_KEY_FILE"] = str(path)
        self.assertNotIn("firstSecret1234", service_logs.redact("firstSecret1234"))
        path.write_text("secondSecret12345")
        self.assertNotIn("secondSecret12345", service_logs.redact("secondSecret12345"))

    def test_a_short_value_does_not_blank_out_ordinary_words(self):
        (self.folder / "key").write_text("on")
        os.environ["BEETLIST_SLSKD_API_KEY_FILE"] = str(self.folder / "key")
        self.assertEqual(service_logs.redact("Soulseek is on"), "Soulseek is on")

    def test_a_secret_across_the_cut_is_removed_before_cutting(self):
        (self.folder / "key").write_text("slskdKey12345678")
        os.environ["BEETLIST_SLSKD_API_KEY_FILE"] = str(self.folder / "key")
        self.assertNotIn("slskdKey", self.saved("x" * (service_logs.TEXT_LIMIT - 8) + "slskdKey12345678"))


class KeptLogTests(ServiceLogCase):
    def test_the_monitor_saves_routine_lines_of_its_own_modules_only(self):
        root = logging.getLogger()
        before = list(root.handlers)
        with patch("sys.stderr"), service_logs.kept(self.folder):
            logging.getLogger("audio_jobs").debug("Nothing due")
            logging.getLogger("urllib3.connectionpool").debug("GET /secret")
            logging.getLogger("urllib3.connectionpool").warning("Retrying")
            logging.getLogger("urllib3.connection").warning("Failed to parse headers (url=/search?q=words)")
        self.assertEqual([entry["text"] for entry in self.entries()], ["Nothing due", "Retrying"])
        self.assertEqual(root.handlers, before)
        logging.getLogger("audio_jobs").warning("After it ended")
        self.assertEqual(len(self.entries()), 2)

    def test_the_console_shows_details_but_no_routine_lines(self):
        with patch("sys.stderr") as console, service_logs.kept(self.folder):
            logging.getLogger("audio_jobs").debug("Nothing due")
            logging.getLogger("audio_jobs").info("1 missing", extra={"details": "Artist - Song"})
            logging.getLogger("audio_jobs").info("Raw", extra={"details": "Authorization: Bearer s3cr3tValue99"})
        shown = "".join(call.args[0] for call in console.write.call_args_list)
        self.assertNotIn("Nothing due", shown)
        self.assertIn("INFO 1 missing\nArtist - Song", shown)
        self.assertNotIn("s3cr3tValue99", shown)
