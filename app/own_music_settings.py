"""Store how BeetList treats the user's own music. Every import can decide differently."""

from pathlib import Path

from playlist_config import is_settings_database, open_settings


FIELDS = ("convert", "delete_originals", "upgrade")


def load_settings(path: Path) -> dict[str, bool]:
    if is_settings_database(path):
        with open_settings(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='own_music_settings'").fetchone():
                saved = db.execute(f"SELECT {', '.join(FIELDS)} FROM own_music_settings WHERE id = 1").fetchone()
                if saved is not None:
                    return dict(zip(FIELDS, map(bool, saved)))
    return dict.fromkeys(FIELDS, False)


def save_settings(path: Path, settings: object) -> None:
    if not isinstance(settings, dict) or settings.keys() != set(FIELDS) or any(type(value) is not bool for value in settings.values()):
        raise ValueError("Invalid settings.")
    with open_settings(path, mode="rw") as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("CREATE TABLE IF NOT EXISTS own_music_settings (id INTEGER PRIMARY KEY CHECK (id = 1), "
                   + ", ".join(f"{name} INTEGER NOT NULL CHECK ({name} IN (0, 1))" for name in FIELDS) + ")")
        db.execute("INSERT OR REPLACE INTO own_music_settings VALUES (1, ?, ?, ?)", tuple(settings[name] for name in FIELDS))
