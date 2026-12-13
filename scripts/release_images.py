"""Read the records produced by the library-only registry rehearsals."""

import json
import re


PLATFORMS = ("linux/amd64", "linux/arm64")
TARGETS = ("runtime", "dashboard")


def load_reports(paths):
    expected = {}
    revisions = set()
    for path in paths:
        for image in json.loads(path.read_text(encoding="utf-8"))["images"]:
            key = image["target"], image["platform"]
            if key in expected:
                raise ValueError(f"Duplicate rehearsal record for {key}")
            for name in ("manifest_digest", "image_id"):
                if not re.fullmatch(r"sha256:[0-9a-f]{64}", image[name]):
                    raise ValueError(f"Invalid {name} for {key}")
            expected[key] = image
            revisions.add(image["source_revision"])
    if set(expected) != {(target, platform) for target in TARGETS for platform in PLATFORMS}:
        raise ValueError("The reports must cover runtime and dashboard on Linux AMD64 and ARM64")
    if len(revisions) != 1 or not re.fullmatch(r"[0-9a-f]{40}", next(iter(revisions))):
        raise ValueError("Use reports from the same full Git revision")
    return revisions.pop(), expected
