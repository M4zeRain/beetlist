"""Install the pinned Mornye bundles used by BeetList."""

import hashlib
import os
from pathlib import Path


BUNDLE_SHA256 = {
    "utilities.sflx": "6b6cb717386d4e326f9108bc565418e614fa343477c3d77f58c831b4b9eb8ff9",
    "qobuz-web.sflx": "778236aceaa91cbec55462b7aae110c8dd922c866b94642314529a6783b4816e",
    "tidal-web.sflx": "54f843f81b7b4f912540975c52550c8f65d4a644154724cffef798147ca19d02",
    "deezer.sflx": "86f3efb1068c2cc07fe197de623962e6d35c171669a732c72cb4c6be77cf43d2",
    "amzn.sflx": "8cf44b0fbc737c25c9e342c70eb470710f9659f4c8e67e65763f27063f932c53",
}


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


def install_bundles(directory: Path) -> None:
    from mornye.extensions import ExtensionManager

    names = ["utilities.sflx", *(PROVIDER_BUNDLES[provider] for provider in configured_providers())]
    for name in names:
        expected = BUNDLE_SHA256[name]
        bundle = directory / name
        if hashlib.sha256(bundle.read_bytes()).hexdigest() != expected:
            raise RuntimeError(f"Mornye bundle checksum mismatch: {name}")

    manager = ExtensionManager(auto_install_downloads=False)
    for name in names:
        manager.install_from_file(directory / name)
