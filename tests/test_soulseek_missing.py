import importlib
import json
import os
import sys
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC

from fake_slskd import FakeSlskd
from stub_downloader import SILENCE_FLAC, SILENCE_OPUS


APP_DIR = Path(__file__).resolve().parents[1] / "app"
TRACK_ID, OTHER_ID = "1" * 22, "2" * 22
NOW = datetime(2026, 12, 24, 20, 0, tzinfo=timezone.utc)
WEEK = timedelta(days=7)
LOSSY = "https://artist.bandcamp.com/track/track"


class MissingTrackTests(unittest.TestCase):
    """A monitor with saved playlists, a stand-in slskd, and no real providers or library."""

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        with patch.dict(os.environ, {"SPOTIFY_CLIENT_ID": "fake", "SPOTIFY_CLIENT_SECRET": "fake"}):
            self.sync = importlib.import_module("sync_playlist")
            self.spotify_playlists = importlib.import_module("spotify_playlists")
        for name in ("audio_jobs", "audio_queue", "download_history", "download_sources", "fallback_reviews", "rejected_audio", "snapshot_requests",
                     "soulseek_queue", "soulseek_upgrades", "state_store", "status_api", "track_names"):
            setattr(self, name.removeprefix("soulseek_"), importlib.import_module(name))
        writer = importlib.import_module("playlist_writer")
        self.media, self.requests, self.downloads = self.root / "media", self.root / "requests", self.root / "downloads"
        for folder in (self.media, self.requests):
            folder.mkdir()
        self.enterContext(patch.object(self.state_store, "STATE_DIR", self.root / "state" / "playlists"))
        self.enterContext(patch.multiple(writer, PLAYLIST_DIR=self.root / "playlists", MEDIA_DIR=self.media,
                                         PLAYLIST_COVER_DIR=self.root / "covers"))
        self.enterContext(patch.multiple(importlib.import_module("lossless_upgrades"), STATE_ROOT=self.root / "state",
                                         DOWNLOAD_DIR=self.downloads, TRASH_DIR=self.root / "trash"))
        self.enterContext(patch.object(self.fallback_reviews, "DOWNLOAD_DIR", self.downloads))
        for name in ("lossless_upgrades", "status_api", "upgrade_review"):
            self.enterContext(patch.object(importlib.import_module(name), "MEDIA_DIR", self.media))
        self.enterContext(patch.object(self.upgrades, "_outage", False))
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists:\n  - {name: One, playlist_id: one, m3u_name: One.m3u8}\n"
                        "  - {name: Two, playlist_id: two, m3u_name: Two.m3u8}\n")
        self.config = self.root / "settings.sqlite3"
        importlib.import_module("playlist_config").import_playlist_settings(yaml, self.config)

        self.fake = self.enterContext(FakeSlskd(self.root))
        self.enterContext(patch.dict(os.environ, {
            **self.fake.environment(), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests), "BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader",
            "BEETLIST_YTPTUBE_URL": "http://ytptube.example", "BEETLIST_YTPTUBE_API_KEY_FILE": "/run/key"}))
        self.now = NOW
        for name in ("failure_backoff", "soulseek_queue", "soulseek_upgrades", "lossless_upgrades", "fallback_reviews", "sync_playlist",
                     "audio_queue"):
            self.enterContext(patch.object(importlib.import_module(name), "now_utc", side_effect=lambda: self.now))

        # The library starts empty, and an import adds the file to it.
        self.library = {"items": [], "by_spotify_track_id": {}, "by_isrc": {}, "by_artist_title": {}}
        self.imported = []
        for name, stand_in in (("build_library_index", {"return_value": self.library}),
                               ("clear_download_dir", {}), ("import_downloads", {"side_effect": self.import_files})):
            self.enterContext(patch.object(self.sync, name, **stand_in))
        self.enterContext(patch.object(importlib.import_module("beets_query"), "beet_list", return_value=[]))
        self.lossless = self.enterContext(patch.object(self.sync, "download_track", side_effect=self.not_found))
        self.lossy = self.enterContext(patch.object(self.sync, "download_discovered_fallback", side_effect=self.lossy_file))
        for name in ("publish_track_files", "publish_audio_quality"):
            self.enterContext(patch.object(self.audio_jobs, name))

        self.track = {"spotify_track_id": TRACK_ID, "title": "Track", "artists": ["Artist"], "album": "Album", "duration_ms": 60}
        self.save("one", self.track)
        self.offer("one", "two", "three")

    # Stand-ins

    def not_found(self, *_args, provider_outcomes, **_options):
        provider_outcomes.append({"provider": "ext:qobuz-web", "outcome": "not_found"})
        raise RuntimeError("No lossless copy")

    def paused(self, *_args, provider_outcomes, **_options):
        provider_outcomes.append({"provider": "ext:qobuz-web", "outcome": "provider_cooldown", "cooldown_seconds": 3600})
        raise importlib.import_module("provider_cooldowns").ProvidersPaused(self.now + timedelta(hours=1))

    def lossy_file(self, track, outcomes, **_options):
        self.downloads.mkdir(exist_ok=True)
        audio = self.downloads / f"{track['spotify_track_id']}.opus"
        audio.write_bytes(SILENCE_OPUS)
        outcomes.append({"provider": "ytptube:bandcamp", "outcome": "downloaded"})
        return audio, LOSSY

    def nothing_lossy(self, _track, outcomes, **_options):
        outcomes.append({"provider": "ytptube", "outcome": "no_search_match"})

    def import_files(self, files):
        for file in files:
            self.imported.append((file.name, file.read_bytes()))
            path = self.media / file.name
            path.write_bytes(file.read_bytes())
            self.library["items"].append({"path": str(path)})
            self.library["by_spotify_track_id"][file.stem] = [{"path": str(path)}]

    # Helpers

    def save(self, playlist, *missing, resolved=(), **extra):
        self.state_store.save_playlist_state(playlist, {
            "playlist_id": playlist, "name": playlist.title(), "snapshot_id": "current", "tracks": [*resolved, *missing],
            "resolved": list(resolved), "missing": list(missing), **extra})

    def saved(self, playlist="one"):
        return self.state_store.load_playlist_state(playlist)

    def offer(self, *peers, data=SILENCE_FLAC, **changes):
        self.fake.responses = [{"username": f"peer-{name}", "queueLength": place, "files": [{
            "filename": f"Music\\Artist\\{name}\\Track.flac", "size": len(data), "length": 1,
            "sampleRate": 44100, "bitDepth": 16, **changes}]} for place, name in enumerate(peers)]

    def stage(self, data=SILENCE_FLAC, track_id=TRACK_ID, **changes):
        folder = self.root / "arrived"
        folder.mkdir(exist_ok=True)
        audio = folder / "Track.flac"
        audio.write_bytes(data)
        return audio, self.fallback_reviews.stage_soulseek_review(self.config, track_id, audio, **{
            "key": "peer-key", "original_file": "one / Track.flac", "found_as": None,
            "results": [{"provider": "slskd", "outcome": "downloaded"}], "started_at": NOW.isoformat(), **changes})

    def attempts(self):
        return self.download_history.download_history_response(self.config)[1]["attempts"]

    def audio_pass(self, *, automatic=False):
        with redirect_stdout(StringIO()):
            self.audio_jobs.run_audio_jobs(self.config, automatic=automatic, stage_upgrades=False)

    def choose(self, missing="lossless soulseek web", *, upgrades="ask", import_web=False):
        """Save the sources for missing tracks in this order. A leading minus turns one off."""
        steps = {kind: [{"source": source, "enabled": True} for source in sources]
                 for kind, sources in self.download_sources.SOURCES.items()}
        steps["missing"] = [{"source": name.removeprefix("-"), "enabled": not name.startswith("-")} for name in missing.split()]
        self.download_sources.save_settings(self.config, {"steps": steps, "upgrades": upgrades, "import_web": import_web})

    def decide(self, decision, track_id=TRACK_ID):
        self.assertTrue(self.fallback_reviews.queue_decision(self.config, track_id, decision))

    def review_folder(self):
        return self.fallback_reviews.review_folder(TRACK_ID)


