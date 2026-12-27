"""Store what happens to songs that no playlist uses any more, and how long files stay in the trash."""

import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from failure_backoff import iso, now_utc
from playlist_config import is_settings_database, open_settings
from state_store import load_orphan_report


DEFAULT_GRACE_DAYS = 14
MAX_GRACE_DAYS = 36500
RETENTION_FIELDS = ("orphan_trash_days", "incorrect_copy_days", "superseded_copy_days")
# Keep a song that its last playlist dropped, or move it to the trash after some days or at the next check.
CHOICES = ("keep", "days", "now")


@dataclass(frozen=True)
class LeavingRule:
    choice: str = "days"
    days: int = DEFAULT_GRACE_DAYS
    # Songs were kept until this time, so the days start then for those that were removed earlier.
    since: datetime | None = None
    # The user kept the songs that were removed up to this time, when a new choice would have moved them at once.
    stays_before: datetime | None = None

    def moves_at(self, removed_at: datetime) -> datetime | None:
        """Return when a song can move to the trash, or None if it stays."""
        if self.choice == "keep" or self.stays_before and removed_at <= self.stays_before:
            return None
        return (max(removed_at, self.since) if self.since else removed_at) + self.wait

    @property
    def wait(self) -> timedelta:
        return timedelta(days=self.days if self.choice == "days" else 0)

    @property
    def grace_days(self) -> int:
        """Return the rule as the one number that BeetList had before it could keep songs."""
        return {"keep": MAX_GRACE_DAYS, "days": self.days, "now": 0}[self.choice]


def load_orphan_grace_days(path: Path) -> int:
    if is_settings_database(path):
        with open_settings(path) as db:
            if db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='orphan_settings'").fetchone():
                saved = db.execute("SELECT grace_days FROM orphan_settings WHERE id = 1").fetchone()
                if saved is not None:
                    return saved[0]
    return DEFAULT_GRACE_DAYS


def load_leaving_rule(path: Path) -> LeavingRule:
    days = load_orphan_grace_days(path)
    earlier = LeavingRule("days", days) if days else LeavingRule("now")
    if not is_settings_database(path):
        return earlier
    with open_settings(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='leaving_songs'").fetchone():
            return earlier
        saved = db.execute("SELECT choice, days, since, stays_before FROM leaving_songs WHERE id = 1").fetchone()
    if saved is None:
        return earlier
    rule = LeavingRule(*saved[:2], *(value and datetime.fromisoformat(value) for value in saved[2:]))
    # An older version changes only its own number.
    return rule if days == MAX_GRACE_DAYS else LeavingRule(earlier.choice, earlier.days, rule.since, rule.stays_before)


def next_rule(saved: LeavingRule, choice: str, days: int, *, keep_due: bool = False) -> LeavingRule:
    """Return the rule after the user's choice. `keep_due` keeps the songs that it would move at once."""
    if choice not in CHOICES or type(days) is not int or not 1 <= days <= MAX_GRACE_DAYS:
        raise ValueError(f"Enter a whole number of days from 1 to {MAX_GRACE_DAYS}.")
    now = now_utc()
    since = now if saved.choice == "keep" != choice else saved.since
    rule = LeavingRule(choice, days, since, saved.stays_before)
    if keep_due and choice != "keep":
        limit = now - rule.wait
        rule = LeavingRule(choice, days, since, max(limit, saved.stays_before) if saved.stays_before else limit)
    return rule


def trash_is_managed() -> bool:
    """Return whether the monitor moves songs to the trash by itself, which its last report says."""
    try:
        report = load_orphan_report()
    except ValueError as error:
        raise OSError("The trash report is unreadable") from error
    return isinstance(report, dict) and report.get("maintenance_enabled") is True


def songs_due_at_once(path: Path, rule: LeavingRule) -> int | None:
    """Count the songs that the new rule moves to the trash at the next check, but the saved one wouldn't.

    Without a complete report, nobody knows. A rule that moves nothing sooner needs no report.
    """
    managed, report = trash_is_managed(), load_orphan_report()
    now, saved = now_utc(), load_leaving_rule(path)
    if report is not None and not managed or rule.choice == "keep" or (rule.wait > timedelta(0) if saved.choice == "keep" else rule.wait >= saved.wait):
        return 0
    if report is None or report.get("leaving_known") is False:
        return None

    def moves(which: LeavingRule, removed_at: datetime) -> bool:
        return (moves_at := which.moves_at(removed_at)) is not None and moves_at <= now

    removed = [datetime.fromisoformat(row["orphaned_at"]) for row in report["tracks"] if row.get("status") in ("waiting", "eligible", "kept")]
    return sum(moves(rule, date) and not moves(saved, date) for date in removed)


def save_leaving_rule(path: Path, choice: str, days: int, retention: dict | None = None, *, keep_due: bool = False) -> None:
    write_rule(path, next_rule(load_leaving_rule(path), choice, days, keep_due=keep_due), retention)


def protect_kept_songs(path: Path) -> None:
    """Let an older version wait as long as it can from now on, because it would move the songs that the user keeps one by one."""
    if is_settings_database(path) and load_orphan_grace_days(path) != MAX_GRACE_DAYS:
        write_rule(path, load_leaving_rule(path))


def write_rule(path: Path, rule: LeavingRule, retention: dict | None = None) -> None:
    check_retention(retention)
    with open_settings(path, mode="rw") as db, db:
        db.execute("BEGIN IMMEDIATE")
        db.execute("""CREATE TABLE IF NOT EXISTS leaving_songs (
            id INTEGER PRIMARY KEY CHECK (id = 1), choice TEXT NOT NULL, days INTEGER NOT NULL, since TEXT, stays_before TEXT
        )""")
        db.execute("INSERT OR REPLACE INTO leaving_songs VALUES (1, ?, ?, ?, ?)",
                   (rule.choice, rule.days, rule.since and iso(rule.since), rule.stays_before and iso(rule.stays_before)))
        # After a rollback, an older version knows neither the choice nor the kept songs.
        write_days(db, MAX_GRACE_DAYS, retention)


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
    check_retention(retention)
    with open_settings(path, mode="rw") as db, db:
        db.execute("BEGIN IMMEDIATE")
        write_days(db, days, retention)


def check_retention(retention: dict | None) -> None:
    if retention is not None and (retention.keys() != set(RETENTION_FIELDS) or any(
        value is not None and (type(value) is not int or not 1 <= value <= MAX_GRACE_DAYS)
        for value in retention.values()
    )):
        raise ValueError(f"Retention must be blank or a whole number from 1 to {MAX_GRACE_DAYS}.")


def write_days(db: sqlite3.Connection, days: int, retention: dict | None) -> None:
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
