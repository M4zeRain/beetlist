"""Verify library-only release tags against the private registry rehearsal reports."""

import argparse
import json
import subprocess
from pathlib import Path

from release_images import TARGETS, load_reports
from release_registry import verify_tag


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for target in TARGETS:
        parser.add_argument(f"--{target}", required=True, help=f"Registry tag for the {target} image")
    parser.add_argument("reports", nargs=2, type=Path, help="AMD64 and ARM64 rehearsal reports")
    args = parser.parse_args()
    try:
        revision, expected = load_reports(args.reports)
        images = [verify_tag(getattr(args, target), target, expected) for target in TARGETS]
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Registry verification failed: {error}\n")
    print(json.dumps({"source_revision": revision, "images": images}, indent=2))


if __name__ == "__main__":
    main()