class SoulseekReviewTests(MissingTrackTests):
    def test_a_file_waits_for_review_with_the_spotify_tags(self):
        audio, staged = self.stage(found_as="Name · Artist")
        self.assertTrue(staged)
        self.assertEqual(audio.read_bytes(), SILENCE_FLAC)
        candidate = self.fallback_reviews.review_candidate(TRACK_ID)
        self.assertEqual(candidate.name, "candidate.flac")
        tags = FLAC(candidate)
        self.assertEqual((tags["title"], tags["spotify_track_id"]), (["Track"], [TRACK_ID]))
        [attempt] = self.attempts()
        self.assertEqual((attempt["kind"], attempt["status"], attempt["started_at"]), ("missing", "staged", NOW.isoformat()))
        self.assertEqual([(row["provider"], row["outcome"]) for row in attempt["providers"]], [("slskd", "downloaded")])
        code, payload = self.status_api.review_queue_response(self.config)
        [review] = payload["tracks"]
        self.assertEqual((code, review["kind"], review["source"], review["provider"], review["original_file"], review["found_as"]),
                         (200, "fallback", None, "slskd", "one / Track.flac", "Name · Artist"))
        self.assertIsNotNone(review["approve_url"])
        self.assertNotIn("peer-key", json.dumps(payload))
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_the_audio_checks_know_where_the_file_came_from(self):
        self.stage()
        checks = importlib.import_module("audio_check_worker")
        [review] = checks.staged_fallbacks(self.config)
        self.assertTrue(review.from_soulseek)

    def test_an_approved_file_is_imported_as_flac(self):
        self.stage()
        staged = self.fallback_reviews.review_candidate(TRACK_ID).read_bytes()
        self.decide("approve")
        self.audio_pass()
        self.assertEqual(self.imported, [(f"{TRACK_ID}.flac", staged)])
        self.lossless.assert_not_called()
        self.assertEqual(self.saved()["missing"], [])
        self.assertFalse(self.review_folder().exists())
        [entry] = self.download_history.successful_audio_response(self.config)[1]["entries"]
        self.assertEqual((entry["providers"], entry["reviewed"]), (["slskd"], True))
        self.assertIn("applied_at", self.attempts()[0])
        self.assertFalse((self.root / "state" / "lossless-upgrades" / TRACK_ID / "retry.json").exists())

    def test_a_file_from_soulseek_says_so_without_naming_anyone(self):
        audio, _ = self.stage()
        candidate = self.fallback_reviews.review_candidate(TRACK_ID)
        source = importlib.import_module("song_source")
        self.assertEqual((source.read_source(candidate)["name"], source.read_source(audio)), ("Soulseek", None))
        self.assertNotIn(b"peer", candidate.read_bytes())

    def test_a_lossless_download_says_which_provider_it_came_from(self):
        def found(track_id, *, provider_outcomes, **_options):
            provider_outcomes += [{"provider": "ext:tidal-web", "outcome": "not_found"}, {"provider": "ext:qobuz-web", "outcome": "downloaded"}]
            self.downloads.mkdir(exist_ok=True)
            audio = self.downloads / f"{track_id}.flac"
            audio.write_bytes(SILENCE_FLAC)
            return [audio]
        self.lossless.side_effect = found
        self.audio_pass(automatic=True)
        [(name, _)] = self.imported
        source = importlib.import_module("song_source").read_source(self.media / name)
        self.assertEqual((source["name"], source.keys()), ("Qobuz", {"name", "date"}))

    def test_a_rejected_file_is_remembered(self):
        self.stage()
        candidate = self.fallback_reviews.review_candidate(TRACK_ID)
        audio, record = candidate.read_bytes(), self.fallback_reviews.review_record(TRACK_ID)
        self.decide("reject")
        request = next(self.requests.glob("fallback-review-*.json"))
        decision = request.read_text()
        self.fallback_reviews.pending_approvals(self.config)
        self.assertIsNone(self.fallback_reviews.review_candidate(TRACK_ID))
        self.assertEqual(self.rejected_audio.rejected_sources(TRACK_ID), {"peer-key"})
        # The monitor stopped before it removed the file and the request.
        candidate.write_bytes(audio)
        request.write_text(decision)
        self.assertTrue(self.rejected_audio.is_rejected(TRACK_ID, candidate))
        self.fallback_reviews.pending_approvals(self.config)
        self.assertFalse(candidate.exists() or request.exists())
        self.assertNotIn(LOSSY, record)
        self.assertEqual(self.fallback_reviews.rejected_sources(TRACK_ID), set())

    def test_an_interrupted_staging_can_be_repeated(self):
        with patch.object(self.fallback_reviews, "copy_audio", side_effect=OSError("stopped")), self.assertRaises(OSError):
            self.stage()
        self.assertIsNone(self.fallback_reviews.review_candidate(TRACK_ID))
        self.assertTrue(self.stage()[1])
        self.assertIsNotNone(self.fallback_reviews.review_candidate(TRACK_ID))

    def test_a_record_from_an_older_version_belongs_to_its_own_file(self):
        self.stage()
        record = self.fallback_reviews.review_record(TRACK_ID)
        opus = self.review_folder() / "candidate.opus"
        opus.write_bytes(SILENCE_OPUS)
        # An older version doesn't see the FLAC, keeps the fields it doesn't know and changes the others.
        self.state_store._write_json(self.review_folder() / "record.json", {
            **record, "source": LOSSY, "sha256": self.fallback_reviews.audio_digest(opus)})
        self.assertEqual(self.fallback_reviews.review_candidate(TRACK_ID), opus)
        [review] = self.fallback_reviews.list_reviews(self.config)
        self.assertEqual((review["source"], review.get("provider")), (LOSSY, None))
        self.decide("approve")
        self.audio_pass()
        self.assertEqual([name for name, _ in self.imported], [f"{TRACK_ID}.opus"])
        self.assertFalse(self.review_folder().exists())

    def test_a_file_that_an_older_version_left_makes_room(self):
        self.stage()
        # An older version didn't see the FLAC, staged its own file, and that one was rejected.
        self.state_store._write_json(self.review_folder() / "record.json", {"rejected": [LOSSY], "rejected_digest": "f" * 64})
        opus = self.root / "new.opus"
        opus.write_bytes(SILENCE_OPUS)
        self.fallback_reviews.stage_review(self.track, opus, LOSSY)
        self.assertEqual([file.name for file in self.review_folder().glob("candidate.*")], ["candidate.opus"])
        self.assertEqual(self.fallback_reviews.review_candidate(TRACK_ID).read_bytes(), SILENCE_OPUS)
        with self.assertRaisesRegex(ValueError, "already staged"):
            self.fallback_reviews.save_review(self.track, opus.with_name("missing"), "candidate.opus")
        self.assertEqual(self.fallback_reviews.review_candidate(TRACK_ID).read_bytes(), SILENCE_OPUS)

    def test_an_interrupted_rejection_still_leads_to_the_lossy_search(self):
        self.stage()
        self.decide("reject")
        with patch.object(self.state_store, "_write_json", side_effect=OSError("stopped")), self.assertRaises(OSError):
            self.fallback_reviews.pending_approvals(self.config)
        write = self.state_store._write_json

        def stop_after_the_record(path, value):
            write(path, value)
            if path.name == "record.json":
                raise OSError("stopped")

        with patch.object(self.state_store, "_write_json", side_effect=stop_after_the_record), self.assertRaises(OSError):
            self.fallback_reviews.pending_approvals(self.config)
        self.audio_pass()
        self.assertEqual(self.lossy.call_count, 1)

    def test_a_track_that_is_no_longer_needed_is_not_staged(self):
        self.save("one")
        self.assertFalse(self.stage()[1])
        self.assertFalse(self.review_folder().exists())
        self.save("one", self.track)
        self.fallback_reviews.queue_missing_source(self.config, "one", TRACK_ID, LOSSY)
        self.assertFalse(self.stage()[1])


