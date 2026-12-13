"""Combine the tested AMD64 and ARM64 images into one verified OCI archive."""

import argparse
import json
import subprocess
import tarfile
import tempfile
from pathlib import Path

from release_images import PLATFORMS, TARGETS, load_reports, verify_layout


def assemble(archives, reports, output):
    revision, expected = load_reports(reports)
    if output.resolve() in {path.resolve() for path in (*archives, *reports)}:
        raise ValueError("Choose an output path distinct from the rehearsal inputs")
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        directory = Path(temp)
        layout = directory / "layout"
        for target in TARGETS:
            tags = []
            for platform, archive in zip(PLATFORMS, archives, strict=True):
                architecture = platform.split("/")[1]
                tag = f"{target}-{architecture}"
                reference = f"{archive.resolve()}:{target}"
                digest = subprocess.check_output(["oras", "resolve", "--oci-layout", reference], text=True).strip()
                if digest != expected[target, platform]["manifest_digest"]:
                    raise ValueError(f"{archive} does not contain the rehearsed {target} {platform} manifest")
                subprocess.run(["oras", "cp", "--from-oci-layout", "--to-oci-layout",
                                reference, f"{layout}:{tag}"], check=True)
                tags.append(tag)
            subprocess.run(["oras", "manifest", "index", "create", "--oci-layout",
                            f"{layout}:{target}", *tags], check=True)
        index = json.loads((layout / "index.json").read_text(encoding="utf-8"))
        indexes = verify_layout(index,
                                lambda digest: (layout / "blobs" / "sha256" / digest.split(":")[1]).open("rb"),
                                revision, expected)
        archive_path = directory / "release-image-layout.tar"
        with tarfile.open(archive_path, "w") as archive:
            for name in ("oci-layout", "index.json", "blobs"):
                archive.add(layout / name, arcname=name)
        archive_path.replace(output)
    print(f"Verified OCI archive for {revision}: {output}")
    for target, digest in indexes.items():
        print(f"{target} {digest}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for architecture in ("amd64", "arm64"):
        parser.add_argument(f"--{architecture}", nargs=2, metavar=("LAYOUT_TAR", "DIGEST_REPORT"),
                            required=True, type=Path)
    parser.add_argument("output", type=Path, help="Combined OCI layout tar archive")
    args = parser.parse_args()
    archives, reports = zip(args.amd64, args.arm64, strict=True)
    try:
        assemble(archives, reports, args.output)
    except (OSError, KeyError, TypeError, ValueError, tarfile.TarError, subprocess.SubprocessError) as error:
        parser.exit(1, f"OCI layout assembly failed: {error}\n")


if __name__ == "__main__":
    main()
