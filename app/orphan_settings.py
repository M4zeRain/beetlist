"""Store the grace period for moving orphaned files to recoverable trash."""

from pathlib import Path

from playlist_config import is_settings_database, open_settings


DEFAULT_GRACE_DAYS = 14
MAX_GRACE_DAYS = 36500
RETENTION_FIELDS = ("orphan_trash_days", "incorrect_copy_days", "superseded_copy_days")


def load_orphan_grace_days(path: Path) -> int:
    if is_settings_database(path):
        with open_settings(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='orphan_settings'").fetchone():
                saved = db.execute("SELECT grace_days FROM orphan_settings WHERE id = 1").fetchone()
                if saved is not None:
                    return saved[0]
    return DEFAULT_GRACE_DAYS


def load_trash_retention(path: Path) -> dict[str, int | None]:
    if is_settings_database(path):
        with open_settings(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='trash_retention'").fetchone():
                saved = db.execute("SELECT " + ", ".join(RETENTION_FIELDS) + " FROM trash_retention WHERE id = 1").fetchone()
                if saved is not None:
                    return dict(zip(RETENTION_FIELDS, saved))
    return dict.fromkeys(RETENTION_FIELDS)


def save_orphan_grace_days(path: Path, days: int, retention: dict | None = None) -> None:
    if type(days) is not int or not 0 <= days <= MAX_GRACE_DAYS:
        raise ValueError(f"Enter a whole number from 0 to {MAX_GRACE_DAYS}.")
    if retention is not None and (retention.keys() != set(RETENTION_FIELDS) or any(
        value is not None and (type(value) is not int or not 1 <= value <= MAX_GRACE_DAYS)
        for value in retention.values()
    )):
        raise ValueError(f"Retention must be blank or a whole number from 1 to {MAX_GRACE_DAYS}.")
    with open_settings(path, mode="rw") as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute(f"""CREATE TABLE IF NOT EXISTS orphan_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1),
            grace_days INTEGER NOT NULL CHECK (grace_days BETWEEN 0 AND {MAX_GRACE_DAYS})
        )""")
        db.execute("""INSERT INTO orphan_settings VALUES (1, ?)
            ON CONFLICT(id) DO UPDATE SET grace_days=excluded.grace_days""", (days,))

        if retention is not None:
            db.execute(f"""CREATE TABLE IF NOT EXISTS trash_retention (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                orphan_trash_days INTEGER CHECK (orphan_trash_days BETWEEN 1 AND {MAX_GRACE_DAYS}),
                incorrect_copy_days INTEGER CHECK (incorrect_copy_days BETWEEN 1 AND {MAX_GRACE_DAYS}),
                superseded_copy_days INTEGER CHECK (superseded_copy_days BETWEEN 1 AND {MAX_GRACE_DAYS})
            )""")
            db.execute("INSERT OR REPLACE INTO trash_retention VALUES (1, ?, ?, ?)",
                       tuple(retention[key] for key in RETENTION_FIELDS))
