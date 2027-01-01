"""Save which download sources to use for what, in which order, and whether to look for upgrades."""

import os
from collections.abc import Collection
from dataclasses import dataclass
from pathlib import Path

import download_order
import mornye_version
import slskd_client
import soulseek_queue
import ytptube_fallback
from fallback_settings import load_fallback_settings, save_fallback_settings
from music_services import of_song
from playlist_config import is_settings_database, open_settings
from quality_goals import load_goals


# Both upgrade sources have lossless files, but Soulseek can take hours, so that order is fixed.
SOURCES = {"missing": ("lossless", "soulseek", "web"), "upgrade": ("lossless", "soulseek"), "incorrect": ("lossless", "soulseek", "web")}
KIND_NAMES = {"missing": "missing tracks", "upgrade": "lossless upgrades", "incorrect": "incorrect tracks"}
FIXED_ORDER = {"upgrade"}
UPGRADE_MODES = ("automatic", "ask", "never")


@dataclass(frozen=True)
class DownloadSettings:
    steps: dict[str, tuple[tuple[str, bool], ...]]
    upgrades: str
    import_web: bool
    review_soulseek: bool = True
    review_soulseek_upgrades: bool = True
    keep_slskd_history: bool = False

    def enabled(self, kind: str) -> tuple[str, ...]:
        if kind == "upgrade" and self.upgrades == "never":
            return ()
        return tuple(source for source, enabled in self.steps[kind] if enabled)

    def public(self) -> dict:
        return {"steps": {kind: [{"source": source, "enabled": enabled} for source, enabled in steps]
                          for kind, steps in self.steps.items()},
                "upgrades": self.upgrades, "import_web": self.import_web,
                "review_soulseek": self.review_soulseek, "review_soulseek_upgrades": self.review_soulseek_upgrades,
                "keep_slskd_history": self.keep_slskd_history}


def has_table(db, name: str) -> bool:
    return db.execute("SELECT 1 FROM sqlite_master WHERE name=? AND type='table'", (name,)).fetchone() is not None


def load_settings(config_file: Path, *, automatic: bool | None = None) -> DownloadSettings:
    """Return the saved choices. Without any, use the older fallback choices and the monitor's default for upgrades.

    Only the monitor has that default in its environment, so the dashboard passes on what the monitor reported.
    """
    if automatic is None:
        automatic = os.environ.get("BEETLIST_STAGE_LOSSLESS_UPGRADES") == "1"
    older = load_fallback_settings(config_file)
    default = {"missing": {"web": older.search_enabled}, "incorrect": {"web": older.replacement_search_enabled}}
    saved, mode, reviews, history = {kind: [] for kind in SOURCES}, None, (True, True), False
    if is_settings_database(config_file):
        with open_settings(config_file) as db:
            if has_table(db, "download_sources"):
                for kind, source, enabled in db.execute("SELECT kind, source, enabled FROM download_sources ORDER BY position"):
                    if source in SOURCES.get(kind, ()):
                        saved[kind].append((source, bool(enabled)))
            if has_table(db, "upgrade_settings"):
                mode = next((row[0] for row in db.execute("SELECT mode FROM upgrade_settings WHERE id=1")), None)
            if has_table(db, "soulseek_review"):
                reviews = next((tuple(map(bool, row)) for row in db.execute("SELECT missing, upgrades FROM soulseek_review WHERE id=1")), reviews)
            if has_table(db, "slskd_history"):
                history = db.execute("SELECT 1 FROM slskd_history WHERE keep=1").fetchone() is not None
    steps = {}
    for kind, sources in SOURCES.items():
        order = [source for source, _ in saved[kind]]
        enabled = {**{source: default.get(kind, {}).get(source, True) for source in sources}, **dict(saved[kind])}
        for number, source in enumerate(sources):
            if source not in order:
                # A source that is new in this version comes after the one that it follows by default.
                order.insert(order.index(sources[number - 1]) + 1 if saved[kind] and number else len(order), source)
        steps[kind] = tuple((source, enabled[source]) for source in order)
    return DownloadSettings(steps, mode if mode in UPGRADE_MODES else "automatic" if automatic else "ask",
                            older.auto_import and dict(steps["missing"])["web"], *reviews, history)


