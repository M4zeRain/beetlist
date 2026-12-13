"""Verify an OCI release archive and optionally stage its candidate tags."""

import argparse
import json
import subprocess
import tarfile
from pathlib import Path

from release_images import TARGETS, load_reports, verify_layout
from release_registry import candidate_tag, existing_tag, validate_repository_prefix


def archive_indexes(path, revision, expected):
    with tarfile.open(path, "r:") as archive:
        def open_member(name):
            member = archive.getmember(name)
            if not member.isfile():
                raise ValueError(f"Expected a regular OCI archive member: {name}")
            return archive.extractfile(member)

        def open_blob(digest):
            return open_member(f"blobs/sha256/{digest.split(':')[1]}")

        with open_member("index.json") as metadata:
            index = json.load(metadata)
        return verify_layout(index, open_blob, revision, expected)


def stage(archive, reports, prefix, push, plain_http):
    revision, expected = load_reports(reports)
    indexes = archive_indexes(archive, revision, expected)
    tag = candidate_tag(revision)
    refs = {target: f"{prefix}-{target}:{tag}" for target in TARGETS}
    options = ["--plain-http"] if plain_http else []

    def available(target):
        return existing_tag(refs[target], indexes[target], options)

    pending = [target for target in TARGETS if not available(target)]
    for target in TARGETS:
        print(f"{'Ready to stage' if target in pending else 'Already staged'}: {refs[target]} {indexes[target]}", flush=True)
    if push:
        for target in pending:
            if available(target):
                continue
            transport = ["--to-plain-http"] if plain_http else []
            subprocess.run(["oras", "cp", "--from-oci-layout", *transport,
                            f"{archive.resolve()}:{target}", refs[target]], check=True)
        for target in TARGETS:
            if not available(target):
                raise ValueError(f"Registry did not serve the staged {target} image")
        print(f"Verified both staged candidate tags for {revision}")
    else:
        print(f"Verified the archive and destination tags for {revision}. Use --push to stage the images.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repository-prefix", required=True, help="Registry and repository prefix, such as ghcr.io/example/beetlist")
    parser.add_argument("--push", action="store_true", help="Copy the verified images to the registry")
    parser.add_argument("--plain-http", action="store_true", help="Use HTTP for a loopback test registry")
    parser.add_argument("archive", type=Path)
    parser.add_argument("reports", nargs=2, type=Path, help="AMD64 and ARM64 rehearsal reports")
    args = parser.parse_args()
    prefix = args.repository_prefix
    try:
        validate_repository_prefix(prefix, args.plain_http)
        stage(args.archive, args.reports, prefix, args.push, args.plain_http)
    except (OSError, KeyError, TypeError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
        parser.exit(1, f"Release image staging failed: {error}\n")


if __name__ == "__main__":
    main()
