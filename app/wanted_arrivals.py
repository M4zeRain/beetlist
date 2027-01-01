"""Bring the files of wanted songs into the import folder, and find out what became of them there."""

import errno
import logging
import shutil
from pathlib import Path

import requests
from mediafile import UnreadableFileError

import own_music
import own_music_archive
import song_links
from failure_backoff import iso, now_utc
from own_music_details import file_name, replace_tags
from own_music_intake import pending_copy, put_into_inbox, remove
from playlist_cover_cache import download_cover
from rejected_audio import content_digest, remember_values
from song_details import embed_cover, front_cover
from song_source import write_source
from state_store import _write_json
from wanted_songs import KEY, load_request, load_state, request_file, save_state, short_id


LOG = logging.getLogger(__name__)
PREFIX = "song-"


def ready_folder(name: str) -> Path:
    """Return where a finished file waits. It looks like an upload that goes into the inbox."""
    return own_music.root() / "work" / f"{PREFIX}{name}"


def building_folder(name: str) -> Path:
    return own_music.root() / "work" / f"new-{PREFIX}{name}"


def use_cover(path: Path, song: dict, *, replace: bool) -> None:
    """Use the album picture of the service that the song is from. The song can do without."""
    if not song.get("cover") or not replace and front_cover(path):
        return
    try:
        embed_cover(path, download_cover(song["cover"]), "verified")
    except (OSError, ValueError, UnreadableFileError, requests.RequestException) as error:
        LOG.info("No album picture for %s (%s)", song["title"], type(error).__name__)


def deliver(name: str, audio: Path, *, site: str, refuse: dict, link: str = "", thumbnail: bool = False) -> bool:
    """Prepare a file for the import folder, with the names that somebody chose. Return False if nobody wants the song any more.

    `refuse` says what must not come back if the user removes the file.
    """
    state = load_state(name)
    try:
        request = load_request(request_file(name))
    except (AttributeError, OSError, ValueError):
        return False
    if state is None or state["step"] not in ("searching", "waiting"):
        return False
    song, folder = state["song"], building_folder(name)
    if own_music_archive.free_bytes(own_music.root()) - audio.stat().st_size < own_music_archive.KEEP_FREE:
        raise OSError(errno.ENOSPC, "Not enough free space for the import folder")
    shutil.rmtree(folder, ignore_errors=True)
    (folder / "files").mkdir(parents=True)
    download = folder / f"download{audio.suffix.lower()}"
    shutil.copyfile(audio, download)
    try:
        replace_tags(download, song)
        use_cover(download, song, replace=thumbnail)
        write_source(download, site, link)
        song_links.write(download, song_links.of_result(song["id"]))
    except UnreadableFileError as error:
        # The caller knows what to do about a file that is no use.
        raise ValueError("The names can't be saved in this file") from error
    download.rename(folder / "files" / file_name(song, download.suffix))
    goal = {"song": {"id": name, "site": site, **({"url": link} if link else {}), "length_known": song["length"] is not None}}
    _write_json(folder / "goal.json", {"goal": {**({"playlist": request["playlist"]} if request["playlist"] else {}), **goal}})
    # From here on, a restart only has to move the folder. Before, it starts over.
    save_state(name, {**state, "step": "arrived", "site": site, "refuse": {"digests": [content_digest(audio)], **refuse}, "round": None, "source": None})
    finish_delivery(name)
    LOG.info("%s arrived from %s", song["title"], site)
    return True


def finish_delivery(name: str) -> None:
    if (building_folder(name) / "goal.json").exists():
        building_folder(name).rename(ready_folder(name))


def hand_over_next(scanner: own_music.Scanner) -> bool:
    """Move one file to the other imports, and return whether there was one."""
    for folder in (own_music.root() / "work").glob(f"new-{PREFIX}*"):
        # The song was cancelled while its file was prepared.
        if (request := request_file(folder.name.removeprefix(f"new-{PREFIX}"))) and not request.exists():
            shutil.rmtree(folder)
    for folder in sorted((own_music.root() / "work").glob(PREFIX + "*")):
        name = folder.name.removeprefix(PREFIX)
        if not KEY.fullmatch(name):
            continue
        if (request := request_file(name)) and request.exists():
            put_into_inbox(folder, scanner)
        else:
            remove(pending_copy(folder.name))
        shutil.rmtree(folder)
        return True
    return False


def song_of(goal: object) -> str | None:
    """Return which wanted song a file in the import folder is."""
    song = goal.get("song") if isinstance(goal, dict) else None
    return song.get("id") if isinstance(song, dict) else None


def settle(name: str, state: dict) -> None:
    """Take a song that is in the library off the list. If its file was removed instead, the user decides about another one."""
    finish_delivery(name)
    # In the order in which a file moves on, so that it is always in one of them.
    if ready_folder(name).is_dir() or any(song_of(goal) == name for goal in own_music.load_goals().values()):
        return
    records = [record for record in own_music.load_imports() if song_of(record.get("goal")) == name]
    if any(record["status"] == "done" for record in records):
        request_file(name).unlink(missing_ok=True)
    elif not records:
        refuse = state.get("refuse") or {}
        for key in ("digests", "sources"):
            if refuse.get(key):
                remember_values(short_id(name), key, refuse[key])
        providers = [*state.get("refused_providers", []), *refuse.get("providers", ())]
        save_state(name, {**state, "step": "removed", "refused_providers": providers, "refuse": None, "outcomes": [], "search_count": 0,
                          "last_search_at": iso(now_utc()), "next_search_after": None})
        LOG.info("The file for %s was removed from the import folder", state["song"]["title"])
