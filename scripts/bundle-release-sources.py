"""Package prepared release sources and notices alongside verified registry references."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import tarfile
from tempfile import TemporaryDirectory
from zipfile import BadZipFile, ZIP_DEFLATED, ZIP_STORED, ZipFile

from release_images import PLATFORMS, TARGETS


REPORT_NAME = "inventories/registry-verification.json"
CHECKSUM_NAME = "SHA256SUMS"
DIGEST = re.compile(r"sha256:[a-f0-9]{64}")


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def verify_bundle(bundle, report, version):
    manifest = read_json(bundle / "sources/release-source-manifest.json")
    revision = manifest["source_revision"]
    if not re.fullmatch(r"[a-f0-9]{40}", revision) or report["source_revision"] != revision or report.get("preview"):
        raise ValueError("Use a final registry verification report for the prepared source revision.")

    images = {entry["target"]: entry for entry in report["images"]}
    if len(report["images"]) != len(TARGETS) or set(images) != set(TARGETS):
        raise ValueError("The registry report must cover exactly the runtime and dashboard.")
    prepared = {(entry["image"], entry["platform"]): entry["image_id"] for entry in manifest["images"]}
    if len(manifest["images"]) != len(TARGETS) * len(PLATFORMS) or len(prepared) != len(manifest["images"]):
        raise ValueError("The source manifest must cover four different images.")

    for target, image in images.items():
        repository, _, tag = image["tag"].rpartition(":")
        index_repository, _, index_digest = image["reference"].rpartition("@")
        if (tag != version or repository != index_repository or not repository.endswith(f"-{target}")
                or not DIGEST.fullmatch(index_digest)):
            raise ValueError(f"The {target} reference does not identify the requested version and index digest.")
        platforms = {entry["platform"]: entry for entry in image["images"]}
        if len(image["images"]) != len(PLATFORMS) or set(platforms) != set(PLATFORMS):
            raise ValueError(f"The {target} image must cover Linux AMD64 and ARM64.")
        for platform, entry in platforms.items():
            arch = platform.split("/")[1]
            name = f"beetlist-{target}:rehearsal"
            inventory = read_json(bundle / "inventories" / arch / f"{target}.json")
            image_id = entry["image_id"]
            if (not DIGEST.fullmatch(image_id) or not DIGEST.fullmatch(entry["manifest_digest"])
                    or prepared.get((name, platform)) != image_id
                    or (inventory["source_revision"], inventory["platform"], inventory["image_id"]) !=
                    (revision, platform, image_id)):
                raise ValueError(f"The prepared {platform} {target} inventory does not match the registry report.")
            notices = bundle / "notices" / "images" / arch / f"{target}-notices.tar.gz"
            with tarfile.open(notices) as notice_archive:
                member = notice_archive.getmember("inventory.json")
                if not member.isfile():
                    raise ValueError(f"Invalid notice inventory for {platform} {target}.")
                with notice_archive.extractfile(member) as notice_inventory:
                    if json.load(notice_inventory) != inventory:
                        raise ValueError(f"The image notices do not match the inventory for {platform} {target}.")

    with tarfile.open(bundle / "sources" / f"beetlist-{revision[:12]}.tar.gz") as source:
        if source.pax_headers.get("comment") != revision:
            raise ValueError("The BeetList source archive does not identify the verified Git revision.")
    return revision


def bundle_sources(bundle, registry_report, version, output):
    bundle = bundle.resolve(strict=True)
    output = output.resolve()
    if output.is_relative_to(bundle) or output.exists():
        raise ValueError("Use a new output directory outside the prepared bundle.")
    paths = {}
    for path in sorted(bundle.rglob("*")):
        name = path.relative_to(bundle).as_posix()
        if path.is_symlink() or not name.isprintable() or "\\" in name:
            raise ValueError(f"Unsupported bundle entry {name!r}.")
        if path.is_file() and name not in {REPORT_NAME, CHECKSUM_NAME}:
            paths[name] = path
        elif not (path.is_dir() or path.is_file()):
            raise ValueError(f"Unsupported bundle entry {name!r}.")
    report = read_json(registry_report)
    revision = verify_bundle(bundle, report, version)
    filename = f"beetlist-source-and-notices-{revision[:7]}.zip"
    report_data = (json.dumps(report, indent=2) + "\n").encode()
    checksums = {name: sha256(path) for name, path in paths.items()}
    checksums[REPORT_NAME] = hashlib.sha256(report_data).hexdigest()
    inner_manifest = "".join(f"{digest}  {name}\n" for name, digest in sorted(checksums.items()))

    with TemporaryDirectory(prefix=".release-bundle-", dir=output.parent) as temp:
        asset = Path(temp) / filename
        with ZipFile(asset, "w") as archive:
            for name, path in paths.items():
                compression = ZIP_DEFLATED if path.suffix in {".json", ".md", ".txt"} else ZIP_STORED
                archive.write(path, name, compress_type=compression)
            archive.writestr(REPORT_NAME, report_data, compress_type=ZIP_DEFLATED)
            archive.writestr(CHECKSUM_NAME, inner_manifest, compress_type=ZIP_DEFLATED)

        with ZipFile(asset) as archive:
            for name, digest in checksums.items():
                with archive.open(name) as contents:
                    if hashlib.file_digest(contents, "sha256").hexdigest() != digest:
                        raise ValueError(f"Archive verification failed for {name}.")
            if archive.read(CHECKSUM_NAME) != inner_manifest.encode():
                raise ValueError("Archive verification failed for SHA256SUMS.")

        checksum_file = Path(temp) / CHECKSUM_NAME
        checksum_file.write_text(f"{sha256(asset)}  {filename}\n", encoding="utf-8", newline="\n")
        output.mkdir()
        asset.rename(output / filename)
        checksum_file.rename(output / CHECKSUM_NAME)
    return output / filename


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--version", required=True, help="Promoted version tag")
    parser.add_argument("bundle", type=Path, help="Prepared source and notices directory")
    parser.add_argument("registry_report", type=Path, help="Final registry verification JSON")
    parser.add_argument("output", type=Path, help="New directory for the ZIP and SHA256SUMS")
    args = parser.parse_args()
    if not re.fullmatch(r"v[0-9][A-Za-z0-9.-]*", args.version):
        parser.error("Use a version tag.")
    try:
        asset = bundle_sources(args.bundle, args.registry_report, args.version, args.output)
    except (OSError, KeyError, TypeError, ValueError, BadZipFile, tarfile.TarError) as error:
        parser.exit(1, f"Could not bundle release sources: {error}\n")
    print(asset)
    print(asset.with_name(CHECKSUM_NAME))


if __name__ == "__main__":
    main()
