"""Download and verify the source files in a BeetList release manifest."""

import argparse
import hashlib
import json
import os
import re
import shutil
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import NamedTemporaryFile
from urllib.error import URLError
from urllib.parse import quote, urlsplit
from urllib.request import urlopen


SOURCE_HOSTS = {"debian": "snapshot.debian.org", "pypi": "files.pythonhosted.org", "cpython": "www.python.org"}


def source_file(root: Path, ecosystem: str, package: str, version: str, file: dict) -> tuple:
    parts = (ecosystem, package, version, file["filename"])
    if any(not part or part in {".", ".."} for part in parts):
        raise ValueError(f"Invalid source filename or package identifier: {parts}")
    url = urlsplit(file["url"])
    if url.scheme != "https" or url.netloc != SOURCE_HOSTS[ecosystem]:
        raise ValueError(f"Unexpected source host for {package}: {url.netloc}")
    algorithm = "sha256" if "sha256" in file else "sha1"
    expected = file[algorithm]
    if not re.fullmatch(r"[a-f0-9]{64}" if algorithm == "sha256" else r"[a-f0-9]{40}", expected):
        raise ValueError(f"Invalid {algorithm} for {file['filename']}")
    destination = root.joinpath(*(quote(part, safe="") for part in parts))
    return destination, file["url"], algorithm, expected


def check_file(path: Path, algorithm: str, expected: str) -> None:
    with path.open("rb") as source:
        if hashlib.file_digest(source, algorithm).hexdigest() != expected:
            raise ValueError(f"{algorithm} mismatch for {path.name}")


def download_source(job: tuple) -> Path:
    destination, url, algorithm, expected = job
    if destination.exists():
        check_file(destination, algorithm, expected)
        return destination
    destination.parent.mkdir(parents=True, exist_ok=True)
    for attempt in range(3):
        pending = NamedTemporaryFile(dir=destination.parent, delete=False)
        path = Path(pending.name)
        try:
            try:
                with pending, urlopen(url, timeout=30) as response:
                    shutil.copyfileobj(response, pending)
            except (URLError, TimeoutError):
                if attempt == 2:
                    raise
                time.sleep(2**attempt)
                continue
            check_file(path, algorithm, expected)
            try:
                os.link(path, destination)
            except FileExistsError:
                check_file(destination, algorithm, expected)
            return destination
        finally:
            path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("manifest", type=Path)
    parser.add_argument("directory", type=Path)
    parser.add_argument("--cpython-sha256", action="append", default=[], metavar="VERSION=SHA256",
                        help="Official CPython release checksum for each interpreter version")
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text(encoding="utf-8"))
    try:
        python_hashes = dict(value.split("=", 1) for value in args.cpython_sha256)
        jobs = []
        for package in manifest["packages"]:
            if "unresolved" in package or not package["files"]:
                raise ValueError(f"Resolve the source for {package['name']} {package['version']} first.")
            jobs.extend(source_file(args.directory, package["ecosystem"], package["name"],
                                    package["version"], file) for file in package["files"])
        for python in manifest["cpython"]:
            version = python["version"]
            if version not in python_hashes and "sha256" not in python:
                raise ValueError(f"Supply the official CPython {version} checksum using --cpython-sha256.")
            python["sha256"] = python_hashes.get(version, python.get("sha256"))
            file = {**python, "filename": f"Python-{version}.tar.xz"}
            jobs.append(source_file(args.directory, "cpython", "python", version, file))
    except (KeyError, ValueError) as error:
        parser.error(str(error))

    try:
        with ThreadPoolExecutor(max_workers=4) as pool:
            paths = list(pool.map(download_source, dict.fromkeys(jobs)))
    except (OSError, ValueError) as error:
        print(f"Source download failed: {error}", file=sys.stderr)
        return 1

    (args.directory / "release-source-manifest.json").write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    with (args.directory / "SHA256SUMS").open("w", encoding="utf-8") as checksums:
        for path in sorted(paths):
            with path.open("rb") as source:
                sha256 = hashlib.file_digest(source, "sha256").hexdigest()
            checksums.write(f"{sha256}  {path.relative_to(args.directory).as_posix()}\n")
    print(f"Verified {len(paths)} source files in {args.directory}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
