import importlib
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus

from fake_slskd import FakeSlskd
from stub_downloader import SILENCE_FLAC, SILENCE_OPUS


APP_DIR = Path(__file__).resolve().parents[1] / "app"
TRACK_ID = "1" * 22
NOW = datetime(2026, 12, 23, 20, 0, tzinfo=timezone.utc)
SLSKD = "slskd"


def convert(*options: str, data: bytes = SILENCE_FLAC, kind: str = "flac") -> bytes:
    with TemporaryDirectory() as folder:
        source, target = Path(folder, "in.flac"), Path(folder, f"out.{kind}")
        source.write_bytes(data)
        subprocess.run(["ffmpeg", "-v", "error", "-i", source, *options, target], check=True, stdin=subprocess.DEVNULL)
        return target.read_bytes()


def tagged(**tags: str) -> bytes:
    with TemporaryDirectory() as folder:
        path = Path(folder, "tagged.flac")
        path.write_bytes(SILENCE_FLAC)
        audio = FLAC(path)
        audio.update({name: [value] for name, value in tags.items()})
        audio.save()
        return path.read_bytes()


class SoulseekUpgradeTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.soulseek = importlib.import_module("soulseek_upgrades")
        self.queue = importlib.import_module("soulseek_queue")
        self.client = importlib.import_module("slskd_client")
        self.upgrades = importlib.import_module("lossless_upgrades")
        self.state_store = importlib.import_module("state_store")
        self.history = importlib.import_module("download_history")
        self.rejected = importlib.import_module("rejected_audio")
        self.copy_id = importlib.import_module("track_replacements").library_copy_id
        self.state_root, media = self.root / "state", self.root / "media"
        media.mkdir()
        self.original = media / "track.opus"
        self.original.write_bytes(SILENCE_OPUS)
        tags = OggOpus(self.original)
        tags.update({"spotify_track_id": [TRACK_ID], "BEETLIST_DOWNLOAD_SOURCE": ["ytptube"], "BEETLIST_UPGRADE_NEEDED": ["1"]})
        tags.save()
        self.library = self.original.read_bytes()
        self.config = self.root / "playlists.yaml"
        self.config.write_text("playlists:\n  - name: Example\n    playlist_id: example\n    library_only: true\n")
        self.enterContext(patch.multiple(self.upgrades, STATE_ROOT=self.state_root, MEDIA_DIR=media, DOWNLOAD_DIR=self.root / "downloads"))
        self.enterContext(patch.object(self.state_store, "STATE_DIR", self.state_root / "playlists"))
        self.enterContext(patch.object(self.soulseek, "_outage", False))
        self.save_track()
        self.fake = self.enterContext(FakeSlskd(self.root))
        self.enterContext(patch.dict(os.environ, {**self.fake.environment(), "BEETLIST_STAGE_LOSSLESS_UPGRADES": "1"}))
        self.now = NOW
        for module in ("failure_backoff", "soulseek_queue", "soulseek_upgrades", "lossless_upgrades"):
            self.enterContext(patch.object(importlib.import_module(module), "now_utc", side_effect=lambda: self.now))
        self.offer("one", "two", "three")
        self.review = self.state_root / "lossless-upgrades" / TRACK_ID
        self.assertTrue(self.queue.add(TRACK_ID, self.copy_id(self.original), timedelta(days=7)))

    def save_track(self, **changes):
        self.state_store.save_playlist_state("example", {"resolved": [{
            "spotify_track_id": TRACK_ID, "title": "Track", "artists": ["Artist"], "album": "Album",
            "duration_ms": 60, "path": str(self.original), "isrc": "USABC0100001", **changes,
        }]})

    def offer(self, *peers, data=SILENCE_FLAC, **changes):
        self.fake.responses = [{"username": f"peer-{name}", "queueLength": place, "files": [{
            "filename": f"Music\\Artist\\{name}\\Track.flac", "size": len(data), "length": 1,
            "sampleRate": 44100, "bitDepth": 16, **changes}]} for place, name in enumerate(peers)]

    def step(self, seconds=15):
        self.now += timedelta(seconds=seconds)
        return self.soulseek.step(self.config, automatic_upgrades=True)

    def start_download(self):
        self.step()
        self.step()
        self.assertEqual(self.queue.load()["job"]["phase"], "downloading")

    def attempts(self):
        return self.history.download_history_response(self.config)[1]["attempts"]

    def outcomes(self):
        [attempt] = self.attempts()
        return [row["outcome"] for row in attempt["providers"]]

    def folders(self):
        return sorted(path.name for path in self.fake.downloads.iterdir())

    def settle(self):
        for _ in range(3):
            work = self.step()
        self.assertFalse(work)
        self.assertEqual(self.folders(), [])
        self.assertEqual(self.fake.searches, {})
        self.assertTrue(all(row["removed"] for batch in self.fake.batches.values() for row in batch["transfers"]))

    def test_an_arrived_file_waits_for_review(self):
        started = self.now + timedelta(seconds=15)
        seen = []
        request = self.client.request_download

        def check_folder(batch_id, pick, folder):
            seen.append((self.fake.downloads / folder).stat().st_uid)
            request(batch_id, pick, folder)

        with patch.object(self.soulseek, "request_download", side_effect=check_folder):
            self.start_download()
        self.assertEqual(seen, [os.getuid()])
        self.fake.progress(20)
        self.step()
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        retry = json.loads((self.review / "retry.json").read_text())
        self.assertEqual((retry["status"], retry["candidate"], retry["current_path"]), ("staged", "candidate.flac", str(self.original)))
        self.assertEqual([(row["provider"], row["outcome"]) for row in retry["providers"]], [(SLSKD, "downloaded")])
        self.assertEqual(FLAC(self.review / "candidate.flac")["title"], ["Track"])
        self.assertEqual(retry["original_file"], "one / Track.flac")
        self.enterContext(patch.dict(os.environ, {"BEETLIST_PLAYLIST_CONFIG": str(self.config)}))
        status = importlib.import_module("status_api")
        with patch.object(status, "staged_lossless_reviews", return_value=[(TRACK_ID, self.original, self.review / "candidate.flac")]):
            code, payload = status.review_queue_response(self.config)
        self.assertEqual((code, payload["tracks"][0]["original_file"]), (200, "one / Track.flac"))
        self.assertEqual(self.original.read_bytes(), self.library)
        [attempt] = self.attempts()
        self.assertEqual((attempt["status"], attempt["started_at"], attempt["kind"]), ("staged", started.isoformat(), "upgrade"))
        review = importlib.import_module("upgrade_review")
        self.assertEqual([row[0] for row in review.staged_lossless_reviews(self.config)], [TRACK_ID])
        report = json.loads((self.state_root / "playlists" / ".audio-upgrade-queue.json").read_text())
        self.assertEqual([row["status"] for row in report["tracks"]], ["staged"])
        self.settle()

    def test_a_48_khz_file_is_staged_when_it_was_the_pick(self):
        data = convert("-ar", "48000", "-sample_fmt", "s32", "-bits_per_raw_sample", "24")
        self.offer("one", data=data, sampleRate=48000, bitDepth=24)
        self.start_download()
        self.fake.deliver(data)
        self.step()
        candidate = FLAC(self.review / "candidate.flac")
        self.assertEqual(candidate["BEETLIST_SOURCE"], ["Soulseek"])
        info = candidate.info
        self.assertEqual((info.sample_rate, info.bits_per_sample), (48000, 24))

    def test_a_stalled_offline_or_failing_peer_gives_the_next_one_a_turn(self):
        self.fake.offline = {"peer-two"}
        self.start_download()
        self.fake.progress(20)
        self.step()
        self.step(299)
        self.assertEqual(len(self.fake.batches), 1)
        self.step(2)
        self.assertEqual(self.fake.current()["transfers"][0]["username"], "peer-three")
        self.fake.fail()
        self.step()
        self.assertEqual(self.outcomes(), ["timed_out", "unavailable", "failed"])
        self.assertFalse(self.queue.add(TRACK_ID, self.copy_id(self.original), timedelta(days=7)))
        self.settle()

    def test_a_long_peer_queue_is_given_up_after_half_an_hour(self):
        self.offer("one")
        self.start_download()
        self.step(1799)
        self.assertIsNotNone(self.queue.load()["job"])
        self.step(2)
        self.assertEqual(self.outcomes(), ["timed_out"])

    def test_no_match_and_only_higher_sample_rates_are_reported(self):
        self.offer("one", sampleRate=96000, bitDepth=24)
        self.step()
        self.step()
        self.assertEqual(self.attempts()[0]["providers"],
                         [{"provider": SLSKD, "outcome": "hires_only", "file_reasons": {"hires": 1}}])
        self.settle()
        self.offer()
        self.now += timedelta(days=1)
        self.queue.add(TRACK_ID, self.copy_id(self.original), timedelta(days=7))
        for _ in range(3):
            self.step()
        self.assertEqual(self.attempts()[0]["providers"], [{"provider": SLSKD, "outcome": "no_search_match", "file_reasons": {}}])

    def test_refused_files_are_counted_without_naming_them(self):
        self.offer("one", "two", length=9)
        self.fake.responses[0]["files"].append({**self.fake.responses[0]["files"][0], "filename": "Music\\Artist\\Track.mp3"})
        self.step()
        self.step()
        self.assertEqual(self.attempts()[0]["providers"], [
            {"provider": SLSKD, "outcome": "no_search_match", "file_reasons": {"different length": 2, "not FLAC": 1}}])
        self.assertNotIn("peer-", json.dumps(self.attempts()))

    def test_a_search_that_never_ends_is_given_up(self):
        self.fake.search_running = True
        self.step()
        self.step(119)
        self.assertEqual(self.attempts(), [])
        self.step(2)
        self.assertEqual(self.outcomes(), ["timed_out"])
        self.settle()

    def add_names(self, title="", artist=""):
        config = self.root / "settings.sqlite3"
        if not config.exists():
            self.config.write_text(self.config.read_text() + "    m3u_name: Example.m3u8\n")
            importlib.import_module("playlist_config").import_playlist_settings(self.config, config)
        self.config = config
        track = self.state_store.load_playlist_state("example")["resolved"][0]
        importlib.import_module("track_names").save_names(config, track, title=title, artist=artist)

    def answer(self, text, *files, artist="Artist", **changes):
        self.offer(*(str(number) for number in range(len(files))), **changes)
        for response, name in zip(self.fake.responses, files):
            response["files"][0]["filename"] = f"Music\\{artist}\\{name}.flac"
        self.fake.answers[text], self.fake.responses = self.fake.responses, []

    def searched(self):
        return [body["searchText"] for body in self.fake.bodies if "searchText" in body]

    def test_an_added_name_finds_a_file_that_spotify_does_not(self):
        self.add_names("Other", "Someone")
        self.answer("artist track", "Unrelated")
        self.answer("someone other", "Other", artist="Someone")
        for _ in range(3):
            self.step()
        self.assertEqual(self.searched(), ["artist track", "someone other"])
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        retry = json.loads((self.review / "retry.json").read_text())
        self.assertEqual((retry["status"], retry["found_as"]), ("staged", "Other · Someone"))
        self.assertEqual(FLAC(self.review / "candidate.flac")["title"], ["Track"])
        status = importlib.import_module("status_api")
        code, payload = status.review_queue_response(self.config)
        self.assertEqual((code, payload["tracks"][0]["found_as"]), (200, "Other · Someone"))
        self.settle()

    def test_reasons_add_up_over_all_names(self):
        self.add_names("Other")
        self.answer("artist track", "Unrelated", "Track (Live)")
        self.answer("artist other", "Unrelated")
        for _ in range(3):
            self.step()
        [attempt] = self.attempts()
        self.assertEqual(attempt["providers"], [{"provider": SLSKD, "outcome": "no_search_match",
                                                 "file_reasons": {"different title": 2, "different version": 1}}])
        self.settle()

    def test_the_next_name_is_tried_after_every_peer_failed(self):
        self.add_names("Other")
        self.answer("artist track", "Track")
        self.answer("artist other", "Other")
        self.start_download()
        self.fake.fail()
        self.step()
        self.assertEqual(self.searched(), ["artist track", "artist other"])
        self.step()
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        retry = json.loads((self.review / "retry.json").read_text())
        self.assertEqual([row["outcome"] for row in retry["providers"]], ["failed", "downloaded"])
        self.settle()

    def test_a_file_that_failed_is_not_asked_for_again_under_another_name(self):
        self.save_track(title="First Song")
        self.add_names("Other Song")
        for text in ("artist first song", "artist other song"):
            self.answer(text, "First Song (Other Song)")
        self.start_download()
        self.fake.fail()
        self.step()
        self.step()
        self.assertEqual(self.searched(), ["artist first song", "artist other song"])
        self.assertEqual(len(self.fake.batches), 1)
        self.assertEqual(self.attempts()[0]["providers"], [{"provider": SLSKD, "outcome": "failed", "reason": "not_finished"}])
        self.settle()

    def test_one_attempt_asks_a_limited_number_of_peers_over_all_names(self):
        self.add_names("Other", "Someone")
        for text, artist, title in (("artist track", "Artist", "Track"), ("someone other", "Someone", "Other"),
                                    ("artist other", "Artist", "Other"), ("someone track", "Someone", "Track")):
            self.answer(text, *[title] * 3, artist=artist)
            for number, response in enumerate(self.fake.answers[text]):
                response["username"] = f"{text}-{number}"
        self.start_download()
        for _ in range(20):
            if self.queue.load()["job"] is None:
                break
            if self.queue.load()["job"]["phase"] == "downloading":
                self.fake.fail()
            self.step()
        self.assertEqual(self.outcomes(), ["failed"] * 6)
        self.assertEqual(self.searched(), ["artist track", "someone other"])

    def test_a_refused_search_still_tries_the_next_name(self):
        self.add_names("Other")
        self.answer("artist other", "Other")
        self.step()
        for _ in range(3):
            for search in self.fake.searches.values():
                if search["searchText"] == "artist track":
                    search["state"] = "Completed, Errored"
            self.step()
        self.step()
        self.assertEqual(self.searched(), ["artist track"] * 3 + ["artist other"])
        self.assertEqual(self.queue.load()["job"]["phase"], "downloading")

    def test_the_next_name_waits_for_the_search_limit_and_survives_a_restart(self):
        self.add_names("Other")
        self.answer("artist track", "Unrelated")
        self.answer("artist other", "Other")
        self.step()
        state = self.queue.load()
        self.queue.save({**state, "searches": [self.now.isoformat()] * 30})
        self.step()
        self.assertEqual(self.searched(), ["artist track"])
        self.add_names("Changed")
        self.step(3600)
        self.step()
        self.assertEqual(self.searched(), ["artist track", "artist other"])
        self.assertEqual(self.queue.load()["job"]["phase"], "downloading")

    def test_a_search_saved_by_an_earlier_version_still_finishes(self):
        self.step()
        state = self.queue.load()
        for key in ("names", "name"):
            state["job"].pop(key, None)
        self.queue.save(state)
        self.step()
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        self.assertNotIn("found_as", json.loads((self.review / "retry.json").read_text()))

    def answer_from(self, text, people, name="Track", folder="Album", artist="Artist", **changes):
        """Let this many people offer a file for one search text."""
        self.answer(text, *[name] * people, artist=f"{artist}\\{folder}", **changes)

    def run_until_done(self):
        for _ in range(12):
            if self.queue.load()["job"] is None:
                return
            self.step()

    def search_again(self):
        self.now += timedelta(days=1)
        self.queue.add(TRACK_ID, self.copy_id(self.original), timedelta(days=7), requested_at=self.now)
        self.step()

    def blocked(self):
        return self.queue.load()["blocked"]

    def test_a_song_whose_artist_gets_no_answers_is_searched_by_title(self):
        self.offer()
        self.answer_from("track", 2)
        for _ in range(3):
            self.step()
        self.assertEqual(self.searched(), ["artist track", "track"])
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        retry = json.loads((self.review / "retry.json").read_text())
        self.assertEqual(retry["status"], "staged")
        self.assertEqual(list(self.blocked()), ["artist"])
        # The file names the artist, so it isn't doubtful.
        self.assertNotIn("found_as", retry)
        self.settle()

    def test_a_file_without_the_artist_is_refused_in_a_search_by_title(self):
        self.offer()
        self.answer_from("track", 3, artist="Somebody")
        self.step()
        self.run_until_done()
        self.assertEqual(self.searched(), ["artist track", "track"])
        self.assertEqual(self.attempts()[0]["providers"], [
            {"provider": SLSKD, "outcome": "no_search_match", "file_reasons": {"different artist": 3}}])
        self.assertEqual(self.blocked(), {})

    def test_answers_with_the_artist_start_no_search_by_title(self):
        self.answer("artist track", "Unrelated")
        self.step()
        self.run_until_done()
        self.assertEqual(self.searched(), ["artist track"])

    def test_a_search_that_never_ended_starts_no_search_by_title(self):
        self.fake.search_running = True
        self.step()
        self.step(121)
        self.assertEqual((self.searched(), self.outcomes()), (["artist track"], ["timed_out"]))

    def test_other_names_come_before_the_search_by_title(self):
        self.add_names("Other", "Someone")
        self.offer()
        self.step()
        self.run_until_done()
        self.assertEqual(self.searched(), ["artist track", "someone other", "artist other", "someone track", "track", "other"])

    def test_a_blocked_artist_is_remembered_for_a_month(self):
        self.offer()
        self.answer_from("track", 2, name="Track (Live)")
        self.step()
        self.run_until_done()
        self.assertEqual(self.searched(), ["artist track", "track"])
        self.assertEqual(list(self.blocked()), ["artist"])
        [row] = self.attempts()[0]["providers"]
        self.assertEqual(row, {"provider": SLSKD, "outcome": "no_search_match", "file_reasons": {"different version": 2}, "artist_blocked": True})
        self.search_again()
        self.run_until_done()
        # The artist comes last, in case the name is answered again.
        self.assertEqual(self.searched()[2:], ["track", "artist track"])
        self.now += timedelta(days=30)
        self.search_again()
        self.run_until_done()
        self.assertEqual(self.searched()[4:], ["artist track", "track"])
        self.now += timedelta(days=60)
        self.answer("artist track", "Unrelated")
        self.search_again()
        self.run_until_done()
        self.assertEqual(self.blocked(), {})

    def test_one_person_does_not_make_an_artist_blocked(self):
        self.offer()
        self.answer_from("track", 1, name="Track (Live)")
        self.step()
        self.run_until_done()
        self.assertEqual(self.blocked(), {})
        self.assertNotIn("artist_blocked", self.attempts()[0]["providers"][0])

    def test_a_common_title_is_searched_again_with_the_album(self):
        self.save_track(album="My Album (Deluxe Edition)")
        self.offer()
        self.answer_from("track", 250, artist="Somebody")
        self.answer_from("track my album", 1, folder="My Album")
        for _ in range(4):
            self.step()
        self.assertEqual(self.searched(), ["artist track", "track", "track my album"])
        self.assertEqual(self.queue.load()["job"]["phase"], "downloading")

    def test_the_album_is_left_out_when_it_would_not_help(self):
        for album in ("Track", "Artist", "The Best of Artist", None, "(2015)"):
            with self.subTest(album=album):
                self.save_track(album=album)
                self.offer()
                self.answer_from("track", 250, name="Track (Live)")
                self.fake.bodies.clear()
                self.queue.save({**self.queue.load(), "blocked": {}, "searches": []})
                self.search_again()
                self.run_until_done()
                self.assertEqual(self.searched(), ["artist track", "track"])

    def test_a_search_with_many_files_was_cut_off_too(self):
        self.offer()
        self.answer_from("track", 2, artist="Somebody")
        self.fake.answers["track"][0]["files"] *= 8000
        self.step()
        self.run_until_done()
        self.assertEqual(self.searched(), ["artist track", "track", "track album"])

    def test_files_in_both_searches_are_counted_once(self):
        self.offer()
        self.answer_from("track", 250, name="Track (Live)")
        self.fake.answers["track album"] = self.fake.answers["track"]
        self.step()
        self.run_until_done()
        self.assertEqual(self.attempts()[0]["providers"][0]["file_reasons"], {"different version": 250})

    def test_a_search_by_title_accepts_every_name_of_the_artist(self):
        for blocked in ({}, {"artist": NOW.isoformat(), "known name": NOW.isoformat()}, {"artist": NOW.isoformat()}):
            with self.subTest(blocked=blocked):
                self.add_names("", "Known Name")
                self.offer()
                self.answer_from("track", 2, artist="Known Name")
                self.fake.bodies.clear()
                self.queue.save({**self.queue.load(), "job": None, "blocked": blocked, "searches": []})
                self.search_again()
                for _ in range(4):
                    if self.queue.load()["job"]["phase"] != "downloading":
                        self.step()
                job = self.queue.load()["job"]
                self.assertEqual((job["phase"], job["names"][job["name"]]["artists"][0]), ("downloading", "Known Name"))
                self.assertEqual(self.searched().count("track"), 1)

    def test_an_added_title_with_the_same_words_keeps_its_own_search(self):
        self.save_track(title="My Song - Live")
        self.add_names("My Song", "")
        self.offer()
        self.answer("artist my song live", "My Song (Wembley Live)")
        self.step()
        for _ in range(3):
            self.step()
        self.assertEqual(self.searched(), ["artist my song live"] * 2)
        self.assertEqual(self.queue.load()["job"]["phase"], "downloading")

    def test_an_answer_with_the_artist_ends_the_block(self):
        self.queue.save({**self.queue.load(), "blocked": {"artist": NOW.isoformat()}})
        self.offer()
        self.answer("artist track", "Track (Live)")
        self.step()
        self.run_until_done()
        self.assertEqual(self.searched(), ["track", "artist track"])
        self.assertEqual(self.blocked(), {})
        self.assertNotIn("artist_blocked", self.attempts()[0]["providers"][0])

    def test_only_an_unanswered_search_with_the_artist_makes_it_blocked(self):
        self.queue.save({**self.queue.load(), "blocked": {"artist": NOW.isoformat()}})
        self.offer()
        self.answer_from("track", 2, name="Track (Live)")
        self.answer("artist track", "Unrelated")
        self.step()
        self.queue.save({**self.queue.load(), "blocked": {}})
        self.step()
        self.assertEqual(self.blocked(), {})

    def test_a_title_of_one_letter_is_not_searched_alone(self):
        self.save_track(title="7", album="Symbol")
        self.offer()
        for blocked in ({}, {"artist": NOW.isoformat()}):
            self.fake.bodies.clear()
            self.queue.save({**self.queue.load(), "blocked": blocked, "searches": []})
            self.search_again()
            self.run_until_done()
            self.assertEqual(self.searched(), ["artist 7"])

    def test_many_waiting_missing_tracks_come_before_a_search_by_title(self):
        self.offer()
        for count, searched in ((30, ["artist track"]), (29, ["artist track", "track"])):
            with self.subTest(count=count):
                self.fake.bodies.clear()
                self.search_again()
                waiting = [{"track_id": f"{index:022d}", "kind": "missing", "queued_at": self.now.isoformat()} for index in range(count)]
                self.queue.save({**self.queue.load(), "queue": waiting, "searches": []})
                with patch.object(self.soulseek, "start_next"):
                    self.run_until_done()
                self.assertEqual(self.searched(), searched)

    def test_a_job_from_an_earlier_version_is_not_searched_by_title(self):
        self.offer()
        self.step()
        state = self.queue.load()
        for key in ("names", "name"):
            state["job"].pop(key)
        self.queue.save(state)
        self.run_until_done()
        self.assertEqual(self.searched(), ["artist track"])

    def test_a_name_without_letters_is_not_searched(self):
        self.save_track(title="???")
        self.step()
        self.assertEqual(self.fake.searches, {})
        self.assertEqual(self.outcomes(), ["no_search_match"])

    def test_a_restart_never_repeats_a_request(self):
        for name, count in (("start_search", 1), ("request_download", 1)):
            real = getattr(self.client, name)

            def stop_before(*_args):
                raise KeyboardInterrupt

            def stop_after(*args, real=real):
                real(*args)
                raise KeyboardInterrupt

            for stop in (stop_before, stop_after):
                with patch.object(self.soulseek, name, side_effect=stop), self.assertRaises(KeyboardInterrupt):
                    for _ in range(3):
                        self.step()
        self.step()
        self.assertEqual((len(self.fake.searches), len(self.fake.batches)), (0, 1))
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        self.assertTrue((self.review / "candidate.flac").is_file())
        self.assertEqual(len(self.fake.batches), 1)
        self.assertEqual(self.fake.posts("/searches"), 1)

    def test_a_transfer_slskd_forgot_moves_on(self):
        self.start_download()
        self.fake.batches.clear()
        self.step(300)
        self.assertEqual(self.fake.current()["transfers"][0]["username"], "peer-two")
        self.assertEqual(self.queue.load()["job"]["results"], [{"provider": SLSKD, "outcome": "failed", "reason": "not_finished"}])

    def test_unavailable_slskd_keeps_the_job_and_the_queue(self):
        self.fake.status_for = {("POST", "/searches"): 409, ("GET", "/searches"): 503}
        with self.assertLogs(self.soulseek.LOG, "WARNING") as logs:
            for _ in range(100):
                self.assertTrue(self.step())
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.attempts(), [])
        self.assertFalse((self.review / "soulseek.json").exists())
        self.fake.status_for = {}
        self.start_download()
        self.fake.status_for = {("GET", "/transfers"): 503}
        with self.assertLogs(self.soulseek.LOG, "WARNING") as logs:
            self.step()
        self.assertEqual(len(logs.output), 1)

    def test_an_unwritable_download_folder_keeps_the_job(self):
        self.step()
        with patch.dict(os.environ, {"BEETLIST_SLSKD_DOWNLOAD_DIR": str(self.root / "missing")}), \
                self.assertLogs(self.soulseek.LOG, "WARNING"):
            self.assertTrue(self.step())
            self.assertTrue(self.step())
        self.assertEqual(self.fake.batches, {})
        self.step()
        self.assertEqual(len(self.fake.batches), 1)

    def test_a_track_that_left_the_playlist_is_cancelled(self):
        self.start_download()
        self.state_store.save_playlist_state("example", {"resolved": []})
        self.step()
        self.assertIsNone(self.queue.load()["job"])
        self.assertEqual(self.attempts(), [])
        self.settle()

    def test_a_review_staged_meanwhile_is_left_alone(self):
        self.start_download()
        self.review.mkdir(parents=True, exist_ok=True)
        (self.review / "candidate.flac").write_bytes(b"other review")
        (self.review / "retry.json").write_text('{"status": "staged"}')
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        self.assertEqual((self.review / "candidate.flac").read_bytes(), b"other review")
        self.assertEqual((self.review / "retry.json").read_text(), '{"status": "staged"}')
        self.settle()

    def test_unsuitable_files_are_dropped_and_not_downloaded_again(self):
        hires = convert("-ar", "96000", "-sample_fmt", "s32", "-bits_per_raw_sample", "24")
        higher = convert("-ar", "48000")
        damaged = bytearray(convert("-f", "lavfi", "-i", "sine=duration=0.5", "-map", "1:a", "-ar", "44100"))
        # The middle of so short a file is only padding.
        damaged[-200] ^= 0xFF
        rejected = tagged(comment="rejected before")
        with TemporaryDirectory() as folder:
            path = Path(folder, "x.flac")
            path.write_bytes(rejected)
            self.rejected.remember("2" * 22, path)
        (self.state_root / "rejected-audio" / f"{'2' * 22}.json").rename(self.state_root / "rejected-audio" / f"{TRACK_ID}.json")
        cases = {"hires": (hires, "wrong_quality"), "higher": (higher, "wrong_quality"), "mp3": (convert(kind="mp3"), "not_flac"),
                 "damaged": (bytes(damaged), "damaged"), "rejected": (rejected, "rejected_audio")}
        for name, (data, reason) in cases.items():
            with self.subTest(name=name):
                self.offer(name, data=data)
                self.now += timedelta(days=30)
                self.queue.add(TRACK_ID, self.copy_id(self.original), timedelta(days=7))
                self.start_download()
                self.fake.deliver(data)
                self.step()
                self.assertEqual(self.attempts()[0]["providers"], [{"provider": SLSKD, "outcome": "rejected_result", "reason": reason}])
                self.assertFalse((self.review / "candidate.flac").exists())
                self.assertIn(importlib.import_module("soulseek_match").source_key(f"peer-{name}", f"Music\\Artist\\{name}\\Track.flac"),
                              self.rejected.rejected_sources(TRACK_ID))
                self.settle()
                self.now += timedelta(days=30)
                self.queue.add(TRACK_ID, self.copy_id(self.original), timedelta(days=7))
                self.step()
                self.step()
                self.assertEqual(self.attempts()[0]["providers"], [
                    {"provider": SLSKD, "outcome": "no_search_match", "file_reasons": {"refused before": 1}}])
                self.settle()

    def test_a_file_that_the_monitor_cannot_check_is_not_called_damaged(self):
        real_open, real_run = Path.open, subprocess.run

        def denied(path, *args, **options):
            if path.suffix == ".flac":
                raise PermissionError("not allowed")
            return real_open(path, *args, **options)

        def killed(command, *args, **options):
            if "md5" in command and "nice" in command:
                raise subprocess.CalledProcessError(-9, command)
            return real_run(command, *args, **options)

        for problem in (patch.object(Path, "open", denied), patch.object(self.soulseek.subprocess, "run", side_effect=killed)):
            self.start_download()
            self.fake.deliver(SILENCE_FLAC)
            with problem, self.assertLogs(self.soulseek.LOG, "WARNING"):
                self.step()
            self.assertEqual(self.queue.load()["job"]["results"][-1], {"provider": SLSKD, "outcome": "failed"})
            self.assertEqual(len(self.rejected.rejected_sources(TRACK_ID)), 0)

    def test_a_file_from_another_release_waits_for_review_with_a_warning(self):
        data = tagged(isrc="USXYZ9999999", album="Greatest Hits")
        self.offer("one", data=data)
        self.start_download()
        self.fake.deliver(data)
        self.step()
        candidate = self.review / "candidate.flac"
        self.assertEqual((FLAC(candidate)["isrc"], FLAC(candidate)["album"]), (["USABC0100001"], ["Album"]))
        status = importlib.import_module("status_api")
        with patch.object(status, "MEDIA_DIR", self.original.parent):
            [review] = status.review_queue_response(self.config)[1]["tracks"]
        self.assertEqual(review["other_album"], {"expected": "Album", "received": "Greatest Hits", "service": "Spotify"})
        self.assertEqual([warning["code"] for warning in review["comparison"]["warnings"]], ["isrc"])
        self.assertIn("USXYZ9999999", review["comparison"]["warnings"][0]["text"])
        self.assertIn("USABC0100001", review["comparison"]["warnings"][0]["text"])

    def test_a_different_real_length_is_reported(self):
        data = convert("-f", "lavfi", "-i", "sine=duration=9", "-map", "1:a", "-ar", "44100")
        self.offer("one", data=data)
        self.start_download()
        self.fake.deliver(data)
        self.step()
        [row] = self.attempts()[0]["providers"]
        self.assertEqual(row, {"provider": SLSKD, "outcome": "duration_mismatch", "expected_seconds": 0.1, "received_seconds": 9.0})

    def test_an_unexpected_size_extra_file_or_link_is_never_used(self):
        secret = self.root / "secret.flac"
        secret.write_bytes(SILENCE_FLAC)

        def short():
            self.fake.deliver(SILENCE_FLAC[:-10])

        def extra():
            self.fake.deliver(SILENCE_FLAC).with_name("other.flac").write_bytes(SILENCE_FLAC)

        def link():
            path = self.fake.deliver(SILENCE_FLAC)
            path.unlink()
            path.symlink_to(secret)

        self.start_download()
        for deliver in (short, extra, link):
            deliver()
            self.step()
            self.step(61)
        self.assertEqual([row.get("reason") for row in self.attempts()[0]["providers"]], ["wrong_file"] * 3)
        self.assertFalse((self.review / "candidate.flac").exists())
        self.settle()
        self.assertEqual(secret.read_bytes(), SILENCE_FLAC)

    def test_a_file_that_is_not_there_yet_gets_a_minute(self):
        self.offer("one")
        self.start_download()
        path = self.fake.deliver(SILENCE_FLAC)
        path.unlink()
        self.step()
        self.step(30)
        self.assertEqual(self.attempts(), [])
        self.step(31)
        self.assertEqual(self.outcomes(), ["failed"])

    def test_a_file_that_slskd_still_copies_is_not_refused(self):
        self.start_download()
        path = self.fake.deliver(SILENCE_FLAC)
        path.write_bytes(SILENCE_FLAC[:20])
        self.step()
        path.write_bytes(SILENCE_FLAC)
        self.step()
        self.assertTrue((self.review / "candidate.flac").is_file())
        self.assertEqual(self.rejected.rejected_sources(TRACK_ID), set())

    def test_days_without_a_soulseek_login_cost_no_attempts(self):
        self.fake.logged_in = False
        with self.assertLogs(self.soulseek.LOG, "WARNING") as logs:
            for _ in range(100):
                self.assertTrue(self.step())
        self.assertEqual(len(logs.output), 1)
        self.assertEqual(self.attempts(), [])
        self.assertLessEqual(len(self.fake.searches), 2)
        self.fake.logged_in = True
        for _ in range(3):
            self.step()
        self.assertEqual(self.queue.load()["job"]["phase"], "downloading")
        self.assertEqual(self.attempts(), [])

    def test_a_search_that_breaks_off_is_repeated_a_few_times(self):
        for count in range(1, 4):
            self.step()
            self.assertEqual(self.fake.posts("/searches"), count)
            for search in self.fake.searches.values():
                search["state"] = "Completed, Errored"
        self.step()
        self.assertEqual(self.outcomes(), ["failed"])
        self.settle()

    def test_an_unreachable_peer_gives_the_next_one_a_turn_at_once(self):
        self.fake.unreachable = {"peer-one"}
        self.start_download()
        self.assertEqual(self.fake.current()["transfers"][0]["username"], "peer-two")
        self.assertEqual(self.queue.load()["job"]["results"], [{"provider": SLSKD, "outcome": "unavailable"}])

    def test_a_download_that_slskd_resumes_by_itself_is_cancelled(self):
        for late in (False, True):
            with self.subTest(late=late):
                self.offer("one")
                self.queue.add(TRACK_ID, self.copy_id(self.original), timedelta(days=7))
                self.start_download()
                own = {**self.fake.current()["transfers"][0], "id": "own", "filename": "Other.flac"}
                self.fake.resumed = [own]
                self.fake.restart(resume=not late)
                self.step()
                if late:
                    self.fake.resume()
                for _ in range(2):
                    self.step()
                self.assertEqual((self.fake.resumed[1]["state"], self.fake.resumed[1]["removed"]), ("Completed, Cancelled", True))
                self.assertEqual((own["state"], own["removed"]), ("Queued, Remotely", False))
                self.step(241)
                self.settle()
                self.now += timedelta(days=30)

    def test_an_unreadable_library_keeps_the_job_and_the_queue(self):
        self.start_download()
        state = self.queue.load()
        state["queue"].append({"track_id": "3" * 22, "copy_id": "x"})
        self.queue.save(state)
        locked = patch.object(self.upgrades, "read_lossy_tracks", side_effect=sqlite3.OperationalError("database is locked"))
        moved = self.root / "unmounted"
        with locked, self.assertLogs(self.soulseek.LOG, "WARNING") as logs:
            self.step()
            self.step()
        self.assertEqual(len(logs.output), 1)
        self.original.parent.rename(moved)
        self.original.parent.mkdir()
        with patch.object(self.soulseek, "_outage", False), self.assertLogs(self.soulseek.LOG, "WARNING"):
            self.step()
        saved = self.queue.load()
        self.assertEqual((saved["job"], saved["queue"]), (state["job"], state["queue"]))
        self.original.parent.rmdir()
        moved.rename(self.original.parent)
        self.fake.deliver(SILENCE_FLAC)
        with locked, patch.object(self.soulseek, "_outage", False), self.assertLogs(self.soulseek.LOG, "WARNING"):
            self.step()
        self.step()
        self.assertTrue((self.review / "candidate.flac").is_file())

    def test_an_outage_is_a_problem_until_soulseek_work_goes_on(self):
        problems = importlib.import_module("service_problems")
        self.enterContext(patch.object(problems, "now_utc", side_effect=lambda: self.now))
        names = lambda: {name for name in ("slskd", "library") if name in problems.load()}
        self.start_download()
        self.assertEqual(names(), set())
        self.fake.status_for = {("GET", "/transfers"): 503}
        self.step()
        self.assertEqual(names(), {"slskd"})
        self.fake.status_for = {}
        locked = patch.object(self.upgrades, "read_lossy_tracks", side_effect=sqlite3.OperationalError("database is locked"))
        with locked:
            self.step()
        self.assertEqual(names(), {"library"})
        self.step()
        self.assertEqual(names(), set())

    def test_an_outage_stays_a_problem_while_the_next_search_waits(self):
        problems = importlib.import_module("service_problems")
        problems.failed("slskd")
        state = self.queue.load()
        state["queue"].append({"track_id": TRACK_ID, "copy_id": "x"})
        self.queue.save(state)
        file = self.state_store.STATE_DIR / ".service-problems.json"
        with patch.object(self.queue, "search_allowed", return_value=False):
            self.assertTrue(self.step())
        self.assertIn("slskd", self.state_store._read_json(file))
        state["queue"].clear()
        self.queue.save(state)
        self.assertFalse(self.step())
        self.assertEqual(self.state_store._read_json(file), {})

    def test_an_unreadable_library_is_a_problem_for_the_only_queued_track(self):
        problems = importlib.import_module("service_problems")
        self.enterContext(patch.object(problems, "now_utc", side_effect=lambda: self.now))
        queued = self.queue.load()["queue"]
        self.assertEqual(len(queued), 1)
        with patch.object(self.upgrades, "read_lossy_tracks", side_effect=sqlite3.OperationalError("database is locked")):
            for _ in range(35):
                self.assertTrue(self.step(seconds=60))
        self.assertEqual(set(problems.current(self.now)), {"library"})
        self.assertEqual(self.queue.load()["queue"], queued)
        self.step()
        self.assertEqual(problems.load(), {})
        self.assertEqual(self.queue.load()["job"]["phase"], "searching")

    def test_an_outage_ends_with_the_soulseek_settings(self):
        importlib.import_module("service_problems").failed("slskd")
        with patch.object(self.soulseek, "configured", return_value=False):
            self.step()
        self.assertEqual(self.state_store._read_json(self.state_store.STATE_DIR / ".service-problems.json"), {})

    def test_an_outage_while_changing_peers_is_not_held_against_the_file(self):
        self.start_download()
        self.fake.deliver(SILENCE_FLAC).unlink()
        self.step()
        self.fake.status_for = {("POST", "/transfers"): 503}
        with self.assertLogs(self.soulseek.LOG, "WARNING"):
            self.step(61)
        self.assertEqual(self.rejected.rejected_sources(TRACK_ID), set())
        self.assertEqual([row["outcome"] for row in self.queue.load()["job"]["results"]], ["failed"])
        self.fake.status_for = {}
        self.step()
        self.assertEqual(self.fake.current()["transfers"][0]["username"], "peer-two")

    def test_a_transfer_that_may_still_start_does_not_hold_up_other_cleanup(self):
        self.start_download()
        self.fake.batches.clear()
        self.state_store.save_playlist_state("example", {"resolved": []})
        state = self.queue.load()
        self.fake.searches["mine"] = {"id": "mine", "searchText": "x"}
        self.step()
        state = self.queue.load()
        state["cleanup"].append({"search_id": "mine", "since": self.now.isoformat()})
        self.queue.save(state)
        self.assertTrue(self.step())
        self.assertEqual((self.fake.searches, len(self.folders())), ({}, 1))
        self.step(240)
        self.settle()

    def test_a_busy_library_keeps_the_arrived_file_for_the_next_step(self):
        self.start_download()
        self.fake.deliver(SILENCE_FLAC)
        with self.state_store.reconciliation_lock():
            self.assertTrue(self.step())
            self.assertTrue(self.step())
        self.assertFalse((self.review / "candidate.flac").exists())
        self.step()
        self.assertTrue((self.review / "candidate.flac").is_file())

    def test_a_busy_library_delays_the_failed_attempt_report(self):
        self.offer()
        self.step()
        with self.state_store.reconciliation_lock():
            self.assertTrue(self.step())
        self.assertEqual(self.attempts(), [])
        self.step()
        self.assertEqual(self.outcomes(), ["no_search_match"])

    def test_rejecting_a_soulseek_review_remembers_its_source(self):
        self.start_download()
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        digest = importlib.import_module("replacement_apply").audio_digest(self.review / "candidate.flac")
        requests = self.root / "requests"
        requests.mkdir()
        (requests / f"reject-upgrade-{TRACK_ID}.json").write_text(json.dumps({"sha256": digest}))
        with patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}):
            self.assertTrue(self.upgrades.apply_rejected_upgrades())
        self.now += timedelta(days=8)
        self.queue.add(TRACK_ID, self.copy_id(self.original), timedelta(days=7))
        self.start_download()
        self.assertEqual(self.fake.current()["transfers"][0]["username"], "peer-two")

    def test_a_pending_provider_retry_time_survives_a_failed_soulseek_attempt(self):
        self.review.mkdir(parents=True)
        saved = '{"status": "failed", "next_attempt_at": "2026-12-23T20:30:00+00:00"}'
        (self.review / "retry.json").write_text(saved)
        self.offer()
        self.step()
        self.step()
        self.assertEqual((self.review / "retry.json").read_text(), saved)

    def test_only_our_own_searches_transfers_and_folders_are_removed(self):
        self.fake.searches["foreign"] = {"id": "foreign", "searchText": "x"}
        foreign = {"id": "foreign", "username": "peer-one", "filename": "x", "state": "Queued", "bytesTransferred": 0, "removed": False}
        self.fake.batches["foreign"] = {"id": "foreign", "options": {"destination": "x"}, "transfers": [foreign]}
        for name in ("album", "attempt-x", "attempt-" + "a" * 32):
            (self.fake.downloads / name).mkdir()
            (self.fake.downloads / name / "file").touch()
        (self.fake.downloads / ("attempt-" + "b" * 32)).symlink_to(self.root / "media")
        self.start_download()
        self.fake.deliver(SILENCE_FLAC)
        for _ in range(3):
            self.step()
        self.assertEqual(self.folders(), ["album", "attempt-" + "b" * 32, "attempt-x"])
        self.assertEqual(list(self.fake.searches), ["foreign"])
        self.assertEqual((foreign["state"], foreign["removed"]), ("Queued", False))
        self.assertTrue(self.original.is_file())

    def keep_history(self):
        sources = importlib.import_module("download_sources")
        settings = replace(sources.load_settings(self.config), keep_slskd_history=True)
        self.enterContext(patch.object(sources, "load_settings", return_value=settings))

    def test_slskd_can_keep_what_is_finished(self):
        self.keep_history()
        self.start_download()
        self.fake.fail()
        self.step()
        self.step()
        self.fake.deliver(SILENCE_FLAC)
        for _ in range(4):
            work = self.step()
        self.assertFalse(work)
        self.assertEqual(self.folders(), [])
        self.assertEqual(len(self.fake.searches), 1)
        self.assertEqual([(row["state"], row["removed"]) for row in self.fake.transfers()],
                         [("Completed, Errored", False), ("Completed, Succeeded", False)])

    def test_unfinished_work_is_cancelled_even_if_slskd_keeps_its_history(self):
        self.keep_history()
        self.fake.search_running = True
        self.step()
        self.state_store.save_playlist_state("example", {"resolved": []})
        self.step()
        self.step()
        self.assertEqual(self.fake.searches, {})
        self.fake.search_running = False
        self.save_track()
        self.queue.add(TRACK_ID, self.copy_id(self.original), timedelta(days=7))
        self.start_download()
        self.state_store.save_playlist_state("example", {"resolved": []})
        self.step()
        self.step()
        self.assertEqual([(row["state"], row["removed"]) for row in self.fake.transfers()], [("Completed, Cancelled", False)])
        self.assertEqual((self.folders(), self.queue.load()["cleanup"]), ([], []))

    def test_an_older_download_of_the_same_file_is_not_taken_for_a_resumed_one(self):
        self.keep_history()
        self.offer("one")
        self.start_download()
        older = {**self.fake.current()["transfers"][0], "id": "older", "state": "Completed, Cancelled"}
        self.fake.resumed = [older]
        self.fake.restart(resume=False)
        self.step()
        self.step()
        self.fake.resume()
        self.step()
        self.assertEqual((self.fake.resumed[1]["state"], self.fake.resumed[1]["removed"]), ("Completed, Cancelled", False))
        self.assertFalse(older["removed"])

    def test_removal_is_finished_after_an_outage(self):
        self.start_download()
        self.fake.deliver(SILENCE_FLAC)
        self.fake.status_for = {("DELETE", "/"): 503}
        for _ in range(3):
            self.assertTrue(self.step())
        self.assertTrue((self.review / "candidate.flac").is_file())
        self.assertEqual(len(self.folders()), 1)
        self.fake.status_for = {}
        self.settle()

    def test_the_status_shows_the_current_search_and_download_without_the_peer(self):
        status = importlib.import_module("status_api")

        def shown():
            code, payload = status.status_response(self.config)
            self.assertEqual(code, 200)
            self.assertNotRegex(json.dumps(payload), r"peer-|Music")
            return payload.get("soulseek")

        self.assertIsNone(shown())
        self.step()
        self.assertEqual(shown(), {"phase": "searching", "title": "Track", "artists": ["Artist"], "progress": None})
        self.step()
        self.fake.progress(20)
        self.step()
        self.assertEqual(shown(), {"phase": "downloading", "title": "Track", "artists": ["Artist"],
                                   "progress": {"bytes_downloaded": 20, "total_bytes": len(SILENCE_FLAC)}})
        with patch.dict(os.environ, {"BEETLIST_SLSKD_URL": ""}):
            self.step()
        self.assertIsNone(shown())

    def test_peer_names_are_not_logged(self):
        with self.assertLogs(level="DEBUG") as logs:
            self.start_download()
            self.fake.deliver(b"not audio".ljust(len(SILENCE_FLAC)))
            self.step()
            self.fake.fail()
            self.step()
            self.fake.deliver(SILENCE_FLAC)
            self.step()
        text = "\n".join(row for row in logs.output if "urllib3" not in row)
        self.assertNotRegex(text, r"peer-|Music|(?:one|two|three)\\Track|Track\.flac")

    def test_nothing_happens_when_slskd_is_not_configured(self):
        with patch.dict(os.environ, {"BEETLIST_SLSKD_URL": ""}):
            self.assertFalse(self.step())
        self.assertEqual(self.fake.requests, [])
        # The page must not show tracks waiting for something that is turned off.
        self.assertEqual(self.queue.load()["queue"], [])


if __name__ == "__main__":
    unittest.main()
