"""Find upstream source files for a set of tested release image inventories."""

import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from urllib.error import URLError
from urllib.parse import quote
from urllib.request import urlopen


SNAPSHOT = "https://snapshot.debian.org"


def get_json(url: str) -> dict:
    with urlopen(url, timeout=20) as response:
        return json.load(response)


def pypi_sources(name: str, version: str) -> list[dict]:
    release = get_json(f"https://pypi.org/pypi/{quote(name, safe='')}/{quote(version, safe='')}/json")
    return [
        {"filename": file["filename"], "url": file["url"], "sha256": file["digests"]["sha256"]}
        for file in release["urls"] if file["packagetype"] == "sdist"
    ]


def debian_sources(name: str, version: str) -> list[dict]:
    release = get_json(f"{SNAPSHOT}/mr/package/{quote(name, safe='')}/{quote(version, safe='')}/srcfiles?fileinfo=1")
    files = []
    for item in release["result"]:
        sha1 = item["hash"]
        details = release["fileinfo"][sha1][0]
        files.append({"filename": details["name"], "url": f"{SNAPSHOT}/file/{sha1}", "sha1": sha1})
    return files


def package_record(package: tuple[str, str, str]) -> dict:
    ecosystem, name, version = package
    lookup = pypi_sources if ecosystem == "pypi" else debian_sources
    record = {"ecosystem": ecosystem, "name": name, "version": version, "files": []}
    try:
        record["files"] = sorted(lookup(name, version), key=lambda file: file["filename"])
    except (URLError, KeyError, ValueError, TimeoutError) as error:
        record["unresolved"] = str(error)
    else:
        if not record["files"]:
            record["unresolved"] = "The upstream index lists no source files."
    return record


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inventories", nargs="+", type=Path)
    args = parser.parse_args()
    inventories = [json.loads(path.read_text(encoding="utf-8")) for path in args.inventories]
    revisions = {image["source_revision"] for image in inventories}
    if len(revisions) != 1:
        parser.error("Use inventories from the same source revision.")

    packages = set()
    for image in inventories:
        packages.update(("pypi", p["name"], p["version"]) for p in image["python_packages"])
        packages.update(
            ("debian", p["source_package"], p["source_version"])
            for p in image["system_packages"]["packages"]
        )
    with ThreadPoolExecutor(max_workers=6) as pool:
        records = list(pool.map(package_record, sorted(packages)))

    interpreter_sources = [
        {"version": version, "url": f"https://www.python.org/ftp/python/{version}/Python-{version}.tar.xz"}
        for version in sorted({image["python_version"] for image in inventories})
    ]
    manifest = {
        "source_revision": revisions.pop(),
        "images": sorted(
            ({key: image[key] for key in ("image", "image_id", "platform")} for image in inventories),
            key=lambda image: (image["platform"], image["image"]),
        ),
        "cpython": interpreter_sources,
        "packages": records,
    }
    print(json.dumps(manifest, indent=2))
    return int(any("unresolved" in package for package in records))


if __name__ == "__main__":
    raise SystemExit(main())
