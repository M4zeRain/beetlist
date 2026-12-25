"""Create the audio preset that BeetList uses in YTPTube, or compare the one that is already there."""

import os
import shlex
import sys

import requests

from ytptube_fallback import YTPTubeHTTPError, connection_settings, request


CLI = "--extract-audio --audio-format opus --format bestaudio/best --embed-metadata"
# With the ID, two recordings with the same title don't share a file.
TEMPLATE = "%(extractor_key)s-%(id)s.%(ext)s"
SHORT_OPTIONS = {"-x": "--extract-audio", "-f": "--format", "-o": "--output"}


def suggested_preset(name: str) -> dict[str, str]:
    return {"name": name, "description": "Audio for BeetList", "template": TEMPLATE, "cli": CLI}


def same_name(name: object, wanted: str) -> bool:
    # YTPTube saves names in lower case, with underscores for spaces.
    return isinstance(name, str) and "_".join(name.lower().split()) == "_".join(wanted.lower().split())


def find_preset(session: requests.Session, base_url: str, name: str) -> dict | None:
    page = pages = 1
    while page <= pages:
        with request(session, "GET", f"{base_url}/api/presets/", params={"page": page, "per_page": 100}) as response:
            payload = response.json()
        items = payload.get("items") if isinstance(payload, dict) else None
        if not isinstance(items, list):
            raise ValueError("YTPTube did not return its presets.")
        for preset in items:
            if isinstance(preset, dict) and same_name(preset.get("name"), name):
                return preset
        pages = payload["pagination"]["total_pages"]
        page += 1
    return None


def options(cli: str) -> dict[str, str | None]:
    found, name = {}, None
    for word in shlex.split(cli):
        if word.startswith("-"):
            name, equals, value = word.partition("=")
            name = SHORT_OPTIONS.get(name, name)
            found[name] = value if equals else None
        elif name is not None:
            found[name] = word
    return found


def compare(preset: dict) -> tuple[bool, list[str]]:
    """Return whether the preset makes Opus files, and how it differs. Values can be private, so name only the options."""
    try:
        found = options(preset.get("cli") or "")
    except ValueError:
        return False, ["its options can't be read"]
    suggested = options(CLI)
    differences = [f"without {name}" for name in suggested if name not in found]
    differences += [f"with another value for {name}" for name, value in suggested.items() if name in found and found[name] != value]
    differences += [f"also with {name}" for name in found if name not in suggested]
    if preset.get("template") != TEMPLATE:
        differences.append(f"with another file name template than {TEMPLATE}")
    return "--extract-audio" in found and found.get("--audio-format") == "opus", differences


def set_up(name: str) -> int:
    base_url, key = connection_settings()
    with requests.Session() as session:
        session.trust_env = False
        session.headers["Authorization"] = f"Bearer {key}"
        preset = find_preset(session, base_url, name)
        if preset is None:
            with request(session, "POST", f"{base_url}/api/presets/", json=suggested_preset(name)):
                pass
            print(f"Created the preset {name} in YTPTube. BeetList can use it now.")
            return 0
    makes_opus, differences = compare(preset)
    if not differences:
        print(f"The preset {name} is ready. Nothing was changed.")
        return 0
    print(f"YTPTube already has a preset {name}, so BeetList didn't change it. Compared with BeetList's own, it is:")
    for difference in differences:
        print(f"- {difference}")
    if "also with --download-archive" in differences and os.environ.get("BEETLIST_YTPTUBE_REMOVE_FINISHED") == "1":
        print("BeetList deletes finished downloads from this YTPTube, and the archive would then refuse the same link later.\n"
              "Use the preset without --download-archive, or rename it in YTPTube and run this again.")
        return 1
    if makes_opus:
        print("It makes Opus files, so BeetList can use it.")
        return 0
    print(f"BeetList can't use it, because it needs one Opus file per track. Use these options: {CLI}\n"
          "Or rename that preset in YTPTube and run this again.")
    return 1


def main() -> int:
    try:
        return set_up(os.environ.get("BEETLIST_YTPTUBE_PRESET") or "beetlist-opus")
    except YTPTubeHTTPError as error:
        problem = "YTPTube refused the API key. Check the key file." if error.status in (401, 403) else str(error)
    except requests.ConnectionError:
        problem = "BeetList can't reach YTPTube. Check that it runs and that the address is right."
    except requests.RequestException as error:
        problem = f"The request to YTPTube failed ({type(error).__name__})."
    except (OSError, KeyError, TypeError, ValueError) as error:
        problem = f"The preset couldn't be set up: {error}"
    print(problem, file=sys.stderr)
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
