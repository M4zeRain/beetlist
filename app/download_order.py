"""Describe where BeetList looks for a file, and in which order.

The dashboard doesn't have the monitor's or the downloader's settings, so the monitor saves what it knows.
"""

import logging
from pathlib import Path

import state_store
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)


def _path() -> Path:
    return state_store.STATE_DIR / ".download-sources.json"


def _load() -> dict:
    try:
        saved = _read_json(_path())
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    known = {name: saved[name] for name in ("soulseek", "web", "automatic_upgrades") if isinstance(saved.get(name), bool)}
    providers = saved.get("providers")
    if isinstance(providers, list) and all(isinstance(provider, str) for provider in providers):
        known["providers"] = providers
    return known


def remember(**changes) -> None:
    """Save what is connected or turned on (soulseek, web, automatic_upgrades), or the lossless providers in their order."""
    saved = _load()
    if (updated := {**saved, **changes}) == saved:
        return
    try:
        _write_json(_path(), updated)
    except OSError:
        LOG.warning("Could not save the download sources.", exc_info=True)


def download_order(settings) -> list[dict]:
    saved = _load()

    def connection(source: str) -> str:
        return {True: "on", False: "not_connected"}.get(saved.get(source), "unknown")

    def web(search: bool) -> dict:
        state = connection("web")
        # Without the search, YTPTube still downloads a link that the operator saved.
        return {"source": "web", "state": "link" if state == "on" and not search else state}

    lossless = {"source": "lossless", "state": "on", "providers": saved.get("providers", [])}
    soulseek = {"source": "soulseek", "state": connection("soulseek")}
    return [
        {"kind": "missing", "steps": [lossless, soulseek, web(settings.search_enabled)]},
        {"kind": "upgrade", "steps": [lossless, soulseek], "only_requested": saved.get("automatic_upgrades") is False},
        {"kind": "incorrect", "steps": [lossless, web(settings.replacement_search_enabled)]},
    ]
