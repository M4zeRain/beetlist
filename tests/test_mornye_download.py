from base64 import b64decode
import json
import os
import subprocess
import sys
import time
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stub_downloader import SILENCE_FLAC


ROOT = Path(__file__).resolve().parents[1]
TRACK_ID = "2vpkLvyod4DAhOe57yWmmb"
COVER = b64decode("iVBORw0KGgoAAAANSUhEUgAAAAQAAAAECAIAAAAmkwkpAAAAEElEQVR4nGP8z4AATAxEcQAz0QEHOoQ+uAAAAABJRU5ErkJggg==")

MORNYE_FIXTURE = """
import json
import os
import sys
import time
from pathlib import Path


if sys.argv[1:] == ["--help"]:
    print("--service --quality --no-fallback --json" + (" --timeout" if os.environ["MORNYE_FIXTURE_SCENARIO"] != "other-version" else ""))
    sys.exit()
url, destination, *flags = sys.argv[1:]
scenario = os.environ["MORNYE_FIXTURE_SCENARIO"]
Path(os.environ.get("MORNYE_FIXTURE_LOG") or os.devnull).open("a").write(" ".join(flags) + "\\n")
if scenario == "three-providers":
    assert flags[:4] == ["--service", "ext:qobuz-web", "ext:deezer", "ext:amazon"]
elif scenario.startswith("fallback-"):
    assert flags == [
        "--service", "ext:tidal-web", "ext:qobuz-web", "ext:deezer", "ext:amazon",
        "--quality", "LOSSLESS", "--no-fallback", "--json", "--timeout", "90",
    ]
else:
    assert flags == ["--service", "ext:qobuz-web", "--quality", "LOSSLESS", "--no-fallback", "--json"]
staging = Path(destination)
audio = staging / "track.flac"
audio.write_bytes({audio_bytes!r})
audio.with_suffix(".lrc").write_text("lyrics", encoding="utf-8")
(staging / "extra.flac").write_bytes({audio_bytes!r})
if scenario in ("separate-cover", "embedded-and-separate", "back-and-separate", "untyped-and-separate"):
    (staging / "Cover.PNG").write_bytes({cover_bytes!r})
    if scenario != "separate-cover":
        from mutagen.flac import FLAC, Picture
        tagged = FLAC(audio)
        picture = Picture()
        picture.type = {{"embedded-and-separate": 3, "back-and-separate": 4, "untyped-and-separate": 0}}[scenario]
        picture.mime = "image/png"
        picture.data = {cover_bytes!r}
        tagged.add_picture(picture)
        tagged.save()
elif scenario == "ambiguous-cover":
    (staging / "Cover.PNG").write_bytes({cover_bytes!r})
    (staging / "track.png").write_bytes({cover_bytes!r})
elif scenario == "corrupt-cover":
    (staging / "Cover.PNG").write_bytes({cover_bytes!r}[:34])
elif scenario == "symlink-cover":
    (staging / "unrelated.png").write_bytes({cover_bytes!r})
    (staging / "cover.png").symlink_to(staging / "unrelated.png")

if scenario == "progress":
    print("Download starting: fixture", file=sys.stderr, flush=True)
    time.sleep(0.25)
    print("⬇  fixture  ·  25%  ·  1.0 MB / 4.0 MB", file=sys.stderr, flush=True)
    release = staging.parent / ".fixture-release"
    deadline = time.monotonic() + 5
    while not release.exists() and time.monotonic() < deadline:
        time.sleep(0.01)
    assert release.exists(), "progress was not observed before the download finished"
track = {{
    "id": url.rsplit("/", 1)[-1],
    "status": "downloaded",
    "provider": "ext:amazon" if scenario.startswith("fallback-") else "ext:qobuz-web",
    "file_path": str(audio),
}}
if scenario == "skipped":
    track["status"] = "skipped"
elif scenario == "provider-failed":
    track.update(status="failed", error="HTTP 404 Not Found")
elif scenario == "wrong-id":
    track["id"] = "another-track"
elif scenario == "wrong-provider":
    track["provider"] = "ext:other"
elif scenario == "outside":
    track["file_path"] = str(staging.parent.parent / "existing.flac")

tracks = [track]
if scenario.startswith("fallback-"):
    tracks = [
        {{"id": track["id"], "status": "failed", "provider": provider, "error": "Provider failed"}}
        for provider in ("ext:tidal-web", "ext:qobuz-web", "ext:deezer")
    ] + tracks
    if scenario == "fallback-other-id":
        tracks[0]["id"] = "another-track"
    elif scenario == "fallback-all-failed":
        tracks[0]["error"] = "Not found on tidal"
        tracks[1]["error"] = "Track not available"
        tracks[2]["error"] = "HTTP 503 for https://provider.example/download?secret=private"
        track.update(status="failed", error="verification paused after a failed attempt — next try in 5 min")
    elif scenario == "fallback-cooldown":
        print("INFO [circuit] Skipping ext:tidal-web: failing, retried in 240 s", file=sys.stderr)
        print("INFO [circuit] Skipping ext:qobuz-web: failing, retried in 30 s", file=sys.stderr)
        print("INFO [circuit] Skipping ext:unconfigured: failing, retried in 12 s", file=sys.stderr)
        tracks = tracks[1:]
        tracks.pop(1)
        track.update(status="failed", error="verification paused after a failed attempt — next try in 5 min")
    elif scenario == "fallback-verification":
        # One verification session serves every provider. The provider whose check fails gets no result.
        paused = "verification paused after a failed attempt — next try in 5 min"
        print("INFO: [ext:tidal-web] Trying: Artist — Track", file=sys.stderr)
        print("WARNING: [signed_session:zarz-v2] Turnstile automatico fallito dopo 82.4s (TimeoutError: Turnstile token "
              "not obtained after 3 attempts (10s each)) — no new verification for 5 min", file=sys.stderr)
        for provider in ("ext:qobuz-web", "ext:deezer", "ext:amazon"):
            print(f"INFO: [{{provider}}] Trying: Artist — Track", file=sys.stderr)
        track.update(status="failed", error=paused)
        tracks[1]["error"] = tracks[2]["error"] = paused
        tracks.pop(0)
    elif scenario in ("fallback-timeout", "fallback-stopped"):
        for provider in ("ext:tidal-web", "ext:qobuz-web", "ext:deezer", "ext:amazon"):
            print(f"INFO: [{{provider}}] Trying: Artist — Track", file=sys.stderr, flush=True)
            if scenario == "fallback-stopped" and provider == "ext:deezer":
                time.sleep(30)
        # Mornye puts this notice in front of its report, and leaves out a provider that it stopped itself.
        print("\\n  ⏱  Timeout reached for 'Track' on ext:qobuz-web — trying next provider.")
        tracks[0]["error"] = "Not found on tidal"
        tracks[1]["error"] = "Download failed on qobuz-web: Provider timed out after 90s"
        tracks[2]["error"] = "HTTP 403 Forbidden"
        tracks.pop()
    elif scenario == "fallback-two-downloads":
        tracks[0].update(status="downloaded", file_path=str(staging / "extra.flac"))

if scenario == "cooldown-no-report":
    print("INFO [circuit] Skipping ext:qobuz-web: failing, retried in 65 s", file=sys.stderr)
if scenario in ("invalid-json", "cooldown-no-report"):
    print("Download completed!")
else:
    print(json.dumps({{"schema_version": 1, "tracks": tracks}}, indent=2))

sys.exit(1 if scenario in ("nonzero", "provider-failed", "fallback-all-failed", "fallback-cooldown") else 0)
"""


