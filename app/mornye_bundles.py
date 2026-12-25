"""Install the verified Mornye bundles used by BeetList."""

import hashlib
import os
import re
from pathlib import Path

from mornye_version import DOES_NOT_FIT, PROBLEMS, has_other_extensions


BUNDLE_SHA256 = {
    "utilities.sflx": "6b6cb717386d4e326f9108bc565418e614fa343477c3d77f58c831b4b9eb8ff9",
    "qobuz-web.sflx": "778236aceaa91cbec55462b7aae110c8dd922c866b94642314529a6783b4816e",
    "tidal-web.sflx": "54f843f81b7b4f912540975c52550c8f65d4a644154724cffef798147ca19d02",
    "deezer.sflx": "86f3efb1068c2cc07fe197de623962e6d35c171669a732c72cb4c6be77cf43d2",
    "amzn.sflx": "8cf44b0fbc737c25c9e342c70eb470710f9659f4c8e67e65763f27063f932c53",
}
CHECKSUM_FILE = "bundles.sha256"


PROVIDER_BUNDLES = {
    "ext:tidal-web": "tidal-web.sflx",
    "ext:qobuz-web": "qobuz-web.sflx",
    "ext:deezer": "deezer.sflx",
    "ext:amazon": "amzn.sflx",
}


def configured_providers() -> list[str]:
    providers = os.environ.get("BEETLIST_MORNYE_PROVIDERS", "ext:qobuz-web").split()
    if not providers or len(providers) != len(set(providers)) or set(providers) - PROVIDER_BUNDLES.keys():
        raise ValueError("BEETLIST_MORNYE_PROVIDERS must list distinct supported extensions in priority order")
    return providers


def expected_checksums(directory: Path) -> dict[str, str]:
    """Return the operator's checksums if there are any, because another Mornye version can need newer bundles."""
    try:
        lines = (directory / CHECKSUM_FILE).read_text(encoding="utf-8").splitlines()
    except FileNotFoundError:
        return BUNDLE_SHA256
    checksums = {}
    for line in lines:
        if not line.strip() or line.startswith("#"):
            continue
        row = re.fullmatch(r"([0-9a-fA-F]{64}) [ *](\S+)\s*", line)
        if row is None:
            raise RuntimeError(f"{CHECKSUM_FILE} must have the format that sha256sum writes")
        checksums[row[2]] = row[1].lower()
    return checksums


def install_bundles(directory: Path) -> None:
    names = ["utilities.sflx", *(PROVIDER_BUNDLES[provider] for provider in configured_providers())]
    checksums = expected_checksums(directory)
    for name in names:
        expected = checksums.get(name)
        if expected is None:
            raise RuntimeError(f"{CHECKSUM_FILE} has no checksum for {name}")
        bundle = directory / name
        if hashlib.sha256(bundle.read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"Mornye bundle checksum mismatch: {name}")

    if has_other_extensions():
        # The worker still starts and tells the monitor, so that the other sources go on.
        print(f"{DOES_NOT_FIT}: {PROBLEMS['extensions']}.", flush=True)
        return
    from mornye.extensions import ExtensionManager

    manager = ExtensionManager(auto_install_downloads=False)
    for name in names:
        manager.install_from_file(directory / name)
