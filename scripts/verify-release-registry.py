"""Verify library-only release tags against the private registry rehearsal reports."""

import argparse
import hashlib
import json
import re
import subprocess
from pathlib import Path

from release_images import PLATFORMS, TARGETS, load_reports

ATTESTATION = "attestation-manifest"


def fetch_manifest(reference):
    raw = subprocess.check_output(
        ["docker", "buildx", "imagetools", "inspect", "--raw", "--", reference], timeout=30
    )
    digest = f"sha256:{hashlib.sha256(raw).hexdigest()}"
    return digest, json.loads(raw)


def platform_manifests(index, reference):
    manifests = {}
    for entry in index.get("manifests", []):
        platform = entry.get("platform", {})
        name = f"{platform.get('os')}/{platform.get('architecture')}"
        if name == "unknown/unknown" and entry.get("annotations", {}).get("vnd.docker.reference.type") == ATTESTATION:
            continue
        if name not in PLATFORMS or name in manifests:
            raise ValueError(f"Unexpected or duplicate platform {name} in {reference}")
        manifests[name] = entry["digest"]
    if set(manifests) != set(PLATFORMS):
        raise ValueError(f"Expected Linux AMD64 and ARM64 manifests in {reference}")
    return manifests


def verify_tag(reference, target, expected):
    repository, separator, tag = reference.rpartition(":")
    if not separator or not repository or "@" in reference or not re.fullmatch(r"[\w][\w.-]{0,127}", tag, re.ASCII):
        raise ValueError(f"Use a tagged image reference for {target}")
    index_digest, index = fetch_manifest(reference)
    manifests = platform_manifests(index, reference)
    verified = []
    for platform, digest in sorted(manifests.items()):
        image = expected[target, platform]
        if digest != image["manifest_digest"]:
            raise ValueError(f"{reference} {platform} manifest differs from the rehearsal")
        fetched_digest, manifest = fetch_manifest(f"{repository}@{digest}")
        if fetched_digest != digest or manifest.get("config", {}).get("digest") != image["image_id"]:
            raise ValueError(f"{reference} {platform} does not describe the rehearsed image")
        verified.append({"platform": platform, "manifest_digest": digest, "image_id": image["image_id"]})
    return {
        "target": target,
        "tag": reference,
        "reference": f"{repository}@{index_digest}",
        "images": verified,
    }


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
