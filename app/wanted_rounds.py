"""Ask the chosen sources for the songs that someone wants, in the order for missing tracks.

Soulseek takes its time, so a round stops there, and a later audio pass goes on with the sources after it.
"""

import errno
import logging
import shutil
import subprocess
from datetime import timedelta
from pathlib import Path

import requests
from mutagen import MutagenError

import download_sources
import own_music
import own_music_archive
import soulseek_queue
from download_history import audio_settings_for_history, download_attempt
from failure_backoff import iso, now_utc
from provider_cooldowns import ProvidersPaused
from rejected_audio import is_rejected, rejected_sources
from song_source import delivered_by, site_name
from spotiflac_download import clear_download_dir, download_track
from state_store import ReconciliationBusy, reconciliation_lock
from wanted_arrivals import deliver, settle
from wanted_songs import due_songs, find_song, finish_round, load_requests, load_state, save_state, short_id, still_wanted, take_requests, track_of
from ytptube_fallback import download_discovered_fallback, excluded_as, likely_length


LOG = logging.getLogger(__name__)
# What a search or a download can end with. The next source still has its turn.
FAILURES = (OSError, RuntimeError, ValueError, MutagenError, requests.RequestException, subprocess.SubprocessError)


def spotify_id(song: dict) -> str | None:
    """The lossless providers only find a song by this."""
    service, _, identifier = (song["id"] or "").partition(":")
    return identifier if service == "spotify" else None


def sources_for(config_file: Path, song: dict) -> tuple[str, ...]:
    return tuple(source for source in download_sources.plan(config_file, "missing") if source != "lossless" or spotify_id(song))


def search_wanted_songs(config_file: Path) -> None:
    """Move the wanted songs along. At most one download runs in an audio pass, so that other requests don't wait for all of them."""
    take_requests()
    if own_music.root() is None:
        return
    for request in load_requests():
        if (state := load_state(request["id"])) and state["step"] == "arrived":
            try:
                settle(request["id"], state)
            except (OSError, ValueError) as error:
                LOG.warning("Could not look after a song that arrived (%s)", type(error).__name__)
    limit = audio_settings_for_history(config_file).retry_limit
    for name in due_songs(limit):
        if go_on(config_file, name, limit):
            break


def go_on(config_file: Path, name: str, limit: timedelta) -> bool:
    """Ask the next sources for a song. Return whether that took a while."""
    state = load_state(name)
    song, sources, took_long = state["song"], sources_for(config_file, state["song"]), False
    current = state.get("round") or {"started_at": iso(now_utc()), "asked": [], "outcomes": []}
    problem = ("no_source" if not sources and not current["asked"]
               else "no_space" if own_music_archive.free_bytes(own_music.root()) < own_music_archive.KEEP_FREE else None)
    if problem:
        # The next pass looks again, because this costs nothing.
        if (state["step"], state.get("problem")) != ("waiting", problem):
            save_state(name, {**state, "step": "waiting", "problem": problem, "round": None, "source": None})
        return False

    def save(source: str) -> None:
        save_state(name, {**state, "step": "searching", "source": source, "problem": None, "round": current})

    for source in sources:
        if source in current["asked"]:
            continue
        if not still_wanted(name):
            return took_long
        if source == "soulseek":
            if not current.get("soulseek"):
                current["soulseek"] = True
                save(source)
                soulseek_queue.add_wanted(short_id(name))
                return took_long
            if soulseek_queue.wanted_waits(short_id(name)):
                return took_long
        else:
            save(source)
            took_long = True
            if download(config_file, name, song, source, current, state.get("refused_providers", [])):
                return True
        current["asked"].append(source)
    finish_round(name, current["outcomes"], limit, problem=current.get("problem"),
                 paused_until=current.get("paused_until") if len(current["asked"]) == 1 else None)
    LOG.info("No source has %s yet", song["title"])
    return took_long


