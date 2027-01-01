#!/usr/bin/env python3
"""Deterministic downloader for the isolated Compose smoke test."""
import base64
import os
import sys
from pathlib import Path


# 50ms of mono silence generated with FFmpeg.
SILENCE_FLAC = base64.b64decode(
    "ZkxhQwAAACISABIAAAANAAANCsRA8AAACJ1Rbz+oPZd9RMBQ4p5aHzQQhAAALAwAAABMYXZmNjEuNy4xMDMBAAAAFAAAAGVuY29kZXI9TGF2ZjYxLjcuMTAz//h5CAAInBQAAAAutw=="
)


# 60ms of mono silence generated with FFmpeg.
SILENCE_OPUS = base64.b64decode(
    "T2dnUwACAAAAAAAAAADeLzvRAAAAAASWcM0BE09wdXNIZWFkAQE4AYC7AAAAAABPZ2dT"
    "AAAAAAAAAAAAAN4vO9EBAAAA5fyX7AE9T3B1c1RhZ3MMAAAATGF2ZjYxLjcuMTAzAQAA"
    "AB0AAABlbmNvZGVyPUxhdmM2MS4xOS4xMDEgbGlib3B1c09nZ1MABHgMAAAAAAAA3i870Q"
    "IAAADq3dXZBAMDAwP4//74//74//74//4="
)


def main() -> None:
    url, output_dir = sys.argv[1:]
    track_id = url.rsplit("/", 1)[-1]
    if track_id not in {"1ReadyTrackFixture0000", "1RetryTrackFixture0000"}:
        raise ValueError(f"Unexpected fixture track {track_id}")
    if track_id == "1RetryTrackFixture0000" and not Path(os.environ["BEETLIST_SMOKE_RETRY_READY"]).exists():
        print("Fixture downloader intentionally exited without audio")
        return

    (Path(output_dir) / f"{track_id}.flac").write_bytes(SILENCE_FLAC)
    print(f"Fixture downloader staged {track_id}")


if __name__ == "__main__":
    main()
