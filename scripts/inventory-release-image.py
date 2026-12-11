"""List installed packages and the license files that ship in a release image."""

import json
import shutil
import subprocess
import sys
from importlib.metadata import distributions
from pathlib import Path


NOTICE_NAMES = ("license", "licence", "copying", "notice", "copyright")


def python_packages() -> list[dict]:
    packages = []
    for package in distributions():
        metadata = package.metadata
        files = []
        for entry in package.files or ():
            if entry.is_absolute() or ".." in entry.parts:
                continue
            if entry.name.lower().startswith(NOTICE_NAMES) or "licenses" in entry.parts[:-1]:
                path = Path(package.locate_file(entry))
                if path.is_file():
                    files.append(str(path.absolute()))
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


if __name__ == "__main__":
    image, image_id, platform, source_revision = sys.argv[1:]
    json.dump({
        "image": image,
        "image_id": image_id,
        "platform": platform,
        "source_revision": source_revision,
        "python_version": sys.version.split()[0],
        "python_packages": python_packages(),
        "system_packages": system_packages(),
    }, sys.stdout, indent=2)
    print()
