"""What every service that BeetList can search for songs has in common.

A service is a module with KEY, NAME, `search(text)`, `song(identifier)` and `link_id(text)`. Songs have the fields of `found_song`,
and a service that can't answer raises `Unavailable`.
"""


class Unavailable(Exception):
    """The service can't answer now. The code says why, and `until` when it can be asked again, if that is known."""

    def __init__(self, code: str, until: str | None = None):
        super().__init__(code)
        self.code, self.until = code, until


def name(value: object) -> str:
    return " ".join(value.split()) if isinstance(value, str) else ""


def number(value: object) -> int | None:
    return value if type(value) is int and 0 < value <= 9999 else None


def year(date: object) -> int | None:
    start = date[:4] if isinstance(date, str) else ""
    return int(start) or None if len(start) == 4 and start.isascii() and start.isdecimal() else None


def seconds(milliseconds: object) -> float | None:
    return milliseconds / 1000 if type(milliseconds) in (int, float) and milliseconds > 0 else None


def rows(value: object) -> list[dict]:
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def found_song(service: str, identifier: str, title: object, artist: str, *, artists: list[str], album: object = "", albumartist: str = "",
               date: object = None, track: object = None, disc: object = None, milliseconds: object = None, note: object = "",
               cover: str | None = None) -> dict | None:
    """Return a result in the fields of a file, or None without a title and an artist."""
    if not name(title) or not artist or not artists:
        return None
    return {"id": f"{service}:{identifier}", "title": name(title), "artist": artist, "artists": artists, "album": name(album), "albumartist": albumartist,
            "year": year(date), "track": number(track), "disc": number(disc), "length": seconds(milliseconds), "note": name(note), "cover": cover}
