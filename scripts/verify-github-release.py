"""Verify the public Git tag and uploaded asset checksums of a GitHub release."""

import argparse
import hashlib
import json
from pathlib import Path
import re
from urllib.request import Request, urlopen


API = "https://api.github.com"
MAX_RESPONSE_BYTES = 1024 * 1024
CHECKSUM_NAME = "SHA256SUMS"
COMMIT = re.compile(r"[a-f0-9]{40}")
CHECKSUM_LINE = re.compile(r"([a-f0-9]{64}) [ *]([A-Za-z0-9][A-Za-z0-9._-]*)")


def read_url(url):
    request = Request(url, headers={"User-Agent": "BeetList release verification"})
    with urlopen(request, timeout=30) as response:
        data = response.read(MAX_RESPONSE_BYTES + 1)
    if len(data) > MAX_RESPONSE_BYTES:
        raise ValueError(f"Response exceeds the verification limit for {url}")
    return data


def tag_commit(api_url, tag):
    target = json.loads(read_url(f"{api_url}/git/ref/tags/{tag}"))["object"]
    for _ in range(5):
        identifier = target["sha"]
        if not COMMIT.fullmatch(identifier):
            raise ValueError("GitHub returned an invalid Git object ID.")
        if target["type"] == "commit":
            return identifier
        if target["type"] != "tag":
            break
        target = json.loads(read_url(f"{api_url}/git/tags/{identifier}"))["object"]
    raise ValueError("The tag does not resolve to a commit.")


def expected_digests(checksums):
    expected = {CHECKSUM_NAME: hashlib.sha256(checksums).hexdigest()}
    for line in checksums.decode("utf-8").splitlines():
        match = CHECKSUM_LINE.fullmatch(line)
        if match is None:
            raise ValueError("Expected SHA-256 checksums for plain asset filenames.")
        digest, name = match.groups()
        if name in expected:
            raise ValueError(f"Duplicate checksum entry for {name}.")
        expected[name] = digest
    if len(expected) == 1:
        raise ValueError("The checksum file must name at least one uploaded asset.")
    return expected


def verify_release(repository, tag, revision, checksums):
    api_url = f"{API}/repos/{repository}"
    if tag_commit(api_url, tag) != revision:
        raise ValueError("The release tag points to a different commit.")
    expected = expected_digests(checksums)
    release = json.loads(read_url(f"{api_url}/releases/tags/{tag}"))
    if release["draft"] or release["tag_name"] != tag:
        raise ValueError("The expected release has not been published.")
    assets = release["assets"]
    by_name = {asset["name"]: asset for asset in assets}
    if set(by_name) != set(expected) or len(assets) != len(expected):
        raise ValueError("The published asset list differs from the local checksum list.")
    for name, digest in expected.items():
        asset = by_name[name]
        if asset["state"] != "uploaded" or asset["digest"] != f"sha256:{digest}":
            raise ValueError(f"The uploaded checksum for {name} differs from the local file.")
    download_url = f"https://github.com/{repository}/releases/download/{tag}/{CHECKSUM_NAME}"
    if read_url(download_url) != checksums:
        raise ValueError("The public checksum download differs from the local file.")
    return sorted(expected)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", required=True, help="GitHub owner/repository")
    parser.add_argument("--tag", required=True, help="Published release tag")
    parser.add_argument("--revision", required=True, help="Full rehearsed Git commit")
    parser.add_argument("--checksums", required=True, type=Path, help="Local SHA256SUMS from the prepared assets")
    args = parser.parse_args()
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]*/[A-Za-z0-9_-][A-Za-z0-9._-]*", args.repo):
        parser.error("Use an owner/repository name.")
    if not re.fullmatch(r"v[0-9][A-Za-z0-9.+-]*", args.tag) or not COMMIT.fullmatch(args.revision):
        parser.error("Use a version tag and a full Git commit.")
    try:
        assets = verify_release(args.repo, args.tag, args.revision, args.checksums.read_bytes())
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.exit(1, f"GitHub release verification failed: {error}\n")
    print(f"{args.repo} {args.tag} points to {args.revision}.")
    for asset in assets:
        print(f"Verified published checksum for {asset}.")


if __name__ == "__main__":
    main()
