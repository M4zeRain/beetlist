"""The filters of the Tracks page: what can be chosen, and which tracks fit.

Each track has facts for every file that it uses. Several choices in one group show more tracks, and different groups narrow
the list. Everything about a file must be true for the same file, because the files of one track can differ.
"""

import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping


# The tags that a file can lack.
TAG_FIELDS = ("title", "artist", "album", "albumartist", "year", "track", "genre")
GROUPS = {
    # Undecided files may need a look, and nobody has decided about them. By playlist means that a lossy playlist makes them fine.
    "status": ("missing", "incorrect", "undecided", "looking", "review", "fine", "by_playlist"),
    # A possible transcode or vinyl recording is also lossless.
    "quality": ("lossless", "transcode", "vinyl", "lossy", "convertible"),
    "library": ("added", "unused", "leaving"),
    "lyrics": ("yes", "no"), "cover": ("missing", "thumbnail"), "lacks": TAG_FIELDS,
}
MAX_FORMATS = 20


def read_choices(params: Mapping[str, str], reasons: Iterable[str] = ()) -> dict[str, set[str]] | None:
    """Return the choices of each group that has any, or None if one of them doesn't exist."""
    chosen = {}
    for name, values in {**GROUPS, "reason": tuple(reasons)}.items():
        wanted = {value for value in params.get(name, "").split(",") if value}
        if not wanted <= set(values):
            return None
        if wanted:
            chosen[name] = wanted
    formats = {value.strip().removeprefix(".").upper() for value in params.get("format", "").split(",")} - {""}
    if len(formats) > MAX_FORMATS or any(len(value) > 16 or not value.isprintable() for value in formats):
        return None
    return {**chosen, **({"format": formats} if formats else {})}


def read_playlists(text: object) -> tuple[str, ...] | None:
    """Return the chosen playlists, or None if this can't be a list of playlists."""
    if not isinstance(text, str) or text and not re.fullmatch(r"[A-Za-z0-9_-]+(,[A-Za-z0-9_-]+)*", text):
        return None
    return tuple(dict.fromkeys(text.split(","))) if text else ()


def sort_out(rows: Iterable[dict], chosen: dict[str, set[str]]) -> tuple[list[dict], dict[str, Counter], int]:
    """Return the rows that fit, how many rows each choice has with the other groups, and how many can't be judged yet.

    A group without an answer is None in the facts of a file, because BeetList hasn't read the file yet.
    """
    fitting, numbers, unread = [], defaultdict(Counter), 0
    for row in rows:
        found, fits, unclear = set(), False, False
        for facts in row["facts"]:
            failed = [name for name, wanted in chosen.items() if not wanted & (facts.get(name) or set())]
            fits = fits or not failed
            unclear = unclear or bool(failed) and all(facts.get(name, ()) is None for name in failed)
            # With one group in the way, only the numbers of that group would change the answer.
            if len(failed) < 2:
                found.update((name, value) for name in failed or facts for value in facts.get(name) or ())
        for name, value in found:
            numbers[name][value] += 1
        if fits:
            fitting.append(row)
        elif unclear:
            unread += 1
    return fitting, numbers, unread
