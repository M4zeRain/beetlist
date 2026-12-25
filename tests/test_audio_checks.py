import shutil
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC
from mutagen.mp4 import MP4


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import audio_checks


class AudioCheckRuleTests(unittest.TestCase):
    def test_cutoff_flags_transcodes_and_spares_genuine_files(self):
        top = range(17500, 22000, 500)
        cases = {
            "genuine, stops at 21 kHz": ([-65.2, -66.9, -69.8, -72.2, -75.1, -78.7, -84.3, -117.3, -117.2], None),
            "genuine, full range": ([-47.7, -49.3, -47.9, -49.6, -48.2, -50.1, -52.1, -59.0, -64.5], None),
            "MP3 320": ([-65.2, -66.8, -69.9, -72.2, -75.6, -92.6, -116.5, -117.0, -116.7], 20000),
            "MP3 192": ([-66.0, -67.8, -79.0, -115.4, -115.8, -115.8, -115.5, -115.8, -115.5], 19000),
            "probable transcode": ([-69.5, -70.3, -70.8, -85.3, -93.4, -93.1, -93.2, -93.5, -93.6], 19000),
        }
        for name, (levels, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(audio_checks.cutoff(dict(zip(top, levels))), expected)

    def test_cutoff_finds_a_step_that_clipping_or_a_slope_would_hide(self):
        cases = {
            "loud transcode": ([-40, -40, -41, -38, -41, -44, -45, -46, -56, -59, -61, -62, -63, -63, -61, -63, -66, -66, -66, -66], 16000),
            "step through one band": ([-33, -33, -33, -33, -34, -34, -34, -34, -34, -44, -54, -55, -55, -55, -55, -56, -56, -56, -56, -56], 16500),
            "one loud tone": ([-51, -52, -53, -54, -55, -56, -57, -58, -59, -59, -60, -60, -60, -61, -60, -43, -60, -60, -68, -101], None),
            "tone between two bands": ([-51] * 13 + [-36, -34, -51, -51, -51, -51, -51], None),
            "tone in the first band": ([-34] + [-51] * 19, None),
            "small step": ([-50] * 8 + [-57] * 12, None),
            "slope that starts abruptly": ([-50] * 8 + [-50 - 10 * step for step in range(1, 13)], None),
            "step above 20 kHz": ([-50] * 16 + [-55, -70, -70, -70], None),
            "tone in front of a cutoff": ([-51, -52, -53, -54, -55, -56, -57, -58, -59, -59, -60, -60, -60, -61, -43, -90, -91, -91, -91, -91], 19500),
            "even slope": ([-43, -45, -46, -49, -49, -50, -53, -55, -63, -65, -71, -77, -82, -86, -93, -99, -109, -117, -118, -118], None),
            "steep even slope": ([-10.0 * step for step in range(20)], None),
            "slope down to the noise": ([-44, -44, -46, -46, -48, -48, -50, -51, -52, -54, -56, -59, -62, -66, -72, -78, -85, -88, -88, -89], None),
            "one quiet band": ([-51, -52, -54, -54, -55, -57, -59, -60, -63, -56, -64, -63, -66, -65, -69, -68, -69, -69, -65, -66], None),
            "genuine, stops at 21 kHz": ([-49, -48, -48, -48, -48, -48, -48, -50, -50, -50, -51, -51, -51, -53, -55, -60, -68, -82, -104, -112], None),
            "silence": ([-150.0] * 20, None),
            "noise below the floor": ([-60, -70, -80, -90, -97, -97, -98, -98, -110, -110, -111, -111, -111, -111, -111, -111, -111, -111, -111, -111], None),
        }
        for name, (levels, expected) in cases.items():
            with self.subTest(name):
                self.assertEqual(audio_checks.cutoff(dict(zip(audio_checks.BANDS, levels))), expected)

    def test_warnings_state_their_evidence(self):
        flac = {"codec": "FLAC", "cutoff_hz": None, "rumble_db": None, "vinyl_tag": None}
        self.assertEqual(audio_checks.warnings({**flac, "cutoff_hz": 19000}, None), [
            {"code": "transcode", "text": "Possible transcode: content stops at 19 kHz."},
        ])
        self.assertEqual(audio_checks.warnings({**flac, "cutoff_hz": 16500}, None)[0]["text"],
                         "Possible transcode: content stops at 16.5 kHz.")
        self.assertEqual(audio_checks.warnings({**flac, "vinyl_tag": "Vinyl (LP, Album, Stereo)"}, 0.99), [
            {"code": "vinyl", "text": "Possible vinyl: the file's tags say “Vinyl (LP, Album, Stereo)”."},
        ])
        self.assertEqual(audio_checks.warnings(flac, 0.52), [
            {"code": "different", "text": "Audio differs from your current copy (52% similar)."},
        ])
        for name, candidate, similarity in (
            ("lossy cutoff", {**flac, "codec": "Opus", "cutoff_hz": 19000}, None),
            ("similar enough", flac, 0.85),
            ("not compared", flac, None),
            ("rumble alone", {**flac, "rumble_db": -40.0}, 0.99),
        ):
            with self.subTest(name):
                self.assertEqual(audio_checks.warnings(candidate, similarity), [])


@unittest.skipIf(shutil.which("ffmpeg") is None, "FFmpeg is not installed")
class MeasuredAudioTests(unittest.TestCase):
    def setUp(self):
        self.folder = Path(self.enterContext(TemporaryDirectory()))

    def generate(self, name, source, *options):
        path = self.folder / name
        subprocess.run(["ffmpeg", "-v", "error", "-nostdin", "-y", *(
            ["-i", str(source)] if isinstance(source, Path) else ["-f", "lavfi", "-i", source]
        ), *options, str(path)], check=True, timeout=30)
        return path

    def test_measures_generated_transcode(self):
        bursts = "anoisesrc=d=15:c=pink:r=44100:a=0.5:s=7,volume='0.3+0.7*lt(mod(t,0.5),0.2)':eval=frame,aformat=s16:44100:stereo"
        genuine = self.generate("genuine.flac", bursts)
        fake = self.generate("fake.flac", self.generate("lossy.mp3", genuine, "-b:a", "128k"))
        spectrum = self.folder / "spectrum.png"
        measured = audio_checks.measure(genuine, spectrum)
        self.assertIsNone(measured["cutoff_hz"])
        self.assertEqual((measured["codec"], measured["sample_rate_hz"], measured["bit_depth"]), ("FLAC", 44100, 16))
        self.assertEqual(measured["size_bytes"], genuine.stat().st_size)
        self.assertGreater(measured["bitrate_bps"], 100_000)
        self.assertAlmostEqual(measured["seconds"], 15, places=1)
        self.assertGreaterEqual(measured["content_up_to_hz"], 21500)
        self.assertTrue(spectrum.read_bytes().startswith(b"\x89PNG"))
        faked = audio_checks.measure(fake)
        cutoff = faked["cutoff_hz"]
        self.assertEqual(faked["content_up_to_hz"], cutoff)
        self.assertIsNotNone(cutoff)
        self.assertTrue(15000 <= cutoff <= 17500, cutoff)

    def test_loud_transcode_is_found_although_clipping_adds_noise(self):
        bursts = "anoisesrc=d=15:c=pink:r=44100:a=0.5:s=7,volume='0.3+0.7*lt(mod(t,0.5),0.2)':eval=frame,aformat=s16:44100:stereo"
        genuine = self.generate("genuine.flac", bursts)
        lossy = self.generate("lossy.mp3", genuine, "-b:a", "128k")
        louder = ("-af", "aformat=dblp,volume=18dB,aformat=s16")
        cutoff = audio_checks.measure(self.generate("fake.flac", lossy, *louder))["cutoff_hz"]
        self.assertIsNotNone(cutoff)
        self.assertTrue(15000 <= cutoff <= 17500, cutoff)
        self.assertIsNone(audio_checks.measure(self.generate("loud.flac", genuine, *louder))["cutoff_hz"])

    def test_fingerprint_matches_itself_and_not_other_audio(self):
        def melody(seed):
            return f"aevalsrc='0.4*sin(2*PI*t*(220+40*mod(floor(t*3)*{seed},11)))':d=30:s=44100"
        first = audio_checks.fingerprint(self.generate("first.flac", melody(3)))
        again = audio_checks.fingerprint(self.generate("again.opus", self.folder / "first.flac", "-b:a", "96k"))
        other = audio_checks.fingerprint(self.generate("other.flac", "anoisesrc=d=30:c=brown:r=44100:a=0.5:s=9"))
        self.assertGreaterEqual(audio_checks.similarity(first, first), 0.95)
        self.assertGreaterEqual(audio_checks.similarity(first, again), 0.85)
        self.assertLess(audio_checks.similarity(first, other), 0.7)
        self.assertIsNone(audio_checks.similarity(first[:40], first))

    def test_short_and_silent_files_have_no_warnings(self):
        for name, source in (("short", "sine=f=440:d=2:r=44100"), ("silent", "anullsrc=r=44100:cl=stereo:d=15")):
            with self.subTest(name):
                path = self.generate(f"{name}.flac", source)
                measured = audio_checks.measure(path)
                self.assertIsNone(measured["cutoff_hz"])
                self.assertIsNone(measured["content_up_to_hz"])
                self.assertIsNone(measured["rumble_db"])
                self.assertEqual(audio_checks.warnings(measured, None), [])

    def test_dull_audio_reports_no_content_above_twelve_khz(self):
        path = self.generate("dull.flac", "sine=f=440:d=15:r=44100")
        measured = audio_checks.measure(path)
        self.assertEqual((measured["content_up_to_hz"], measured["cutoff_hz"]), (12000, None))
        self.assertEqual(audio_checks.warnings(measured, None), [])

    def test_long_files_are_measured_from_the_beginning(self):
        # Treble starts only after the measured part.
        path = self.generate("long.flac", "aevalsrc='0.3*sin(2*PI*440*t)+0.3*gt(t,20)*sin(2*PI*15250*t)':d=30:s=44100")
        self.assertGreater(audio_checks.measure(path)["content_up_to_hz"], 15000)
        with patch.object(audio_checks, "MEASURED_SECONDS", 15):
            measured = audio_checks.measure(path)
        self.assertEqual(measured["content_up_to_hz"], 12000)
        self.assertAlmostEqual(measured["seconds"], 30, places=1)

    def test_vinyl_tag_ignores_title_artist_and_album(self):
        path = self.generate("tagged.flac", "sine=f=440:d=2:r=44100")
        tags = FLAC(path)
        tags.update({"title": ["Vinyl"], "artist": ["Vinyl Theatre"], "album": ["Vinyl"], "lyrics": ["on vinyl"],
                     "comment": ["polyvinyls"]})
        tags.save()
        self.assertIsNone(audio_checks.measure(path)["vinyl_tag"])
        tags["comment"] = ["12\" VINYL rip"]
        tags.save()
        self.assertEqual(audio_checks.measure(path)["vinyl_tag"], "12\" VINYL rip")

    def test_an_m4a_copyright_never_counts_as_vinyl(self):
        path = self.generate("tagged.m4a", "sine=f=440:d=2:r=44100")
        for name, expected in (("cprt", None), ("\xa9cmt", "(P) 2012 Cooking Vinyl Ltd")):
            with self.subTest(name):
                tags = MP4(path)
                tags.delete()
                tags[name] = ["(P) 2012 Cooking Vinyl Ltd"]
                tags.save()
                self.assertEqual(audio_checks.vinyl_tag(path, release_format=True), expected)

    def test_labels_never_count_as_vinyl_and_release_formats_only_on_request(self):
        path = self.generate("tagged.flac", "sine=f=440:d=2:r=44100")
        for name, value, by_default, with_format in (
            ("LABEL", "Cooking Vinyl", None, None), ("ORGANIZATION", "Cooking Vinyl/MRI", None, None),
            ("PUBLISHER", "Cooking Vinyl", None, None), ("COPYRIGHT", "(C) 2020 Cooking Vinyl Australia", None, None),
            ("RECORD LABEL", "Cooking Vinyl", None, None),
            ("MEDIA", '12" Vinyl', None, '12" Vinyl'), ("MEDIATYPE", "Vinyl", None, "Vinyl"),
            ("SOURCEMEDIA", "Vinyl", None, "Vinyl"), ("MUSICBRAINZ_ALBUMCOMMENT", "blue vinyl", None, "blue vinyl"),
            ("COMMENT", "vinyl rip", "vinyl rip", "vinyl rip"), ("SOURCE", "Vinyl", "Vinyl", "Vinyl"),
        ):
            with self.subTest(name):
                tags = FLAC(path)
                tags.delete()
                tags[name] = [value]
                tags.save()
                self.assertEqual((audio_checks.vinyl_tag(path), audio_checks.vinyl_tag(path, release_format=True)),
                                 (by_default, with_format))
                self.assertEqual(audio_checks.measure(path, release_format=True)["vinyl_tag"], with_format)
