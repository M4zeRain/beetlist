import json
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stub_downloader import SILENCE_FLAC, SILENCE_OPUS


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import audio_check_worker as worker
import state_store
import track_replacements


UPGRADE, FALLBACK, REPLACEMENT = "1" * 22, "2" * 22, "3" * 22
MEASURED = {"codec": "FLAC", "cutoff_hz": 19000, "vinyl_tag": None, "rumble_db": None}


class AudioCheckWorkerTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state = root / "state"
        media = root / "media"
        requests = root / "requests"
        for folder in (media, requests):
            folder.mkdir()
        self.config = root / "playlists.yaml"
        self.config.write_text("playlists:\n  - {name: Example, playlist_id: example}\n")
        self.enterContext(patch.object(state_store, "STATE_DIR", self.state / "playlists"))
        self.enterContext(patch.multiple(track_replacements, STATE_ROOT=self.state, MEDIA_DIR=media))
        self.enterContext(patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}))
        self.measure = self.enterContext(patch.object(worker, "measure", side_effect=self.fake_measure))
        self.enterContext(patch.object(worker, "fingerprint", return_value=[1] * 100))

        self.originals = {UPGRADE: media / "upgrade.opus", REPLACEMENT: media / "replacement.flac"}
        self.originals[UPGRADE].write_bytes(SILENCE_OPUS)
        self.originals[REPLACEMENT].write_bytes(SILENCE_FLAC)
        track = {"title": "Track", "artists": ["Artist"], "duration_ms": 60}
        state_store.save_playlist_state("example", {
            "resolved": [{**track, "spotify_track_id": key, "path": str(path)} for key, path in self.originals.items()],
            "missing": [{**track, "spotify_track_id": FALLBACK}],
        })
        copy_id = track_replacements.library_copy_id(self.originals[REPLACEMENT])
        self.candidates = {
            f"upgrade:{UPGRADE}": self.state / "lossless-upgrades" / UPGRADE / "candidate.flac",
            f"fallback:{FALLBACK}": self.state / "fallback-reviews" / FALLBACK / "candidate.opus",
            f"replacement:{REPLACEMENT}:{copy_id}":
                self.state / "track-replacements" / copy_id / REPLACEMENT / "candidate.flac",
        }
        for path in self.candidates.values():
            path.parent.mkdir(parents=True)
            path.write_bytes(SILENCE_FLAC if path.suffix == ".flac" else SILENCE_OPUS)
        upgrade, fallback, replacement = self.candidates.values()
        upgrade.with_name("retry.json").write_text(json.dumps({
            "status": "staged", "spotify_track_id": UPGRADE, "candidate": upgrade.name,
            "current_path": str(self.originals[UPGRADE]),
        }))
        fallback.with_name("record.json").write_text(json.dumps({"sha256": "0" * 64}))
        self.request = requests / f"replacement-{copy_id}.json"
        self.request.write_text(json.dumps({
            "track_id": REPLACEMENT, "status": "staged", "review_file": replacement.relative_to(self.state).as_posix(),
        }))
        self.root = self.state / "audio-checks"
        self.enterContext(patch.dict(worker.postponed, clear=True))

    @staticmethod
    def fake_measure(_path, spectrum, **_options):
        spectrum.write_bytes(b"\x89PNG")
        return dict(MEASURED)

    def check_all(self):
        checked = 0
        while worker.check_next(self.config):
            checked += 1
            self.assertLess(checked, 10)
        return checked

    def folder(self, review_id):
        return self.root / worker.review_key(review_id)

    def test_checks_each_review_once_and_saves_a_playable_current_copy(self):
        self.assertEqual({review.id for review in worker.staged_reviews(self.config)}, set(self.candidates))
        self.assertEqual(self.check_all(), 3)
        self.assertEqual(self.measure.call_count, 5)
        self.assertFalse(worker.check_next(self.config))
        for review_id, candidate in self.candidates.items():
            with self.subTest(review_id):
                result = worker.load_result(review_id, candidate)
                self.assertEqual(result["candidate"], MEASURED)
                if candidate.suffix == ".flac":
                    self.assertEqual(result["warnings"][0]["code"], "transcode")
                names = {path.name for path in self.folder(review_id).iterdir()}
                original = self.originals.get(review_id.split(":")[1])
                if original is None:
                    self.assertEqual(names, {"result.json", "candidate.png"})
                    self.assertIsNone(result["current"])
                    self.assertIsNone(result["similarity"])
                else:
                    copy = f"current{original.suffix}"
                    self.assertEqual(names, {"result.json", "candidate.png", "current.png", copy})
                    self.assertEqual((self.folder(review_id) / copy).read_bytes(), original.read_bytes())
                    self.assertEqual(result["similarity"], 1.0)

    def test_a_release_format_counts_only_for_soulseek_reviews(self):
        record = self.candidates[f"upgrade:{UPGRADE}"].with_name("retry.json")
        saved = json.loads(record.read_text())
        for providers, expected in (
            ([{"provider": "ext:qobuz-web", "outcome": "not_found"}, {"provider": "slskd", "outcome": "downloaded"}], True),
            ([{"provider": "slskd", "outcome": "timed_out"}, {"provider": "ext:deezer", "outcome": "downloaded"}], False),
            (None, False),
        ):
            with self.subTest(providers):
                record.write_text(json.dumps({**saved, "providers": providers}))
                [review] = [row for row in worker.staged_reviews(self.config) if row.id.startswith("upgrade:")]
                self.measure.reset_mock()
                worker.check_review(review, worker.current_signatures(review))
                self.assertEqual(self.measure.call_args_list[0].kwargs, {"release_format": expected})

    def test_changed_candidate_is_checked_again(self):
        self.check_all()
        review_id, candidate = next(iter(self.candidates.items()))
        candidate.write_bytes(SILENCE_FLAC + b"changed")
        self.assertIsNone(worker.load_result(review_id, candidate))
        self.assertEqual(self.check_all(), 1)
        self.assertIsNotNone(worker.load_result(review_id, candidate))
        self.originals[UPGRADE].write_bytes(SILENCE_OPUS + b"changed")
        self.assertEqual(self.check_all(), 1)

    def test_candidate_removed_during_analysis_is_discarded(self):
        def vanish(path, spectrum, **_options):
            path.unlink()
            raise subprocess.CalledProcessError(1, "ffmpeg")

        review_id, candidate = next(iter(self.candidates.items()))
        self.measure.side_effect = vanish
        with self.assertNoLogs(worker.LOG, "WARNING"):
            self.assertTrue(worker.check_next(self.config))
        self.assertFalse(candidate.exists())
        self.assertEqual(list(self.root.iterdir()), [])

    def test_failure_is_saved_and_the_next_review_is_checked(self):
        self.measure.side_effect = subprocess.TimeoutExpired("ffmpeg", 120)
        with self.assertLogs(worker.LOG, "WARNING"):
            self.assertTrue(worker.check_next(self.config))
        self.measure.side_effect = self.fake_measure
        self.assertEqual(self.check_all(), 2)
        failed = [worker.load_result(*item) for item in self.candidates.items()]
        self.assertEqual([result.get("error", False) for result in failed].count(True), 1)

    def test_result_that_cannot_be_saved_waits_and_does_not_block_other_reviews(self):
        blocked = next(iter(self.candidates))
        self.candidates[blocked].write_bytes(SILENCE_FLAC + b"a different size")
        save = worker._write_json

        def full_disk(path, data):
            if data["candidate_signature"] == worker.signature(self.candidates[blocked]):
                raise OSError("No space left on device")
            save(path, data)

        with patch.object(worker, "_write_json", side_effect=full_disk), self.assertLogs(worker.LOG, "ERROR") as logs:
            self.assertEqual(self.check_all(), 3)
        self.assertEqual(len(logs.output), 1)
        self.assertEqual([worker.load_result(*item) is not None for item in self.candidates.items()], [False, True, True])
        with patch.object(worker.time, "monotonic", return_value=worker.time.monotonic() + worker.SAVE_RETRY + 1):
            self.assertEqual(self.check_all(), 1)
        self.assertIsNotNone(worker.load_result(blocked, self.candidates[blocked]))

    def test_results_are_removed_when_the_review_is_gone(self):
        self.check_all()
        unrelated = self.root / "notes"
        unrelated.mkdir()
        leftover = self.root / ".pending-crashed"
        leftover.mkdir()
        self.request.unlink()
        self.assertFalse(worker.check_next(self.config))
        kept = {worker.review_key(review_id) for review_id in list(self.candidates)[:2]}
        self.assertEqual({path.name for path in self.root.iterdir()}, kept | {"notes"})

    def test_missing_ffmpeg_does_not_stop_the_monitor(self):
        with patch.object(worker.shutil, "which", return_value=None), self.assertLogs(worker.LOG, "WARNING") as logs:
            self.assertIsNone(worker.start(self.config))
        self.assertEqual(len(logs.output), 1)

    def test_the_folder_for_the_dashboard_exists_from_the_start(self):
        with patch.object(worker.shutil, "which", return_value="/usr/bin/ffmpeg"), patch.object(worker, "run"):
            worker.start(self.config).join()
            self.assertTrue(self.root.is_dir())
            self.root.rmdir()
            self.root.write_text("not a folder")
            with self.assertLogs(worker.LOG, "WARNING"):
                worker.start(self.config).join()

    def test_one_unreadable_review_does_not_hide_the_others(self):
        folder = self.state / "fallback-reviews" / FALLBACK
        (folder / "record.json").unlink()
        (folder / "record.json").symlink_to(self.config)
        self.assertEqual(len(list(worker.staged_reviews(self.config))), 2)


if __name__ == "__main__":
    unittest.main()
