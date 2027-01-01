import importlib
import json
import os
import sqlite3
import sys
import unittest
from base64 import b64decode
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import ANY, MagicMock, Mock, patch

from mediafile import Image, ImageType, MediaFile
from mutagen.flac import FLAC
from mutagen.oggopus import OggOpus
from PIL import Image as PillowImage

from stub_downloader import SILENCE_FLAC, SILENCE_OPUS


APP_DIR = Path(__file__).resolve().parents[1] / "app"
TRACK_ID = "1" * 22
FRONT_COVER = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+jRaoAAAAASUVORK5CYII=")


class LosslessUpgradeTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.upgrades = importlib.import_module("lossless_upgrades")
        state_store = importlib.import_module("state_store")
        self.state_root = root / "state"
        media = root / "media"
        media.mkdir()
        self.downloads = root / "downloads"
        self.original = media / "track.opus"
        self.original.write_bytes(SILENCE_OPUS)
        tags = OggOpus(self.original)
        tags["spotify_track_id"] = [TRACK_ID]
        tags["BEETLIST_DOWNLOAD_SOURCE"] = ["ytptube"]
        tags["BEETLIST_UPGRADE_NEEDED"] = ["1"]
        tags.save()
        self.original_bytes = self.original.read_bytes()
        self.config = root / "playlists.yaml"
        self.config.write_text("playlists:\n  - name: Example\n    playlist_id: example\n    library_only: true\n")
        self.enterContext(patch.multiple(self.upgrades, STATE_ROOT=self.state_root, MEDIA_DIR=media, DOWNLOAD_DIR=self.downloads))
        self.enterContext(patch.object(state_store, "STATE_DIR", self.state_root / "playlists"))
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader", "BEETLIST_YTPTUBE_URL": "http://ytptube.invalid",
            "BEETLIST_YTPTUBE_API_KEY_FILE": "/run/key"}))
        state_store.save_playlist_state("example", {"resolved": [{
            "spotify_track_id": TRACK_ID, "title": "Track", "artists": ["Artist"],
            "album": "Album", "duration_ms": 60, "path": str(self.original), "isrc": "USABC0100001",
        }]})
        self.started = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.review = self.state_root / "lossless-upgrades" / TRACK_ID

    def fake_download(self, *_args, **_kwargs):
        ready = self.downloads / "attempt-fixture-ready"
        ready.mkdir(parents=True)
        audio = ready / "track.flac"
        audio.write_bytes(SILENCE_FLAC)
        return [audio]

    def test_upgrade_queue_uses_verified_lossy_tags_and_reports_review_state(self):
        queue = importlib.import_module("audio_queue")
        self.review.mkdir(parents=True)
        (self.review / "retry.json").write_text(json.dumps({
            "status": "failed", "next_attempt_at": "2099-01-01T00:00:00+00:00",
        }))
        self.upgrades.publish_upgrade_queue(self.config, automatic_enabled=True)
        response = queue.audio_queue_response(self.config)[1]
        [track] = response["tracks"]
        self.assertEqual((track["kind"], track["status"], track["playlists"]), ("upgrade", "retry_wait", ["Example"]))
        self.assertEqual(track["playlist_refs"], [{"id": "example", "name": "Example"}])
        self.assertIsNotNone(response["upgrades_checked_at"])
        (self.review / "candidate.flac").write_bytes(SILENCE_FLAC)
        self.upgrades.publish_upgrade_queue(self.config, automatic_enabled=False)
        [track] = queue.audio_queue_response(self.config)[1]["tracks"]
        self.assertEqual(track["status"], "staged")
        self.assertNotIn("path", track)

    def test_indexed_mp3_is_eligible_from_enabled_playlist_but_lossless_and_disabled_only_are_skipped(self):
        state_store = importlib.import_module("state_store")
        self.config.write_text("playlists: [{name: Something, playlist_id: example, library_only: true}, "
                               "{name: Small test, playlist_id: test, enabled: false}]")
        mp3 = self.original.with_suffix(".mp3")
        mp3.write_bytes(b"untagged indexed MP3 fixture")
        lossless = self.original.with_suffix(".flac")
        lossless.write_bytes(SILENCE_FLAC)
        disabled = mp3.with_name("disabled.mp3")
        disabled.write_bytes(b"disabled-only fixture")
        base = state_store.load_playlist_state("example")["resolved"][0]
        shared = {**base, "path": str(mp3)}
        state_store.save_playlist_state("example", {"resolved": [
            shared, {**base, "spotify_track_id": "2" * 22, "path": str(lossless)},
        ]})
        state_store.save_playlist_state("test", {"resolved": [
            shared, {**base, "spotify_track_id": "3" * 22, "path": str(disabled)},
        ]})
        database = self.state_root / "upgrades.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, "
                       "format TEXT, bitdepth INTEGER, samplerate INTEGER)")
            db.executemany("INSERT INTO items (path, format) VALUES (?, ?)", [
                (os.fsencode(mp3.name), "MP3"),
                (os.fsencode(lossless), "FLAC"),
                (os.fsencode(disabled), "MP3"),
            ])

        with (
            patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(database)}),
            patch.object(self.upgrades, "download_track", side_effect=self.fake_download) as download,
        ):
            self.upgrades.publish_upgrade_queue(self.config, automatic_enabled=True)
            [row] = importlib.import_module("audio_queue").audio_queue_response(self.config)[1]["tracks"]
            self.assertEqual(row["playlists"], ["Something"])
            candidate = self.upgrades.stage_due_upgrade(self.config, now=self.started)
            self.assertIsNone(self.upgrades.stage_due_upgrade(self.config, now=self.started))
            download.assert_called_once_with(TRACK_ID, duration_ms=60, provider_outcomes=ANY, review_duration_mismatch=ANY, excluded_providers=set())

        self.assertEqual(candidate, self.review / "candidate.flac")
        self.assertEqual(FLAC(candidate)["spotify_track_id"], [TRACK_ID])
        self.assertEqual(mp3.read_bytes(), b"untagged indexed MP3 fixture")

    def test_retries_after_seven_days_and_preserves_original_with_candidate_waiting(self):
        with (
            patch.object(self.upgrades, "download_track", side_effect=[RuntimeError("Unavailable"), None]) as downloader,
            patch.object(self.upgrades, "download_fallback") as fallback,
        ):
            with self.assertLogs(self.upgrades.LOG, "WARNING"):
                self.assertIsNone(self.upgrades.stage_due_upgrade(self.config, now=self.started))
            retry = json.loads((self.review / "retry.json").read_text())
            self.assertEqual(retry["status"], "failed")
            self.assertEqual(retry["next_attempt_at"], (self.started + timedelta(days=7)).isoformat())
            self.assertIsNone(self.upgrades.stage_due_upgrade(self.config, now=self.started + timedelta(days=6)))
            downloader.assert_called_once_with(TRACK_ID, duration_ms=60, provider_outcomes=ANY, review_duration_mismatch=ANY, excluded_providers=set())
            downloader.side_effect = self.fake_download
            candidate = self.upgrades.stage_due_upgrade(self.config, now=self.started + timedelta(days=7))
            self.assertIsNone(self.upgrades.stage_due_upgrade(self.config, now=self.started + timedelta(days=30)))
            self.assertEqual(downloader.call_count, 2)
            fallback.assert_not_called()

        history = importlib.import_module("download_history")
        self.assertEqual(
            [(row["kind"], row["status"]) for row in history.download_history_response()[1]["attempts"]],
            [("upgrade", "staged"), ("upgrade", "failed")],
        )
        self.assertEqual(candidate, self.review / "candidate.flac")
        self.assertEqual(FLAC(candidate)["spotify_track_id"], [TRACK_ID])
        self.assertEqual(FLAC(candidate)["isrc"], ["USABC0100001"])
        self.assertEqual(self.original.read_bytes(), self.original_bytes)
        self.assertEqual(list(self.downloads.iterdir()), [])
        self.assertEqual(json.loads((self.review / "retry.json").read_text())["status"], "staged")

    def test_local_flac_artwork_replaces_ytptube_thumbnail_before_import(self):
        importer = importlib.import_module("beets_import")
        artwork = importlib.import_module("library_artwork")
        original_thumbnail = b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
        release = "90ef2057-e262-4c93-baca-861022728cd8"
        media = self.original.parent
        source = media / "album.flac"
        source.write_bytes(SILENCE_FLAC)
        source_audio = MediaFile(source)
        source_audio.album, source_audio.albumartist, source_audio.mb_albumid = "Album", "Artist", release
        source_audio.images = [Image(FRONT_COVER, type=ImageType.front)]
        source_audio.save()
        self.downloads.mkdir()
        candidate = self.downloads / "fallback.opus"
        candidate.write_bytes(self.original_bytes)
        fallback = MediaFile(candidate)
        fallback.album, fallback.albumartist = "Album", "Artist"
        fallback.images = [Image(original_thumbnail, type=ImageType.front)]
        fallback.save()
        database = self.state_root / "artwork.db"
        database.parent.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute("CREATE TABLE items(path BLOB, album TEXT, albumartist TEXT, artist TEXT)")
            conn.execute("INSERT INTO items VALUES (?, 'Album', 'Artist', 'Artist')", (os.fsencode(source),))

        before = source.read_bytes()
        with (
            patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(database)}),
            patch.object(artwork, "MEDIA_DIR", media),
            patch.object(importer.subprocess, "run") as process,
        ):
            process.return_value.returncode, process.return_value.stdout = 0, ""
            importer.import_downloads([candidate])
            process.assert_called_once()
        imported = MediaFile(candidate)
        self.assertEqual([cover.data for cover in imported.images], [FRONT_COVER])
        self.assertFalse(artwork.has_ytptube_artwork(imported))
        self.assertEqual(source.read_bytes(), before)

    def test_import_uses_only_unambiguous_registered_beets_album_art(self):
        importer = importlib.import_module("beets_import")
        artwork = importlib.import_module("library_artwork")

        media = self.original.parent
        cover = media / "art.png"
        PillowImage.new("RGB", (4, 4), "red").save(cover)
        outside = media.parent / "outside.png"
        outside.write_bytes(cover.read_bytes())
        linked = media / "linked.png"
        linked.symlink_to(cover)
        corrupt = media / "bad.png"
        corrupt.write_bytes(b"corrupt image")
        release = "90ef2057-e262-4c93-baca-861022728cd8"
        other_release = "6d127e71-98af-47e0-b814-9280b158c788"
        candidate = media.parent / "candidate.opus"
        database = self.state_root / "artwork.db"
        good = (os.fsencode(cover.name), release)
        other = (os.fsencode(cover), other_release)
        with closing(sqlite3.connect(database)) as conn, conn:
            conn.execute("CREATE TABLE items(path BLOB, album TEXT, albumartist TEXT, artist TEXT)")
            conn.execute("CREATE TABLE albums(album TEXT, albumartist TEXT, artpath BLOB, mb_albumid TEXT)")

        for albums, expected_release, embedded_type, expected in (
            ([good], None, None, "front"),
            ([good], release, ImageType.front, "front"),
            ([good], release, ImageType.back, "front"),
            ([good, other], release, None, "front"),
            ([good, other], None, None, "none"),
            ([other], release, None, "none"),
            ([(os.fsencode(outside), release)], release, None, "none"),
            ([(os.fsencode(linked), release)], release, None, "none"),
            ([(os.fsencode(corrupt), release)], release, None, "none"),
        ):
            with self.subTest(albums=albums, expected_release=expected_release, embedded_type=embedded_type):
                with closing(sqlite3.connect(database)) as conn, conn:
                    conn.execute("DELETE FROM albums")
                    conn.executemany("INSERT INTO albums VALUES ('Album', 'Artist', ?, ?)", albums)
                candidate.write_bytes(SILENCE_OPUS)
                audio = MediaFile(candidate)
                audio.album, audio.albumartist, audio.mb_albumid = "Album", "Artist", expected_release
                if embedded_type is not None:
                    audio.images = [Image(FRONT_COVER, type=embedded_type)]
                audio.save()

                with (
                    patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(database)}),
                    patch.object(artwork, "MEDIA_DIR", media),
                    patch.object(importer.subprocess, "run", return_value=Mock(returncode=0, stdout="")) as process,
                ):
                    importer.import_downloads([candidate])
                    process.assert_called_once()

                self.assertEqual(artwork.embedded_artwork(candidate), expected)
                if expected == "front":
                    imported = MediaFile(candidate)
                    if embedded_type == ImageType.front:
                        self.assertEqual(imported.images[0].data, FRONT_COVER)
                    else:
                        self.assertEqual(imported.images[0].data, cover.read_bytes())
                        self.assertEqual(imported.mgfile[artwork.ARTWORK_SOURCE], ["beets-album"])
                    if embedded_type == ImageType.back:
                        self.assertEqual((imported.images[1].type, imported.images[1].data), (ImageType.back, FRONT_COVER))

    def test_same_album_upgrade_carries_front_cover_into_review(self):
        other = b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
        for album, provider_cover, expected in (
            ("Album", None, FRONT_COVER),
            ("Other release", None, None),
            ("Album", other, other),
        ):
            with self.subTest(album=album, provider_cover=provider_cover is not None):
                original = MediaFile(self.original)
                original.album = album
                original.images = [Image(FRONT_COVER, type=ImageType.front)]
                original.save()
                before = self.original.read_bytes()

                def download(*args, **kwargs):
                    [audio] = self.fake_download(*args, **kwargs)
                    if provider_cover:
                        source = MediaFile(audio)
                        source.images = [Image(provider_cover, type=ImageType.front)]
                        source.save()
                    return [audio]

                with patch.object(self.upgrades, "download_track", side_effect=download):
                    candidate = self.upgrades.stage_due_upgrade(self.config, now=self.started, bypass_retry=True)
                self.assertEqual(candidate, self.review / "candidate.flac")
                self.assertEqual(self.original.read_bytes(), before)
                self.assertEqual([cover.data for cover in MediaFile(candidate).images or []],
                                 [expected] if expected else [])
                candidate.unlink()

    def test_duration_mismatch_with_matching_tags_stages_only_for_review(self):
        downloader = importlib.import_module("spotiflac_download")
        state = importlib.import_module("state_store")
        saved = state.load_playlist_state("example")
        saved["resolved"][0]["duration_ms"] = 217_800
        state.save_playlist_state("example", saved)

        title, album, isrc = "Other track", "Other release", "USABC0100001"

        def produce_audio(command, **_kwargs):
            path = Path(command[-1]) / "candidate.flac"
            path.write_bytes(SILENCE_FLAC)
            tags = FLAC(path)
            tags["title"] = [title]
            tags["artist"] = ["Artist"]
            tags["album"] = [album]
            tags["isrc"] = [isrc]
            tags.save()

        warning = {"expected_seconds": 217.8, "received_seconds": 222.3}
        with (
            patch.object(downloader, "HOST_DOWNLOAD_DIR", self.downloads),
            patch.object(downloader, "MutagenFile", return_value=SimpleNamespace(info=SimpleNamespace(length=222.3))),
            patch.object(downloader, "download_command", side_effect=lambda url, directory: [url, directory]),
            patch.object(downloader.subprocess, "run", side_effect=produce_audio),
        ):
            with self.assertRaises(downloader.DurationMismatch):
                downloader.download_track(TRACK_ID, duration_ms=217_800)
            track = saved["resolved"][0]
            with self.assertRaises(downloader.DurationMismatch):
                self.upgrades.stage_candidate(track, 217_800, self.review)
            title, album, isrc = "Track", "Album", "USABC0100002"
            warned = {}
            other = self.state_root / "other-code"
            other.mkdir()
            candidate = self.upgrades.stage_candidate(track, 217_800, other, duration_warning=warned)
            self.assertEqual(warned, warning)
            self.assertEqual(importlib.import_module("release_details").load(candidate)["isrc"]["received"], isrc)
            title, album, isrc = "Track", "Other release", "USABC0100001"
            candidate = self.upgrades.stage_due_upgrade(self.config, now=self.started)
        self.assertEqual(candidate, self.review / "candidate.flac")
        self.assertEqual(self.original.read_bytes(), self.original_bytes)
        [attempt] = importlib.import_module("download_history").download_history_response()[1]["attempts"]
        self.assertEqual(attempt["status"], "staged")
        self.assertEqual(FLAC(candidate)["BEETLIST_SOURCE"], ["Lossless"])
        self.assertEqual(attempt["duration_warning"], warning)
        status = importlib.import_module("status_api")
        with patch.object(status, "MEDIA_DIR", self.original.parent):
            code, response = status.review_queue_response(self.config)
        self.assertEqual(code, 200)
        [review] = response["tracks"]
        self.assertEqual(review["duration_warning"], warning)
        self.assertEqual(review["file"], "track.opus")
        self.assertEqual(review["other_album"], {"expected": "Album", "received": "Other release", "service": "Spotify"})
        self.assertEqual(list(self.downloads.iterdir()), [])

    def test_another_recording_code_from_a_provider_is_a_warning(self):
        def download(*_args, **_kwargs):
            [audio] = self.fake_download()
            tags = FLAC(audio)
            tags["isrc"] = ["USXYZ9900009"]
            tags.save()
            return [audio]

        details = importlib.import_module("release_details")
        expected = {"isrc": {"expected": "USABC0100001", "received": "USXYZ9900009"}}
        track = importlib.import_module("state_store").load_playlist_state("example")["resolved"][0]
        with patch.object(self.upgrades, "download_track", side_effect=download):
            candidate = self.upgrades.stage_due_upgrade(self.config, now=self.started)
            self.assertEqual(details.load(candidate), expected)
            self.assertEqual(FLAC(candidate)["isrc"], ["USABC0100001"])
            replacement = self.state_root / "replacement"
            replacement.mkdir()
            candidate = self.upgrades.stage_replacement_candidate(track, replacement, [], original=self.original)
            self.assertEqual(details.load(candidate), expected)
        candidate.unlink()
        with patch.object(self.upgrades, "download_track", side_effect=self.fake_download):
            candidate = self.upgrades.stage_replacement_candidate(track, replacement, [], original=self.original)
        self.assertEqual(details.load(candidate), {})

    def test_a_file_without_a_named_provider_does_not_get_an_earlier_one(self):
        earlier = {"provider": "ext:qobuz-web", "outcome": "downloaded"}
        track = importlib.import_module("state_store").load_playlist_state("example")["resolved"][0]
        self.review.mkdir(parents=True)
        with patch.object(self.upgrades, "download_track", side_effect=self.fake_download):
            candidate = self.upgrades.stage_candidate(track, track["duration_ms"], self.review, provider_outcomes=[earlier])
        self.assertEqual(importlib.import_module("song_source").read_source(candidate)["name"], "Lossless")

    def test_the_details_are_saved_before_the_candidate_appears(self):
        def download(*_args, **_kwargs):
            [audio] = self.fake_download()
            tags = FLAC(audio)
            tags["isrc"] = ["USXYZ9900009"]
            tags.save()
            return [audio]

        details = importlib.import_module("release_details")
        track = importlib.import_module("state_store").load_playlist_state("example")["resolved"][0]
        self.review.mkdir(parents=True)
        for error in (KeyboardInterrupt, BlockingIOError):
            with (patch.object(self.upgrades, "download_track", side_effect=download),
                  patch.object(details, "save", side_effect=error), self.assertRaises(error)):
                self.upgrades.stage_candidate(track, track["duration_ms"], self.review)
            self.assertFalse((self.review / "candidate.flac").exists())

    def test_a_replacement_is_never_the_reported_audio_again(self):
        reported = self.original.with_suffix(".flac")
        reported.write_bytes(SILENCE_FLAC)
        tags = FLAC(reported)
        tags["isrc"] = ["USABC0100001"]
        tags.save()
        folder = self.state_root / "replacement"
        folder.mkdir()
        opus = self.downloads / "ytptube-x" / "linked.opus"
        opus.parent.mkdir(parents=True)
        opus.write_bytes(self.original_bytes)
        track, link = importlib.import_module("state_store").load_playlist_state("example")["resolved"][0], "https://artist.bandcamp.com/track/title"

        def download(*_args, provider_outcomes, **_kwargs):
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "downloaded"})
            return self.fake_download()

        with (patch.object(self.upgrades, "download_track", side_effect=download),
              patch.object(self.upgrades, "download_fallback", return_value=opus) as fallback):
            candidate = self.upgrades.stage_replacement_candidate(track, folder, [], source_url=link, original=reported)
        fallback.assert_called_once()
        self.assertEqual(candidate.name, "candidate.opus")

    def test_a_replacement_says_which_provider_it_came_from(self):
        folder = self.state_root / "replacement"
        folder.mkdir()
        track = importlib.import_module("state_store").load_playlist_state("example")["resolved"][0]

        def download(*_args, provider_outcomes, **_kwargs):
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "downloaded"})
            return self.fake_download()
        with patch.object(self.upgrades, "download_track", side_effect=download):
            candidate = self.upgrades.stage_replacement_candidate(track, folder, [], original=self.original)
        self.assertEqual(FLAC(candidate)["BEETLIST_SOURCE"], ["TIDAL"])

    def test_upgrade_reports_validation_failure_after_provider_download(self):
        def mismatched(*_args, provider_outcomes, **_kwargs):
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "downloaded"})
            raise self.upgrades.DurationMismatch(181, 168.2)

        with patch.object(self.upgrades, "download_track", side_effect=mismatched), self.assertLogs(
            self.upgrades.LOG, "WARNING",
        ):
            self.assertIsNone(self.upgrades.stage_due_upgrade(self.config, now=self.started))
        [attempt] = importlib.import_module("download_history").download_history_response()[1]["attempts"]
        self.assertEqual(attempt["status"], "failed")
        self.assertEqual(attempt["providers"], [{"provider": "ext:tidal-web", "outcome": "downloaded"}])
        self.assertEqual(attempt["duration_warning"], {"expected_seconds": 181, "received_seconds": 168.2})
        self.assertEqual(self.original.read_bytes(), self.original_bytes)

    def test_provider_outage_retries_upgrade_with_backoff_and_honors_reported_wait(self):
        def fail(*_args, provider_outcomes, **_kwargs):
            provider_outcomes.extend([
                {"provider": "ext:tidal-web", "outcome": "verification_paused", "cooldown_seconds": 2700},
                {"provider": "ext:qobuz-web", "outcome": "http_error", "http_status": 503},
            ])
            raise RuntimeError("No provider available")

        receipt = self.review / "retry.json"
        with patch.object(self.upgrades, "download_track", side_effect=fail) as downloader:
            self.assertIsNone(self.upgrades.stage_due_upgrade(self.config, now=self.started))
            retry = json.loads(receipt.read_text())
            self.assertEqual(retry["next_attempt_at"], (self.started + timedelta(minutes=45)).isoformat())
            self.assertEqual(retry["provider_failures"], 1)
            self.assertIsNone(self.upgrades.stage_due_upgrade(self.config, now=self.started + timedelta(minutes=30)))
            downloader.assert_called_once()
            second = self.started + timedelta(minutes=45)
            self.assertIsNone(self.upgrades.stage_due_upgrade(self.config, now=second))
            retry = json.loads(receipt.read_text())
            self.assertEqual(retry["next_attempt_at"], (second + timedelta(hours=1)).isoformat())
            self.assertEqual(retry["provider_failures"], 2)

    def test_upgrades_use_the_saved_longest_wait(self):
        audio_settings = importlib.import_module("audio_settings")
        config = self.config.with_suffix(".sqlite3")
        self.config.write_text("playlists: [{name: Example, playlist_id: example, m3u_name: example.m3u8, library_only: true}]")
        importlib.import_module("playlist_config").import_playlist_settings(self.config, config)
        values = {"interval_seconds": 1800, "download_history_limit": 100, "replacement_history_limit": 10}
        audio_settings.save_audio_settings(config, {**values, "retry_limit_days": 5})
        with patch.object(self.upgrades, "download_track", side_effect=RuntimeError("Not found")) as downloader:
            self.upgrades.stage_due_upgrade(config, now=self.started)
            retry = json.loads((self.review / "retry.json").read_text())
            self.assertEqual(retry["next_attempt_at"], (self.started + timedelta(days=5)).isoformat())

            audio_settings.save_audio_settings(config, {**values, "retry_limit_days": 2})
            with patch.object(self.upgrades, "now_utc", return_value=self.started):
                self.upgrades.publish_upgrade_queue(config, automatic_enabled=True)
            report = json.loads((importlib.import_module("state_store").STATE_DIR / ".audio-upgrade-queue.json").read_text())
            self.assertEqual(report["tracks"][0]["retry_at"], (self.started + timedelta(days=2)).isoformat())
            self.upgrades.stage_due_upgrade(config, now=self.started + timedelta(days=1))
            downloader.assert_called_once()
            self.upgrades.stage_due_upgrade(config, now=self.started + timedelta(days=2))
            self.assertEqual(downloader.call_count, 2)

    def test_queued_upgrade_bypasses_cooldown_without_replacing_a_staged_candidate(self):
        jobs = importlib.import_module("audio_jobs")
        self.review.mkdir(parents=True)
        (self.review / "retry.json").write_text(json.dumps({
            "status": "failed", "attempted_at": datetime.now(timezone.utc).isoformat(),
            "next_attempt_at": "2099-01-01T00:00:00+00:00",
        }))
        requests = self.state_root / "requests"
        requests.mkdir()
        marker = requests / "upgrade-example"
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(self.upgrades, "download_track", side_effect=self.fake_download) as download,
        ):
            jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=True)
            download.assert_not_called()
            marker.touch()
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=True)
            self.assertFalse(marker.exists())
            marker.touch()
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=True)
            download.assert_called_once()
        self.assertTrue((self.review / "candidate.flac").is_file())
        self.assertEqual(self.original.read_bytes(), self.original_bytes)
        retry = json.loads((self.review / "retry.json").read_text())
        self.assertEqual(datetime.fromisoformat(retry["next_attempt_at"]) - datetime.fromisoformat(retry["attempted_at"]),
                         timedelta(days=7))

    def add_lossy_tracks(self, *digits):
        state = importlib.import_module("state_store")
        resolved = state.load_playlist_state("example")["resolved"]
        for digit in digits:
            path = self.original.with_name(f"{digit}.opus")
            path.write_bytes(SILENCE_OPUS)
            tags = OggOpus(path)
            tags.update({"spotify_track_id": [digit * 22], "BEETLIST_DOWNLOAD_SOURCE": ["ytptube"],
                         "BEETLIST_UPGRADE_NEEDED": ["1"]})
            tags.save()
            resolved.append({**resolved[0], "spotify_track_id": digit * 22, "path": str(path)})
        state.save_playlist_state("example", {"resolved": resolved})

    def test_queued_upgrades_run_first_and_one_at_a_time(self):
        jobs = importlib.import_module("audio_jobs")
        self.add_lossy_tracks("2", "3", "4")
        for minute, digit in enumerate("423"):
            with patch.object(self.upgrades, "now_utc", return_value=self.started + timedelta(minutes=minute)):
                self.upgrades.queue_upgrade(digit * 22)
        tried = []

        def fail(track_id, **_kwargs):
            tried.append(track_id[0])
            raise RuntimeError("Not found")

        with patch.object(self.upgrades, "download_track", side_effect=fail), self.assertLogs(self.upgrades.LOG, "WARNING"):
            for count in range(1, 6):
                jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=True)
                self.assertEqual(len(tried), min(count, 4))
        self.assertEqual("".join(tried), "4231")

    def test_a_queued_upgrade_waits_for_a_request_with_automatic_upgrades_off(self):
        jobs = importlib.import_module("audio_jobs")
        queue = importlib.import_module("audio_queue")
        self.add_lossy_tracks("2")
        self.upgrades.queue_upgrade("2" * 22)
        self.upgrades.publish_upgrade_queue(self.config, automatic_enabled=False)
        rows = queue.audio_queue_response(self.config)[1]["tracks"]
        self.assertEqual({row["track_id"][0]: row["status"] for row in rows}, {"1": "manual_only", "2": "manual_only"})
        with patch.object(self.upgrades, "download_track") as download:
            jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=False)
            download.assert_not_called()

    def test_queueing_an_upgrade_keeps_staged_and_applied_ones(self):
        self.review.mkdir(parents=True)
        receipt = self.review / "retry.json"
        receipt.write_text('{"status": "applied"}')
        self.upgrades.queue_upgrade(TRACK_ID)
        self.assertEqual(receipt.read_text(), '{"status": "applied"}')
        receipt.write_text('{"status": "staged"}')
        (self.review / "candidate.flac").touch()
        self.upgrades.queue_upgrade(TRACK_ID)
        self.assertEqual(receipt.read_text(), '{"status": "staged"}')

    def test_a_requested_upgrade_stays_queued_during_a_pause(self):
        jobs = importlib.import_module("audio_jobs")
        cooldowns = importlib.import_module("provider_cooldowns")
        history = importlib.import_module("download_history")
        requests = importlib.import_module("snapshot_requests")
        replacements = importlib.import_module("track_replacements")
        self.review.mkdir(parents=True)
        receipt = self.review / "retry.json"
        saved = json.dumps({"status": "failed", "next_attempt_at": "2099-01-01T00:00:00+00:00"}, indent=2)
        receipt.write_text(saved)
        folder = self.state_root / "requests"
        folder.mkdir()
        now = datetime.now(timezone.utc)

        def paused(*_args, provider_outcomes, **_kwargs):
            rows = [{"provider": "ext:tidal-web", "outcome": "provider_cooldown", "cooldown_seconds": 600}]
            provider_outcomes.extend(rows)
            cooldowns.record_outcomes(rows, {}, now)
            raise cooldowns.ProvidersPaused(now + timedelta(minutes=10))

        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(folder)}),
            patch.object(self.upgrades, "download_track", side_effect=paused) as download,
        ):
            markers = [requests.upgrade_retry_file(TRACK_ID, replacements.library_copy_id(self.original)),
                       requests.audio_request_file("upgrade", "example")]
            for marker in markers:
                marker.touch()
            for _ in range(2):
                jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=True)
            download.assert_called_once()
            self.assertTrue(all(requests.request_pending(marker) for marker in markers))
            self.assertEqual(receipt.read_text(), saved)
            self.assertEqual(history.download_history_response()[1]["attempts"], [])

            download.side_effect = self.fake_download
            cooldowns.record_outcomes([{"provider": "ext:tidal-web", "outcome": "not_found"}], {}, now)
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=True)
            self.assertTrue((self.review / "candidate.flac").is_file())
            self.assertFalse(any(requests.request_pending(marker) for marker in markers))

    def use_soulseek(self):
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_SLSKD_URL": "http://slskd:5030", "BEETLIST_SLSKD_API_KEY_FILE": "/key", "BEETLIST_SLSKD_DOWNLOAD_DIR": "/soulseek",
        }))
        queue = importlib.import_module("soulseek_queue")
        return lambda: [entry["track_id"][0] for entry in queue.load()["queue"]]

    def pause_every_provider(self):
        cooldowns = importlib.import_module("provider_cooldowns")
        now = datetime.now(timezone.utc)
        cooldowns.record_outcomes([{"provider": "ext:tidal-web", "outcome": "verification_paused", "cooldown_seconds": 600}], {}, now)
        return cooldowns.ProvidersPaused(now + timedelta(minutes=10))

    def test_failed_providers_queue_soulseek(self):
        queued = self.use_soulseek()
        self.add_lossy_tracks("2")
        with patch.object(self.upgrades, "download_track", side_effect=RuntimeError("Not found")), \
                self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.upgrades.stage_due_upgrade(self.config, now=self.started)
        self.assertEqual(queued(), ["1"])
        with patch.object(self.upgrades, "download_track", side_effect=self.fake_download):
            self.upgrades.stage_due_upgrade(self.config, now=self.started)
        self.assertTrue((self.state_root / "lossless-upgrades" / ("2" * 22) / "candidate.flac").is_file())
        self.assertEqual(queued(), ["1"])

    def test_a_pause_during_an_attempt_queues_soulseek(self):
        queued = self.use_soulseek()
        paused = self.pause_every_provider()
        with patch.object(self.upgrades, "download_track", side_effect=paused), self.assertRaises(type(paused)):
            self.upgrades.stage_due_upgrade(self.config, now=self.started)
        self.assertEqual(queued(), ["1"])
        self.assertFalse((self.review / "retry.json").exists())

    def test_paused_providers_queue_one_due_track_without_asking_them(self):
        jobs = importlib.import_module("audio_jobs")
        queued = self.use_soulseek()
        self.add_lossy_tracks("2", "3")
        self.review.mkdir(parents=True)
        receipt = self.review / "retry.json"
        receipt.write_text('{"status": "failed", "next_attempt_at": "2099-01-01T00:00:00+00:00"}')
        self.pause_every_provider()
        with patch.object(self.upgrades, "download_track") as download:
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=True)
            self.assertEqual(queued(), [])
            jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=False)
            self.assertEqual(queued(), [])
            jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=True)
            self.assertEqual(queued(), ["2"])
            jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=True)
            self.assertEqual(queued(), ["2", "3"])
            download.assert_not_called()
        self.assertEqual(receipt.read_text(), '{"status": "failed", "next_attempt_at": "2099-01-01T00:00:00+00:00"}')

    def test_a_manual_retry_during_a_pause_tries_soulseek_and_keeps_its_place(self):
        jobs = importlib.import_module("audio_jobs")
        soulseek = importlib.import_module("soulseek_queue")
        requests = importlib.import_module("snapshot_requests")
        replacements = importlib.import_module("track_replacements")
        queued = self.use_soulseek()
        self.pause_every_provider()
        folder = self.state_root / "requests"
        folder.mkdir(parents=True)
        with patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(folder)}), \
                patch.object(self.upgrades, "download_track") as download:
            marker = requests.upgrade_retry_file(TRACK_ID, replacements.library_copy_id(self.original))
            marker.touch()
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=True)
            self.assertEqual(queued(), ["1"])
            soulseek.save({**soulseek.load(), "queue": []})
            soulseek.finish_attempt(TRACK_ID, timedelta(days=7), None)
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=True)
            self.assertEqual(queued(), [])
            self.assertTrue(requests.request_pending(marker))
            download.assert_not_called()

    def test_a_replacement_waits_unless_it_has_a_link_or_search(self):
        cooldowns = importlib.import_module("provider_cooldowns")
        replacements = importlib.import_module("track_replacements")
        settings, sources = importlib.import_module("fallback_settings").FallbackSettings, importlib.import_module("download_sources")
        self.config.write_text("playlists: [{name: Example, playlist_id: example, m3u_name: Example.m3u8}]")
        folder = self.state_root / "requests"
        folder.mkdir(parents=True)
        copy_id = replacements.library_copy_id(self.original)
        request = folder / f"replacement-{copy_id}.json"
        staged = self.downloads / "ytptube-fixture" / "track.opus"
        until = datetime.now(timezone.utc) + timedelta(minutes=10)

        def paused(*_args, provider_outcomes, **_kwargs):
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "provider_cooldown", "cooldown_seconds": 600})
            raise cooldowns.ProvidersPaused(until)

        for name, link, search, found in (("neither", None, False, False), ("no match", None, True, False),
                                          ("link", "https://artist.bandcamp.com/track/title", False, True),
                                          ("search", None, True, True)):
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(self.original_bytes)
            request.unlink(missing_ok=True)
            with (
                self.subTest(name),
                patch.multiple(replacements, STATE_ROOT=self.state_root, MEDIA_DIR=self.original.parent),
                patch.object(sources, "load_fallback_settings", return_value=settings(replacement_search_enabled=search)),
                patch.object(self.upgrades, "download_track", side_effect=paused) as download,
                patch.object(self.upgrades, "download_fallback", return_value=staged if found else None) as fallback,
                patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(folder), "BEETLIST_STAGE_LOSSLESS_UPGRADES": "1"}),
            ):
                replacements.queue_replacement(self.config, TRACK_ID, copy_id, None, source_url=link)
                replacements.stage_queued_replacement(self.config)
                replacements.stage_queued_replacement(self.config)
                job = json.loads(request.read_text())
                self.assertEqual(job["status"], "staged" if found else "queued")
                self.assertEqual(job.get("queue_upgrade"), True if found else None)
                self.assertEqual(download.call_count, 1)
                self.assertEqual(fallback.call_count, 1)
                if not found:
                    self.assertEqual(job.get("attempts"), [])
                    with patch.object(replacements, "now_utc", return_value=until):
                        replacements.stage_queued_replacement(self.config)
                    self.assertEqual(download.call_count, 2)

    def paused_replacement(self, *, until, search=True):
        """Every provider stays paused. Returns the module, the request file and the fallback stand-in."""
        cooldowns = importlib.import_module("provider_cooldowns")
        replacements = importlib.import_module("track_replacements")
        settings, sources = importlib.import_module("fallback_settings").FallbackSettings, importlib.import_module("download_sources")
        self.config.write_text("playlists: [{name: Example, playlist_id: example, m3u_name: Example.m3u8}]")
        folder = self.state_root / "requests"
        folder.mkdir(parents=True)

        def paused(*_args, provider_outcomes, **_kwargs):
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "provider_cooldown", "cooldown_seconds": 600})
            raise cooldowns.ProvidersPaused(until)

        self.enterContext(patch.multiple(replacements, STATE_ROOT=self.state_root, MEDIA_DIR=self.original.parent))
        self.enterContext(patch.object(sources, "load_fallback_settings",
                                       return_value=settings(replacement_search_enabled=search)))
        self.enterContext(patch.object(self.upgrades, "download_track", side_effect=paused))
        fallback = self.enterContext(patch.object(self.upgrades, "download_fallback", return_value=None))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(folder)}))
        copy_id = replacements.library_copy_id(self.original)
        return replacements, folder / f"replacement-{copy_id}.json", copy_id, fallback

    def test_a_replacement_keeps_waiting_when_the_search_fails_during_a_pause(self):
        until = datetime.now(timezone.utc) + timedelta(minutes=10)
        replacements, request, copy_id, fallback = self.paused_replacement(until=until)
        fallback.side_effect = RuntimeError("YTPTube is unreachable")
        replacements.queue_replacement(self.config, TRACK_ID, copy_id, None)
        with self.assertLogs(self.upgrades.LOG, "WARNING") as logged:
            replacements.stage_queued_replacement(self.config)
        self.assertIn("YTPTube is unreachable", logged.output[0])
        job = json.loads(request.read_text())
        self.assertEqual((job["status"], job["provider_retry_at"]), ("queued", until.isoformat()))

    def test_replacement_searches_back_off_while_providers_stay_paused(self):
        start = datetime.now(timezone.utc)
        backoff = importlib.import_module("failure_backoff")
        replacements, request, copy_id, fallback = self.paused_replacement(until=start)
        replacements.queue_replacement(self.config, TRACK_ID, copy_id, None)
        for minutes, searches in ((0, 1), (20, 1), (31, 2), (80, 2), (92, 3)):
            now = start + timedelta(minutes=minutes)
            with patch.object(backoff, "now_utc", return_value=now), patch.object(replacements, "now_utc", return_value=now):
                replacements.stage_queued_replacement(self.config)
            self.assertEqual(fallback.call_count, searches, minutes)
            self.assertEqual(json.loads(request.read_text())["status"], "queued")

    def test_a_waiting_replacement_accepts_a_link(self):
        until = datetime.now(timezone.utc) + timedelta(minutes=10)
        link = "https://artist.bandcamp.com/track/title"
        replacements, request, copy_id, _ = self.paused_replacement(until=until)
        save = replacements.save_replacement_source
        replacements.queue_replacement(self.config, TRACK_ID, copy_id, None)
        self.assertEqual(save(self.config, TRACK_ID, copy_id, None, link), "occupied")
        [copy] = replacements.replacement_status(self.config, TRACK_ID, None)
        self.assertEqual((copy["source_editable"], copy["provider_retry_at"]), (False, None))

        replacements.stage_queued_replacement(self.config)
        [copy] = replacements.replacement_status(self.config, TRACK_ID, None)
        self.assertEqual((copy["source_editable"], copy["provider_retry_at"]), (True, until.isoformat()))
        self.assertEqual(save(self.config, TRACK_ID, copy_id, None, link), "saved")
        [copy] = replacements.replacement_status(self.config, TRACK_ID, None)
        self.assertEqual((copy["source_url"], copy["provider_retry_at"]), (link, None))
        self.assertEqual(save(self.config, TRACK_ID, copy_id, None, ""), "saved")
        self.assertEqual(replacements.queue_replacement(self.config, TRACK_ID, copy_id, None, source_url=link), "queued")
        self.assertEqual(json.loads(request.read_text())["source_url"], link)

    def test_a_link_saved_during_a_replacement_attempt_is_kept(self):
        until = datetime.now(timezone.utc)
        first, second = ("https://artist.bandcamp.com/track/" + name for name in ("first", "second"))
        replacements, request, copy_id, fallback = self.paused_replacement(until=until)
        staged = self.downloads / "ytptube-fixture" / "track.opus"

        def save_during(result):
            def attempt(*_args, **_kwargs):
                self.assertEqual(
                    replacements.save_replacement_source(self.config, TRACK_ID, copy_id, None, second), "saved")
                if isinstance(result, Exception):
                    raise result
                return result
            return attempt

        for name, source, result, status in (("paused", None, None, "queued"),
                                             ("failed", first, RuntimeError("Unavailable"), "queued"),
                                             ("staged", first, staged, "staged")):
            staged.parent.mkdir(parents=True, exist_ok=True)
            staged.write_bytes(self.original_bytes)
            request.unlink(missing_ok=True)
            with self.subTest(name):
                replacements.queue_replacement(self.config, TRACK_ID, copy_id, None, source_url=source)
                request.write_text(json.dumps({**json.loads(request.read_text()), "provider_retry_at": until.isoformat()}))
                fallback.side_effect = save_during(result)
                if status == "queued" and source:
                    with self.assertLogs(replacements.LOG, "ERROR"):
                        replacements.stage_queued_replacement(self.config)
                else:
                    replacements.stage_queued_replacement(self.config)
                job = json.loads(request.read_text())
                self.assertEqual((job["status"], job["source_url"]), (status, second))

    def test_a_queued_upgrade_keeps_its_place_without_an_answer(self):
        jobs = importlib.import_module("audio_jobs")
        queue = importlib.import_module("audio_queue")
        self.add_lossy_tracks("2")
        self.review.mkdir(parents=True)
        (self.review / "retry.json").write_text('{"status": "failed", "next_attempt_at": "2099-01-01T00:00:00+00:00"}')
        receipt = self.review.with_name("2" * 22) / "retry.json"

        def no_answer(*_args, provider_outcomes, **_kwargs):
            provider_outcomes.append({"provider": "ext:tidal-web", "outcome": "timed_out"})
            raise RuntimeError("Timed out")

        self.upgrades.queue_upgrade("2" * 22)
        queued_at = json.loads(receipt.read_text())["queued_at"]
        with (
            patch.object(self.upgrades, "download_track", side_effect=no_answer) as download,
            self.assertLogs(self.upgrades.LOG, "WARNING"),
        ):
            jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=True)
            saved = json.loads(receipt.read_text())
            self.assertEqual((saved["status"], saved["queued_at"], saved["provider_failures"]), ("queued", queued_at, 1))
            self.upgrades.publish_upgrade_queue(self.config, automatic_enabled=True)
            rows = {row["track_id"][0]: row for row in queue.audio_queue_response(self.config)[1]["tracks"]}
            self.assertEqual((rows["2"]["status"], rows["2"]["retry_at"]), ("retry_wait", saved["next_attempt_at"]))
            jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=True)
            self.assertEqual(download.call_count, 1)

            later = datetime.now(timezone.utc) + timedelta(minutes=31)
            with patch.object(self.upgrades, "now_utc", return_value=later):
                jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=True)
                self.assertEqual(json.loads(receipt.read_text())["provider_failures"], 2)
            download.side_effect = RuntimeError("Not found")
            with patch.object(self.upgrades, "now_utc", return_value=later + timedelta(hours=2)):
                jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=True)
        saved = json.loads(receipt.read_text())
        self.assertEqual(saved["status"], "failed")
        self.assertNotIn("queued_at", saved)

    def test_a_queued_upgrade_survives_a_stopped_monitor(self):
        jobs = importlib.import_module("audio_jobs")
        queue = importlib.import_module("audio_queue")
        self.upgrades.queue_upgrade(TRACK_ID)
        with patch.object(self.upgrades, "download_track", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.upgrades.stage_due_upgrade(self.config, marked_only=False)
        self.upgrades.publish_upgrade_queue(self.config, automatic_enabled=True)
        [row] = queue.audio_queue_response(self.config)[1]["tracks"]
        self.assertEqual(row["status"], "next_pass")
        with patch.object(self.upgrades, "download_track", side_effect=self.fake_download):
            jobs.run_audio_jobs(self.config, automatic=True, stage_upgrades=True)
        saved = json.loads((self.review / "retry.json").read_text())
        self.assertEqual(saved["status"], "staged")
        self.assertNotIn("queued_at", saved)

    def test_targeted_retry_resumes_and_stages_only_the_requested_copy(self):
        jobs = importlib.import_module("audio_jobs")
        state = importlib.import_module("state_store")
        requests = importlib.import_module("snapshot_requests")
        replacements = importlib.import_module("track_replacements")
        alternate = self.original.with_name("other-copy.opus")
        alternate.write_bytes(self.original_bytes)
        first = state.load_playlist_state("example")["resolved"][0]
        state.save_playlist_state("example", {"resolved": [first, {**first, "path": str(alternate)}]})
        self.review.mkdir(parents=True)
        receipt = self.review / "retry.json"
        receipt.write_text(json.dumps({"status": "failed", "next_attempt_at": "2099-01-01T00:00:00+00:00"}))
        queue = self.state_root / "requests"
        queue.mkdir()
        with (
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(queue)}),
            patch.object(self.upgrades, "download_track", side_effect=self.fake_download) as download,
        ):
            marker = requests.upgrade_retry_file(TRACK_ID, replacements.library_copy_id(alternate))
            claimed = requests.claimed_request_file(marker)
            claimed.touch()
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=False)
            self.assertFalse(requests.request_pending(marker))
            self.assertEqual(json.loads(receipt.read_text())["current_path"], str(alternate))
            self.assertTrue((self.review / "candidate.flac").is_file())
            marker.touch()
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=False)
            download.assert_called_once()
        self.assertEqual(self.original.read_bytes(), self.original_bytes)
        self.assertEqual(alternate.read_bytes(), self.original_bytes)

    def test_apply_approved_flac_updates_export_and_beets_item_and_retries_safely(self):
        apply = importlib.import_module("replacement_apply")
        state_store = importlib.import_module("state_store")
        playlists = self.state_root / "exports"
        playlists.mkdir(parents=True)
        export = playlists / "Playlist.m3u8"
        old_line = os.path.relpath(self.original, export.parent)
        export.write_text(f"#EXTM3U\n{old_line}\n")
        saved = state_store.load_playlist_state("example")
        saved["m3u_path"] = str(export)
        saved["resolved_history"] = {str(self.original): {"memberships": {TRACK_ID: None}}}
        state_store.save_playlist_state("example", saved)
        database = self.state_root / "fixture.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, format TEXT, length REAL, "
                       "bitrate INTEGER, bitdepth INTEGER, samplerate INTEGER, channels INTEGER, mtime REAL, title TEXT)")
            db.execute("INSERT INTO items (id, path, title) VALUES (19, ?, 'Keep title')", (os.fsencode(self.original),))
        candidate = self.fake_download()[0]
        tags = FLAC(candidate)
        tags["spotify_track_id"] = [TRACK_ID]
        tags.save()
        archive = self.state_root / "original.opus"

        with (
            patch.multiple(apply, MEDIA_DIR=self.original.parent, PLAYLIST_DIR=playlists),
            patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(database)}),
            patch.object(state_store, "_write_json", side_effect=OSError("test interrupted state update")),
        ):
            with self.assertRaisesRegex(OSError, "interrupted"):
                apply.apply_candidate(candidate, self.original, archive, TRACK_ID, apply.audio_digest(candidate))
        self.assertTrue(self.original.exists())

        with (
            patch.multiple(apply, MEDIA_DIR=self.original.parent, PLAYLIST_DIR=playlists),
            patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(database)}),
        ):
            for _ in range(2):
                target = apply.apply_candidate(candidate, self.original, archive, TRACK_ID, apply.audio_digest(candidate))
        self.assertEqual(target, self.original.with_suffix(".flac"))
        self.assertEqual(target.read_bytes(), candidate.read_bytes())
        self.assertEqual(archive.read_bytes(), self.original_bytes)
        self.assertFalse(self.original.exists())
        self.assertEqual(export.read_text(), f"#EXTM3U\n{os.path.relpath(target, export.parent)}\n")
        saved = state_store.load_playlist_state("example")
        self.assertEqual(saved["resolved"][0]["path"], str(target))
        self.assertIn(str(target), saved["resolved_history"])
        with closing(sqlite3.connect(database)) as db, db:
            self.assertEqual(db.execute("SELECT id, path, format, title FROM items").fetchall(),
                             [(19, os.fsencode(target), "FLAC", "Keep title")])

    def test_reviewed_upgrade_resumes_and_preserves_original_index_id_and_playlist(self):
        apply = importlib.import_module("replacement_apply")
        jobs = importlib.import_module("audio_jobs")
        state_store = importlib.import_module("state_store")
        review = importlib.import_module("upgrade_review")
        original = self.original.with_suffix(".mp3")
        original.write_bytes(b"fixture original MP3")
        self.original.unlink()
        archives = self.state_root / "trash"
        exports = self.state_root / "exports"
        exports.mkdir()
        playlist = exports / "Something.m3u8"
        playlist.write_text(f"#EXTM3U\n{os.path.relpath(original, exports)}\n")
        saved = state_store.load_playlist_state("example")
        saved["resolved"][0]["path"] = str(original)
        saved["m3u_path"] = str(playlist)
        state_store.save_playlist_state("example", saved)
        requests = self.state_root / "requests"
        requests.mkdir()

        database = self.state_root / "review.db"
        with closing(sqlite3.connect(database)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, format TEXT, length REAL, "
                       "bitrate INTEGER, bitdepth INTEGER, samplerate INTEGER, channels INTEGER, mtime REAL, "
                       "title TEXT, artist TEXT)")
            db.execute("INSERT INTO items (id, path, format) VALUES (19, ?, 'MP3')", (os.fsencode(original.name),))

        with (
            patch.multiple(apply, MEDIA_DIR=original.parent, PLAYLIST_DIR=exports),
            patch.object(self.upgrades, "TRASH_DIR", archives),
            patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(database), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
            patch.object(self.upgrades, "download_track", side_effect=self.fake_download) as download,
        ):
            candidate = self.upgrades.stage_due_upgrade(self.config)
            self.assertTrue(review.approve_lossless_upgrade(self.config, TRACK_ID))
            [request] = requests.glob("approve-upgrade-*.json")
            approval_id = json.loads(request.read_text())["approval_id"]
            self.assertTrue(review.approve_lossless_upgrade(self.config, TRACK_ID))
            self.assertEqual(json.loads(request.read_text())["approval_id"], approval_id)
            archive = archives / "upgraded-lossy" / approval_id / original.name
            self.assertTrue(original.is_file())
            actual_write = apply.write_file
            def interrupted(path, *args, **kwargs):
                if path == playlist:
                    raise OSError("Temporary export failure")
                return actual_write(path, *args, **kwargs)
            with patch.object(apply, "write_file", side_effect=interrupted), self.assertLogs(self.upgrades.LOG, "ERROR"):
                jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=False)

            self.assertEqual(archive.read_bytes(), original.read_bytes())
            self.assertTrue(candidate.is_file())
            queued = json.loads(request.read_text())
            self.assertIn("apply_retry_at", queued)
            state_store._write_json(request, {**queued, "apply_retry_at": self.started.isoformat()})
            jobs.run_audio_jobs(self.config, automatic=False, stage_upgrades=False)
            download.assert_called_once()

        target = original.with_suffix(".flac")
        self.assertTrue(target.is_file())
        self.assertFalse(original.exists())
        self.assertFalse(candidate.exists())
        self.assertFalse(request.exists())
        self.assertEqual(archive.read_bytes(), b"fixture original MP3")
        self.assertEqual((archives / "upgraded-lossy" / ".ndignore").read_bytes(), b"")
        self.assertEqual(playlist.read_text(), f"#EXTM3U\n{os.path.relpath(target, exports)}\n")
        self.assertEqual(state_store.load_playlist_state("example")["resolved"][0]["path"], str(target))
        self.assertEqual(json.loads((self.review / "retry.json").read_text())["status"], "applied")
        with closing(sqlite3.connect(database)) as db:
            self.assertEqual(db.execute("SELECT id, path, format FROM items").fetchall(),
                             [(19, os.fsencode(target.name), "FLAC")])

    def test_a_file_of_two_songs_waits_for_one_review_at_a_time(self):
        state_store = importlib.import_module("state_store")
        [track] = state_store.load_playlist_state("example")["resolved"]
        other = {**track, "spotify_track_id": "2" * 22}
        state_store.save_playlist_state("example", {"resolved": [track, other]})

        def candidates():
            with patch.object(self.upgrades, "indexed_lossy_paths", return_value={self.original}):
                return [row["spotify_track_id"] for row, _, _ in self.upgrades.upgrade_candidates(self.config, None, self.started, True)]
        self.assertEqual(candidates(), [TRACK_ID, "2" * 22])
        with patch.object(self.upgrades, "download_track", side_effect=self.fake_download):
            self.assertIsNotNone(self.upgrades.stage_due_upgrade(self.config, now=self.started, target=(TRACK_ID, self.upgrades.library_copy_id(self.original))))
        self.assertEqual(candidates(), [])
        with patch.object(self.upgrades, "indexed_lossy_paths", return_value={self.original}):
            self.upgrades.publish_upgrade_queue(self.config, automatic_enabled=True)
        queue = json.loads((state_store.STATE_DIR / ".audio-upgrade-queue.json").read_text())["tracks"]
        self.assertEqual([(row["track_id"], row["status"]) for row in queue], [(TRACK_ID, "staged")])

    def test_apply_same_format_preserves_relative_index_path_and_cleans_review(self):
        apply = importlib.import_module("replacement_apply")
        db_path = self.state_root / "same-format.db"
        with closing(sqlite3.connect(db_path)) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, format TEXT, length REAL, "
                       "bitrate INTEGER, bitdepth INTEGER, samplerate INTEGER, channels INTEGER, mtime REAL)")
            db.execute("INSERT INTO items (id, path, format) VALUES (19, ?, 'Opus')", (os.fsencode(self.original.name),))
        replacements = importlib.import_module("track_replacements")
        copy_id = replacements.library_copy_id(self.original)
        folder = self.state_root / "track-replacements" / copy_id / TRACK_ID
        folder.mkdir(parents=True)
        candidate = folder / "candidate.opus"
        candidate.write_bytes(self.original_bytes)
        tags = OggOpus(candidate)
        tags["title"] = ["Reviewed"]
        tags.save()
        reviewed_bytes = candidate.read_bytes()
        requests = self.state_root / "requests"
        requests.mkdir()
        request = requests / f"replacement-{copy_id}.json"
        request.write_text(json.dumps({
            "track_id": TRACK_ID, "status": "staged",
            "review_file": candidate.relative_to(self.state_root).as_posix(),
        }))
        state_store = importlib.import_module("state_store")
        history = importlib.import_module("download_history")
        failed = {"kind": "replacement", "track_id": TRACK_ID, "status": "failed"}
        other = {"kind": "replacement", "track_id": "2" * 22, "status": "failed"}
        state_store._write_json(state_store.STATE_DIR / ".download-history.json", {
            "attempts": [{"kind": "replacement", "track_id": TRACK_ID, "status": "staged"}, failed, other],
        })
        with (
            patch.object(apply, "MEDIA_DIR", self.original.parent),
            patch.multiple(replacements, STATE_ROOT=self.state_root, MEDIA_DIR=self.original.parent),
            patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(db_path), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
        ):
            self.assertEqual(replacements.approve_replacement(self.config, TRACK_ID, copy_id, "example"), "approved")
            approval_id = json.loads(request.read_text())["approval_id"]
            archive = self.state_root / "replacement-originals" / copy_id / approval_id / self.original.name
            replacements.apply_queued_replacement(self.config)
            self.assertEqual(json.loads(request.read_text())["status"], "approved")
            self.assertFalse(archive.exists())
            self.assertEqual(self.original.read_bytes(), self.original_bytes)

            config_before = self.config.read_text()
            self.config.write_text(config_before + "  - name: Shared\n    playlist_id: shared\n")
            state_store.save_playlist_state("shared", {"resolved": state_store.load_playlist_state("example")["resolved"]})
            save_json = replacements._write_json

            def interrupt_archive_manifest(path, data):
                if path == archive.parent / "archive.json":
                    raise OSError("Temporary archive manifest failure")
                save_json(path, data)

            with patch.object(replacements, "_write_json", side_effect=interrupt_archive_manifest), self.assertLogs(
                replacements.LOG, "ERROR"
            ):
                replacements.apply_queued_replacement(self.config)
            self.assertEqual(archive.read_bytes(), self.original_bytes)
            self.assertEqual(self.original.read_bytes(), reviewed_bytes)
            queued = json.loads(request.read_text())
            self.assertIn("apply_retry_at", queued)

            self.config.write_text(config_before + "  - name: Shared\n    playlist_id: shared\n    enabled: false\n")
            state_store._write_json(request, {**queued, "apply_retry_at": self.started.isoformat()})
            replacements.apply_queued_replacement(self.config)
        applied = json.loads(request.read_text())
        self.assertEqual(applied["status"], "applied")
        self.assertEqual(applied["replacement_path"], str(self.original))
        archive = self.state_root / "replacement-originals" / copy_id / applied["approval_id"] / self.original.name
        self.assertFalse(candidate.exists())
        self.assertNotIn("attempts", applied)
        self.assertNotIn("review_file", applied)
        self.assertNotIn("approved_sha256", applied)
        self.assertEqual(history.download_history_response()[1]["attempts"], [
            {"kind": "replacement", "track_id": TRACK_ID, "status": "staged", "applied_at": applied["applied_at"]}, failed, other,
        ])
        [completed] = history.successful_audio_response()[1]["entries"]
        self.assertEqual(completed["kind"], "replacement")
        self.assertEqual(completed["title"], "Track")
        self.assertEqual(self.original.read_bytes(), reviewed_bytes)
        self.assertEqual(archive.read_bytes(), self.original_bytes)
        self.assertEqual(json.loads((archive.parent / "archive.json").read_text()), {
            "file": self.original.name, "archived_at": applied["applied_at"],
            "original_file": self.original.name, "replacement_path": str(self.original),
        })
        with closing(sqlite3.connect(db_path)) as db, db:
            self.assertEqual(db.execute("SELECT id, path FROM items").fetchall(), [(19, os.fsencode(self.original.name))])

    def test_untagged_opus_is_not_attempted(self):
        self.original.write_bytes(SILENCE_OPUS)
        with patch.object(self.upgrades, "download_track") as download:
            self.assertIsNone(self.upgrades.stage_due_upgrade(self.config, now=self.started))
        download.assert_not_called()
        self.assertFalse(self.review.exists())

    def test_manual_ytptube_url_can_stage_a_shorter_candidate_for_review(self):
        connector = importlib.import_module("ytptube_fallback")
        replacements = importlib.import_module("track_replacements")
        state_store = importlib.import_module("state_store")
        saved = state_store.load_playlist_state("example")
        saved["resolved"][0]["duration_ms"] = 171400
        state_store.save_playlist_state("example", saved)
        self.config.write_text(self.config.read_text().replace("library_only: true", "library_only: false"))
        requests = self.state_root / "requests"
        requests.mkdir(parents=True)
        copy_id = replacements.library_copy_id(self.original)
        source = "https://soundcloud.com/example-artist/example-track"
        mapping = self.state_root / "sources.json"
        mapping.write_text(json.dumps({TRACK_ID: source}))
        finished = {
            "_id": "job", "status": "finished", "folder": "beetlist", "url": source + "?si=tracking",
            "filename": "audio.opus", "preset": "beetlist-opus",
        }
        queued = []

        def request(session, method, url, **kwargs):
            result = MagicMock()
            result.__enter__.return_value = result
            if method == "POST":
                queued.append(kwargs["json"]["url"])
                result.json.return_value = [{"status": True}]
            elif url.endswith("/api/history/"):
                done = kwargs["params"]["type"] == "done"
                result.json.return_value = {"items": [finished] if done and queued else []}
            else:
                result.json.return_value = finished
            result.headers = {}
            result.iter_content.return_value = [SILENCE_OPUS]
            return result

        with (
            patch.multiple(replacements, STATE_ROOT=self.state_root, MEDIA_DIR=self.original.parent),
            patch.object(self.upgrades, "download_track", side_effect=RuntimeError("Unavailable")),
            patch.object(connector, "connection_settings", return_value=("http://ytptube.invalid", "key")),
            patch.object(connector, "request", side_effect=request),
            patch.object(connector, "DOWNLOAD_DIR", self.downloads),
            patch.dict(os.environ, {
                "BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests), "BEETLIST_YTPTUBE_SOURCES_FILE": str(mapping),
            }),
        ):
            self.assertEqual(replacements.queue_replacement(self.config, TRACK_ID, copy_id, None), "queued")
            replacements.stage_queued_replacement(self.config)
            [copy] = replacements.replacement_status(self.config, TRACK_ID, None)
            self.assertEqual(copy["status"], "failed")
            self.assertEqual(copy["attempts"][0]["providers"][0]["outcome"], "duration_mismatch")

            self.assertEqual(replacements.queue_replacement(self.config, TRACK_ID, copy_id, None, source_url=source), "queued")
            replacements.stage_queued_replacement(self.config)
            [copy] = replacements.replacement_status(self.config, TRACK_ID, None)
            self.assertEqual(copy["status"], "staged")
            self.assertTrue(copy["review_available"])
            warning = copy["duration_warning"]
            self.assertEqual(warning["expected_seconds"], 171.4)
            self.assertLess(warning["received_seconds"], 1)
            candidate = self.state_root / copy["review_file"]
            tags = OggOpus(candidate)
            self.assertEqual(tags["BEETLIST_UPGRADE_NEEDED"], ["1"])
            self.assertEqual(tags["BEETLIST_SOURCE_URL"], [source])
            self.assertEqual(tags["BEETLIST_SOURCE"], ["SoundCloud"])
            self.assertEqual(tags["BEETLIST_DOWNLOAD_SOURCE"], ["ytptube"])
            self.assertEqual(queued, [source])
            self.assertEqual(self.original.read_bytes(), self.original_bytes)

    def test_replacement_search_requires_opt_in_and_stages_for_approval(self):
        from fallback_settings import save_fallback_settings
        from playlist_config import import_playlist_settings

        connector = importlib.import_module("ytptube_fallback")
        replacements = importlib.import_module("track_replacements")
        self.config.write_text("playlists: [{name: Example, playlist_id: example, m3u_name: Example.m3u8}]")
        config = self.config.with_suffix(".sqlite3")
        import_playlist_settings(self.config, config)
        requests = self.state_root / "requests"
        requests.mkdir(parents=True)
        copy_id = replacements.library_copy_id(self.original)
        tags = OggOpus(self.original)
        tags["BEETLIST_SOURCE_URL"] = ["https://soundcloud.com/artist/incorrect"]
        tags.save()
        original = self.original.read_bytes()
        staged = self.downloads / "ytptube-fixture" / "track.opus"
        staged.parent.mkdir(parents=True)
        staged.write_bytes(self.original_bytes)

        with (
            patch.multiple(replacements, STATE_ROOT=self.state_root, MEDIA_DIR=self.original.parent),
            patch.object(self.upgrades, "download_track", side_effect=RuntimeError("Unavailable")),
            patch.object(connector, "download_discovered_fallback",
                         return_value=(staged, "https://artist.bandcamp.com/track/alternative")) as discovery,
            patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests), "BEETLIST_YTPTUBE_SOURCES_FILE": ""}),
        ):
            self.assertEqual(replacements.queue_replacement(config, TRACK_ID, copy_id, None), "queued")
            replacements.stage_queued_replacement(config)
            copy, = replacements.replacement_status(config, TRACK_ID, None)
            self.assertEqual(copy["status"], "failed")
            discovery.assert_not_called()

            save_fallback_settings(config, {"search_enabled": True, "auto_import": True, "replacement_search_enabled": True})
            self.assertEqual(replacements.queue_replacement(config, TRACK_ID, copy_id, None), "queued")
            replacements.stage_queued_replacement(config)
            copy, = replacements.replacement_status(config, TRACK_ID, None)
            self.assertEqual(copy["status"], "staged")
            self.assertTrue(copy["review_available"])
            self.assertEqual(discovery.call_args.kwargs["excluded"], {"https://soundcloud.com/artist/incorrect"})
            self.assertEqual(self.original.read_bytes(), original)

    def test_replacement_search_preserves_supplied_and_mapped_url_priority(self):
        connector = importlib.import_module("ytptube_fallback")
        mapped = "https://soundcloud.com/artist/track"
        explicit = "https://artist.bandcamp.com/track/track"
        source_map = self.state_root / "sources.json"
        source_map.parent.mkdir(exist_ok=True, parents=True)
        source_map.write_text(json.dumps({TRACK_ID: mapped}))
        track = {"spotify_track_id": TRACK_ID}
        with (
            patch.dict(os.environ, {"BEETLIST_YTPTUBE_SOURCES_FILE": str(source_map)}),
            patch.object(connector, "download_discovered_fallback") as discovery,
            patch.object(connector, "download_from_source", return_value=Path("candidate.opus")) as download,
        ):
            connector.download_fallback(track, [], search_replacement=True)
            download.assert_called_once_with(track, mapped, on_status=None, allow_duration_mismatch=False)
            download.reset_mock()
            connector.download_fallback(track, [], source_url=explicit, search_replacement=True)
            download.assert_called_once_with(track, explicit, on_status=None, allow_duration_mismatch=True)
            discovery.assert_not_called()

    def test_replacement_search_skips_rejected_sources(self):
        connector = importlib.import_module("ytptube_fallback")
        rejected = importlib.import_module("rejected_audio")
        with patch.object(rejected, "content_digest", return_value="packets:same"):
            rejected.remember(TRACK_ID, self.original, sources={"abcdefghijk"})
        with (
            patch.dict(os.environ, {"BEETLIST_YTPTUBE_SOURCES_FILE": ""}),
            patch.object(connector, "download_discovered_fallback", return_value=None) as discovery,
        ):
            connector.download_fallback({"spotify_track_id": TRACK_ID}, [], search_replacement=True, original=self.original)
        self.assertEqual(discovery.call_args.kwargs["excluded"], {"abcdefghijk"})

    def test_replacement_stages_tagged_fallback_without_touching_original(self):
        source = self.downloads / "ytptube-fixture" / "track.opus"
        source.parent.mkdir(parents=True)
        source.write_bytes(self.original_bytes)
        downloaded = MediaFile(source)
        downloaded.album = "Album"
        downloaded.save()
        original = MediaFile(self.original)
        original.album = "Album"
        original.images = [Image(FRONT_COVER, type=ImageType.front)]
        original.save()
        before = self.original.read_bytes()
        folder = self.state_root / "replacement"
        folder.mkdir(parents=True)
        track = {"spotify_track_id": TRACK_ID, "duration_ms": 60}
        outcomes = []
        connector = importlib.import_module("ytptube_fallback")

        with (
            patch.object(self.upgrades, "download_track", side_effect=RuntimeError("Unavailable")),
            patch.object(connector, "download_approved_fallback", return_value=source),
        ):
            candidate = self.upgrades.stage_replacement_candidate(track, folder, outcomes, original=self.original)

        self.assertEqual(candidate, folder / "candidate.opus")
        tags = OggOpus(candidate)
        self.assertEqual(tags["spotify_track_id"], [TRACK_ID])
        self.assertEqual(tags["BEETLIST_DOWNLOAD_SOURCE"], ["ytptube"])
        [cover] = MediaFile(candidate).images
        self.assertEqual((cover.type, cover.data), (ImageType.front, FRONT_COVER))
        self.assertEqual(self.original.read_bytes(), before)
        self.assertEqual(list(self.downloads.iterdir()), [])
        self.assertEqual(outcomes, [{"provider": "ytptube", "outcome": "downloaded", "embedded_artwork": "none"}])
