"""Shared audio automation settings, with defaults for existing deployments."""

from dataclasses import asdict, dataclass
from datetime import timedelta
from pathlib import Path

from playlist_config import MAX_INTERVAL_SECONDS, is_settings_database, open_settings


DEFAULT_AUDIO_INTERVAL = 1800
MAX_DOWNLOAD_HISTORY = 1000
MAX_REPLACEMENT_HISTORY = 100
MAX_SUCCESS_HISTORY = 1000
DEFAULT_RETRY_LIMIT_DAYS = 7
MAX_RETRY_LIMIT_DAYS = 90


@dataclass(frozen=True)
class AudioSettings:
    interval_seconds: int | None = None
    download_history_limit: int = 100
    replacement_history_limit: int = 10
    success_history_limit: int = 100
    retry_limit_days: int = DEFAULT_RETRY_LIMIT_DAYS

    @property
    def retry_limit(self) -> timedelta:
        return timedelta(days=self.retry_limit_days)

    def public(self, default_interval: int = DEFAULT_AUDIO_INTERVAL) -> dict:
        return {**asdict(self), "interval_seconds": self.interval_seconds or default_interval}


def saved_retry_limit(db) -> int:
    if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audio_retry_settings'").fetchone():
        row = db.execute("SELECT limit_days FROM audio_retry_settings WHERE id = 1").fetchone()
        if row is not None:
            return row[0]
    return DEFAULT_RETRY_LIMIT_DAYS


def load_audio_settings(path: Path) -> AudioSettings:
    if is_settings_database(path):
        with open_settings(path) as db:
            retry_limit = saved_retry_limit(db)
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='audio_settings'").fetchone():
                row = db.execute("SELECT * FROM audio_settings WHERE id = 1")
                values = row.fetchone()
                if values is not None:
                    data = {field[0]: value for field, value in zip(row.description, values) if field[0] != "id"}
                    return AudioSettings(**data, retry_limit_days=retry_limit)
            return AudioSettings(retry_limit_days=retry_limit)
    return AudioSettings()


def save_audio_settings(path: Path, values: dict) -> AudioSettings:
    ranges = {"interval_seconds": (60, MAX_INTERVAL_SECONDS), "download_history_limit": (1, MAX_DOWNLOAD_HISTORY),
              "replacement_history_limit": (1, MAX_REPLACEMENT_HISTORY),
              "success_history_limit": (1, MAX_SUCCESS_HISTORY),
              "retry_limit_days": (1, MAX_RETRY_LIMIT_DAYS)}
    required = ranges.keys() - {"success_history_limit", "retry_limit_days"}
    if not isinstance(values, dict) or not required <= values.keys() <= ranges.keys() or any(
        type(value) is not int or not ranges[key][0] <= value <= ranges[key][1]
        for key, value in values.items()
    ):
        raise ValueError("Invalid audio automation settings")
    with open_settings(path, mode="rw") as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS audio_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            interval_seconds INTEGER NOT NULL,
            download_history_limit INTEGER NOT NULL,
            replacement_history_limit INTEGER NOT NULL,
            success_history_limit INTEGER NOT NULL DEFAULT 100
        )""")
        if "success_history_limit" not in {row[1] for row in db.execute("PRAGMA table_info(audio_settings)")}:
            db.execute("ALTER TABLE audio_settings ADD COLUMN success_history_limit INTEGER NOT NULL DEFAULT 100")
        current = db.execute("SELECT success_history_limit FROM audio_settings WHERE id = 1").fetchone()
        settings = AudioSettings(**{"success_history_limit": current[0] if current else 100,
                                    "retry_limit_days": saved_retry_limit(db), **values})
        db.execute("""INSERT INTO audio_settings VALUES (1, ?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET interval_seconds=excluded.interval_seconds,
                download_history_limit=excluded.download_history_limit,
                replacement_history_limit=excluded.replacement_history_limit,
                success_history_limit=excluded.success_history_limit""",
                   (settings.interval_seconds, settings.download_history_limit, settings.replacement_history_limit,
                    settings.success_history_limit))
        # An older image can't load a new audio_settings column after a rollback, so this has its own table.
        db.execute("""CREATE TABLE IF NOT EXISTS audio_retry_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1), limit_days INTEGER NOT NULL
        )""")
        db.execute("""INSERT INTO audio_retry_settings VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET limit_days=excluded.limit_days""", (settings.retry_limit_days,))
    return settings