def download(config_file: Path, name: str, song: dict, source: str, current: dict, refused: list[str]) -> bool:
    """Ask the lossless providers or YTPTube, and return whether a file arrived. The round keeps what they answered."""
    track, found = track_of(name, song), []
    try:
        with reconciliation_lock():
            clear_download_dir()
            with download_attempt("wanted", {key: track[key] for key in ("title", "artists")}, config_file=config_file) as attempt:
                try:
                    if source == "lossless":
                        [audio] = download_track(spotify_id(song), duration_ms=track["duration_ms"], provider_outcomes=attempt["providers"],
                                                 excluded_providers=refused)
                        provider = next((row["provider"] for row in reversed(attempt["providers"]) if row["outcome"] == "downloaded"), None)
                        details = {"site": delivered_by(attempt["providers"]) or "Lossless", "refuse": {"providers": [provider] if provider else []}}
                        found.append(audio.parent)
                    else:
                        result = search_web(track, attempt["providers"])
                        if result is None:
                            return False
                        audio, link = result
                        found.append(audio.parent)
                        details = {"site": site_name(link), "link": link, "refuse": {"sources": [excluded_as(link)]}, "thumbnail": True}
                    if is_rejected(track["spotify_track_id"], audio):
                        if not attempt["providers"]:
                            # Another downloader doesn't have to name its providers.
                            attempt["providers"].append({"provider": "lossless"})
                        attempt["providers"][-1].update(outcome="rejected_result")
                        return False
                    arrived = deliver(name, audio, **details)
                    attempt["status"] = "staged" if arrived else "failed"
                    return arrived
                finally:
                    current["outcomes"] += attempt["providers"]
    except ReconciliationBusy:
        # The next audio pass goes on with this source.
        raise
    except ProvidersPaused as error:
        current["paused_until"] = iso(error.until)
        return False
    except FAILURES as error:
        if isinstance(error, OSError) and error.errno == errno.ENOSPC:
            current["problem"] = "no_space"
        LOG.info("%s gave no usable file for %s (%s)", source, song["title"], type(error).__name__)
        return False
    except Exception:
        # Without this, the song would be downloaded again in every audio pass.
        LOG.exception("%s could not be asked for %s", source, song["title"])
        return False
    finally:
        for folder in found:
            shutil.rmtree(folder, ignore_errors=True)


def search_web(track: dict, outcomes: list[dict]) -> tuple[Path, str] | None:
    if not track["duration_ms"]:
        outcomes.append(answer := {"provider": "ytptube", "outcome": "failed"})
        length = likely_length(track)
        if length is None:
            answer["outcome"] = "no_search_match"
            return None
        outcomes.remove(answer)
        track = {**track, "duration_ms": round(length * 1000)}
    return download_discovered_fallback(track, outcomes, excluded=rejected_sources(track["spotify_track_id"]))


# What the Soulseek work asks for


def track_for_soulseek(track_id: str) -> dict | None:
    """Return the song while its round waits for Soulseek and there is a folder for its file."""
    found = find_song(track_id) if own_music.root() else None
    if found is None or found[1]["step"] != "searching" or found[1].get("source") != "soulseek":
        return None
    return track_of(found[0], found[1]["song"])


def take_soulseek_file(config_file: Path, track_id: str, audio: Path, *, key: str, results: list[dict], started_at: str) -> bool:
    found = find_song(track_id)
    if found is None:
        return False
    name, state = found
    with reconciliation_lock():
        if not deliver(name, audio, site="Soulseek", refuse={"sources": [key]}):
            return False
        with download_attempt("wanted", {key: state["song"][key] for key in ("title", "artists")}, config_file=config_file) as history:
            history.update(started_at=started_at, providers=results, status="staged")
    return True


def note_soulseek(track_id: str, results: list[dict]) -> None:
    """Keep what Soulseek answered for the row of the song."""
    if found := find_song(track_id):
        name, state = found
        if current := state.get("round"):
            save_state(name, {**state, "round": {**current, "outcomes": [*current["outcomes"], *results]}})
