"""Keep the operator's own songs at their place while the source playlist changes.

A place is the number of source songs before the own song. None is the end of the playlist.
"""

from collections import defaultdict
from collections.abc import Iterator
from difflib import SequenceMatcher


def song_key(track: dict) -> str | tuple:
    return track.get("spotify_track_id") or (track.get("title"), tuple(track.get("artists") or ()), track.get("album"))


def carry(before: list, after: list, positions: list[int]) -> list[int]:
    """Follow the source songs at these positions from one version of the list to the next.

    A position moves with its song. Without the song, it goes to the nearest earlier one that is left.
    """
    kept = {}
    for start, new_start, length in SequenceMatcher(None, before, after, autojunk=False).get_matching_blocks():
        kept.update((start + step, new_start + step) for step in range(1, length + 1))
    taken, free = set(kept.values()), defaultdict(list)
    for position, song in enumerate(after, 1):
        if position not in taken:
            free[song].append(position)
    for position, song in enumerate(before, 1):
        if position not in kept and free[song]:
            kept[position] = free[song].pop(0)
    carried = []
    for position in positions:
        while position and position not in kept:
            position -= 1
        carried.append(kept.get(position, 0))
    return carried


def chosen_position(entry: dict, source: list[dict]) -> int | None:
    """Find the place that an entry asks for in the list that it was chosen from, or in a later one."""
    anchor, position = entry["after"], entry.get("position")
    if anchor == "":
        return 0
    if type(position) is int and 0 < position <= len(source) and source[position - 1].get("spotify_track_id") == anchor:
        return position
    copies = [number for number, track in enumerate(source, 1) if anchor and track.get("spotify_track_id") == anchor]
    if entry["occurrence"] <= len(copies):
        return copies[entry["occurrence"] - 1]
    # Entries of the command line have no number to fall back on.
    return min(position, len(source)) if type(position) is int and position > 0 else None


def insert(places: list[dict], entry: dict, source: list[dict]) -> None:
    position = chosen_position(entry, source)
    neighbours = [number for number, place in enumerate(places) if place["position"] == position]
    before = next((number for number in neighbours if places[number]["id"] == entry.get("after_entry")), None)
    if before is not None:
        index = before + 1
    elif neighbours:
        # An empty link asks for the first place, also at the end of the playlist.
        first = entry.get("after_entry") == "" or position is not None and "change" in entry
        index = neighbours[0] if first else neighbours[-1] + 1
    else:
        index = sum(comes_before(place["position"], position) for place in places)
    places.insert(index, {"id": entry["id"], "change": entry.get("change", 0), "position": position})


def comes_before(position: int | None, other: int | None) -> bool:
    return position is not None and (other is None or position < other)


def settle(entries: list[dict], saved: object, before: list[dict], after: list[dict]) -> list[dict]:
    """Return the place of every own song in the new list, in the order of the export.

    The saved places belong to the previous list. A newer choice of the operator replaces them.
    """
    waiting = {entry["id"]: entry for entry in entries}
    places = []
    for place in saved if isinstance(saved, list) else ():
        entry = waiting.get(place.get("id")) if isinstance(place, dict) else None
        if entry is None or place.get("change") != entry.get("change", 0) or "position" not in place:
            continue
        position = place["position"]
        if position is None or type(position) is int and 0 <= position <= len(before):
            places.append({"id": entry["id"], "change": place["change"], "position": position})
            del waiting[entry["id"]]
    in_order(places)
    for entry in sorted(waiting.values(), key=lambda entry: entry.get("change", 0)):
        insert(places, entry, before)
    if places and before is not after:
        moving = [place for place in places if place["position"] is not None]
        carried = carry([song_key(track) for track in before], [song_key(track) for track in after], [place["position"] for place in moving])
        for place, position in zip(moving, carried):
            place["position"] = position
        in_order(places)
    return places


def in_order(places: list[dict]) -> None:
    places.sort(key=lambda place: (place["position"] is None, place["position"] or 0))


def arranged(source: list[dict], places: list[dict]) -> Iterator[tuple[int | None, dict | None]]:
    """Yield BeetList's version of the playlist: the number of a source song, or the place of an own song."""
    own = defaultdict(list)
    for place in places:
        own[place["position"]].append(place)
    for position in range(len(source) + 1):
        if position:
            yield position, None
        for place in own[position]:
            yield None, place
    for place in own[None]:
        yield None, place