class SoulseekTurnTests(MissingTrackTests):
    """What the Soulseek worker does with a missing track."""

    def setUp(self):
        super().setUp()
        self.assertTrue(self.queue.add(TRACK_ID, None, WEEK))

    def step(self, seconds=15):
        self.now += timedelta(seconds=seconds)
        return self.upgrades.step(self.config, automatic_upgrades=False)

    def start_download(self):
        self.step()
        self.step()
        self.assertEqual(self.queue.load()["job"]["phase"], "downloading")

    def assert_over(self, *, lossy=True):
        """Soulseek is done with the track, and nothing of it is left."""
        for _ in range(3):
            work = self.step()
        state = self.queue.load()
        self.assertEqual((work, state["job"], state["queue"], state["cleanup"]), (False, None, [], []))
        self.assertEqual(self.queue.next_turns(), {TRACK_ID} if lossy else set())
        self.assertEqual(list(self.fake.downloads.iterdir()), [])
        self.assertEqual(self.fake.searches, {})
        self.assertTrue(all(row["removed"] for batch in self.fake.batches.values() for row in batch["transfers"]))

    def outcomes(self):
        [attempt] = self.attempts()
        self.assertEqual((attempt["kind"], attempt["status"]), ("missing", "failed"))
        return [row["outcome"] for row in attempt["providers"]]

    def test_an_arrived_file_waits_for_review(self):
        self.step()
        self.assertEqual(self.queue.public_job(self.queue.load())["title"], "Track")
        self.step()
        self.fake.progress(20)
        self.step()
        self.assertEqual(self.queue.public_progress(self.queue.load())[TRACK_ID, None]["phase"], "downloading")
        self.assertNotIn("copy_id", self.queue.load()["job"])
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        self.assertEqual(FLAC(self.fallback_reviews.review_candidate(TRACK_ID))["title"], ["Track"])
        [review] = self.fallback_reviews.list_reviews(self.config)
        self.assertEqual((review["provider"], review["original_file"]), ("slskd", "one / Track.flac"))
        self.assertEqual([(row["kind"], row["status"]) for row in self.attempts()], [("missing", "staged")])
        self.assert_over(lossy=False)
        self.assertFalse(self.queue.add(TRACK_ID, None, WEEK))

    def test_without_a_file_the_lossy_search_is_next(self):
        self.fake.responses = []
        for _ in range(3):
            self.step()
        self.assertEqual(self.outcomes(), ["no_search_match"])
        self.assert_over()
        self.assertFalse(self.queue.add(TRACK_ID, None, WEEK))

    def test_a_file_from_another_release_waits_for_review_with_a_warning(self):
        self.save("one", {**self.track, "isrc": "USABC0100001"})
        self.start_download()
        other = FLAC(self.fake.deliver(SILENCE_FLAC))
        other.update({"isrc": ["USXYZ9900009"], "album": ["Greatest Hits"]})
        other.save()
        state = self.queue.load()
        state["job"]["pick"]["size"] = Path(other.filename).stat().st_size
        self.queue.save(state)
        self.step()
        self.assertEqual(FLAC(self.fallback_reviews.review_candidate(TRACK_ID))["isrc"], ["USABC0100001"])
        [review] = self.status_api.review_queue_response(self.config)[1]["tracks"]
        self.assertEqual([warning["code"] for warning in review["comparison"]["warnings"]], ["isrc"])
        self.assertEqual(review["other_album"], {"expected": "Album", "received": "Greatest Hits", "service": "Spotify"})

    def test_a_damaged_file_is_refused_and_the_next_peer_asked(self):
        self.start_download()
        self.fake.deliver(b"x" * len(SILENCE_FLAC))
        with self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.step()
        self.assertEqual(len(self.rejected_audio.rejected_sources(TRACK_ID)), 1)
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        self.assertIsNotNone(self.fallback_reviews.review_candidate(TRACK_ID))
        self.assert_over(lossy=False)

    def test_audio_that_was_rejected_before_is_refused(self):
        audio, _ = self.stage()
        self.decide("reject")
        self.fallback_reviews.pending_approvals(self.config)
        self.start_download()
        self.fake.deliver(SILENCE_FLAC)
        with self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.step()
        self.assertIsNone(self.fallback_reviews.review_candidate(TRACK_ID))

    def test_the_turn_ends_while_other_work_goes_first(self):
        self.queue.add(OTHER_ID, None, WEEK)
        self.save("one", self.track, {**self.track, "spotify_track_id": OTHER_ID})
        self.enterContext(patch.object(self.queue, "search_allowed", return_value=False))
        self.step(2 * 3600)
        self.assertEqual(self.queue.next_turns(), set())
        self.assertTrue(self.queue.waits(TRACK_ID) and self.queue.waits(OTHER_ID))
        self.step(1)
        self.assertEqual(self.queue.next_turns(), {TRACK_ID, OTHER_ID})
        self.assertFalse(self.queue.waits(OTHER_ID) or self.queue.waits(TRACK_ID))
        # A turn that never came counts as an attempt too. Otherwise each retry would wait for two hours.
        self.assertFalse(self.queue.add(OTHER_ID, None, WEEK) or self.queue.add(TRACK_ID, None, WEEK))

    def test_the_turn_ends_while_slskd_is_offline(self):
        self.fake.status_for = {(method, "/"): 503 for method in ("GET", "POST", "DELETE")}
        with self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.step()
        self.step(2 * 3600 - 30)
        self.assertEqual(self.queue.next_turns(), set())
        self.step(16)
        self.assertEqual(self.queue.next_turns(), {TRACK_ID})
        self.assertIsNone(self.queue.load()["job"])
        self.fake.status_for = {}
        self.assert_over()

    def test_the_turn_ends_when_slskd_goes_offline_during_a_download(self):
        self.start_download()
        self.fake.progress(20)
        self.step()
        self.fake.status_for = {(method, "/"): 503 for method in ("GET", "POST", "DELETE")}
        with self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.step()
        self.step(2 * 3600)
        self.assertEqual(self.outcomes(), ["timed_out"])
        self.assertEqual(self.queue.next_turns(), {TRACK_ID})
        self.fake.status_for = {}
        self.assert_over()

    def test_a_moving_download_may_finish_after_the_limit(self):
        self.start_download()
        for amount in range(1, 31):
            self.fake.progress(amount)
            self.step(285)
        self.assertGreater(self.now - NOW, timedelta(hours=2))
        self.assertEqual(self.queue.load()["job"]["phase"], "downloading")
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        self.assertIsNotNone(self.fallback_reviews.review_candidate(TRACK_ID))
        self.assert_over(lossy=False)

    def test_a_download_that_went_on_while_the_monitor_was_busy_is_kept(self):
        def finished():
            self.fake.deliver(SILENCE_FLAC)

        def moving():
            self.fake.progress(60)

        for name, before, meanwhile in (("finished", 20, finished), ("finished before the first look", 0, finished),
                                        ("still moving", 20, moving), ("started moving", 0, moving)):
            with self.subTest(name):
                self.setUp()
                self.start_download()
                if before:
                    self.fake.progress(before)
                    self.step()
                meanwhile()
                self.step(3 * 3600)
                if meanwhile is moving:
                    self.assertEqual(self.queue.load()["job"]["phase"], "downloading")
                    self.fake.deliver(SILENCE_FLAC)
                    self.step()
                self.assertIsNotNone(self.fallback_reviews.review_candidate(TRACK_ID))
                self.assert_over(lossy=False)

    def test_a_finished_download_waits_a_moment_for_slskd_after_a_restart(self):
        self.start_download()
        self.fake.deliver(SILENCE_FLAC)
        self.fake.status_for = {(method, "/"): 503 for method in ("GET", "POST", "DELETE")}
        with self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.step(3 * 3600)
        self.step(60)
        self.fake.status_for = {}
        self.step()
        self.assertIsNotNone(self.fallback_reviews.review_candidate(TRACK_ID))

    def test_a_request_that_slskd_never_took_ends_with_the_turn(self):
        self.step()
        self.fake.status_for = {("POST", "/transfers"): 503}
        with self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.step()
        for _ in range(3):
            self.step(3600)
        self.assertEqual(self.outcomes(), ["timed_out"])
        self.fake.status_for = {}
        self.assert_over()

    def test_no_other_peer_or_name_starts_after_the_limit(self):
        self.track_names.save_names(self.config, self.track, title="Other", artist="")
        self.start_download()
        for amount in range(1, 31):
            self.fake.progress(amount)
            self.step(285)
        self.fake.fail()
        self.step()
        self.assertEqual((len(self.fake.batches), self.fake.posts("/searches")), (1, 1))
        self.assertEqual(self.outcomes(), ["failed"])
        self.assert_over()

    def test_a_peer_that_keeps_us_waiting_ends_the_turn(self):
        self.start_download()
        state = self.queue.load()
        state["job"]["queued_at"] = (self.now - timedelta(hours=2)).isoformat()
        self.queue.save(state)
        self.step()
        self.assertEqual(self.outcomes(), ["timed_out"])
        self.assert_over()

    def test_the_search_ends_when_the_track_is_not_needed(self):
        def disabled():
            self.set_playlist("one", enabled=False)

        def library_only():
            self.set_playlist("one", library_only=True)

        changes = {"found or removed": lambda: self.save("one"), "disabled": disabled, "library only": library_only,
                   "reviewed": self.stage, "fallback URL": lambda: self.fallback_reviews.queue_missing_source(
                       self.config, "one", TRACK_ID, LOSSY)}
        for name, change in changes.items():
            with self.subTest(name):
                self.setUp()
                self.start_download()
                change()
                self.step()
                self.assertIsNone(self.queue.load()["job"])
                # The note stays only until the next audio pass looks at it.
                self.assert_over()

    def set_playlist(self, identifier, **changes):
        settings = importlib.import_module("playlist_config")
        with settings.open_settings(self.config, mode="rw") as db, db:
            for column, value in changes.items():
                db.execute("UPDATE playlists SET config = json_set(config, ?, json(?)) WHERE spotify_id = ?",
                           (f"$.{column}", json.dumps(value), identifier))

    def test_a_restart_continues_the_same_work(self):
        self.step()
        for _ in range(3):
            self.assertEqual(json.loads(json.dumps(self.queue.load())), self.queue.load())
        self.step()
        with patch.object(self.fallback_reviews, "save_review", side_effect=OSError("stopped")):
            self.fake.deliver(SILENCE_FLAC)
            state = json.dumps(self.queue.load())
        self.queue.save(json.loads(state))
        self.step()
        self.assertIsNotNone(self.fallback_reviews.review_candidate(TRACK_ID))
        self.assertEqual((len(self.fake.batches), self.fake.posts("/searches")), (1, 1))
        self.assert_over(lossy=False)

    def test_a_busy_monitor_keeps_the_file_and_the_report(self):
        self.start_download()
        self.fake.deliver(SILENCE_FLAC)
        with self.state_store.reconciliation_lock():
            self.step()
        self.step()
        self.assertIsNotNone(self.fallback_reviews.review_candidate(TRACK_ID))

    def test_disconnecting_slskd_leaves_the_track_to_the_lossy_search(self):
        self.start_download()
        self.queue.add(OTHER_ID, None, WEEK)
        with patch.dict(os.environ, {"BEETLIST_SLSKD_URL": ""}):
            self.assertFalse(self.step())
        self.assertEqual(self.queue.next_turns(), {TRACK_ID, OTHER_ID})

    def test_a_search_for_a_new_name_keeps_the_lossy_one_waiting(self):
        self.fake.responses = []
        self.step()
        self.assertTrue(self.queue.add(TRACK_ID, None, WEEK, requested_at=self.now + timedelta(seconds=1)))
        self.step()
        self.assertTrue(self.queue.waits(TRACK_ID))
        self.assertEqual(self.queue.next_turns(), set())
        self.step()
        self.step()
        self.assert_over()

    def test_an_added_name_finds_the_file(self):
        self.track_names.save_names(self.config, self.track, title="Other", artist="")
        self.fake.answers = {"artist track": []}
        self.offer("one", filename="Music\\Artist\\one\\Other.flac")
        self.step()
        self.step()
        self.step()
        self.step()
        self.fake.deliver(SILENCE_FLAC)
        self.step()
        [review] = self.fallback_reviews.list_reviews(self.config)
        self.assertEqual(review["found_as"], "Other · Artist")


