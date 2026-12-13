"""Promote audited candidate images to a versioned registry tag."""

import argparse
import hashlib
import json
import re
import subprocess
import sys
from pathlib import Path

from release_images import TARGETS, load_reports
from release_registry import candidate_tag, existing_tag, validate_repository_prefix, verify_tag


def validate_version(version):
    number = r"(?:0|[1-9][0-9]*)"
    pattern = rf"v{number}\.{number}\.{number}(?:-([A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)*))?"
    match = re.fullmatch(pattern, version) if len(version) <= 128 else None
    if not match:
        raise ValueError("Use a SemVer release tag such as v1.2.3 or v1.2.3-rc.1")
    prerelease = match.group(1)
    identifiers = prerelease.split(".") if prerelease else ()
    if any(part.isdecimal() and len(part) > 1 and part.startswith("0") for part in identifiers):
        raise ValueError("Numeric prerelease identifiers must have no leading zeroes")


def promote(reports, prefix, version, candidate, push, plain_http, expected_preview=None):
    validate_version(version)
    revision, expected = load_reports(reports)
    if candidate is None:
        candidate = candidate_tag(revision)
    elif not re.fullmatch(r"candidate-[0-9a-f]{7,40}", candidate) or not revision.startswith(candidate[10:]):
        raise ValueError(f"Candidate tag must identify revision {revision}")
    options = ["--plain-http"] if plain_http else []

    def fetch(reference):
        raw = subprocess.check_output(["oras", "manifest", "fetch", *options, "--output", "-", reference], timeout=30)
        return f"sha256:{hashlib.sha256(raw).hexdigest()}", json.loads(raw)

    candidates = {target: verify_tag(f"{prefix}-{target}:{candidate}", target, expected, fetch) for target in TARGETS}
    refs = {target: f"{prefix}-{target}:{version}" for target in TARGETS}
    images = [dict(candidates[target], tag=refs[target]) for target in TARGETS]
    preview = {"source_revision": revision, "images": images, "preview": True}
    if expected_preview is not None and preview != expected_preview:
        raise ValueError("The candidate image references differ from the saved promotion preview")

    def available(target):
        digest = candidates[target]["reference"].rsplit("@", 1)[1]
        return existing_tag(refs[target], digest, options)

    pending = [target for target in TARGETS if not available(target)]
    for plan in images:
        target = plan["target"]
        print(f"{'Ready to promote' if target in pending else 'Already promoted'}: {refs[target]}", file=sys.stderr)
        if push:
            if target in pending and not available(target):
                subprocess.run(["oras", "tag", *options, plan["reference"], version], check=True, stdout=sys.stderr)
            verified = verify_tag(refs[target], target, expected, fetch)
            if verified != plan:
                raise ValueError(f"Registry did not serve the expected index for {refs[target]}")
    return dict(preview, preview=not push)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository-prefix", required=True, help="Registry and repository prefix, such as ghcr.io/example/beetlist")
    parser.add_argument("--version", required=True, help="Release tag, such as v1.2.3")
    parser.add_argument("--candidate-tag", help="Override the candidate tag for older runs using shorter revision prefixes")
    parser.add_argument("--push", action="store_true", help="Set the versioned tags after verification")
    parser.add_argument("--expect-preview", type=Path, help="Require the image references to match this saved preview")
    parser.add_argument("--plain-http", action="store_true", help="Use HTTP for a loopback test registry")
    parser.add_argument("reports", nargs=2, type=Path, help="AMD64 and ARM64 rehearsal reports")
    args = parser.parse_args()
    try:
        validate_repository_prefix(args.repository_prefix, args.plain_http)
        expected_preview = json.loads(args.expect_preview.read_text(encoding="utf-8")) if args.expect_preview else None
        report = promote(args.reports, args.repository_prefix, args.version, args.candidate_tag,
                         args.push, args.plain_http, expected_preview)
    except (OSError, KeyError, TypeError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Release image promotion failed: {error}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
