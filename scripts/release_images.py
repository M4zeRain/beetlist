"""Read the records produced by the library-only registry rehearsals."""

import hashlib
import json
import re


PLATFORMS = ("linux/amd64", "linux/arm64")
TARGETS = ("runtime", "dashboard")
REF_NAME = "org.opencontainers.image.ref.name"
REVISION_LABEL = "org.opencontainers.image.revision"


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


def verify_layout(index, open_blob, revision, expected):
    verified_sizes = {}

    def verify_blob(descriptor):
        digest = descriptor["digest"]
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
            raise ValueError(f"Invalid blob digest: {digest}")
        if digest not in verified_sizes:
            checksum = hashlib.sha256()
            size = 0
            with open_blob(digest) as stream:
                while chunk := stream.read(1024 * 1024):
                    checksum.update(chunk)
                    size += len(chunk)
            if f"sha256:{checksum.hexdigest()}" != digest:
                raise ValueError(f"Blob checksum mismatch: {digest}")
            verified_sizes[digest] = size
        if descriptor["size"] != verified_sizes[digest]:
            raise ValueError(f"Blob size mismatch: {digest}")

    def read_descriptor(descriptor):
        verify_blob(descriptor)
        with open_blob(descriptor["digest"]) as stream:
            return json.load(stream)

    indexes = {}
    for target in TARGETS:
        tags = [entry for entry in index["manifests"] if entry.get("annotations", {}).get(REF_NAME) == target]
        if len(tags) != 1:
            raise ValueError(f"Expected one {target} image index in the OCI layout")
        descriptor = tags[0]
        children_list = read_descriptor(descriptor)["manifests"]
        children = {f"{m['platform']['os']}/{m['platform']['architecture']}": m for m in children_list}
        if len(children_list) != len(PLATFORMS) or set(children) != set(PLATFORMS):
            raise ValueError(f"Expected Linux AMD64 and ARM64 manifests for {target}")
        for platform, child in children.items():
            image = expected[target, platform]
            if child["digest"] != image["manifest_digest"]:
                raise ValueError(f"{target} {platform} manifest differs from the rehearsal")
            manifest = read_descriptor(child)
            if manifest["config"]["digest"] != image["image_id"]:
                raise ValueError(f"{target} {platform} configuration differs from the rehearsal")
            config = read_descriptor(manifest["config"])
            config_platform = f"{config['os']}/{config['architecture']}"
            config_revision = config["config"]["Labels"].get(REVISION_LABEL)
            if config_platform != platform or config_revision != revision:
                raise ValueError(f"Unexpected platform or revision in the {target} {platform} image configuration")
            for layer in manifest["layers"]:
                verify_blob(layer)
        indexes[target] = descriptor["digest"]
    return indexes
