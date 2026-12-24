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
        for name in ("audio_jobs", "audio_queue", "download_history", "fallback_reviews", "rejected_audio", "snapshot_requests",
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
        self.enterContext(patch.dict(os.environ, {**self.fake.environment(), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests)}))
        self.now = NOW
        for name in ("failure_backoff", "soulseek_queue", "soulseek_upgrades", "lossless_upgrades", "fallback_reviews", "sync_playlist",
                     "audio_queue"):
            self.enterContext(patch.object(importlib.import_module(name), "now_utc", side_effect=lambda: self.now))

        # The library starts empty, and an import adds the file to it.
        self.library = {"items": [], "by_spotify_track_id": {}, "by_isrc": {}, "by_artist_title": {}}
        self.imported = []
        for name, stand_in in (("build_library_index", {"return_value": self.library}), ("process_lyrics_for_tracks", {}),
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

    def test_a_track_that_is_no_longer_needed_is_not_staged(self):
        self.save("one")
        self.assertFalse(self.stage()[1])
        self.assertFalse(self.review_folder().exists())
        self.save("one", self.track)
        self.fallback_reviews.queue_missing_source(self.config, "one", TRACK_ID, LOSSY)
        self.assertFalse(self.stage()[1])


if __name__ == "__main__":
    unittest.main()
