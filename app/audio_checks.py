"""Measure audio for signs of lossy, vinyl or mismatched sources."""

import array
import re
import subprocess
import time
from math import isfinite
from pathlib import Path

from mediafile import MediaFile
from mutagen import File as MutagenFile


FILE_TIMEOUT = 120
# A spectrogram of an hour-long mix needs over 1 GB of memory.
MEASURED_SECONDS = 600
MIN_MEASURED_SECONDS = 10
BAND_WIDTH = 500
BANDS = range(12000, 22000, BAND_WIDTH)
HIGHEST_CUTOFF = 20000
CUTOFF_DROP_DB = 12
# Measured on 156 library files. Files without a cutoff reached 5 dB above their slope.
STEP_DB = 8
STEP_ABOVE_SLOPE_DB = 6
WIDE_STEP_DB = 10
CONTENT_FLOOR_DB = -95
AUDIBLE_DB = -60
SILENCE_DB = -150.0
FINGERPRINT_SECONDS = 120
MAX_FINGERPRINT_SHIFT = 60
MIN_FINGERPRINT_OVERLAP = 80
SIMILARITY_WARNING = 0.85
LOSSLESS_CODECS = {"FLAC", "ALAC", "WAVE", "AIFF"}
# These describe the music, so a word such as "vinyl" in them says nothing about the source.
MUSIC_TAGS = re.compile(r"(?:title|artist|album|albumartist|performer|composer|lyricist|author|work)s?(?:sort)?(?:order)?"
                        r"|(?:unsynced|synced)?lyrics"
                        # A label can be called Cooking Vinyl.
                        r"|(?:record)?labels?(?:no|number)?|organi[sz]ation|publisher|copyright(?:message|url)?|cprt|license")
# These describe a release. A downloader copies them from any edition of the recording.
RELEASE_FORMAT_TAGS = re.compile(r"(?:source)?media(?:type)?|musicbrainz.*|releasecomment|disambiguation|albumdisambig")


class Deadline:
    def __init__(self, seconds: float = FILE_TIMEOUT):
        self.end = time.monotonic() + seconds

    def remaining(self) -> float:
        return max(0.1, self.end - time.monotonic())


def ffmpeg(path: Path, *options: str, deadline: Deadline) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["nice", "-n", "15", "ffmpeg", "-nostdin", "-hide_banner", "-nostats", "-threads", "2",
         "-filter_threads", "2", "-filter_complex_threads", "2",
         "-protocol_whitelist", "file,pipe", "-t", str(MEASURED_SECONDS), "-i", f"file:{path}", *options],
        stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True, timeout=deadline.remaining(),
    )


def band_levels(path: Path, deadline: Deadline) -> tuple[dict[int, float], float]:
    """Return the average level in dB of each 500 Hz band and of the whole signal."""
    graph = [f"[0:a:0]aresample=44100,asplit={len(BANDS) + 1}" + "".join(f"[in{low}]" for low in BANDS) + "[all]"]
    outputs = []
    for low in BANDS:
        graph.append(f"[in{low}]firequalizer=gain='if(between(f,{low},{low + BAND_WIDTH}),0,-200)':delay=0.02:accuracy=20,"
                     f"astats=measure_perchannel=none:measure_overall=RMS_level[out{low}]")
        outputs += ["-map", f"[out{low}]", "-f", "null", "-"]
    graph.append("[all]astats=measure_perchannel=none:measure_overall=RMS_level[outall]")
    outputs += ["-map", "[outall]", "-f", "null", "-"]
    log = ffmpeg(path, "-filter_complex", ";".join(graph), *outputs, deadline=deadline).stderr.decode(errors="replace")
    found = {int(number): level(value)
             for number, value in re.findall(r"Parsed_astats_(\d+) @ [^\]]+\] RMS level dB: (\S+)", log)}
    if len(found) != len(BANDS) + 1:
        raise ValueError("FFmpeg did not report every frequency band.")
    *levels, overall = (found[number] for number in sorted(found))
    return dict(zip(BANDS, levels)), overall


def level(value: str) -> float:
    number = float(value)
    return round(max(number, SILENCE_DB), 1) if isfinite(number) else SILENCE_DB


def side_rumble(path: Path, deadline: Deadline) -> float | None:
    """Return the left-right difference at 5 to 25 Hz in the quietest second."""
    chain = ("aformat=channel_layouts=stereo,pan=mono|c0=0.5*c0-0.5*c1,aresample=1000,highpass=f=5,highpass=f=5,"
             "lowpass=f=25,lowpass=f=25,lowpass=f=25,astats=length=1:measure_perchannel=none:measure_overall=RMS_trough")
    log = ffmpeg(path, "-map", "0:a:0", "-af", chain, "-f", "null", "-", deadline=deadline).stderr.decode(errors="replace")
    match = re.search(r"RMS trough dB: (\S+)", log)
    value = level(match[1]) if match else SILENCE_DB
    return value if value > SILENCE_DB else None