class MornyeDownloadTests(unittest.TestCase):
    def test_records_verification_failure_and_pause_as_different_outcomes(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            from mornye_download import save_provider_outcomes
            from provider_outcomes import OUTCOMES_FILENAME

        providers = ["ext:tidal-web", "ext:qobuz-web"]
        save_provider_outcomes([
            {"provider": providers[0], "status": "failed", "error": "Provider verification failed"},
            {"provider": providers[1], "status": "failed", "error": "verification paused after a failed attempt"},
        ], providers, self.staging)
        self.assertEqual(json.loads((self.staging / OUTCOMES_FILENAME).read_text()), [
            {"provider": providers[0], "outcome": "verification_failed"},
            {"provider": providers[1], "outcome": "verification_paused"},
        ])

    def test_records_verification_waits_reported_in_hours(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            from mornye_download import save_provider_outcomes
            from provider_outcomes import OUTCOMES_FILENAME

        for wait, seconds in (("45 s", 45), ("15 min", 900), ("2 h 15 min", 8100), ("4 h 00 min", 14400), ("3 h", 10800)):
            with self.subTest(wait=wait):
                save_provider_outcomes([{
                    "provider": "ext:amazon", "status": "failed",
                    "error": f"verification paused after a failed attempt \u2014 next try in {wait}",
                }], ["ext:amazon"], self.staging)
                self.assertEqual(json.loads((self.staging / OUTCOMES_FILENAME).read_text()), [
                    {"provider": "ext:amazon", "outcome": "verification_paused", "cooldown_seconds": seconds},
                ])

    def setUp(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import spotiflac_download
            import state_store

        self.downloader = spotiflac_download
        root = Path(self.enterContext(TemporaryDirectory()))
        # A pause saved by one test must not reach the next.
        self.enterContext(patch.object(state_store, "STATE_DIR", root / "state"))
        self.staging = root / "staging"
        self.staging.mkdir()
        self.existing = self.staging / "existing.flac"
        self.existing.write_bytes(SILENCE_FLAC)

        fixture = root / "mornye"
        fixture.write_text(
            "#!/usr/bin/env python3\n" + MORNYE_FIXTURE.format(audio_bytes=SILENCE_FLAC, cover_bytes=COVER),
            encoding="utf-8",
        )
        fixture.chmod(0o755)
        self.enterContext(patch.object(self.downloader, "HOST_DOWNLOAD_DIR", self.staging))
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_DOWNLOADER_EXECUTABLE": str(ROOT / "app" / "mornye_download.py"),
            "BEETLIST_MORNYE_EXECUTABLE": str(fixture),
            "BEETLIST_MORNYE_PROVIDERS": "ext:qobuz-web",
        }))

    def test_promotes_only_reported_audio_and_lyrics_through_beetlist_hook(self):
        with patch.dict(os.environ, {"MORNYE_FIXTURE_SCENARIO": "downloaded"}):
            [audio] = self.downloader.download_track(TRACK_ID, duration_ms=50)

        self.assertEqual(audio.read_bytes(), SILENCE_FLAC)
        lyrics = audio.with_suffix(".lrc")
        self.assertEqual(lyrics.read_text(encoding="utf-8"), "lyrics")
        self.assertEqual(self.downloader.list_run_files(), {self.existing, audio, lyrics})

    def test_embeds_one_valid_separate_cover_and_reports_it(self):
        from mediafile import ImageType, MediaFile

        with patch.dict(os.environ, {"MORNYE_FIXTURE_SCENARIO": "separate-cover"}):
            outcomes = []
            [audio] = self.downloader.download_track(TRACK_ID, duration_ms=50, provider_outcomes=outcomes)

        [image] = MediaFile(audio).images
        self.assertEqual((image.type, image.data), (ImageType.front, COVER))
        self.assertEqual(outcomes, [{"provider": "ext:qobuz-web", "outcome": "downloaded",
                                     "embedded_artwork": "none", "cover_file_embedded": True}])
        self.assertEqual(self.downloader.list_run_files(), {self.existing, audio, audio.with_suffix(".lrc")})

    def test_preserves_an_existing_embedded_cover(self):
        with patch.dict(os.environ, {"MORNYE_FIXTURE_SCENARIO": "embedded-and-separate"}):
            outcomes = []
            [audio] = self.downloader.download_track(TRACK_ID, duration_ms=50, provider_outcomes=outcomes)
        self.assertEqual(self.downloader.embedded_artwork(audio), "front")
        self.assertEqual(outcomes, [{"provider": "ext:qobuz-web", "outcome": "downloaded", "embedded_artwork": "front"}])

    def test_separate_front_cover_preserves_back_cover_and_leaves_untyped_artwork_alone(self):
        from mediafile import ImageType, MediaFile

        for scenario, expected, cover_added in (
            ("back-and-separate", [ImageType.front, ImageType.back], True),
            ("untyped-and-separate", [ImageType.other], False),
        ):
            with self.subTest(scenario=scenario), patch.dict(os.environ, {"MORNYE_FIXTURE_SCENARIO": scenario}):
                outcomes = []
                [audio] = self.downloader.download_track(TRACK_ID, duration_ms=50, provider_outcomes=outcomes)
                images = MediaFile(audio).images
                self.assertEqual([(image.type, image.data) for image in images], [(kind, COVER) for kind in expected])
                self.assertEqual(outcomes[0]["embedded_artwork"], "other")
                self.assertEqual(outcomes[0].get("cover_file_embedded", False), cover_added)

    def test_unusable_separate_covers_do_not_block_audio(self):
        for scenario in ("ambiguous-cover", "corrupt-cover", "symlink-cover"):
            with self.subTest(scenario=scenario), patch.dict(os.environ, {"MORNYE_FIXTURE_SCENARIO": scenario}):
                outcomes = []
                [audio] = self.downloader.download_track(TRACK_ID, duration_ms=50, provider_outcomes=outcomes)
                self.assertEqual(audio.read_bytes(), SILENCE_FLAC)
                self.assertEqual(outcomes, [{"provider": "ext:qobuz-web", "outcome": "downloaded", "embedded_artwork": "none"}])

    def test_passes_the_provider_order_and_accepts_a_later_provider(self):
        with patch.dict(os.environ, {
            "BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web ext:deezer ext:amazon",
            "MORNYE_FIXTURE_SCENARIO": "fallback-amazon",
        }):
            [audio] = self.downloader.download_track(TRACK_ID)
        self.assertEqual(audio.read_bytes(), SILENCE_FLAC)

    def test_the_whole_provider_order_is_remembered_even_when_a_run_leaves_some_out(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import state_store

        order = ["ext:tidal-web", "ext:qobuz-web", "ext:deezer", "ext:amazon"]
        with TemporaryDirectory() as state, patch.object(state_store, "STATE_DIR", Path(state)), patch.dict(os.environ, {
            "BEETLIST_MORNYE_PROVIDERS": " ".join(order), "MORNYE_FIXTURE_SCENARIO": "downloaded",
        }):
            for excluded in (["ext:qobuz-web"], order):
                with self.subTest(excluded):
                    try:
                        self.downloader.download_track(TRACK_ID, excluded_providers=excluded)
                    except (RuntimeError, subprocess.SubprocessError):
                        pass
                    saved = Path(state) / ".download-sources.json"
                    self.assertEqual(json.loads(saved.read_text())["providers"], order)
                    saved.unlink()

    def test_preserves_reported_cooldown_when_no_valid_json_result_is_available(self):
        with patch.dict(os.environ, {"MORNYE_FIXTURE_SCENARIO": "cooldown-no-report"}):
            outcomes = []
            with self.assertRaisesRegex(RuntimeError, "did not return valid JSON"):
                self.downloader.download_track(TRACK_ID, provider_outcomes=outcomes)
        self.assertEqual(outcomes, [{"provider": "ext:qobuz-web", "outcome": "provider_cooldown", "cooldown_seconds": 65}])
        self.assertEqual(list(self.staging.iterdir()), [self.existing])

    def test_keeps_every_result_when_a_provider_times_out(self):
        with patch.dict(os.environ, {
            "BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web ext:deezer ext:amazon",
            "MORNYE_FIXTURE_SCENARIO": "fallback-timeout",
        }):
            outcomes = []
            with self.assertRaisesRegex(RuntimeError, "HTTP 403 Forbidden"):
                self.downloader.download_track(TRACK_ID, provider_outcomes=outcomes)
        self.assertEqual(outcomes, [
            {"provider": "ext:tidal-web", "outcome": "not_found"},
            {"provider": "ext:qobuz-web", "outcome": "timed_out"},
            {"provider": "ext:deezer", "outcome": "http_error", "http_status": 403},
            {"provider": "ext:amazon", "outcome": "timed_out"},
        ])

    def test_a_failed_verification_pauses_the_provider_that_ran_it(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import provider_cooldowns

        providers = ["ext:tidal-web", "ext:qobuz-web", "ext:deezer", "ext:amazon"]
        with patch.dict(os.environ, {
            "BEETLIST_MORNYE_PROVIDERS": " ".join(providers), "MORNYE_FIXTURE_SCENARIO": "fallback-verification",
        }):
            outcomes = []
            with self.assertRaisesRegex(RuntimeError, "verification paused"):
                self.downloader.download_track(TRACK_ID, provider_outcomes=outcomes)
        self.assertEqual(outcomes, [{
            "provider": provider, "outcome": "verification_paused" if index else "verification_failed", "cooldown_seconds": 300,
        } for index, provider in enumerate(providers)])
        self.assertTrue(provider_cooldowns.every_provider_paused(outcomes))
        self.assertEqual(sorted(provider_cooldowns.load_cooldowns()), sorted(providers))
        self.assertIsNotNone(provider_cooldowns.all_paused_until())

    def test_reports_the_provider_that_was_running_when_the_download_was_stopped(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import mornye_download

        with patch.dict(os.environ, {
            "BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web ext:deezer ext:amazon",
            "MORNYE_FIXTURE_SCENARIO": "fallback-stopped",
        }), patch.object(mornye_download, "DOWNLOAD_LIMIT", 2):
            with self.assertRaisesRegex(RuntimeError, "stopped after"):
                mornye_download.download(f"https://open.spotify.com/track/{TRACK_ID}", self.staging)
        self.assertEqual(json.loads((self.staging / mornye_download.OUTCOMES_FILENAME).read_text()),
                         [{"provider": "ext:deezer", "outcome": "timed_out"}])

    def stage_report(self, providers, **options):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import mornye_download

        path = self.staging / mornye_download.PROGRESS_FILENAME
        report = mornye_download.StageReport(path, providers, **options)
        return report, lambda: json.loads(path.read_text())

    def test_stage_follows_mornye_output(self):
        started = time.time()
        report, saved = self.stage_report(
            ["ext:qobuz-web", "ext:deezer", "ext:amazon"], paused={"ext:tidal-web": 600},
        )
        skipped = {"provider": "ext:tidal-web", "outcome": "provider_cooldown", "cooldown_seconds": 600}
        first = saved()
        self.assertEqual((first["stage"], first["count"], first["results"]), ("starting", 3, [skipped]))
        self.assertNotIn("provider", first)
        self.assertAlmostEqual(first["limit_ends_at"], started + 480, delta=5)

        report.read("INFO: [ext:qobuz-web] Trying: Artist \u2014 Track\n")
        checking = saved()
        self.assertEqual((checking["stage"], checking["provider"], checking["position"], checking["count"]),
                         ("checking", "ext:qobuz-web", 1, 3))
        report.read("INFO: [ext:qobuz-web] Download starting: 'Track' \u2014 Artist \u00b7 quality=LOSSLESS\n")
        self.assertEqual(saved()["stage"], "downloading")
        self.assertNotIn("bytes_downloaded", saved())
        report.read("\u2b07  Track  \u00b7  25%  \u00b7  1.0 MB / 4.0 MB\r")
        self.assertEqual((saved()["bytes_downloaded"], saved()["total_bytes"]), (1_000_000, 4_000_000))
        report.read("  \u2717  [#1] ext:qobuz-web  \u00b7  HTTP 403 Forbidden\n")
        refused = {"provider": "ext:qobuz-web", "outcome": "http_error", "http_status": 403}
        self.assertEqual(saved()["results"], [skipped, refused])

        # Mornye prints no result for a provider that it stopped for taking too long.
        report.read("INFO: [ext:deezer] Trying: Artist \u2014 Track\n")
        self.assertEqual((saved()["stage"], saved()["position"]), ("checking", 2))
        self.assertNotIn("bytes_downloaded", saved())
        report.read("INFO: [ext:amazon] Trying: Artist \u2014 Track\n")
        self.assertEqual(saved()["results"], [skipped, refused, {"provider": "ext:deezer", "outcome": "timed_out"}])

        before = saved()
        report.read("INFO: [ext:other] Trying: Artist \u2014 Track\n")
        report.read("  \u2717  [#1] ext:other  \u00b7  Not found\n")
        self.assertEqual(saved(), before)

    def test_a_provider_that_mornye_skips_is_listed_as_paused(self):
        report, saved = self.stage_report(["ext:tidal-web", "ext:deezer"])
        report.read("INFO [circuit] Skipping ext:tidal-web: failing, retried in 240 s\n")
        report.read("INFO [circuit] Skipping ext:other: failing, retried in 240 s\n")
        self.assertEqual(saved()["results"], [
            {"provider": "ext:tidal-web", "outcome": "provider_cooldown", "cooldown_seconds": 240}])

    def test_a_failed_verification_is_shown_with_its_pause(self):
        report, saved = self.stage_report(["ext:tidal-web", "ext:qobuz-web", "ext:deezer"])
        failed = "WARNING: [signed_session:zarz-v2] Turnstile automatico fallito dopo 80s (X: y) \u2014 no new verification for "
        report.read("INFO: [ext:tidal-web] Trying: Artist \u2014 Track\n")
        report.read(failed + "1 h 05 min\n")
        tidal = {"provider": "ext:tidal-web", "outcome": "verification_failed", "cooldown_seconds": 3900}
        self.assertEqual(saved()["results"], [tidal])
        report.read("INFO: [ext:qobuz-web] Trying: Artist \u2014 Track\n")
        report.read(failed + "15 min\n")
        # The provider's own answer says more than the verification did.
        report.read("  \u2717  [#1] ext:qobuz-web  \u00b7  Track not available: HTTP 403 for https://provider.example\n")
        self.assertEqual(saved()["results"], [tidal, {"provider": "ext:qobuz-web", "outcome": "http_error", "http_status": 403}])
        report.read("INFO: [ext:deezer] Trying: Artist \u2014 Track\n")
        report.read(failed + "15 min\n")
        report.read("  \u2717  [#1] ext:deezer  \u00b7  TimeoutError: Turnstile token not obtained\n")
        self.assertEqual(saved()["results"][-1],
                         {"provider": "ext:deezer", "outcome": "verification_failed", "cooldown_seconds": 900})

    def test_the_output_is_kept_with_times_and_without_transfer_progress(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import mornye_download

        path = self.staging / ".downloader-output"
        with path.open("w", encoding="utf-8") as file:
            output = mornye_download.SavedOutput(file, limit=200)
            for line in ("INFO: [ext:qobuz-web] Trying: Artist — Track\n", "\n", "⬇  fixture  ·  25%  ·  1.0 MB / 4.0 MB\r", "✗ [#1] failed\r\n",
                         "x" * 500 + "\n", "too much\n"):
                output.write(line)
        lines = path.read_text(encoding="utf-8").splitlines()
        self.assertRegex(lines[0], r"^\d\d:\d\d:\d\d INFO: \[ext:qobuz-web\] Trying: Artist — Track$")
        self.assertRegex(lines[1], r"^\d\d:\d\d:\d\d ✗ \[#1\] failed$")
        self.assertEqual(len(lines), 3)
        self.assertEqual(lines[2], "The rest was left out.")

    def test_the_output_has_utc_times_in_every_time_zone(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import mornye_download

        path = self.staging / ".downloader-output"
        self.addCleanup(time.tzset)
        with patch.dict(os.environ, {"TZ": "Etc/GMT-7"}), path.open("w", encoding="utf-8") as file:
            time.tzset()
            before = time.strftime("%H", time.gmtime())
            mornye_download.SavedOutput(file).write("A line")
            after = time.strftime("%H", time.gmtime())
        self.assertIn(path.read_text(encoding="utf-8")[:2], (before, after))

    def test_a_download_saves_the_output_next_to_the_outcomes(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import mornye_download

        with patch.dict(os.environ, {"BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web ext:deezer ext:amazon",
                                     "MORNYE_FIXTURE_SCENARIO": "fallback-verification"}), self.assertRaises(RuntimeError):
            mornye_download.download(f"https://open.spotify.com/track/{TRACK_ID}", self.staging)
        saved = (self.staging / ".downloader-output").read_text(encoding="utf-8")
        self.assertIn("Trying: Artist", saved)

    def test_error_text_stays_out_of_progress(self):
        report, saved = self.stage_report(["ext:deezer"])
        report.read("INFO: [ext:deezer] Trying: Artist \u2014 Track\n")
        report.read("  \u2717  [#1] ext:deezer  \u00b7  HTTP 503 for https://provider.example/download?secret=private\n")
        self.assertEqual(saved()["results"], [{"provider": "ext:deezer", "outcome": "http_error", "http_status": 503}])
        for text in ("provider.example", "private", "Artist"):
            self.assertNotIn(text, json.dumps(saved()))

    def test_download_continues_when_progress_cannot_be_written(self):
        with patch.object(sys, "path", [str(ROOT / "app"), *sys.path]):
            import mornye_download

        (self.staging / mornye_download.PROGRESS_FILENAME).mkdir()
        with patch.dict(os.environ, {"MORNYE_FIXTURE_SCENARIO": "success"}):
            mornye_download.download(f"https://open.spotify.com/track/{TRACK_ID}", self.staging, progress=True)
        self.assertEqual((self.staging / "track.flac").read_bytes(), SILENCE_FLAC)

    def test_rejects_mixed_track_ids_and_multiple_successes(self):
        for scenario, diagnostic in (
            ("fallback-other-id", "different Spotify track"),
            ("fallback-two-downloads", "ambiguous download results"),
        ):
            with self.subTest(scenario=scenario), patch.dict(os.environ, {
                "BEETLIST_MORNYE_PROVIDERS": "ext:tidal-web ext:qobuz-web ext:deezer ext:amazon",
                "MORNYE_FIXTURE_SCENARIO": scenario,
            }):
                with self.assertRaisesRegex(RuntimeError, diagnostic):
                    self.downloader.download_track(TRACK_ID)
                self.assertEqual(list(self.staging.iterdir()), [self.existing])

    def test_failure_does_not_promote_files_even_if_mornye_wrote_audio(self):
        scenarios = {
            "nonzero": "Mornye exited with status 1",
            "skipped": "Mornye did not report a new download",
            "provider-failed": "HTTP 404 Not Found",
            "wrong-id": "different Spotify track",
            "wrong-provider": "unexpected provider",
            "outside": "outside its staging files",
            "invalid-json": "did not return valid JSON",
        }
        for scenario, diagnostic in scenarios.items():
            with self.subTest(scenario=scenario):
                with patch.dict(os.environ, {"MORNYE_FIXTURE_SCENARIO": scenario}):
                    with self.assertRaisesRegex(RuntimeError, diagnostic):
                        self.downloader.download_track(TRACK_ID)
                self.assertEqual(list(self.staging.iterdir()), [self.existing])
                self.assertEqual(self.existing.read_bytes(), SILENCE_FLAC)
