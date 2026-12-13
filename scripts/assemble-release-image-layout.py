"""Combine the tested AMD64 and ARM64 images into one verified OCI archive."""

import argparse
import hashlib
import json
import re
import subprocess
import tarfile
import tempfile
from pathlib import Path

from release_images import PLATFORMS, TARGETS, load_reports


REF_NAME = "org.opencontainers.image.ref.name"
REVISION_LABEL = "org.opencontainers.image.revision"


def verify_layout(layout, revision, expected):
    verified_sizes = {}

    def blob(descriptor):
        digest = descriptor["digest"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"Invalid blob digest: {digest}")
        hexdigest = digest.removeprefix("sha256:")
        path = layout / "blobs" / "sha256" / hexdigest
        if digest not in verified_sizes:
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() != hexdigest:
                    raise ValueError(f"Blob checksum mismatch: {digest}")
            verified_sizes[digest] = path.stat().st_size
        if descriptor["size"] != verified_sizes[digest]:
            raise ValueError(f"Blob size mismatch: {digest}")
        return path

    root = json.loads((layout / "index.json").read_text(encoding="utf-8"))
    indexes = {}
    for target in TARGETS:
        tags = [entry for entry in root["manifests"] if entry.get("annotations", {}).get(REF_NAME) == target]
        if len(tags) != 1:
            raise ValueError(f"Expected one {target} image index in the OCI layout")
        descriptor = tags[0]
        index = json.loads(blob(descriptor).read_bytes())
        children = {f"{m['platform']['os']}/{m['platform']['architecture']}": m for m in index["manifests"]}
        if len(index["manifests"]) != len(PLATFORMS) or set(children) != set(PLATFORMS):
            raise ValueError(f"Expected Linux AMD64 and ARM64 manifests for {target}")
        for platform, child in children.items():
            image = expected[target, platform]
            if child["digest"] != image["manifest_digest"]:
                raise ValueError(f"{target} {platform} manifest differs from the rehearsal")
            manifest = json.loads(blob(child).read_bytes())
            if manifest["config"]["digest"] != image["image_id"]:
                raise ValueError(f"{target} {platform} configuration differs from the rehearsal")
            config = json.loads(blob(manifest["config"]).read_bytes())
            config_platform = f"{config['os']}/{config['architecture']}"
            config_revision = config["config"]["Labels"].get(REVISION_LABEL)
            if config_platform != platform or config_revision != revision:
                raise ValueError(f"Unexpected platform or revision in the {target} {platform} image configuration")
            for layer in manifest["layers"]:
                blob(layer)
        indexes[target] = descriptor["digest"]
    return indexes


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
        indexes = verify_layout(layout, revision, expected)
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