def cutoff(bands: dict[int, float]) -> int | None:
    """Return where content stops abruptly, which a genuine CD rarely does below 20 kHz."""
    frequencies = sorted(bands)
    levels = [bands[low] for low in frequencies]
    for at in range(2, len(levels)):
        if frequencies[at] > HIGHEST_CUTOFF:
            break
        if levels[at - 1] <= CONTENT_FLOOR_DB:
            continue
        # The quietest band counts, because a loud tone also ends abruptly. It can fill two bands.
        if min(levels[max(0, at - 3):at]) - levels[at] >= CUTOFF_DROP_DB or is_step(levels, at):
            return frequencies[at]
        # A cutoff inside a band spreads the step over two drops.
        if is_step(levels, at, wide=True):
            larger = at if levels[at - 1] - levels[at] >= levels[at] - levels[at + 1] else at + 1
            if frequencies[larger] <= HIGHEST_CUTOFF:
                return frequencies[larger]
    return None


def is_step(levels: list[float], at: int, *, wide: bool = False) -> bool:
    """Tell a step from an even slope. Clipping fills the part above a cutoff with noise, so the step can be small."""
    below, above = levels[max(0, at - 3):at], levels[at + wide:at + wide + 3]
    if len(below) < 3 or len(above) < 3:
        return False
    step = min(below) - max(above)
    slope = max(0, (below[0] - below[-1]) / 2, (above[0] - above[-1]) / 2)
    if wide:
        return step - 2 * slope >= WIDE_STEP_DB
    return step >= STEP_DB and step - slope >= STEP_ABOVE_SLOPE_DB


def vinyl_tag(path: Path, *, release_format: bool = False) -> str | None:
    """Return a tag that says vinyl. Release formats count only for a file that its owner ripped and tagged."""
    tags = getattr(MutagenFile(path), "tags", None)
    if tags is None:
        return None
    for name, values in tags.items():
        name = re.sub(r"[^a-z]", "", str(name).casefold())
        if MUSIC_TAGS.fullmatch(name) or (not release_format and RELEASE_FORMAT_TAGS.fullmatch(name)):
            continue
        for value in values if isinstance(values, list) else [values]:
            if isinstance(value, str) and re.search(r"\bvinyl\b", value, re.IGNORECASE):
                return " ".join(value.split())[:80]
    return None


def draw_spectrum(path: Path, spectrum: Path, deadline: Deadline) -> None:
    ffmpeg(path, "-filter_complex", "[0:a:0]aresample=44100,showspectrumpic=s=1200x512:legend=1:drange=120",
           "-frames:v", "1", "-c:v", "png", "-f", "image2", "-update", "1", "-y", f"file:{spectrum}", deadline=deadline)


def measure(path: Path, spectrum: Path | None = None, *, release_format: bool = False) -> dict:
    deadline = Deadline()
    audio = MediaFile(path)
    size, seconds = path.stat().st_size, audio.length or None
    result = {
        "codec": audio.format, "sample_rate_hz": audio.samplerate or None, "bit_depth": audio.bitdepth or None,
        "bitrate_bps": audio.bitrate or (round(size * 8 / seconds) if seconds else None),
        "size_bytes": size, "seconds": round(seconds, 3) if seconds else None,
        "bands": None, "content_up_to_hz": None, "cutoff_hz": None, "rumble_db": None,
        "vinyl_tag": vinyl_tag(path, release_format=release_format),
    }
    if seconds and seconds >= MIN_MEASURED_SECONDS:
        bands, overall = band_levels(path, deadline)
        stops_at = cutoff(bands)
        highest = max((low + BAND_WIDTH for low, value in bands.items() if value > CONTENT_FLOOR_DB),
                      default=min(BANDS) if overall > AUDIBLE_DB else None)
        # Only noise remains above an abrupt cutoff, even when it is louder than the floor.
        result.update(bands=bands, cutoff_hz=stops_at, content_up_to_hz=stops_at or highest,
                      rumble_db=side_rumble(path, deadline))
    if spectrum is not None:
        draw_spectrum(path, spectrum, deadline)
    return result


def fingerprint(path: Path) -> list[int]:
    raw = ffmpeg(path, "-map", "0:a:0", "-t", str(FINGERPRINT_SECONDS), "-f", "chromaprint", "-fp_format", "raw", "pipe:1",
                 deadline=Deadline()).stdout
    values = array.array("I")
    values.frombytes(raw[:len(raw) // 4 * 4])
    return values.tolist()


def similarity(a: list[int], b: list[int]) -> float | None:
    """Return the best share of equal fingerprint bits. Unrelated audio scores about 0.5."""
    best = None
    for shift in range(-MAX_FINGERPRINT_SHIFT, MAX_FINGERPRINT_SHIFT + 1):
        first, second = (a[shift:], b) if shift >= 0 else (a, b[-shift:])
        size = min(len(first), len(second))
        if size >= MIN_FINGERPRINT_OVERLAP:
            different = sum((x ^ y).bit_count() for x, y in zip(first, second))
            best = max(best or 0.0, 1 - different / (32 * size))
    return None if best is None else round(best, 3)


def warnings(candidate: dict, similarity: float | None) -> list[dict]:
    """Return reasons to listen closely. None of them proves where a file came from."""
    found = []
    if candidate["codec"] in LOSSLESS_CODECS and candidate["cutoff_hz"]:
        found.append({"code": "transcode",
                      "text": f"Possible transcode: content stops at {candidate['cutoff_hz'] / 1000:g} kHz."})
    if candidate["vinyl_tag"]:
        found.append({"code": "vinyl", "text": f"Possible vinyl: the file's tags say “{candidate['vinyl_tag']}”."})
    if similarity is not None and similarity < SIMILARITY_WARNING:
        found.append({"code": "different", "text": f"Audio differs from your current copy ({similarity:.0%} similar)."})
    return found