def parse_settings(values: object, *, keeps_history: bool) -> DownloadSettings:
    required, later = {"steps", "upgrades", "import_web"}, ("review_soulseek", "review_soulseek_upgrades", "keep_slskd_history")
    # A page that was opened before an update doesn't know these. The reviews stay on without an answer.
    if (not isinstance(values, dict) or not required <= values.keys() <= {*required, *later}
            or any(type(values.get(name, True)) is not bool for name in later)):
        raise ValueError("Invalid download settings.")
    rows, mode, import_web = values["steps"], values["upgrades"], values["import_web"]
    if (not isinstance(rows, dict) or rows.keys() != SOURCES.keys() or not isinstance(mode, str) or mode not in UPGRADE_MODES
            or type(import_web) is not bool):
        raise ValueError("Invalid download settings.")
    steps = {}
    for kind, sources in SOURCES.items():
        if not isinstance(rows[kind], list) or any(
            not isinstance(row, dict) or row.keys() != {"source", "enabled"} or not isinstance(row["source"], str)
            or type(row["enabled"]) is not bool for row in rows[kind]
        ):
            raise ValueError("Invalid download settings.")
        steps[kind] = tuple((row["source"], row["enabled"]) for row in rows[kind])
        order = tuple(source for source, _ in steps[kind])
        if sorted(order) != sorted(sources) or kind in FIXED_ORDER and order != sources:
            raise ValueError("Invalid download settings.")
    enabled = {kind: dict(rows) for kind, rows in steps.items()}
    return DownloadSettings(
        steps, mode, import_web and enabled["missing"]["web"],
        values.get("review_soulseek", True) or not enabled["missing"]["soulseek"],
        values.get("review_soulseek_upgrades", True) or not enabled["upgrade"]["soulseek"],
        values.get("keep_slskd_history", keeps_history))


def save_settings(config_file: Path, values: object) -> DownloadSettings:
    settings = parse_settings(values, keeps_history=load_settings(config_file).keep_slskd_history)
    # An older version reads these after a rollback. Import without review is only saved here.
    save_fallback_settings(config_file, {
        "search_enabled": dict(settings.steps["missing"])["web"], "auto_import": settings.import_web,
        "replacement_search_enabled": dict(settings.steps["incorrect"])["web"],
    })
    with open_settings(config_file, mode="rw") as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS download_sources (
            kind TEXT NOT NULL, source TEXT NOT NULL, position INTEGER NOT NULL,
            enabled INTEGER NOT NULL CHECK (enabled IN (0, 1)), PRIMARY KEY (kind, source)
        )""")
        db.execute("CREATE TABLE IF NOT EXISTS upgrade_settings (id INTEGER PRIMARY KEY CHECK (id = 1), mode TEXT NOT NULL)")
        db.execute("DELETE FROM download_sources")
        db.executemany("INSERT INTO download_sources VALUES (?, ?, ?, ?)", [
            (kind, source, position, enabled) for kind, steps in settings.steps.items() for position, (source, enabled) in enumerate(steps)])
        db.execute("INSERT INTO upgrade_settings VALUES (1, ?) ON CONFLICT(id) DO UPDATE SET mode=excluded.mode", (settings.upgrades,))
        db.execute("""CREATE TABLE IF NOT EXISTS soulseek_review (
            id INTEGER PRIMARY KEY CHECK (id = 1), missing INTEGER NOT NULL CHECK (missing IN (0, 1)),
            upgrades INTEGER NOT NULL CHECK (upgrades IN (0, 1))
        )""")
        db.execute("INSERT OR REPLACE INTO soulseek_review VALUES (1, ?, ?)", (settings.review_soulseek, settings.review_soulseek_upgrades))
        # An older version fills the table above by position, so this has its own.
        db.execute("CREATE TABLE IF NOT EXISTS slskd_history (id INTEGER PRIMARY KEY CHECK (id = 1), keep INTEGER NOT NULL CHECK (keep IN (0, 1)))")
        db.execute("INSERT OR REPLACE INTO slskd_history VALUES (1, ?)", (settings.keep_slskd_history,))
    return settings


def connected() -> frozenset[str]:
    """Return the sources that this monitor can use."""
    downloader = bool(os.environ.get("BEETLIST_DOWNLOADER_EXECUTABLE", "").strip())
    found = {"lossless": downloader and not (mornye_version.load() or {}).get("problem"),
             "soulseek": slskd_client.configured(), "web": ytptube_fallback.configured()}
    return frozenset(source for source, available in found.items() if available)


def for_song(sources: tuple[str, ...], track_id: object) -> tuple[str, ...]:
    """Leave out the sources that can't look for a song. The lossless providers find songs by the ID of a service that they know."""
    return sources if of_song(track_id).lossless else tuple(source for source in sources if source != "lossless")


