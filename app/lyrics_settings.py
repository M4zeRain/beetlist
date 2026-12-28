"""Store where lyrics are kept and for which songs BeetList looks for them."""

from dataclasses import asdict, dataclass
from pathlib import Path

from playlist_config import CONFIG_FILE, is_settings_database, open_settings


# Where lyrics go: beside the file, into the file, and whether lyrics that a download has inside may stay there.
PLACES = {"beside": (True, False, True), "beside_only": (True, False, False), "inside_only": (False, True, True),
          "both": (True, True, True), "none": (False, False, False)}
SONGS = ("playlists", "all")


@dataclass(frozen=True)
class LyricsSettings:
    keep: str = "beside"
    look_up: bool = True
    songs: str = "playlists"
    plain: bool = True

    @property
    def beside(self) -> bool:
        return PLACES[self.keep][0]

    @property
    def inside(self) -> bool:
        return PLACES[self.keep][1]

    @property
    def leave_inside(self) -> bool:
        return PLACES[self.keep][2]

    @property
    def searches(self) -> bool:
        return self.look_up and self.keep != "none"

    def public(self) -> dict:
        return asdict(self)


def load_settings(path: Path | None = None) -> LyricsSettings:
    path = path or CONFIG_FILE
    if not is_settings_database(path):
        return LyricsSettings()
    with open_settings(path) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='lyrics_settings'").fetchone():
            return LyricsSettings()
        saved = db.execute("SELECT keep, look_up, songs, plain FROM lyrics_settings WHERE id = 1").fetchone()
    if saved is None:
        return LyricsSettings()
    keep, look_up, songs, plain = saved
    # A later version can have choices that this one doesn't know.
    return LyricsSettings(keep if keep in PLACES else "beside", bool(look_up), songs if songs in SONGS else "playlists", bool(plain))


def save_settings(path: Path, values: object) -> LyricsSettings:
    if (not isinstance(values, dict) or values.keys() != {"keep", "look_up", "songs", "plain"}
            or not isinstance(values["keep"], str) or values["keep"] not in PLACES
            or not isinstance(values["songs"], str) or values["songs"] not in SONGS
            or type(values["look_up"]) is not bool or type(values["plain"]) is not bool):
        raise ValueError("Invalid lyrics settings.")
    if not is_settings_database(path):
        raise ValueError("Lyrics settings require SQLite settings.")
    settings = LyricsSettings(**values)
    with open_settings(path, mode="rw") as db, db:
        db.execute("""CREATE TABLE IF NOT EXISTS lyrics_settings (
            id INTEGER PRIMARY KEY CHECK (id = 1), keep TEXT NOT NULL, look_up INTEGER NOT NULL CHECK (look_up IN (0, 1)),
            songs TEXT NOT NULL, plain INTEGER NOT NULL CHECK (plain IN (0, 1)))""")
        db.execute("INSERT OR REPLACE INTO lyrics_settings VALUES (1, ?, ?, ?, ?)", (settings.keep, settings.look_up, settings.songs, settings.plain))
    return settings
