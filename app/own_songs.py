"""Describe BeetList's version of a playlist: the source songs with the operator's own songs between them."""

from pathlib import Path

import own_music
from playlist_places import arranged, settle


def current_places(entries: list[dict], state: dict) -> list[dict]:
    """Return where the own songs are, also right after a choice that the monitor doesn't know yet."""
    return settle(entries, state.get("local_places"), state["tracks"], state["tracks"])


def save_order(entries: list[dict], places: list[dict], state: dict) -> None:
    """Link every choice that the monitor doesn't know yet to the own song before it.

    The monitor repeats these choices one after another, so a removed or moved song may not be part of them.
    """
    known = {entry["id"]: entry for entry in entries}
    settled = {(place["id"], place["change"]) for place in state.get("local_places", [])}
    change = max((entry.get("change", 0) for entry in entries), default=0)
    before = None
    for place in places:
        entry = known[place["id"]]
        if (entry["id"], entry.get("change", 0)) not in settled:
            change += 1
            follows = before is not None and before["position"] == place["position"]
            entry.update(change=change, after_entry=before["id"] if follows else "")
        before = place


def waiting_entries(entries: list[dict]) -> set[str]:
    """Return the own songs that get their file from an import that isn't finished."""
    if not any(entry["beets_id"] < 0 for entry in entries):
        return set()
    waiting = own_music.waiting_songs()
    return {entry["id"] for entry in entries if entry["beets_id"] in waiting}


def without_file(entries: list[dict], state: dict) -> set[str]:
    """Return the own songs that had no file when the export was last written, except for those that wait for an import."""
    exported = {track["id"] for track in state.get("local_tracks", [])}
    settled = {(place["id"], place["change"]) for place in state.get("local_places", [])}
    absent = {entry["id"] for entry in entries if entry["id"] not in exported and (entry["id"], entry.get("change", 0)) in settled}
    return absent - waiting_entries(entries)


def is_exported(entries: list[dict], state: dict) -> bool:
    """Whether the playlist file has the present choices."""
    return current_places(entries, state) == state.get("local_places", [])


def playlist_version(entries: list[dict], state: dict, songs: dict[int, dict]) -> list[dict]:
    """Number every song. A song without a file counts too, so the numbers stay when it is found."""
    chosen = {entry["id"]: entry for entry in entries}
    exported = {track["id"]: track["path"] for track in state.get("local_tracks", [])}
    absent, waiting = without_file(entries, state), waiting_entries(entries)
    rows = []
    for number, (position, place) in enumerate(arranged(state["tracks"], current_places(entries, state)), 1):
        if place is None:
            rows.append({"number": number, "position": position})
            continue
        entry_id = place["id"]
        song = songs.get(chosen[entry_id]["beets_id"]) or chosen[entry_id]
        path = exported.get(entry_id) or song.get("path") or state.get("local_last_seen", {}).get(entry_id)
        rows.append({
            "number": number, "entry_id": entry_id, "title": song.get("title") or (Path(path).stem if path else "Unknown song"),
            "artists": [song["artist"]] if song.get("artist") else [], "album": song.get("album") or "",
            "path": path, "file_missing": entry_id in absent, **({"waiting": True} if entry_id in waiting else {}),
        })
    return rows