def in_order(sources: tuple[str, ...], handling: str | None, track_id: str | None = None) -> tuple[str, ...]:
    """Return the sources for a song that can stay lossy. Only YTPTube has lossy files.

    If its FLAC gets converted, the lossless providers keep their place, because they find it by its exact ID. Soulseek
    can take hours, so it only gets the songs that nobody else has. A provider pause then leads straight to YTPTube.
    """
    sources = for_song(tuple(sources), track_id)
    if handling == "skip":
        return tuple(source for source in sources if source == "web")
    if handling == "keep":
        return tuple(sorted(sources, key=("web", "lossless", "soulseek").index))
    return tuple(sorted(sources, key="soulseek".__eq__)) if handling == "convert" else sources


def plan(config_file: Path, kind: str, handling: str | None = None, track_id: str | None = None) -> tuple[str, ...]:
    """Return the sources to ask, the first one first."""
    available = connected()
    return in_order(tuple(source for source in load_settings(config_file).enabled(kind) if source in available), handling, track_id)


def around_soulseek(config_file: Path, handling: str | None = None, track_id: str | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Return a missing track's sources before and after Soulseek, even if that was turned off in the meantime."""
    order, sources = in_order(tuple(source for source, _ in load_settings(config_file).steps["missing"]), handling, track_id), plan(config_file, "missing", handling, track_id)
    if "soulseek" not in order:
        return sources, ()
    place = order.index("soulseek")
    return (tuple(source for source in sources if order.index(source) < place),
            tuple(source for source in sources if order.index(source) > place))


class MissingSources:
    """The sources for each missing track. The goals of its playlists can change them."""

    def __init__(self, config_file: Path, *, soulseek: bool = True, current: dict[str, list[dict]] | None = None):
        self.config_file, self.soulseek, self.current = config_file, soulseek, current
        self.plans, self.parts = {}, {}
        self.read_goals()

    def read_goals(self) -> None:
        """Follow what someone changed since then. A round can take hours."""
        self.goals = load_goals(self.config_file, current=self.current)

    def handling(self, track_id: str) -> str | None:
        return self.goals.for_track(track_id)

    def plan(self, track_id: str) -> tuple[str, ...]:
        kind = handling, _ = self.handling(track_id), of_song(track_id).key
        if kind not in self.plans:
            self.plans[kind] = tuple(source for source in plan(self.config_file, "missing", handling, track_id) if self.soulseek or source != "soulseek")
        return self.plans[kind]

    def asked_before(self, track_id: str) -> set[str] | None:
        """Return the sources that had their turn before Soulseek in this song's round, or None if the order tells."""
        asked = soulseek_queue.asked_before(track_id)
        if asked is None and self.handling(track_id) == "convert":
            # A version that didn't save this kept the usual order for these songs.
            return set(around_soulseek(self.config_file)[0])
        return asked

    def around_soulseek(self, track_id: str, asked: Collection[str] | None = None) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Return the sources that had their turn before Soulseek, and those that are next.

        Without a saved turn, the order decides. The goal can have changed since then, and with it the order.
        """
        if asked is not None:
            return tuple(asked), tuple(source for source in self.plan(track_id) if source != "soulseek" and source not in asked)
        kind = handling, _ = self.handling(track_id), of_song(track_id).key
        if kind not in self.parts:
            self.parts[kind] = around_soulseek(self.config_file, handling, track_id)
        return self.parts[kind]


def library_only() -> bool:
    """Return whether this installation never downloads."""
    return os.environ.get("BEETLIST_LIBRARY_ONLY") == "1"


def reported_settings(config_file: Path) -> DownloadSettings:
    """Return the settings in the dashboard, with the upgrade default that the monitor reported."""
    return load_settings(config_file, automatic=download_order.load().get("automatic_upgrades", True))


def usable(config_file: Path, kind: str, handling: str | None = None) -> tuple[str, ...]:
    """Return the plan in the dashboard. A source counts as connected until the monitor reports otherwise."""
    if library_only():
        return ()
    reported = download_order.load()
    return in_order(tuple(source for source in reported_settings(config_file).enabled(kind) if reported.get(source) is not False), handling)


def refusal(config_file: Path, kind: str) -> str | None:
    """Say why nothing can look for a track of this kind now."""
    if usable(config_file, kind):
        return None
    if library_only():
        return "This installation only organizes your library and doesn't download anything."
    if kind == "upgrade" and reported_settings(config_file).upgrades == "never":
        return "Lossless upgrades are turned off under Settings → Automation → Downloads."
    return f"No connected source is turned on for {KIND_NAMES[kind]}. Check Settings → Automation → Downloads."


def public_settings(settings: DownloadSettings) -> dict:
    """Describe the settings and the connections for the settings page. An unknown connection is null."""
    reported = download_order.load()
    return {**settings.public(), "downloads": not library_only(), "providers": reported.get("providers", []),
            "mornye": reported.get("mornye"),
            "connected": {source: reported.get(source) for source in SOURCES["missing"]}}
