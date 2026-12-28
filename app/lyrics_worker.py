"""Look for lyrics on LRCLIB beside the monitor's normal work. The monitor saves what was found, because only it changes the library."""

import logging
import threading
import time
from collections import defaultdict
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import lrclib
import lyrics
import lyrics_settings
import musicbrainz_search
from better_copies import saved_rows
from failure_backoff import iso, now_utc, saved_time
from local_playlist_tracks import exportable_file, publish_library_songs
from lossless_upgrades import files_in_review
from lyrics import load_searches, searches_file
from playlist_config import configured_playlist_id, load_enabled_playlists, playlist_library_only
from replacement_apply import open_library
from runtime_paths import MEDIA_DIR
from search_service import Unavailable
from song_deletion import library_is_there, request_file, saved_request
from song_edit_worker import FAILED, NotEditable, change_file, kept_lyrics, library_path, load_edits, update_library
from song_edits import reason_to_wait
from state_store import ReconciliationBusy, _write_json, load_library_songs, load_playlist_state, load_track_file_report, reconciliation_lock
from track_files import publish_track_files
from track_names import artist_key, search_names


LOG = logging.getLogger(__name__)
FIRST_WAIT, LONGEST_WAIT = timedelta(days=7), timedelta(days=90)
# LRCLIB knows no longer songs.
LONGEST_SONG = 3600
LOOK_INTERVAL, UNREACHABLE = 60, 300
# How often and how long a run by hand waits while the monitor works.
MOST_TRIES, TRY_AGAIN = 24, 5
# Files are copied and read again, so other work gets its turn in between.
PASS_SECONDS = 30
# When a file that couldn't be changed gets another try, and a song that LRCLIB gave no answer for.
REST, ANSWER_REST = timedelta(days=1), timedelta(hours=1)
# After this many songs in a row without an answer, LRCLIB itself seems to have a problem.
MOST_FAILURES = 3
# What the monitor still has to save, by the number of the song. Lyrics that aren't saved are looked up again after a restart.
found: dict[int, dict] = {}
resting: dict[int, tuple[str, datetime]] = {}
unanswered: dict[int, datetime] = {}
out_of_reach = False


# Which songs


def names_of(song: dict, tracks: list[dict], other_names: tuple[dict, dict]) -> list[tuple[str, str, str]]:
    """Return the title, artist and album to ask for: as in the library, as in the playlists, and as the user added them."""
    wanted, (titles, artists_by_key) = [], other_names

    def add(title: object, artists: list[str], album: object = "") -> None:
        title, album = str(title or "").strip(), str(album or "").strip()
        artists = [name.strip() for name in artists if isinstance(name, str) and name.strip()]
        if title and artists:
            wanted.extend([(title, ", ".join(artists), album), (title, ", ".join(artists), ""), (title, artists[0], "")])

    add(song["title"], [song["artist"]], song["album"])
    for track in tracks:
        add(track.get("title"), track.get("artists") or [], track.get("album"))
    for track in tracks:
        added = {"title": titles.get(track["spotify_track_id"]), "artist": artists_by_key.get(artist_key(track))}
        for row in search_names(track, added) if any(added.values()) else ():
            if row["kind"] == "added":
                same_artist = row["artists"] == (track.get("artists") or [])
                add(row["title"], row["artists"] if same_artist else row["artists"][:1])
    return list({tuple(part.casefold() for part in names): names for names in reversed(wanted)}.values())[::-1] if wanted else []


def playlist_tracks(config_file: Path, only: str | None = None) -> tuple[dict[str, list[dict]], set[str]]:
    """Return the streaming tracks of each file, and the files of the playlists that get lyrics."""
    tracks, wanted = defaultdict(list), set()
    for playlist in load_enabled_playlists(config_file):
        state = load_playlist_state(configured_playlist_id(playlist)) or {}
        for track in state.get("resolved") or ():
            if track.get("path") and track.get("spotify_track_id") and track not in tracks[track["path"]]:
                tracks[track["path"]].append(track)
        if not playlist_library_only(playlist) and only in (None, configured_playlist_id(playlist)):
            wanted.update(track["path"] for track in [*(state.get("resolved") or ()), *state.get("local_tracks", ())] if track.get("path"))
    return tracks, wanted


