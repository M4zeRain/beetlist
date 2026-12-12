"""List installed packages and the license files that ship in a release image."""

import hashlib
import io
import json
import shutil
import subprocess
import sys
import sysconfig
import tarfile
from importlib.metadata import distributions
from pathlib import Path


NOTICE_NAMES = ("license", "licence", "copying", "notice", "copyright")


def native_file(path: Path) -> dict | None:
    if ".so" not in path.name or not path.is_file():
        return None
    with path.open("rb") as binary:
        if binary.read(4) != b"\x7fELF":
            return None
        binary.seek(0)
        digest = hashlib.file_digest(binary, "sha256").hexdigest()
    extension_suffix = sysconfig.get_config_var("EXT_SUFFIX")
    is_extension = path.name.endswith((extension_suffix, ".abi3.so"))
    return {
        "path": str(path.absolute()),
        "kind": "python_extension" if is_extension else "shared_library",
        "sha256": digest,
    }


def python_packages() -> list[dict]:
    packages = []
    for package in distributions():
        metadata = package.metadata
        files = []
        native_files = []
        for entry in package.files or ():
            if entry.is_absolute() or ".." in entry.parts:
                continue
            path = Path(package.locate_file(entry))
            if entry.name.lower().startswith(NOTICE_NAMES) or "licenses" in entry.parts[:-1]:
                if path.is_file():
                    files.append(str(path.absolute()))
            if binary := native_file(path):
                native_files.append(binary)
        packages.append({
            "name": metadata["Name"],
            "version": package.version,
            "license_expression": metadata.get("License-Expression"),
            "license": metadata.get("License"),
            "license_classifiers": [
                classifier for classifier in metadata.get_all("Classifier", [])
                if classifier.startswith("License ::")
            ],
            "license_files": sorted(files),
            "native_files": sorted(native_files, key=lambda file: file["path"]),
        })
    return sorted(packages, key=lambda package: (package["name"].casefold(), package["version"]))


def system_packages() -> dict:
    if not shutil.which("dpkg-query"):
        return {"source": None, "packages": [], "note": "The image has no dpkg-query package inventory."}

    fields = (
        "${binary:Package}\t${Package}\t${Architecture}\t${Version}\t"
        "${source:Package}\t${source:Version}\t${db:Status-Status}\n"
    )
    output = subprocess.check_output(["dpkg-query", "-W", f"-f={fields}"], text=True)
    packages = []
    for line in output.splitlines():
        name, package, architecture, version, source_package, source_version, status = line.split("\t")
        if status != "installed":
            continue
        copyright_path = Path("/usr/share/doc") / package / "copyright"
        packages.append({
            "name": name,
            "version": version,
            "architecture": architecture,
            "source_package": source_package,
            "source_version": source_version,
            "copyright_file": str(copyright_path) if copyright_path.is_file() else None,
        })
    return {"source": "dpkg-query", "packages": sorted(packages, key=lambda package: package["name"])}


def additional_license_files() -> list[str]:
    candidates = [Path(sysconfig.get_path("stdlib")) / "LICENSE.txt"]
    common_licenses = Path("/usr/share/common-licenses")
    if common_licenses.is_dir():
        candidates.extend(common_licenses.iterdir())
    return sorted(str(path) for path in candidates if path.is_file())


def write_notice_archive(inventory: dict) -> None:
    paths = set(inventory["additional_license_files"])
    for package in inventory["python_packages"]:
        paths.update(package["license_files"])
    for package in inventory["system_packages"]["packages"]:
        if package["copyright_file"]:
            paths.add(package["copyright_file"])

    manifest = (json.dumps(inventory, indent=2) + "\n").encode()
    with tarfile.open(fileobj=sys.stdout.buffer, mode="w|gz", dereference=True) as archive:
        entry = tarfile.TarInfo("inventory.json")
        entry.size = len(manifest)
        archive.addfile(entry, io.BytesIO(manifest))
        for path in sorted(paths):
            archive.add(path, arcname=path.lstrip("/"), recursive=False)


if __name__ == "__main__":
    if sys.argv[1:] == ["--notices"]:
        write_notice_archive(json.load(sys.stdin))
    else:
        image, image_id, platform, source_revision = sys.argv[1:]
        json.dump({
            "image": image,
            "image_id": image_id,
            "platform": platform,
            "source_revision": source_revision,
            "python_version": sys.version.split()[0],
            "python_packages": python_packages(),
            "system_packages": system_packages(),
            "additional_license_files": additional_license_files(),
        }, sys.stdout, indent=2)
        print()
