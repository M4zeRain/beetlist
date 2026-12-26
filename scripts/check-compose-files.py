#!/usr/bin/env python3
"""Check that every setup in the deployment guide gives a valid Compose project. This starts nothing."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path


REPO = Path(__file__).resolve().parent.parent
MONITOR_OVERLAYS = ("compose.soulseek.yaml", "compose.orphan-report.yaml", "compose.lossless-approval.yaml",
                    "compose.trash-maintenance.yaml", "compose.playlist-cover-management.yaml", "compose.ytptube.yaml", "compose.own-music.yaml")
DASHBOARD_OVERLAYS = ("compose.playlist-settings.yaml", "compose.dashboard.covers.yaml", "compose.dashboard.review.yaml",
                      "compose.dashboard.library.yaml", "compose.dashboard.own-music.yaml", "compose.dashboard.own-music-uploads.yaml")
MORNYE_VERSION = "compose.mornye-version.yaml"
BASES = {
    "compose.deploy.yaml": ({"beetlist", "downloader"}, (*MONITOR_OVERLAYS, MORNYE_VERSION)),
    "compose.downloads.yaml": ({"beetlist", "dashboard"}, (*MONITOR_OVERLAYS, *DASHBOARD_OVERLAYS)),
    "compose.full-example.yaml": ({"beetlist", "downloader", "gluetun", "dashboard"}, (*MONITOR_OVERLAYS, *DASHBOARD_OVERLAYS, MORNYE_VERSION)),
}
MORNYE = "BEETLIST_MORNYE_BUNDLE_DIR"
OWN_MUSIC_LIMITS = ("BEETLIST_OWN_MUSIC_MAX_FILE_GB", "BEETLIST_OWN_MUSIC_MAX_IMPORT_GB")
SETTINGS = {
    **{f"BEETLIST_{name}_HOST_DIR": f"/srv/{name.lower()}" for name in (
        "CONFIG", "STATE", "BEETS", "MEDIA", "PLAYLIST", "TRASH", "DASHBOARD_ACCOUNT", "PLAYLIST_COVERS", "SLSKD_DOWNLOAD", "OWN_MUSIC")},
    **{f"BEETLIST_{name}_HOST_FILE": f"/srv/{name.lower()}" for name in ("DASHBOARD_SECRET", "SLSKD_API_KEY", "YTPTUBE_API_KEY", "WIREGUARD")},
    "BEETLIST_DASHBOARD_HOSTS": "beetlist.test", "BEETLIST_DASHBOARD_PROXY_NETWORK": "proxy",
    "BEETLIST_SLSKD_URL": "http://slskd:5030", "BEETLIST_SLSKD_NETWORK": "slskd", MORNYE: "/srv/bundles",
    "BEETLIST_MORNYE_IMAGE": "example.test/mornye:next", **dict.fromkeys(OWN_MUSIC_LIMITS, "7"),
}


def project(*files: str, without: tuple[str, ...] = ()) -> dict:
    environment = {name: value for name, value in os.environ.items() if not name.startswith("BEETLIST_")}
    environment |= {name: value for name, value in SETTINGS.items() if name not in without}
    command = ["docker", "compose", "--env-file", os.devnull, *(part for file in files for part in ("-f", str(REPO / file))),
               "config", "--format", "json"]
    result = subprocess.run(command, env=environment, capture_output=True, text=True, timeout=60)
    if result.returncode:
        raise ValueError(result.stderr.strip())
    return json.loads(result.stdout)


def check(base: str, *overlays: str) -> str | None:
    """Return what is wrong with this combination."""
    services = BASES[base][0] | ({"ytptube"} if "compose.ytptube.yaml" in overlays else set())
    uses_mornye = "downloader" in services
    try:
        found = project(base, *overlays, without=() if uses_mornye else (MORNYE,))
    except (ValueError, subprocess.SubprocessError) as error:
        return str(error)
    if found["services"].keys() != services:
        return f"Unexpected services: {', '.join(sorted(found['services']))}"
    monitor = found["services"]["beetlist"]
    if ("BEETLIST_DOWNLOADER_EXECUTABLE" in monitor["environment"]) != uses_mornye:
        return "The monitor's downloader doesn't match the services."
    if "dashboard" in services and found["services"]["dashboard"]["environment"].get("BEETLIST_LIBRARY_ONLY"):
        return "The dashboard says that this installation doesn't download."
    if "compose.dashboard.library.yaml" in overlays:
        library = {service: mount for service in ("beetlist", "dashboard") for mount in found["services"][service]["volumes"]
                   if mount["source"] == SETTINGS["BEETLIST_MEDIA_HOST_DIR"]}
        if len(library) != 2 or library["dashboard"]["target"] != library["beetlist"]["target"]:
            return "The dashboard doesn't see the library where the monitor does."
        if not library["dashboard"].get("read_only"):
            return "The dashboard can change the library."
    for overlay, service in (("compose.own-music.yaml", "beetlist"), ("compose.dashboard.own-music.yaml", "dashboard")):
        if overlay in overlays:
            folder, settings = SETTINGS["BEETLIST_OWN_MUSIC_HOST_DIR"], found["services"][service]
            mounts = {mount["target"]: (mount["source"], not mount.get("read_only")) for mount in settings["volumes"]
                      if mount["source"].startswith(folder)}
            expected = {"/own-music": (folder, service == "beetlist")}
            if service == "dashboard" and "compose.dashboard.own-music-uploads.yaml" in overlays:
                expected["/own-music/uploads"] = (f"{folder}/uploads", True)
            if mounts != expected:
                return f"The import folder is wrong in the service {service}."
            if any(settings["environment"].get(name) != SETTINGS[name] for name in OWN_MUSIC_LIMITS):
                return f"The limits for your own music don't reach the service {service}."
    if "--library-only" in (monitor.get("command") or ()):
        return "The monitor doesn't download."
    if "compose.soulseek.yaml" in overlays and "slskd" not in monitor["networks"]:
        return "The monitor can't reach slskd."
    if uses_mornye:
        chosen = found["services"]["downloader"]["build"].get("args", {}).get("MORNYE_IMAGE")
        if chosen != (SETTINGS["BEETLIST_MORNYE_IMAGE"] if MORNYE_VERSION in overlays else None):
            return "The downloader is built from another Mornye than the chosen one."
    if "ytptube" in services:
        ytptube = found["services"]["ytptube"]
        if not monitor["networks"].keys() & ytptube["networks"].keys():
            return "The monitor can't reach YTPTube."
        if [port.get("host_ip") for port in ytptube["ports"]] != ["127.0.0.1"]:
            return "YTPTube's page is open to other machines."
    return None


def main() -> int:
    needs = {"compose.lossless-approval.yaml": "compose.orphan-report.yaml", "compose.trash-maintenance.yaml": "compose.orphan-report.yaml",
             "compose.dashboard.own-music-uploads.yaml": "compose.dashboard.own-music.yaml"}
    setups = []
    for base, (_, overlays) in BASES.items():
        setups += [(base,), (base, *overlays)]
        setups += [(base, *([needs[overlay]] if overlay in needs else []), overlay) for overlay in overlays]
    with ThreadPoolExecutor(4) as pool:
        problems = list(pool.map(lambda setup: check(*setup), setups))
    for setup, problem in zip(setups, problems):
        if problem:
            print(f"{' + '.join(setup)}: {problem}", file=sys.stderr)
    failed = sum(problem is not None for problem in problems)
    print(f"{len(setups) - failed} of {len(setups)} Compose setups are valid.")
    return 1 if failed else 0


if __name__ == "__main__":
    raise SystemExit(main())