def missing_lyrics(config_file: Path, settings: lyrics_settings.LyricsSettings, playlist: str | None = None) -> list[dict]:
    """Return the songs that lack lyrics in a place where the user wants them, of one playlist or of all."""
    report, songs = load_track_file_report(), load_library_songs()
    tracks, in_playlists = playlist_tracks(config_file, playlist)
    other_names = tuple(dict(saved_rows(config_file, table, columns)) for table, columns in (
        ("track_names", "track_id, title"), ("artist_names", "artist, name")))
    rows = []
    for beets_id, song in songs.items():
        path, details = song["path"], report.get(song["path"])
        if (not isinstance(details, dict) or song.get("lyrics") == "removed" or beets_id in found
                or (playlist or settings.songs == "playlists") and path not in in_playlists):
            continue
        # Without metadata, nothing is known about the inside of the file.
        metadata = details.get("metadata") if isinstance(details.get("metadata"), dict) else {}
        beside, inside = details.get("lyrics") or [], metadata.get("lyrics")
        needs_beside, needs_inside = settings.beside and not beside, settings.inside and "lyrics" in metadata and inside is None
        if not needs_beside and not needs_inside or resting.get(beets_id, ("", None))[0] == path and now_utc() < resting[beets_id][1]:
            continue
        copy = (needs_inside and bool(beside) and (settings.plain or "lrc" in beside)
                or needs_beside and settings.inside and inside is not None and (settings.plain or inside == "synced"))
        rows.append({
            "id": beets_id, "path": path, "title": song["title"], "names": names_of(song, tracks.get(path, []), other_names),
            "length": metadata.get("duration_seconds"),
            "track_ids": [track["spotify_track_id"] for track in tracks.get(path, [])],
            "recording": (metadata.get("tags") or {}).get("mb_trackid"),
            # Lyrics beside the file only have to be copied into it. The other way around, LRCLIB may have better ones.
            "copy": copy, "ask": song.get("lyrics") != "chosen" and (needs_beside or not copy)})
    return rows


# Searches


def same_question(row: dict | None, song: dict, settings: lyrics_settings.LyricsSettings) -> bool:
    return row is not None and row.get("names") == [list(names) for names in song["names"]] and row.get("plain") == settings.plain


def is_due(row: dict | None, song: dict, settings: lyrics_settings.LyricsSettings) -> bool:
    if not same_question(row, song, settings):
        return True
    due = saved_time(row.get("next"))
    return due is None or now_utc() >= due


def remember_miss(searches: dict, song: dict, settings: lyrics_settings.LyricsSettings, *, instrumental: bool) -> None:
    earlier = searches.get(str(song["id"]))
    tries = (earlier["tries"] if same_question(earlier, song, settings) and type(earlier.get("tries")) is int else 0) + 1
    wait = LONGEST_WAIT if instrumental else min(FIRST_WAIT * 2 ** min(tries - 1, 10), LONGEST_WAIT)
    searches[str(song["id"])] = {"names": [list(names) for names in song["names"]], "plain": settings.plain, "tries": tries,
                                 "instrumental": instrumental, "next": iso(now_utc() + wait)}


def recording_names(song: dict) -> list[tuple[str, str, str]]:
    """Return how MusicBrainz writes the names, if the file says which recording it is."""
    if not isinstance(song["recording"], str) or not musicbrainz_search.link_id(song["recording"]):
        return []
    try:
        entry = musicbrainz_search.song(song["recording"].casefold())
    except Unavailable:
        return []
    known = {tuple(part.casefold() for part in names[:2]) for names in song["names"]}
    names = (entry["title"], entry["artist"], "")
    return [] if tuple(part.casefold() for part in names[:2]) in known else [names]