class DownloadOrderTests(MissingTrackTests):
    """Lossless providers, then Soulseek, then the lossy search."""

    def soulseek(self, steps=6):
        for _ in range(steps):
            self.now += timedelta(seconds=15)
            self.upgrades.step(self.config, automatic_upgrades=False)

    def calls(self):
        return self.lossless.call_count, self.lossy.call_count

    def failure(self, playlist="one"):
        return self.saved(playlist)["failures"].get(TRACK_ID)

    def staged_source(self):
        [review] = self.fallback_reviews.list_reviews(self.config)
        return review.get("provider") or review["source"]

    def test_soulseek_has_its_turn_before_the_lossy_search(self):
        self.fake.responses = []
        self.audio_pass(automatic=True)
        self.assertEqual(self.calls(), (1, 0))
        self.assertTrue(self.queue.waits(TRACK_ID))
        self.audio_pass()
        self.assertEqual(self.calls(), (1, 0))
        self.soulseek()
        before = self.failure()
        self.audio_pass()
        self.assertEqual(self.calls(), (1, 1))
        self.assertEqual(self.staged_source(), LOSSY)
        self.assertEqual(self.failure(), before)
        self.audio_pass()
        self.assertEqual(self.calls(), (1, 1))
        self.assertEqual([(row["status"], [name["provider"] for name in row["providers"]]) for row in self.attempts()],
                         [("staged", ["ytptube:bandcamp"]), ("failed", ["slskd"]), ("failed", ["ext:qobuz-web"])])

    def test_a_soulseek_file_makes_the_lossy_search_unnecessary(self):
        self.audio_pass(automatic=True)
        self.soulseek(2)
        self.fake.deliver(SILENCE_FLAC)
        self.soulseek()
        self.assertEqual(self.staged_source(), "slskd")
        self.audio_pass()
        self.decide("approve")
        self.audio_pass()
        self.assertEqual([name for name, _ in self.imported], [f"{TRACK_ID}.flac"])
        self.assertEqual(self.calls(), (1, 0))
        self.assertEqual(self.queue.next_turns(), set())

    def test_paused_providers_leave_the_track_to_soulseek_too(self):
        self.choose(upgrades="automatic")
        self.lossless.side_effect = self.paused
        self.fake.responses = []
        self.audio_pass(automatic=True)
        self.assertEqual(self.calls(), (1, 0))
        self.assertTrue(self.queue.waits(TRACK_ID))
        self.soulseek()
        self.audio_pass()
        self.assertEqual(self.calls(), (1, 1))
        self.assertTrue(self.failure()["waiting_for_provider"])
        # The lossy copy is upgraded early, because no provider was asked.
        self.assertTrue(self.fallback_reviews.review_record(TRACK_ID)["queue_upgrade"])

    def test_a_retry_during_the_soulseek_wait_goes_straight_to_the_lossy_search(self):
        self.fake.responses = []
        self.lossy.side_effect = self.nothing_lossy
        self.audio_pass(automatic=True)
        self.soulseek()
        self.audio_pass()
        self.assertEqual(self.calls(), (1, 1))
        self.audio_pass(automatic=True)
        self.assertEqual(self.calls(), (2, 2))
        self.assertFalse(self.queue.waits(TRACK_ID))
        self.now += timedelta(minutes=31)
        self.audio_pass(automatic=True)
        self.assertEqual(self.calls(), (3, 2))
        self.assertTrue(self.queue.waits(TRACK_ID))

    def test_without_slskd_or_a_length_the_lossy_search_runs_at_once(self):
        with patch.dict(os.environ, {"BEETLIST_SLSKD_URL": ""}):
            self.audio_pass(automatic=True)
        self.assertEqual(self.calls(), (1, 1))
        self.assertFalse(self.queue.state_path().exists())
        self.fallback_reviews.remove_review(TRACK_ID)
        self.save("one", {**self.track, "duration_ms": None})
        self.audio_pass(automatic=True)
        self.assertEqual(self.calls(), (2, 2))
        self.assertFalse(self.queue.waits(TRACK_ID))

    def test_a_command_line_sync_has_no_worker_to_wait_for(self):
        with patch.object(self.spotify_playlists, "get_playlist", return_value={"id": "one", "name": "One", "snapshot_id": "current"}), \
                redirect_stdout(StringIO()):
            self.sync.sync_playlist("one", "One.m3u8", config_file=self.config)
        self.assertEqual(self.calls(), (1, 1))
        self.assertFalse(self.queue.waits(TRACK_ID))

    def test_two_playlists_share_one_search_and_one_review(self):
        self.save("two", self.track)
        self.fake.responses = []
        self.audio_pass(automatic=True)
        self.assertEqual(self.calls(), (2, 0))
        self.assertEqual(len(self.queue.load()["queue"]), 1)
        self.soulseek()
        # One with the artist, and one by title.
        self.assertEqual(self.fake.posts("/searches"), 2)
        self.audio_pass()
        self.assertEqual(self.calls(), (2, 1))
        [review] = self.fallback_reviews.list_reviews(self.config)
        self.assertEqual(review["playlists"], ["One", "Two"])

    def test_the_lossy_search_runs_for_the_playlist_that_can_import(self):
        self.save("two", self.track)
        settings = importlib.import_module("playlist_config")
        with settings.open_settings(self.config, mode="rw") as db, db:
            db.execute("UPDATE playlists SET config = json_set(config, '$.library_only', json('true')) WHERE spotify_id = 'one'")
        self.queue.give_next_turn(TRACK_ID)
        self.audio_pass()
        self.assertEqual(self.calls(), (0, 1))

    def test_rejecting_the_file_runs_the_lossy_search_in_the_same_pass(self):
        self.audio_pass(automatic=True)
        self.soulseek(2)
        self.fake.deliver(SILENCE_FLAC)
        self.soulseek()
        self.decide("reject")
        self.audio_pass()
        self.assertEqual(self.calls(), (1, 1))
        self.assertEqual(self.staged_source(), LOSSY)
        self.assertFalse(self.queue.waits(TRACK_ID))

    def test_the_lossy_turn_ends_when_that_search_is_off_or_not_connected(self):
        def not_connected(_track, outcomes, **_options):
            outcomes.append({"provider": "ytptube", "outcome": "not_configured"})

        self.lossy.side_effect = not_connected
        self.queue.give_next_turn(TRACK_ID)
        self.audio_pass()
        self.assertEqual((self.calls(), self.queue.next_turns(), self.attempts()), ((0, 1), set(), []))
        self.choose("lossless soulseek -web")
        self.queue.give_next_turn(TRACK_ID)
        self.audio_pass()
        self.assertEqual((self.calls(), self.queue.next_turns(), self.attempts()), ((0, 1), set(), []))
        # Soulseek has lossless files, so that setting doesn't concern it.
        self.audio_pass(automatic=True)
        self.assertTrue(self.queue.waits(TRACK_ID))

    def test_an_automatic_import_of_lossy_copies_does_not_import_soulseek_files(self):
        self.choose(import_web=True)
        self.audio_pass(automatic=True)
        self.soulseek(2)
        self.fake.deliver(SILENCE_FLAC)
        self.soulseek()
        self.audio_pass()
        self.assertEqual((self.imported, self.staged_source()), ([], "slskd"))
        self.decide("reject")
        self.audio_pass()
        self.assertEqual([name for name, _ in self.imported], [f"{TRACK_ID}.opus"])

    def test_every_queued_url_is_used(self):
        other = {**self.track, "spotify_track_id": OTHER_ID}
        self.save("one", self.track, other)
        self.audio_pass(automatic=True)
        for track_id in (TRACK_ID, OTHER_ID):
            self.assertTrue(self.fallback_reviews.queue_missing_source(self.config, "one", track_id, LOSSY + track_id))
        self.soulseek()

        def download(track, source, **_options):
            used.append(source)
            return self.lossy_file(track, [])[0]

        used = []
        with patch.object(self.fallback_reviews, "download_from_source", side_effect=download):
            self.audio_pass(automatic=True)
            self.audio_pass()
        self.assertEqual(used, [LOSSY + TRACK_ID, LOSSY + OTHER_ID])
        self.assertEqual(self.lossy.call_count, 0)
        self.audio_pass()
        self.assertEqual(self.queue.next_turns(), set())

    def test_a_failed_url_still_leaves_the_lossy_search(self):
        self.audio_pass(automatic=True)
        self.fallback_reviews.queue_missing_source(self.config, "one", TRACK_ID, LOSSY)
        self.soulseek()
        with patch.object(self.fallback_reviews, "download_from_source", side_effect=RuntimeError("gone")), \
                self.assertLogs(self.fallback_reviews.LOG, "ERROR"):
            self.audio_pass()
        self.assertEqual(self.lossy.call_count, 1)

    def test_a_saved_name_is_searched_first_and_once(self):
        self.fake.responses = []
        self.audio_pass(automatic=True)
        self.soulseek()
        self.queue.add(OTHER_ID, "a" * 64, WEEK)
        self.track_names.save_names(self.config, self.track, title="Other", artist="")
        request = self.snapshot_requests.missing_search_file(TRACK_ID)
        request.touch()
        os.utime(request, (self.now.timestamp() + 1,) * 2)
        self.audio_pass()
        # The new search goes before the lossy one, which Soulseek had already left to the next pass.
        self.assertEqual((self.lossy.call_count, request.exists()), (0, False))
        self.assertEqual([entry["track_id"] for entry in self.queue.load()["queue"]], [TRACK_ID, OTHER_ID])
        self.soulseek(1)
        self.assertEqual(self.queue.load()["job"]["names"][1]["title"], "Other")

    def test_a_name_saved_during_a_search_that_just_ended_is_searched(self):
        self.fake.responses = []
        self.audio_pass(automatic=True)
        self.soulseek(1)
        self.track_names.save_names(self.config, self.track, title="Other", artist="")
        request = self.snapshot_requests.missing_search_file(TRACK_ID)
        request.touch()
        os.utime(request, (self.now.timestamp() + 5,) * 2)
        # A long audio pass kept the monitor from reading the request before the search ended.
        self.soulseek(2)
        self.assertEqual(self.queue.next_turns(), {TRACK_ID})
        self.audio_pass()
        self.assertEqual((self.lossy.call_count, self.queue.waits(TRACK_ID)), (0, True))
        self.soulseek(1)
        self.assertEqual(self.queue.load()["job"]["names"][1]["title"], "Other")
        self.soulseek()
        self.audio_pass()
        self.assertEqual(self.lossy.call_count, 1)

    def often_failed(self):
        """The next retry after another failure is a week away, so only the saved turn leads to the lossy search."""
        return {"count": 3, "last_attempt": (NOW - timedelta(days=8)).isoformat(),
                "next_retry_after": (NOW - timedelta(days=1)).isoformat()}

    def test_an_interrupted_lossy_search_runs_again_later(self):
        self.fake.responses = []
        self.save("one", self.track, failures={TRACK_ID: self.often_failed()})
        self.audio_pass(automatic=True)
        self.soulseek()
        self.lossy.side_effect = KeyboardInterrupt
        with self.assertRaises(KeyboardInterrupt):
            self.audio_pass()
        self.lossy.side_effect = self.lossy_file
        self.audio_pass()
        # A search that stops the monitor must not run every few seconds.
        self.assertEqual(self.lossy.call_count, 1)
        self.now += timedelta(minutes=31)
        self.audio_pass()
        self.assertEqual(self.calls(), (1, 2))
        self.assertEqual(self.staged_source(), LOSSY)
        self.assertEqual(self.queue.next_turns(), set())

    def test_an_automatic_import_that_failed_is_repeated_later(self):
        self.choose(import_web=True)
        self.fake.responses = []
        self.save("one", self.track, failures={TRACK_ID: self.often_failed()})
        self.audio_pass(automatic=True)
        self.soulseek()
        with patch.object(self.sync, "import_downloads", side_effect=RuntimeError("database is locked")), \
                self.assertLogs(self.audio_jobs.LOG, "ERROR"):
            self.audio_pass()
        self.audio_pass()
        self.assertEqual((self.imported, self.lossy.call_count), ([], 1))
        self.now += timedelta(minutes=31)
        self.audio_pass()
        self.assertEqual([name for name, _ in self.imported], [f"{TRACK_ID}.opus"])
        self.assertEqual(self.queue.next_turns(), set())

    def test_two_failed_urls_leave_both_tracks_their_other_searches(self):
        other = {**self.track, "spotify_track_id": OTHER_ID}
        for connected in (True, False):
            with self.subTest(slskd=connected):
                self.setUp()
                self.fake.responses = []
                self.save("one", self.track, other, failures={key: self.often_failed() for key in (TRACK_ID, OTHER_ID)})
                for track_id in (TRACK_ID, OTHER_ID):
                    self.fallback_reviews.queue_missing_source(self.config, "one", track_id, LOSSY + track_id)
                with patch.dict(os.environ, {} if connected else {"BEETLIST_SLSKD_URL": ""}), \
                        patch.object(self.fallback_reviews, "download_from_source", side_effect=RuntimeError("gone")), \
                        self.assertLogs(self.fallback_reviews.LOG, "ERROR"):
                    self.audio_pass(automatic=True)
                    self.assertEqual(self.lossless.call_count, 1)
                    self.audio_pass()
                    self.soulseek(8)
                    self.audio_pass()
                self.assertEqual(self.calls(), (2, 2))
                self.assertEqual(self.saved().get("new_missing_downloads"), None)
                self.assertEqual(self.queue.state_path().exists(), connected)

    def test_a_url_added_during_the_lossless_search_goes_first(self):
        def add_url(*_args, provider_outcomes, **_options):
            self.fallback_reviews.queue_missing_source(self.config, "one", TRACK_ID, LOSSY)
            return self.not_found(provider_outcomes=provider_outcomes)

        self.save("one", self.track, failures={TRACK_ID: self.often_failed()})
        self.lossless.side_effect = add_url
        self.audio_pass(automatic=True)
        self.assertEqual((self.lossy.call_count, self.queue.waits(TRACK_ID)), (0, False))
        self.lossless.side_effect = self.not_found
        with patch.object(self.fallback_reviews, "download_from_source", side_effect=RuntimeError("gone")), \
                self.assertLogs(self.fallback_reviews.LOG, "ERROR"):
            self.audio_pass()
        self.assertTrue(self.queue.waits(TRACK_ID))

    def test_a_search_request_for_nothing_is_dropped(self):
        request = self.snapshot_requests.missing_search_file(TRACK_ID)
        request.touch()
        with patch.dict(os.environ, {"BEETLIST_SLSKD_URL": ""}):
            self.audio_pass()
        self.assertFalse(request.exists())
        self.assertIsNone(self.snapshot_requests.missing_search_file("short"))

    def test_the_queue_shows_the_soulseek_progress(self):
        def shown():
            [row] = self.audio_queue.audio_queue_response(self.config)[1]["tracks"]
            return row["kind"], row.get("soulseek")

        self.assertEqual(shown(), ("missing", None))
        request = self.snapshot_requests.missing_search_file(TRACK_ID)
        request.touch()
        self.assertEqual(self.audio_queue.audio_queue_response(self.config)[1]["tracks"][0]["status"], "queued")
        request.unlink()
        self.audio_pass(automatic=True)
        self.assertEqual(shown(), ("missing", {"phase": "queued", "percent": None}))
        self.soulseek(1)
        self.assertEqual(shown(), ("missing", {"phase": "searching", "percent": None}))
        self.soulseek(1)
        self.fake.progress(len(SILENCE_FLAC) // 2)
        self.soulseek(1)
        self.assertEqual(shown()[1]["phase"], "downloading")
        self.assertIn(shown()[1]["percent"], (49, 50))
        self.fake.deliver(SILENCE_FLAC)
        self.soulseek(1)
        self.assertEqual(shown(), ("missing", None))

    def test_a_track_that_left_every_playlist_leaves_nothing_behind(self):
        self.audio_pass(automatic=True)
        self.soulseek(2)
        self.save("one")
        self.soulseek()
        self.audio_pass()
        state = self.queue.load()
        self.assertEqual((state["queue"], state["job"], state["lossy"], state["cleanup"]), ([], None, {}, []))
        self.assertEqual(self.lossy.call_count, 0)


if __name__ == "__main__":
    unittest.main()
