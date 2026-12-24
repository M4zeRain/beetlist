import importlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC

from fake_slskd import FakeSlskd


APP_DIR = Path(__file__).resolve().parents[1] / "app"
TRACK_ID, LOSSY_ID = "1" * 22, "2" * 22
NOW = datetime(2026, 1, 1, tzinfo=timezone.utc)
NOISE = "anoisesrc=d=15:c=pink:r=44100:a=0.5:s={},volume='0.3+0.7*lt(mod(t,0.5),0.2)':eval=frame,aformat=s16:44100:stereo"
UNLIKE = "sine=f=440:r=44100:d=15,tremolo=f=3,aformat=s16:44100:stereo[a];anoisesrc=d=15:c=white:r=44100:a=0.1:s=9,aformat=s16:44100:stereo[b];[a][b]amix"


def ffmpeg(*options):
    subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *map(str, options)], check=True, timeout=30)


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class BetterCopyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.audio = Path(cls.enterClassContext(TemporaryDirectory()))
        ffmpeg("-f", "lavfi", "-i", NOISE.format(7), cls.audio / "genuine.flac")
        ffmpeg("-f", "lavfi", "-i", UNLIKE, "-sample_fmt", "s16", cls.audio / "unlike.flac")
        for name, rate in (("fake", "128k"), ("other-fake", "160k")):
            ffmpeg("-i", cls.audio / "genuine.flac", "-b:a", rate, cls.audio / f"{name}.mp3")
            ffmpeg("-i", cls.audio / f"{name}.mp3", "-sample_fmt", "s16", cls.audio / f"{name}.flac")

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        load = importlib.import_module
        self.better, self.upgrades, self.state = load("better_copies"), load("lossless_upgrades"), load("state_store")
        self.rejected, self.history = load("rejected_audio"), load("download_history")
        self.state_root, self.media, self.downloads = self.root / "state", self.root / "media", self.root / "downloads"
        self.media.mkdir()
        self.current = self.media / "track.flac"
        shutil.copyfile(self.audio / "fake.flac", self.current)
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists: [{name: Example, playlist_id: example, m3u_name: Example.m3u8, library_only: true}]")
        self.config = self.root / "settings.sqlite3"
        load("playlist_config").import_playlist_settings(yaml, self.config)
        self.yaml = yaml
        self.enterContext(patch.multiple(self.upgrades, STATE_ROOT=self.state_root, MEDIA_DIR=self.media,
                                         DOWNLOAD_DIR=self.downloads, TRASH_DIR=self.root / "trash"))
        self.enterContext(patch.object(self.state, "STATE_DIR", self.state_root / "playlists"))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_BEETS_DB": str(self.root / "library.db")}))
        self.save_tracks(self.track())
        self.review = self.state_root / "lossless-upgrades" / TRACK_ID

    def track(self, track_id=TRACK_ID, path=None):
        return {"spotify_track_id": track_id, "title": "Track", "artists": ["Artist"], "album": "Album",
                "duration_ms": 15000, "path": str(path or self.current), "isrc": "USABC0100001"}

    def save_tracks(self, *tracks, **extra):
        self.state.save_playlist_state("example", {"resolved": list(tracks), **extra})

    def mark(self):
        self.better.mark(self.config, TRACK_ID, self.current, self.rejected.content_digest(self.current))

    def candidates(self):
        return [track["spotify_track_id"] for track, _, _ in
                self.upgrades.upgrade_candidates(self.config, None, NOW, False)]

    def providers(self, *names):
        """Answer like the downloader: each provider returns its file until it is excluded."""
        self.asked = []

        def download(*_args, provider_outcomes, excluded_providers, **_kwargs):
            for number, name in enumerate(names):
                if f"p{number}" not in excluded_providers:
                    self.asked.append(name)
                    provider_outcomes.append({"provider": f"p{number}", "outcome": "downloaded"})
                    ready = self.downloads / f"attempt-{len(self.asked)}-ready"
                    ready.mkdir(parents=True)
                    return [Path(shutil.copyfile(self.audio / f"{name}.flac", ready / "track.flac"))]
            raise RuntimeError("No provider is left")
        return patch.object(self.upgrades, "download_track", side_effect=download)

    def attempt(self, now=NOW, **options):
        return self.upgrades.stage_due_upgrade(self.config, now=now, **options)

    def attempts(self):
        return self.history.download_history_response(self.config)[1]["attempts"]

    def outcomes(self):
        return [row["outcome"] for row in self.attempts()[0]["providers"]]

    def reasons(self):
        return [row.get("reason") for row in self.attempts()[0]["providers"]]

    # Marks

    def test_only_a_marked_flac_is_looked_for(self):
        self.assertEqual(self.candidates(), [])
        self.mark()
        self.assertEqual(self.candidates(), [TRACK_ID])
        self.better.unmark(self.config, TRACK_ID)
        self.assertEqual(self.candidates(), [])

    def test_a_mark_survives_new_tags_but_not_other_audio(self):
        self.mark()
        tags = FLAC(self.current)
        tags["title"] = ["Renamed"]
        tags.save()
        self.assertEqual(self.candidates(), [TRACK_ID])
        shutil.copyfile(self.audio / "genuine.flac", self.current)
        self.assertEqual(self.candidates(), [])

    def test_a_mark_waits_while_its_file_is_missing_or_unused(self):
        self.mark()
        self.save_tracks()
        self.assertEqual(self.candidates(), [])
        self.save_tracks(self.track())
        self.current.unlink()
        self.assertEqual(self.candidates(), [])

    def test_a_fine_copy_is_remembered_by_its_audio(self):
        digest = self.rejected.content_digest(self.current)
        self.assertEqual(self.better.accepted_copies(self.config), {})
        self.mark()
        self.better.accept(self.config, self.current, digest, track_id=TRACK_ID)
        self.assertEqual(self.better.accepted_copies(self.config), {str(self.current): digest})
        self.assertEqual(self.candidates(), [])

    def test_a_yaml_configuration_refuses_marks(self):
        with self.assertRaisesRegex(ValueError, "settings database"):
            self.better.mark(self.yaml, TRACK_ID, self.current, "flac:1")
        self.assertEqual(self.better.saved_marks(self.yaml), {})
        self.better.unmark(self.yaml, TRACK_ID)

    def test_lossy_copies_go_before_marked_ones(self):
        lossy = self.media / "lossy.mp3"
        lossy.write_bytes(b"lossy")
        self.save_tracks(self.track(), self.track(LOSSY_ID, lossy))
        self.mark()
        with patch.object(self.upgrades, "indexed_lossy_paths", return_value={lossy}):
            self.assertEqual(self.candidates(), [LOSSY_ID, TRACK_ID])

    def test_marked_tracks_appear_in_the_queue(self):
        self.mark()
        self.upgrades.publish_upgrade_queue(self.config, automatic_enabled=True)
        [row] = json.loads((self.state.STATE_DIR / ".audio-upgrade-queue.json").read_text())["tracks"]
        self.assertEqual((row["title"], row["kind"], row["status"]), ("Track", "upgrade", "next_pass"))

    # Comparison

    def test_compares_with_the_current_copy(self):
        for current, candidate, expected in (
            ("fake", "genuine", None), ("fake", "fake", "same"), ("fake", "other-fake", "transcode"),
            ("genuine", "genuine", "same"), ("fake", "unlike", "different"),
        ):
            with self.subTest(current=current, candidate=candidate):
                self.assertEqual(self.better.compare_copy(self.audio / f"{current}.flac", self.audio / f"{candidate}.flac"), expected)

    def test_a_copy_without_a_warning_has_nothing_to_gain(self):
        retagged = self.root / "louder.flac"
        ffmpeg("-i", self.audio / "genuine.flac", "-af", "volume=0.9", retagged)
        self.assertEqual(self.better.compare_copy(self.audio / "genuine.flac", retagged), "no_gain")

    def tagged(self, name, **tags):
        path = Path(shutil.copyfile(self.audio / f"{name}.flac", self.root / f"tagged-{name}.flac"))
        audio = FLAC(path)
        audio.update({key: [value] for key, value in tags.items()})
        audio.save()
        return path

    def test_a_release_format_counts_only_for_soulseek_files(self):
        # A downloader copies the format of a matching release, which can be a vinyl edition of a streamed file.
        file = self.tagged("genuine", MEDIA='12" Vinyl')
        self.assertIsNone(self.better.compare_copy(self.current, file))
        self.assertEqual(self.better.compare_copy(self.current, file, from_soulseek=True), "vinyl")
        label = self.tagged("genuine", LABEL="Cooking Vinyl")
        self.assertIsNone(self.better.compare_copy(self.current, label, from_soulseek=True))

    def test_a_marked_vinyl_copy_can_still_be_beaten(self):
        current = self.tagged("genuine", MEDIA="Vinyl")
        cleaner = self.root / "cleaner.flac"
        ffmpeg("-i", self.audio / "genuine.flac", "-af", "volume=0.9", cleaner)
        self.assertIsNone(self.better.compare_copy(current, cleaner))

    # Lossless providers

    def test_a_better_file_waits_for_review_after_worse_ones(self):
        self.mark()
        before = self.current.read_bytes()
        with self.providers("fake", "other-fake", "genuine"):
            self.assertEqual(self.attempt(), self.review / "candidate.flac")
        self.assertEqual(self.asked, ["fake", "other-fake", "genuine"])
        self.assertEqual(self.outcomes(), ["not_better", "not_better", "downloaded"])
        self.assertEqual(self.reasons(), ["same", "transcode", None])
        self.assertEqual(self.current.read_bytes(), before)
        self.assertEqual(len(self.rejected.rejected_digests(TRACK_ID)), 2)

    def test_nothing_better_waits_as_long_as_the_retry_setting(self):
        self.mark()
        with self.providers("other-fake"), self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.assertIsNone(self.attempt())
            self.assertIsNone(self.attempt(NOW + timedelta(days=6)))
            self.assertEqual(self.asked, ["other-fake"])
            self.assertIsNone(self.attempt(NOW + timedelta(days=6), bypass_retry=True))
        self.assertEqual(self.asked, ["other-fake"] * 2)
        self.assertFalse((self.review / "candidate.flac").exists())
        self.assertEqual(self.history.download_history_response(self.config)[1]["attempts"][-1]["failure_reason"], "not_better")

    def test_a_remembered_file_is_still_named_as_no_better(self):
        self.mark()
        with self.providers("other-fake"), self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.attempt()
            self.attempt(NOW + timedelta(days=8))
        [latest, _] = self.history.download_history_response(self.config)[1]["attempts"]
        self.assertEqual((self.outcomes(), latest["failure_reason"]), (["not_better"], "not_better"))
        self.assertEqual(self.reasons(), ["refused_before"])
        with self.providers("other-fake", "genuine"):
            self.assertIsNotNone(self.attempt(NOW + timedelta(days=16)))
        self.assertEqual(self.outcomes(), ["not_better", "downloaded"])

    def test_a_provider_without_an_answer_does_not_repeat_the_download_early(self):
        self.mark()
        for name in ("other-fake", "unlike"):
            with self.subTest(name), self.providers(name) as download, self.assertLogs(self.upgrades.LOG, "WARNING"):
                answer = download.side_effect

                def then_time_out(*args, provider_outcomes, excluded_providers, **kwargs):
                    if excluded_providers:
                        provider_outcomes.append({"provider": "p1", "outcome": "timed_out"})
                    return answer(*args, provider_outcomes=provider_outcomes, excluded_providers=excluded_providers, **kwargs)

                download.side_effect = then_time_out
                self.attempt(bypass_retry=True)
            self.assertNotIn("provider_failures", json.loads((self.review / "retry.json").read_text()))

    def test_other_audio_is_named_but_not_remembered(self):
        # The current copy can be the wrong recording. The right file must stay welcome once that is fixed.
        self.mark()
        with self.providers("unlike"), self.assertLogs(self.upgrades.LOG, "WARNING"):
            self.assertIsNone(self.attempt())
        self.assertEqual(self.outcomes(), ["different_audio"])
        self.assertEqual(self.rejected.rejected_digests(TRACK_ID), [])

    def test_a_lossy_copy_still_accepts_any_flac(self):
        lossy = self.media / "lossy.mp3"
        lossy.write_bytes(b"lossy")
        self.save_tracks(self.track(LOSSY_ID, lossy))
        with patch.object(self.upgrades, "indexed_lossy_paths", return_value={lossy}), self.providers("fake"):
            self.assertIsNotNone(self.attempt())

    def test_a_mislabeled_file_does_not_stop_other_upgrades(self):
        wrong = self.media / "wrong.flac"
        wrong.write_bytes(b"not a FLAC")
        lossy = self.media / "lossy.mp3"
        lossy.write_bytes(b"lossy")
        self.save_tracks(self.track(path=wrong), self.track(LOSSY_ID, lossy))
        with patch.object(self.upgrades, "indexed_lossy_paths", return_value={wrong, lossy}), self.providers("genuine"):
            with self.assertLogs(self.upgrades.LOG, "WARNING"):
                self.assertIsNone(self.attempt())
            self.assertIsNotNone(self.attempt())

    # Approval

    def library(self):
        exports = self.root / "exports"
        exports.mkdir()
        export = exports / "Example.m3u8"
        export.write_text(f"#EXTM3U\n{os.path.relpath(self.current, exports)}\n")
        self.save_tracks(self.track(), m3u_path=str(export))
        with closing(sqlite3.connect(self.root / "library.db")) as db, db:
            db.execute("CREATE TABLE items (id INTEGER PRIMARY KEY, path BLOB, format TEXT, length REAL, bitrate INTEGER, "
                       "bitdepth INTEGER, samplerate INTEGER, channels INTEGER, mtime REAL, title TEXT, artist TEXT)")
            db.execute("INSERT INTO items (id, path, format) VALUES (19, ?, 'FLAC')", (os.fsencode(self.current.name),))
        requests = self.root / "requests"
        requests.mkdir()
        apply = importlib.import_module("replacement_apply")
        self.enterContext(patch.multiple(apply, MEDIA_DIR=self.media, PLAYLIST_DIR=exports))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}))
        self.requests = requests
        return apply

    def approve(self, **options):
        review = importlib.import_module("upgrade_review")
        self.assertTrue(review.approve_lossless_upgrade(self.config, TRACK_ID, **options))

    def archived(self):
        return sorted((self.root / "trash" / "upgraded-lossy").rglob("*.flac"))

    def test_approval_replaces_the_flac_and_ends_the_mark(self):
        self.library()
        self.mark()
        before = self.current.read_bytes()
        with self.providers("genuine"):
            candidate = self.attempt().read_bytes()
        self.approve()
        self.assertTrue(self.upgrades.apply_queued_upgrade(self.config))
        self.assertEqual(self.current.read_bytes(), candidate)
        self.assertEqual([path.read_bytes() for path in self.archived()], [before])
        self.assertEqual(self.better.saved_marks(self.config), {})
        self.assertNotIn("applied_at", self.attempts()[0])
        self.upgrades.clean_applied_upgrades(self.config)
        self.assertEqual(self.candidates(), [])
        self.assertEqual(list(self.requests.glob("*.json")), [])
        archived_at = json.loads((self.review / "retry.json").read_text())["archived_at"]
        self.assertEqual((self.attempts()[0]["status"], self.attempts()[0]["applied_at"]), ("staged", archived_at))

    def test_an_interrupted_approval_finishes_later(self):
        apply = self.library()
        self.mark()
        before = self.current.read_bytes()
        with self.providers("genuine"):
            candidate = self.attempt().read_bytes()
        self.approve()
        [request] = self.requests.glob("approve-upgrade-*.json")
        original_write, original_record = apply.write_file, self.upgrades._write_json

        def full_disk(path, *args, **kwargs):
            if path == self.current:
                raise OSError("Interrupted")
            return original_write(path, *args, **kwargs)

        def no_record(path, value):
            if path.name == "retry.json":
                raise OSError("Interrupted")
            original_record(path, value)

        for target, name, fault, expected in (
            (apply, "write_file", full_disk, before), (self.upgrades, "_write_json", no_record, candidate),
        ):
            with self.subTest(name), patch.object(target, name, side_effect=fault), self.assertLogs(self.upgrades.LOG, "ERROR"):
                self.assertFalse(self.upgrades.apply_queued_upgrade(self.config))
            self.assertEqual(self.current.read_bytes(), expected)
            self.assertEqual([path.read_bytes() for path in self.archived()], [before])
            saved = json.loads(request.read_text())
            request.write_text(json.dumps({**saved, "apply_retry_at": NOW.isoformat()}))
        self.assertTrue(self.upgrades.apply_queued_upgrade(self.config))
        self.assertEqual(self.current.read_bytes(), candidate)
        self.assertEqual(self.better.saved_marks(self.config), {})

    def test_an_approved_review_applies_even_after_the_mark_ended(self):
        self.library()
        self.mark()
        with self.providers("genuine"):
            self.attempt()
        self.better.unmark(self.config, TRACK_ID)
        self.approve()
        self.assertTrue(self.upgrades.apply_queued_upgrade(self.config))

    def test_a_changed_copy_is_not_replaced(self):
        self.library()
        self.mark()
        with self.providers("genuine"):
            self.attempt()
        self.approve()
        shutil.copyfile(self.audio / "other-fake.flac", self.current)
        with self.assertLogs(self.upgrades.LOG, "ERROR"):
            self.assertFalse(self.upgrades.apply_queued_upgrade(self.config))
        self.assertEqual(self.current.read_bytes(), (self.audio / "other-fake.flac").read_bytes())
        self.assertEqual(self.archived(), [])

    def test_keep_looking_follows_the_new_file_and_keeps_both_archives(self):
        self.library()
        lossy = self.current.with_suffix(".mp3")
        shutil.copyfile(self.audio / "fake.mp3", lossy)
        self.current.unlink()
        export = self.root / "exports" / "Example.m3u8"
        export.write_text(f"#EXTM3U\n{os.path.relpath(lossy, export.parent)}\n")
        self.save_tracks(self.track(path=lossy), m3u_path=str(export))
        with closing(sqlite3.connect(self.root / "library.db")) as db, db:
            db.execute("UPDATE items SET path=?, format='MP3'", (os.fsencode(lossy.name),))
        with patch.object(self.upgrades, "indexed_lossy_paths", return_value={lossy}):
            with self.providers("other-fake"):
                self.attempt()
            self.approve(keep_looking=True)
            self.assertTrue(self.upgrades.apply_queued_upgrade(self.config))
        self.upgrades.clean_applied_upgrades(self.config)
        self.assertEqual(self.candidates(), [TRACK_ID])

        with self.providers("other-fake", "genuine"):
            self.assertIsNotNone(self.attempt())
        self.assertEqual(self.outcomes(), ["not_better", "downloaded"])
        self.approve()
        self.assertTrue(self.upgrades.apply_queued_upgrade(self.config))
        self.upgrades.clean_applied_upgrades(self.config)
        self.assertEqual(self.candidates(), [])

        orphans = importlib.import_module("orphan_status")
        with patch.multiple(orphans, TRASH_DIR=self.root / "trash", MEDIA_DIR=self.media, PLAYLIST_STATE_DIR=self.state.STATE_DIR):
            self.assertEqual({path.name for path in orphans.upgrade_archives({})}, {"track.mp3", "track.flac"})

    def test_the_monitor_never_writes_the_settings(self):
        # Its settings folder can be mounted read-only.
        self.library()
        self.mark()
        open_settings = self.better.open_settings

        def read_only(path, *, mode="ro"):
            if mode != "ro":
                raise OSError("Read-only file system")
            return open_settings(path, mode=mode)

        for keep_looking, name in ((True, "other-fake"), (False, "genuine")):
            with self.subTest(keep_looking=keep_looking):
                with (patch.object(self.better, "open_settings", side_effect=read_only), self.providers(name),
                      patch.object(self.upgrades, "require_better_copy")):
                    self.assertIsNotNone(self.attempt())
                self.approve(keep_looking=keep_looking)
                with patch.object(self.better, "open_settings", side_effect=read_only):
                    self.assertTrue(self.upgrades.apply_queued_upgrade(self.config))
                    self.upgrades.clean_applied_upgrades(self.config)
                self.assertEqual(self.candidates(), [TRACK_ID] if keep_looking else [])

    def test_an_approval_that_cannot_save_the_mark_is_not_queued(self):
        review = importlib.import_module("upgrade_review")
        self.library()
        self.mark()
        with self.providers("genuine"):
            self.attempt()
        for keep_looking, name in ((True, "mark"), (False, "unmark")):
            with self.subTest(name), patch.object(self.better, name, side_effect=OSError("Locked")), self.assertRaises(OSError):
                review.approve_lossless_upgrade(self.config, TRACK_ID, keep_looking=keep_looking)
            self.assertEqual(list(self.requests.glob("*.json")), [])
        self.assertEqual(list(self.better.saved_marks(self.config)), [TRACK_ID])

    def test_an_approval_stays_in_the_queue_until_it_is_applied(self):
        self.library()
        self.mark()
        with self.providers("genuine"):
            self.attempt()
        self.approve()
        self.upgrades.publish_upgrade_queue(self.config, automatic_enabled=True)
        [row] = json.loads((self.state.STATE_DIR / ".audio-upgrade-queue.json").read_text())["tracks"]
        self.assertEqual(row["status"], "staged")
        unrelated = self.track("3" * 22, self.media / "other.flac")
        shutil.copyfile(self.audio / "genuine.flac", self.media / "other.flac")
        self.state.save_playlist_state("example", {**self.state.load_playlist_state("example"), "resolved": [self.track(), unrelated]})
        damaged = self.state_root / "lossless-upgrades" / ("3" * 22)
        damaged.mkdir()
        (damaged / "retry.json").write_text("{")
        self.assertTrue(self.upgrades.apply_queued_upgrade(self.config))
        self.upgrades.publish_upgrade_queue(self.config, automatic_enabled=True)
        self.assertEqual(json.loads((self.state.STATE_DIR / ".audio-upgrade-queue.json").read_text())["tracks"], [])

    def test_new_tags_during_a_review_do_not_block_the_approval(self):
        self.library()
        self.mark()
        with self.providers("genuine"):
            candidate = self.attempt().read_bytes()
        tags = FLAC(self.current)
        tags["genre"] = ["Pop"]
        tags.save()
        tagged = self.current.read_bytes()
        self.approve()
        self.assertTrue(self.upgrades.apply_queued_upgrade(self.config))
        self.assertEqual(self.current.read_bytes(), candidate)
        self.assertEqual([path.read_bytes() for path in self.archived()], [tagged])

    def test_keep_looking_needs_the_settings_database(self):
        review = importlib.import_module("upgrade_review")
        with self.assertRaisesRegex(ValueError, "settings database"):
            review.approve_lossless_upgrade(self.yaml, TRACK_ID, keep_looking=True)

    # Soulseek

    def soulseek(self, *names):
        self.fake = self.enterContext(FakeSlskd(self.root))
        self.enterContext(patch.dict(os.environ, self.fake.environment()))
        self.steps, self.queue = importlib.import_module("soulseek_upgrades"), importlib.import_module("soulseek_queue")
        self.enterContext(patch.object(self.steps, "_outage", False))
        self.now = NOW
        for module in ("failure_backoff", "soulseek_queue", "soulseek_upgrades", "lossless_upgrades"):
            self.enterContext(patch.object(importlib.import_module(module), "now_utc", side_effect=lambda: self.now))
        self.files = [(self.audio / f"{name}.flac").read_bytes() for name in names]
        self.fake.responses = [{"username": f"peer-{number}", "queueLength": number, "files": [{
            "filename": f"Music\\Artist\\{number}\\Track.flac", "size": len(data), "length": 15,
            "sampleRate": 44100, "bitDepth": 16}]} for number, data in enumerate(self.files)]
        copy_id = importlib.import_module("track_replacements").library_copy_id
        self.assertTrue(self.queue.add(TRACK_ID, copy_id(self.current), timedelta(days=7)))

    def step(self):
        self.now += timedelta(seconds=15)
        return self.steps.step(self.config, automatic_upgrades=True)

    def test_soulseek_passes_over_a_file_that_is_not_better(self):
        self.mark()
        self.soulseek("other-fake", "unlike", "genuine")
        self.step()
        self.step()
        for data in self.files:
            self.fake.deliver(data)
            self.step()
        self.assertEqual([row["outcome"] for row in json.loads((self.review / "retry.json").read_text())["providers"]],
                         ["not_better", "different_audio", "downloaded"])
        self.assertEqual([row.get("reason") for row in json.loads((self.review / "retry.json").read_text())["providers"]],
                         ["transcode", None, None])
        self.assertEqual(len(self.rejected.rejected_sources(TRACK_ID)), 2)
        self.assertEqual(len(self.rejected.rejected_digests(TRACK_ID)), 1)

    def test_soulseek_passes_over_a_file_that_its_owner_tagged_as_vinyl(self):
        self.mark()
        self.soulseek("genuine")
        self.files = [self.tagged("genuine", MEDIA="Vinyl").read_bytes()]
        self.fake.responses[0]["files"][0]["size"] = len(self.files[0])
        self.step()
        self.step()
        self.fake.deliver(self.files[0])
        self.step()
        self.assertFalse((self.review / "candidate.flac").exists())
        self.assertEqual(self.queue.load()["job"], None)

    def test_soulseek_measures_before_it_takes_the_library_lock(self):
        self.mark()
        self.soulseek("genuine")
        self.step()
        self.step()
        self.fake.deliver(self.files[0])
        measured = []
        compare = self.better.compare_copy

        def outside_the_lock(*paths, **options):
            with self.state.reconciliation_lock():
                measured.append(True)
            return compare(*paths, **options)

        with patch.object(self.better, "compare_copy", side_effect=outside_the_lock):
            self.step()
        self.assertEqual(measured, [True])
        self.assertTrue((self.review / "candidate.flac").is_file())


if __name__ == "__main__":
    unittest.main()
