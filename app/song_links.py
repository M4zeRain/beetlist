"""Links between a song and its entries on the services that BeetList searches.

MusicBrainz has a usual tag, which beets and music servers know. Links to other services go into a tag of BeetList. SPOTIFY_TRACK_ID isn't used
for them, because it decides which playlist tracks a file belongs to, and a result can be chosen only for its names.
"""

import re
from pathlib import Path

from mediafile import MediaFile
from mutagen import File as MutagenFile

import music_services
from track_ids import ids_in, tag_values, write_values


TAG = "BEETLIST_LINKS"
# The services that can be searched. A playlist's song also links to its own service, which needs no search.
NAMES = {"spotify": music_services.SERVICES["spotify"].name, "musicbrainz": "MusicBrainz"}
ADDRESSES = {"spotify": music_services.SERVICES["spotify"].song_address, "musicbrainz": "https://musicbrainz.org/recording/"}
IDS = {"spotify": music_services.TRACK_ID, "musicbrainz": re.compile(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}")}
# A recording has its own place on a release, which another recording doesn't share.
RECORDING_TAGS = ("mb_trackid", "mb_releasetrackid")


def valid_links(links: object) -> dict[str, str]:
    if not isinstance(links, dict) or not all(service in IDS and isinstance(entry, str) and IDS[service].fullmatch(entry) for service, entry in links.items()):
        raise ValueError("Invalid link.")
    return links


def chosen(results: object) -> dict[str, str]:
    """Return the entries of chosen search results, such as "spotify:<ID>". Each service can have one."""
    if not isinstance(results, list) or not all(isinstance(result, str) for result in results):
        raise ValueError("Invalid link.")
    found = valid_links(dict(result.partition(":")[::2] for result in results))
    if len(found) != len(results):
        raise ValueError("Invalid link.")
    return found


def of_result(result: object) -> dict[str, str]:
    """Return the entry of a result that the monitor saved, or nothing if its service has no links."""
    try:
        return chosen([result])
    except ValueError:
        return {}


def links_in(tags) -> dict[str, str]:
    """Return the entries in BeetList's own tag. Editors can join or change its values, so only complete addresses count."""
    text, found = " ".join(tag_values(tags, TAG)) if tags is not None else "", {}
    for service, address in ADDRESSES.items():
        if match := re.search(rf"{re.escape(address)}({IDS[service].pattern})(?![A-Za-z0-9-])", text):
            found[service] = match[1]
    return found


def in_file(tags) -> dict:
    """Return what the page needs from the tags of a file: its playlist songs, and the entries that someone chose."""
    return {"tracks": [] if tags is None else [entry for entry in ids_in(tags) if music_services.song_link(entry)],
            "chosen": links_in(tags)}


def read(path: Path) -> dict[str, str]:
    """Return the entries that belong to a file, with its recording on MusicBrainz."""
    recording = (MediaFile(path).mb_trackid or "").casefold()
    return {**links_in(MutagenFile(path).tags), **({"musicbrainz": recording} if IDS["musicbrainz"].fullmatch(recording) else {})}


def write(path: Path, links: dict[str, str]) -> None:
    """Save these entries beside what the file has from other services."""
    others = {service: entry for service, entry in links.items() if service != "musicbrainz"}
    if others:
        entries = {**links_in(MutagenFile(path).tags), **others}
        write_values(path, {TAG: [ADDRESSES[service] + entry for service, entry in entries.items()]})
    if "musicbrainz" in links:
        audio = MediaFile(path)
        if (audio.mb_trackid or "").casefold() != links["musicbrainz"]:
            del audio.mb_releasetrackid
            audio.mb_trackid = links["musicbrainz"]
            audio.save()


def earlier(path: Path, links: dict[str, str]) -> dict:
    """Return what `restore` needs to take these links back. What they don't touch isn't part of it."""
    audio, saved = MediaFile(path), {}
    if links.keys() - {"musicbrainz"}:
        saved["tag"] = tag_values(MutagenFile(path).tags or {}, TAG)
    if "musicbrainz" in links:
        saved["recording"] = {name: getattr(audio, name) or None for name in RECORDING_TAGS}
    return saved


def restore(path: Path, saved: dict) -> None:
    if "tag" in saved:
        write_values(path, {TAG: saved["tag"]})
    if "recording" not in saved:
        return
    audio = MediaFile(path)
    for name, value in saved["recording"].items():
        if value:
            setattr(audio, name, value)
        else:
            delattr(audio, name)
    audio.save()


def shown(metadata: dict, tracks: dict[str, dict]) -> list[dict]:
    """Return the links of a file for the page. The saved playlists know the albums of their tracks."""
    def part(of: dict, name: str, kind: type):
        return of[name] if isinstance(of.get(name), kind) else kind()

    saved, tags = part(metadata, "links", dict), part(metadata, "tags", dict)
    found = {}

    def add(name: str, url: str, album: object = "", by_user: bool = False) -> None:
        found.setdefault(url, {"name": name, "url": url, "album": album if isinstance(album, str) else "", "chosen": by_user})

    for track_id in [*tracks, *part(saved, "tracks", list)]:
        if url := music_services.song_link(track_id):
            add(music_services.of_song(track_id).name, url, tracks.get(track_id, {}).get("album"))
    chosen_entries = [(service, entry, True) for service, entry in part(saved, "chosen", dict).items() if service in IDS and service != "musicbrainz"]
    for service, entry, by_user in [*chosen_entries, ("musicbrainz", str(tags.get("mb_trackid") or "").casefold(), False)]:
        if isinstance(entry, str) and IDS[service].fullmatch(entry):
            add(NAMES[service], ADDRESSES[service] + entry, by_user=by_user)
    return list(found.values())
