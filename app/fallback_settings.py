"""Persist automated fallback choices in the shared settings database."""

from dataclasses import dataclass
from pathlib import Path

from playlist_config import is_settings_database, open_settings


@dataclass(frozen=True)
class FallbackSettings:
    search_enabled: bool = True
    auto_import: bool = False
    replacement_search_enabled: bool = False


def saved_replacement_search(db) -> bool:
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='replacement_fallback_settings' AND type='table'").fetchone():
        row = db.execute("SELECT search_enabled FROM replacement_fallback_settings WHERE id=1").fetchone()
        if row is not None:
            return bool(row[0])
    return False


def load_fallback_settings(config_file: Path) -> FallbackSettings:
    if not is_settings_database(config_file):
        return FallbackSettings()
    with open_settings(config_file) as db:
        search, auto_import = True, False
        if db.execute("SELECT 1 FROM sqlite_master WHERE name='fallback_settings' AND type='table'").fetchone():
            row = db.execute("SELECT search_enabled, auto_import FROM fallback_settings WHERE id=1").fetchone()
            if row is not None:
                search, auto_import = map(bool, row)
        return FallbackSettings(search, auto_import, saved_replacement_search(db))


def save_fallback_settings(config_file: Path, values: dict) -> FallbackSettings:
    required = {"search_enabled", "auto_import"}
    if (not isinstance(values, dict) or not required <= values.keys() <= required | {"replacement_search_enabled"}
            or any(type(value) is not bool for value in values.values())):
        raise ValueError("Invalid fallback settings.")
    search = values["search_enabled"]
    auto_import = search and values["auto_import"]
    with open_settings(config_file, mode="rw") as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS fallback_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            search_enabled INTEGER NOT NULL CHECK (search_enabled IN (0, 1)),
            auto_import INTEGER NOT NULL CHECK (auto_import IN (0, 1))
        )""")
        db.execute("""INSERT INTO fallback_settings VALUES (1, ?, ?)
            ON CONFLICT(id) DO UPDATE SET search_enabled=excluded.search_enabled, auto_import=excluded.auto_import""",
                   (search, auto_import))
        if "replacement_search_enabled" in values:
            replacement_search = values["replacement_search_enabled"]
            # Keep the original table compatible with older dashboard images.
            db.execute("""CREATE TABLE IF NOT EXISTS replacement_fallback_settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                search_enabled INTEGER NOT NULL CHECK (search_enabled IN (0, 1))
            )""")
            db.execute("""INSERT INTO replacement_fallback_settings VALUES (1, ?)
                ON CONFLICT(id) DO UPDATE SET search_enabled=excluded.search_enabled""", (replacement_search,))
        else:
            replacement_search = saved_replacement_search(db)
    return FallbackSettings(search, auto_import, replacement_search)
