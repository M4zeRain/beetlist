"""Remember what the monitor can download with, because the dashboard doesn't have its settings."""

import logging
from pathlib import Path

import mornye_version
import state_store
from state_store import _read_json, _write_json


LOG = logging.getLogger(__name__)
# What is connected, and the Compose default for upgrades.
REPORTED = ("lossless", "soulseek", "web", "automatic_upgrades")


def _path() -> Path:
    return state_store.STATE_DIR / ".download-sources.json"


def load() -> dict:
    try:
        saved = _read_json(_path())
    except (OSError, ValueError):
        return {}
    if not isinstance(saved, dict):
        return {}
    known = {name: saved[name] for name in REPORTED if isinstance(saved.get(name), bool)}
    providers = saved.get("providers")
    if isinstance(providers, list) and all(isinstance(provider, str) for provider in providers):
        known["providers"] = providers
    if mornye := mornye_version.valid(saved.get("mornye")):
        known["mornye"] = mornye
    return known


def remember(**changes) -> None:
    """Save some of the reported names, the lossless providers in their order, or the Mornye version."""
    saved = load()
    updated = {name: value for name, value in {**saved, **changes}.items() if value is not None}
    if updated == saved:
        return
    try:
        _write_json(_path(), updated)
    except OSError:
        LOG.warning("Could not save the download sources.", exc_info=True)