def ask_for(song: dict, settings: lyrics_settings.LyricsSettings) -> tuple[str | None, bool]:
    """Ask with one name after another. Return the lyrics, and whether LRCLIB says that the song has none.

    Another release can have lyrics with times, so other answers let the same names have another try.
    """
    length = song["length"] if type(song["length"]) in (int, float) else lyrics.read_length(Path(song["path"]))
    if length is None or not 1 <= round(length) <= LONGEST_SONG or not song["names"]:
        return None, False
    plain, instrumental, answered = None, False, None
    for part in (lambda: song["names"], lambda: recording_names(song)):
        for title, artist, album in part():
            if answered not in (None, (title, artist)):
                break
            texts = lrclib.find(title, artist, album, length)
            if texts and texts["synced"]:
                return texts["synced"], False
            if texts and (texts["instrumental"] or settings.plain):
                plain, instrumental, answered = plain or texts["plain"] or None, instrumental or texts["instrumental"], (title, artist)
        if answered:
            break
    return plain, instrumental and plain is None


def from_downloads(song: dict, settings: lyrics_settings.LyricsSettings) -> str | None:
    """Return the lyrics that a download had inside, if they may only be beside the file."""
    if not settings.beside or settings.leave_inside:
        return None
    text = next(filter(None, map(lyrics.from_download, song["track_ids"])), None)
    return text if text and (settings.plain or lyrics.is_synced(text)) else None


def look_up(config_file: Path, *, remember: bool = True, playlist: str | None = None) -> float | None:
    """Look for the lyrics of every song that needs some. Return how many seconds to wait if LRCLIB can't answer now."""
    global out_of_reach
    settings = lyrics_settings.load_settings(config_file)
    if settings.keep == "none":
        return None
    songs, searches = missing_lyrics(config_file, settings, playlist), load_searches()
    known = {str(beets_id) for beets_id in load_library_songs()}
    if remember and known and searches.keys() - known:
        searches = {key: row for key, row in searches.items() if key in known}
        _write_json(searches_file(), searches)
    pause, failures = None, 0
    for song in songs:
        text, instrumental, brought = None, False, from_downloads(song, settings)
        if (pause is None and settings.searches and song["ask"] and not (brought and lyrics.is_synced(brought))
                and now_utc() >= unanswered.get(song["id"], datetime.min.replace(tzinfo=timezone.utc)) and is_due(searches.get(str(song["id"])), song, settings)):
            if lyrics_settings.load_settings(config_file) != settings:
                return None
            try:
                text, instrumental = ask_for(song, settings)
                failures, out_of_reach = 0, False
                unanswered.pop(song["id"], None)
            except Exception as error:
                # Without an answer, nothing is known about this song. The next one still has its turn.
                if isinstance(error, Unavailable) and (until := saved_time(error.until)):
                    LOG.warning("LRCLIB asked BeetList to wait until %s", error.until)
                    pause = max(1.0, (until - now_utc()).total_seconds())
                    continue
                # A lasting problem is only worth one line for each song.
                if song["id"] not in unanswered:
                    LOG.warning("LRCLIB gave no answer for %s", song["title"], exc_info=not isinstance(error, Unavailable))
                unanswered[song["id"]], failures = now_utc() + ANSWER_REST, failures + 1
                if failures == MOST_FAILURES:
                    if not out_of_reach:
                        LOG.warning("LRCLIB can't be reached. BeetList tries again later")
                    out_of_reach, pause = True, UNREACHABLE
                continue
            if text is None:
                remember_miss(searches, song, settings, instrumental=instrumental)
            else:
                searches.pop(str(song["id"]), None)
            if remember:
                _write_json(searches_file(), searches)
        text = text or brought
        if text is not None or song["copy"]:
            found[song["id"]] = {"path": song["path"], "title": song["title"], "text": text, "track_ids": song["track_ids"]}
    return pause


# Saving


def save_lyrics(song: dict, beets_id: int, settings: lyrics_settings.LyricsSettings) -> bool:
    """Fill the places that have no lyrics. Nothing that is there is replaced."""
    path = Path(song["path"])
    beside, inside = lyrics.read_beside(path) or bool(lyrics.own_files(path)), lyrics.read_inside(path) or lyrics.has_any_inside(path)
    # Two songs with the same file name share the file beside them, so nobody knows whose lyrics these are.
    copied = None if lyrics.shares_name(path) else beside

    def usable(text: object) -> str | None:
        return text if isinstance(text, str) and (settings.plain or lyrics.is_synced(text)) else None

    done = False
    if settings.inside and not inside and (text := usable(copied) or song["text"]):
        change_file(path, lambda copy: lyrics.write_inside(copy, text))
        update_library(beets_id, path, ["lyrics"], lambda db: None)
        done = True
    if settings.beside and not beside and (text := song["text"] or settings.inside and usable(inside)):
        lyrics.write_beside(path, text)
        done = True
    return done


def save_found(config_file: Path) -> int:
    if not found:
        return 0
    settings, done, ends = lyrics_settings.load_settings(config_file), 0, time.monotonic() + PASS_SECONDS
    with reconciliation_lock():
        if not library_is_there():
            return 0
        reviewed = files_in_review(config_file) if settings.inside else frozenset()
        for beets_id, song in list(found.items()):
            if time.monotonic() >= ends:
                break
            path = Path(song["path"])
            try:
                with closing(open_library()) as db:
                    current, removed = library_path(db, beets_id), kept_lyrics(load_edits(db, beets_id)).get("lyrics", {}).get("text") == ""
                deletion = saved_request(file) if (file := request_file(beets_id)) else None
                leaves = deletion is not None and not deletion.get("failed")
                if current == path and not removed and not leaves and exportable_file(path, {}):
                    if settings.inside and reason_to_wait(path, reviewed):
                        continue
                    if save_lyrics(song, beets_id, settings):
                        LOG.info("Saved the lyrics of %s", song["title"])
                        done += 1
                    else:
                        # Something else is there by now, or it can't be used.
                        resting[beets_id] = (song["path"], now_utc() + REST)
                    for track_id in song["track_ids"] if settings.beside else ():
                        if lyrics.from_download(track_id):
                            lyrics.forget_download(track_id)
            except FAILED as error:
                resting[beets_id] = (song["path"], now_utc() + REST)
                LOG.warning("Could not save the lyrics of %s (%s)", song["title"], error.code if isinstance(error, NotEditable) else type(error).__name__)
            found.pop(beets_id, None)
        if done:
            # Without this, the next look would find the same songs again.
            publish_track_files(config_file)
    return done


# Running


def publish(config_file: Path) -> None:
    publish_library_songs()
    publish_track_files(config_file)


def run_once(config_file: Path, *, dry_run: bool = False, playlist: str | None = None) -> None:
    """Look for all lyrics now, for a monitor that ends after one check or a playlist that is synced by hand."""
    publish(config_file)
    pause = look_up(config_file, remember=not dry_run, playlist=playlist)
    if dry_run:
        for song in found.values():
            LOG.info("Would save the lyrics of %s", song["title"])
        found.clear()
        return
    tries = 0
    while found:
        try:
            if not save_found(config_file):
                break
        except ReconciliationBusy:
            tries += 1
            if tries == MOST_TRIES:
                LOG.warning("The monitor is busy, so %s lyrics were not saved", len(found))
                break
            time.sleep(TRY_AGAIN)
    if pause is not None:
        LOG.info("The other lyrics are looked up next time")


def run(config_file: Path) -> None:
    while True:
        try:
            pause = look_up(config_file)
        except Exception:
            LOG.exception("Could not look for lyrics")
            pause = UNREACHABLE
        time.sleep(max(LOOK_INTERVAL, pause or 0))


def start(config_file: Path) -> threading.Thread:
    thread = threading.Thread(target=run, args=(config_file,), name="lyrics", daemon=True)
    thread.start()
    return thread
