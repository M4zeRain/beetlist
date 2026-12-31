"""Fetch one lossless file at a time from Soulseek, without waiting for peers."""

import logging
import re
import shutil
import subprocess
from collections import Counter
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from mutagen import MutagenError
from mutagen.flac import FLAC, FLACNoHeaderError

import automatic_reviews
import better_copies
import download_sources
import soulseek_queue as queue
from download_history import audio_settings_for_history, download_attempt
from failure_backoff import now_utc, saved_time
from fallback_reviews import needs_soulseek, stage_soulseek_review
from lossless_upgrades import (
    LibraryUnavailable, NotBetterError, RejectedAudioError, UpgradeCandidateError, check_candidate, is_better_copy_search, leftover_details, offer_leftovers,
    lossy_choices, publish_upgrade_queue, require_better_copy, stage_arrived_upgrade, upgrade_candidates,
)
from provider_outcomes import REJECTED_REASONS
from quality_goals import Goals, load_goals
from rejected_audio import rejected_sources, remember_values
from service_problems import failed, worked
from slskd_client import (
    PeerUnavailable, SearchFailed, SlskdUnavailable, UnexpectedStatus, configured, cut_off_transfer, delete_search,
    download_root, end_transfer, request_download, resumed_transfer, search_results, start_search, transfer,
)
from soulseek_match import (
    REVIEWED_TOLERANCE, album_to_search, choose, has_plain_name, names as names_of, naming_artist, original_name, quality, search_text,
)
from spotiflac_download import DurationMismatch, duration_matches, validate_audio
from state_store import ReconciliationBusy, reconciliation_lock
from track_names import load_names, search_names
from upgrade_review import file_signature
import wanted_rounds
from track_replacements import (
    add_replacement_attempt, library_copy_id, refuse_same_recording, replacement_in_turn, stage_soulseek_replacement,
)


LOG = logging.getLogger(__name__)
PROVIDER = "slskd"
SEARCH_LIMIT = timedelta(minutes=2)
# Afterwards the sources after Soulseek have their turn, whether or not it answered. Upgrades have none after it.
TURN_LIMIT = timedelta(hours=2)
SEARCH_TRIES = 3
# So many people naming the artist would have answered the search with the artist too.
PEOPLE_NAMING_ARTIST = 2
# slskd ends a search after about 250 people or 10,000 files, so the right file can be missing from an answer of this size.
MANY_ANSWERS = 200
MANY_FILES = 8000
# A search by several names must not keep the other tracks waiting for hours.
PEERS_PER_ATTEMPT = 6
# slskd itself waits up to three minutes for a peer to accept a request.
REQUEST_LIMIT = timedelta(minutes=4)
PEER_QUEUE_LIMIT = timedelta(minutes=30)
STALL_LIMIT = timedelta(minutes=5)
FILE_LIMIT = timedelta(minutes=1)
CLEANUP_LIMIT = timedelta(days=1)
DECODE_TIMEOUT = 120
FOLDER = re.compile(r"attempt-[a-f0-9]{32}")
_outage = False


class UnusableFile(ValueError):
    def __init__(self, reason: str, message: str):
        self.reason = reason
        super().__init__(message)


def step(config_file: Path, *, automatic_upgrades: bool) -> bool:
    """Move the current work along. Return whether any remains."""
    global _outage
    state = queue.load()
    if not configured():
        if state["queue"] or state["job"]:
            # Nothing should look as if it still waits for Soulseek. The next setup finishes the cleanup.
            if state["job"]:
                discard(state)
            ended = [*state["queue"], *([state["job"]] if state["job"] else [])]
            state.update(queue=[], job=None)
            for entry in ended:
                queue.end_turn(state, entry)
            queue.save(state)
        end_problems()
        return False
    end_unwanted(config_file, state)
    end_turns(config_file, state)
    clean_up(config_file, state)
    # A search that has to wait for its turn doesn't ask slskd anything.
    waits = state["job"] is None and state["queue"] and not queue.search_allowed(state, now_utc())
    try:
        if state["job"] is None:
            remove_stray_folders(state)
            start_next(config_file, state)
        else:
            continue_job(config_file, state, automatic_upgrades)
            if state["job"] is None and offer_leftovers(config_file):
                refresh_queue_report(config_file, automatic_upgrades)
        _outage = False
        if not waits:
            end_problems()
    except (SlskdUnavailable, LibraryUnavailable) as error:
        if not _outage:
            LOG.warning("Soulseek work waits: %s", error)
        _outage = True
        # Only one of them stops the work at a time.
        cause, other = ("slskd", "library") if isinstance(error, SlskdUnavailable) else ("library", "slskd")
        failed(cause)
        worked(other)
        end_offline_turn(config_file, state)
    if not state["job"] and not state["queue"]:
        end_problems()
    return bool(state["job"] or state["queue"] or state["cleanup"])


def end_unwanted(config_file: Path, state: dict) -> None:
    """Drop the work for which Soulseek was turned off. This must work while slskd is offline."""
    settings = download_sources.load_settings(config_file)
    only_requests = settings.upgrades == "ask"
    entries = (*state["queue"], *([state["job"]] if state["job"] else []))
    choices = {library_copy_id(path): choice for path, choice in lossy_choices(config_file).items()} if any(map(queue.is_upgrade, entries)) else {}
    marks = better_copies.saved_marks(config_file) if only_requests or "playlist" in choices.values() else {}
    goals = load_goals(config_file) if any(queue.is_missing(entry) or queue.is_incorrect(entry) for entry in entries) else Goals()
    skipped = {library_copy_id(path) for path, handling in goals.lossy_files.items() if handling == "skip"}

    def wanted(entry: dict) -> bool:
        if not queue.is_upgrade(entry):
            # Soulseek only has lossless files so far.
            skips = entry["replace_id"] in skipped if queue.is_incorrect(entry) else queue.is_missing(entry) and goals.for_track(entry["track_id"]) == "skip"
            return not skips and "soulseek" in settings.enabled("incorrect" if queue.is_incorrect(entry) else "missing")
        # A search from an earlier version doesn't say whether it was requested, so it may finish.
        requested = entry.get("on_request", entry is state["job"]) or entry.get("requested")
        choice = choices.get(entry["copy_id"])
        # One tick on Look for a better copy also requests a search, and that one ends with the choice.
        requested = requested and not entry.get("chosen")
        return "soulseek" in settings.enabled("upgrade") and (
            choice == "look" or requested or entry["track_id"] in marks or not only_requests and choice != "playlist" and not (entry.get("chosen") and choice == "own"))

    ended = [entry for entry in state["queue"] if not wanted(entry)]
    if ended:
        state["queue"] = [entry for entry in state["queue"] if entry not in ended]
        for entry in ended:
            queue.end_turn(state, entry)
        queue.save(state)
    job = state["job"]
    # A finished attempt still has to be saved.
    if job and not wanted(job) and job["phase"] != "reporting":
        LOG.info("Soulseek was turned off during the search for %s", job["track_id"])
        discard(state)
        drop_job(state)


def end_problems() -> None:
    worked("slskd")
    worked("library")


def past(value: str, limit: timedelta) -> bool:
    started = saved_time(value)
    return started is None or now_utc() - started > limit


def turn_over(job: dict) -> bool:
    return not queue.is_upgrade(job) and past(job.get("queued_at"), TURN_LIMIT)


def end_turns(config_file: Path, state: dict) -> None:
    """Don't let the other sources wait for Soulseek for too long. This must work while slskd is offline.

    A download may have finished while other work kept the monitor busy, so follow_transfer looks at it first.
    """
    late = [entry for entry in state["queue"] if turn_over(entry)]
    if late:
        state["queue"] = [entry for entry in state["queue"] if entry not in late]
        for entry in late:
            LOG.info("Soulseek had no time for %s", entry["track_id"])
            finish_attempt(config_file, entry, entry["queued_at"])
            queue.end_turn(state, entry)
        queue.save(state)
    job = state["job"]
    if job and turn_over(job) and job["phase"] == "searching":
        discard(state)
        report(config_file, state, "timed_out")


def end_offline_turn(config_file: Path, state: dict) -> None:
    """Give up a download that other sources wait for at the limit if slskd stays offline. After a restart it needs a moment."""
    job = state["job"]
    if not job or queue.is_upgrade(job) or job["phase"] != "downloading":
        return
    if "offline_since" not in job:
        job["offline_since"] = now_utc().isoformat()
        queue.save(state)
    if turn_over(job) and past(job["offline_since"], STALL_LIMIT):
        discard(state)
        report(config_file, state, "timed_out")


def finish_attempt(config_file: Path, entry: dict, started_at: str) -> None:
    # The list of wanted songs has waiting times of its own.
    if not queue.is_wanted(entry):
        queue.finish_attempt(entry["track_id"], audio_settings_for_history(config_file).retry_limit, started_at)


def match_for(config_file: Path, target: dict) -> dict | None:
    """Return the saved track while it still needs this file."""
    if queue.is_wanted(target):
        return wanted_rounds.track_for_soulseek(target["track_id"])
    if queue.is_missing(target):
        return needs_soulseek(config_file, target["track_id"])
    if queue.is_incorrect(target):
        return replacement_in_turn(config_file, target["track_id"], target["replace_id"])
    match = next(upgrade_candidates(config_file, None, now_utc(), True, (target["track_id"], target["copy_id"]), strict=True), None)
    return match[0] if match else None


def start_next(config_file: Path, state: dict) -> None:
    if not state["queue"] or not queue.search_allowed(state, now_utc()):
        return
    while state["queue"]:
        entry = state["queue"][0]
        # If the library can't be read, the entry keeps its place.
        track = match_for(config_file, entry)
        state["queue"].pop(0)
        if track is not None:
            break
        queue.end_turn(state, entry)
        queue.save(state)
    else:
        return
    now, names = now_utc().isoformat(), without_blocked(state, track, search_names(track, load_names(config_file, track)))
    state["job"] = job = {
        **{key: entry[key] for key in ("track_id", "copy_id", "replace_id", "kind", "queued_at", "chosen", "asked") if key in entry}, "title": track.get("title"),
        "artists": track.get("artists") or [], "on_request": bool(entry.get("requested")), "started_at": now, "phase": "searching", "since": now,
        "search_id": str(uuid4()), "picks": [], "results": [], "names": names, "name": 0,
    }
    if not names:
        report(config_file, state, "no_search_match")
        return
    LOG.info("Searching Soulseek for %s", job["track_id"])
    search(state, track)


def named(job: dict, track: dict) -> dict:
    """Return the track under the name that is searched now. A job from an earlier version has no list."""
    return {**track, **job["names"][job["name"]]} if job.get("names") else track


def artist_of(track: dict, row: dict) -> str:
    return names_of({**track, **row})[0]


def without_blocked(state: dict, track: dict, rows: list[dict]) -> list[dict]:
    """Start with the title for artists whose names get no answers. The search with the artist comes last, in case it is answered again."""
    first, last = [], []
    for row in rows:
        blocked = artist_of(track, row) in state["blocked"] and search_text({**track, **row, "by": "title"})
        if blocked:
            add_search_by_title(first, track, row)
        (last if blocked else first).append(row)
    return first + last


def add_search_by_title(rows: list[dict], track: dict, row: dict) -> None:
    row = {**row, "by": "title"}
    text = search_text({**track, **row})
    if text and text not in [search_text({**track, **other}) for other in rows if other.get("by")]:
        rows.append(row)


def same_search(job: dict, track: dict) -> list[dict]:
    """Return the names that the current search covers. Without the artist, one search is for all artist names."""
    if not job.get("names"):
        return [{}]
    row = job["names"][job["name"]]
    if not row.get("by"):
        return [row]
    text = search_text({**track, **row, "by": "title"})
    others = [{**other, "by": row["by"]} for other in job["names"] if not other.get("by") and search_text({**track, **other, "by": "title"}) == text]
    return [row, *(other for other in others if (other["title"], other["artists"]) != (row["title"], row["artists"]))]


def add_searches_without_artist(state: dict, track: dict, results: list[dict]) -> None:
    """Soulseek's server leaves searches for some artists unanswered. Search for their songs by title, then with the album."""
    job = state["job"]
    if not job.get("names"):
        return
    row = job["names"][job["name"]]
    if not row.get("by"):
        if results:
            job["artist_answered"] = True
            state["blocked"].pop(artist_of(track, row), None)
            return
        row["unanswered"] = True
        # Missing tracks only have so much time on Soulseek, so a long queue needs this hour's searches for itself.
        if sum(map(queue.is_missing, state["queue"])) < queue.SEARCHES_PER_HOUR:
            add_search_by_title(job["names"], track, row)
    elif row["by"] == "title":
        for name in same_search(job, track):
            if name.get("unanswered") and naming_artist(results, {**track, **name}) >= PEOPLE_NAMING_ARTIST:
                LOG.info("Soulseek answers no searches for the artist of %s, so their songs are searched by title", job["track_id"])
                state["blocked"].setdefault(artist_of(track, name), now_utc().isoformat())
        cut_off = len(results) >= MANY_ANSWERS or sum(len(response.get("files") or []) for response in results) >= MANY_FILES
        if cut_off and album_to_search({**track, **row}):
            job["names"].insert(job["name"] + 1, {**row, "by": "album"})


def choose_by_name(job: dict, track: dict, results: list[dict], refused: set[str]) -> tuple[list[dict], dict[str, int]]:
    """Judge the files by every name that this search covers, and go on with the one that fits."""
    answers = []
    for row in same_search(job, track):
        picks, reasons = choose(results, {**track, **row}, refused, other_lengths=queue.is_incorrect(job))
        if picks:
            if row:
                job["names"][job["name"]] = row
            return picks, reasons
        answers.append(reasons)
    return [], min(answers, key=lambda reasons: reasons.get("different artist", 0))


def searched_blocked(state: dict, track: dict) -> bool:
    """Tell whether only searches without the artist had answers, because the name is blocked."""
    job = state["job"]
    names = job.get("names") or []
    return not job.get("artist_answered") and any(row.get("by") for row in names) and any(artist_of(track, row) in state["blocked"] for row in names)


def search_next_name(state: dict, track: dict) -> bool:
    """Go on with the next name, and return whether there is one."""
    job = state["job"]
    if job.get("name", 0) + 1 >= len(job.get("names") or []) or len(job.get("tried", [])) >= PEERS_PER_ATTEMPT:
        return False
    for key in ("folder", "batch_id", "pick", "bytes", "moved_at", "requested", "checked"):
        job.pop(key, None)
    job.update(name=job["name"] + 1, phase="searching", since=now_utc().isoformat(), search_id=str(uuid4()), tries=0, picks=[])
    # Save first, so a restart or the search limit doesn't lose the place in the list.
    queue.save(state)
    LOG.info("Searching Soulseek for another name of %s", job["track_id"])
    if queue.search_allowed(state, now_utc()):
        search(state, track)
    return True


def search(state: dict, track: dict) -> None:
    before = list(state["searches"])
    now = now_utc()
    queue.record_search_start(state, now)
    state["job"].update(since=now.isoformat(), tries=state["job"].get("tries", 0) + 1)
    queue.save(state)
    try:
        start_search(state["job"]["search_id"], search_text(named(state["job"], track)))
    except SlskdUnavailable as error:
        if isinstance(error, UnexpectedStatus) and error.status == 400:
            # slskd refuses this text, so it saved a failed search that counts as a try.
            return
        # The search didn't reach Soulseek, so an outage doesn't use up the hourly limit.
        state["searches"] = before
        state["job"]["tries"] = max(0, state["job"].get("tries", 1) - 1)
        queue.save(state)
        raise


def continue_job(config_file: Path, state: dict, automatic_upgrades: bool) -> None:
    job = state["job"]
    if job["phase"] == "reporting":
        report(config_file, state)
        return
    track = match_for(config_file, job)
    if track is None:
        LOG.info("The Soulseek search for %s is no longer needed", job["track_id"])
        discard(state)
        drop_job(state)
    elif job["phase"] == "searching":
        read_search(config_file, state, track)
    elif job["phase"] == "downloading":
        follow_transfer(config_file, state, track)
    if state["job"] and job["phase"] == "arrived":
        use_file(config_file, state, track, automatic_upgrades)


def drop_job(state: dict) -> None:
    """End work that isn't needed. The next audio pass decides whether a missing track still needs a lossy copy."""
    queue.end_turn(state, state["job"])
    state["job"] = None
    queue.save(state)


def read_search(config_file: Path, state: dict, track: dict) -> None:
    job = state["job"]
    try:
        results = search_results(job["search_id"])
    except KeyError:
        if queue.search_allowed(state, now_utc()):
            search(state, track)
        return
    except SearchFailed:
        discard(state)
        if job.get("tries", 0) >= SEARCH_TRIES:
            if not search_next_name(state, track):
                report(config_file, state, "failed", reason="search")
            return
        job["search_id"] = str(uuid4())
        queue.save(state)
        if queue.search_allowed(state, now_utc()):
            search(state, track)
        return
    if results is None and not past(job["since"], SEARCH_LIMIT):
        return
    if results is not None:
        add_searches_without_artist(state, track, results)
    tried = job.setdefault("tried", [])
    picks, reasons = choose_by_name(job, track, results or [], rejected_sources(job["track_id"]) | set(tried))
    picks = picks[:PEERS_PER_ATTEMPT - len(tried)]
    if picks:
        LOG.info("Soulseek has %d suitable %s for %s", len(picks), "file" if len(picks) == 1 else "files", job["track_id"])
    discard(state)
    job["picks"] = picks
    if picks:
        ask_next_peer(config_file, state, track)
        return
    before, reasons = Counter(job.get("reasons") or {}), Counter(reasons)
    # A search by title finds most files of the later searches too, so don't count them twice.
    by_title = any(row.get("by") for row in (job.get("names") or [])[:job.get("name", 0)])
    job["reasons"] = reasons = dict(before | reasons if by_title else before + reasons)
    if search_next_name(state, track):
        return
    if job["results"]:
        # An earlier name did find files, and the history already says why they didn't work out.
        report(config_file, state)
    elif results is None:
        report(config_file, state, "timed_out")
    else:
        only_hires = "hires" in reasons and "refused before" not in reasons
        report(config_file, state, "hires_only" if only_hires else "no_search_match", file_reasons=reasons,
               **({"artist_blocked": True} if searched_blocked(state, track) else {}))


def ask_next_peer(config_file: Path, state: dict, track: dict) -> None:
    job = state["job"]
    if turn_over(job):
        report(config_file, state, None if job["results"] else "timed_out")
        return
    if not job["picks"]:
        if not search_next_name(state, track):
            report(config_file, state)
        return
    now = now_utc().isoformat()
    job.update(phase="downloading", since=now, moved_at=now, pick=job["picks"].pop(0), batch_id=str(uuid4()),
               folder=f"attempt-{uuid4().hex}", bytes=0, requested=False)
    job.setdefault("tried", []).append(job["pick"]["key"])
    # Save the IDs before asking, so a restart finds this request instead of repeating it.
    queue.save(state)
    ask_peer(config_file, state, track)


def ask_peer(config_file: Path, state: dict, track: dict) -> None:
    job = state["job"]
    try:
        # slskd runs as another user. BeetList can only delete the file from a folder of its own.
        (download_root() / job["folder"]).mkdir(exist_ok=True)
    except OSError as error:
        raise SlskdUnavailable(f"BeetList can't write to the Soulseek download folder ({type(error).__name__}).") from None
    try:
        request_download(job["batch_id"], job["pick"], job["folder"])
    except PeerUnavailable:
        next_peer(config_file, state, track, "unavailable", refused=True)
        return
    job.update(requested=True, since=now_utc().isoformat())
    queue.save(state)


def next_peer(config_file: Path, state: dict, track: dict, outcome: str, *, refused: bool = False, **details) -> None:
    job = state["job"]
    job["results"].append({"provider": PROVIDER, "outcome": outcome, **details})
    LOG.info("A Soulseek download for %s did not work out: %s", job["track_id"], outcome)
    discard(state, refused=refused)
    ask_next_peer(config_file, state, track)


def follow_transfer(config_file: Path, state: dict, track: dict) -> None:
    job = state["job"]
    current = transfer(job["batch_id"])
    if job.pop("offline_since", None):
        queue.save(state)
    if current is None:
        if turn_over(job):
            next_peer(config_file, state, track, "timed_out")
        elif not job["requested"]:
            ask_peer(config_file, state, track)
        elif past(job["since"], REQUEST_LIMIT) or cut_off_transfer(job["batch_id"]):
            next_peer(config_file, state, track, "failed", reason="not_finished")
        return
    if "Completed" in current["state"]:
        if "Succeeded" not in current["state"]:
            next_peer(config_file, state, track, "failed", reason="not_finished")
            return
        job.pop("review", None)
        job.update(phase="arrived", since=now_utc().isoformat(), bytes=job["pick"]["size"], checked=False)
        queue.save(state)
        return
    if current["bytes"] != job["bytes"]:
        job.update(bytes=current["bytes"], moved_at=now_utc().isoformat())
        queue.save(state)
    elif past(job["moved_at"], STALL_LIMIT) if job["bytes"] else turn_over(job) or past(job["since"], PEER_QUEUE_LIMIT):
        next_peer(config_file, state, track, "timed_out")


def use_file(config_file: Path, state: dict, track: dict, automatic_upgrades: bool) -> None:
    job = state["job"]
    try:
        audio = arrived_file(job)
        if audio is not None:
            copy = None if queue.is_missing(job) or queue.is_wanted(job) else file_signature(Path(track["path"]))
            if job.get("compared_with", copy) != copy:
                # Another file took the place of the copy while the staging had to wait.
                job["checked"] = False
                job.pop("review", None)
            job["compared_with"] = copy
            if not job["checked"]:
                job.pop("duration_warning", None)
                try:
                    check_file(audio, job["pick"]["quality"], track["duration_ms"])
                except DurationMismatch as error:
                    # The operator hears every replacement. Peers list whole seconds, so the file can be up to one more off.
                    if not queue.is_incorrect(job) or not duration_matches(
                            error.expected, error.received, minimum_seconds=REVIEWED_TOLERANCE + 1):
                        raise
                    check_file(audio, job["pick"]["quality"], None)
                    job["duration_warning"] = {"expected_seconds": round(error.expected, 1), "received_seconds": round(error.received, 1)}
                if replaces_flac(job, track):
                    # Only a file that can be offered may take the place of another one.
                    check_candidate(track, audio)
                    details = leftover_details(config_file, Path(track["path"]), saved_time(job["started_at"]) or now_utc())
                    require_better_copy(track, Path(track["path"]), audio, from_soulseek=True, leftover=details and {
                        **details, "provider": PROVIDER, "source": job["pick"]["key"], "found_as": found_as(job),
                        "original_file": original_name(job["pick"]["filename"], job["pick"]["username"])})
                if not queue.is_upgrade(job):
                    check_candidate(track, audio)
                if queue.is_incorrect(job):
                    refuse_same_recording(Path(track["path"]), audio)
                job["checked"] = True
                queue.save(state)
            if "review" not in job:
                job["review"] = review_details(config_file, job, track, audio)
                queue.save(state)
            details = {
                "review": job["review"], "original_file": original_name(job["pick"]["filename"], job["pick"]["username"]), "found_as": found_as(job),
                "results": [*job["results"], {"provider": PROVIDER, "outcome": "downloaded"}], "started_at": job["started_at"]}
            if queue.is_missing(job):
                staged = stage_soulseek_review(config_file, job["track_id"], audio, key=job["pick"]["key"], asked=job.get("asked"), **details)
            elif queue.is_wanted(job):
                staged = wanted_rounds.take_soulseek_file(config_file, job["track_id"], audio, key=job["pick"]["key"],
                                                          results=details["results"], started_at=job["started_at"])
            elif queue.is_incorrect(job):
                # Its review has no place for other details, because every such file waits for the operator.
                del details["review"]
                staged = stage_soulseek_replacement(config_file, job["track_id"], job["replace_id"], audio, key=job["pick"]["key"],
                                                    duration_warning=job.get("duration_warning"), **details)
            else:
                staged = stage_arrived_upgrade(config_file, (job["track_id"], job["copy_id"]), audio, source=job["pick"]["key"], **details)
    except ReconciliationBusy:
        return
    except LibraryUnavailable:
        raise
    except DurationMismatch as error:
        refuse(config_file, state, track, "duration_mismatch", expected_seconds=round(error.expected, 1),
               received_seconds=round(error.received, 1))
        return
    except NotBetterError as error:
        (next_peer if error.kept else refuse)(config_file, state, track, error.outcome, **error.details)
        return
    except (UpgradeCandidateError, RuntimeError, ValueError, MutagenError, subprocess.SubprocessError) as error:
        if isinstance(error, RejectedAudioError) and replaces_flac(job, track):
            refuse(config_file, state, track, "not_better", reason="refused_before")
            return
        # The error can contain the peer's file name, so log only its type and our reason.
        reason = getattr(error, "reason", None)
        LOG.warning("The Soulseek file for %s is not usable (%s)", job["track_id"], reason or type(error).__name__)
        refuse(config_file, state, track, "rejected_result", **({"reason": reason} if reason in REJECTED_REASONS else {}))
        return
    except OSError as error:
        LOG.warning("Could not stage the Soulseek file for %s (%s)", job["track_id"], type(error).__name__)
        next_peer(config_file, state, track, "failed")
        return
    if audio is None:
        if past(job["since"], FILE_LIMIT):
            next_peer(config_file, state, track, "failed")
        return
    discard(state)
    if not staged:
        drop_job(state)
        return
    LOG.info("Staged a Soulseek file for %s", job["track_id"])
    if not queue.is_upgrade(job):
        # After a rejection, the other sources have their turn before another search here.
        finish_attempt(config_file, job, job["started_at"])
    state["job"] = None
    queue.save(state)
    if job["review"].get("without_review"):
        try:
            automatic_reviews.settle(config_file)
        except ReconciliationBusy:
            LOG.info("The import of %s waits while another reconciliation is running", job["track_id"])
    if queue.is_upgrade(job):
        refresh_queue_report(config_file, automatic_upgrades)


def review_details(config_file: Path, job: dict, track: dict, audio: Path) -> dict:
    """Decide whether the operator has to review this file. With their review on, no doubt has to be named."""
    settings, missing = download_sources.load_settings(config_file), queue.is_missing(job)
    if queue.is_incorrect(job) or queue.is_wanted(job):
        return {}
    if settings.review_soulseek if missing else settings.review_soulseek_upgrades:
        return {}
    doubt = automatic_reviews.needs_review(
        track, audio, plain_name=has_plain_name(job["pick"]["filename"], named(job, track)), found_as=found_as(job),
        current=None if missing else Path(track["path"]))
    return {"waits_because": doubt} if doubt else {"without_review": True}


def replaces_flac(job: dict, track: dict) -> bool:
    return queue.is_upgrade(job) and is_better_copy_search(Path(track["path"]))


def refresh_queue_report(config_file: Path, automatic_upgrades: bool) -> None:
    try:
        publish_upgrade_queue(config_file, automatic_upgrades)
    except ReconciliationBusy:
        LOG.info("Upgrade queue report deferred while another reconciliation is running")


def refuse(config_file: Path, state: dict, track: dict, outcome: str, **details) -> None:
    """Remember a file that arrived but isn't usable, so it isn't downloaded again."""
    remember_values(state["job"]["track_id"], "sources", [state["job"]["pick"]["key"]])
    next_peer(config_file, state, track, outcome, **details)


def found_as(job: dict) -> str | None:
    """Return the added name that led to the file."""
    name = job["names"][job["name"]] if job.get("names") else {"kind": "spotify"}
    return " · ".join([name["title"], *name["artists"][:1]]) if name["kind"] == "added" else None


def arrived_file(job: dict) -> Path | None:
    folder = download_root() / job["folder"]
    if folder.is_symlink():
        raise UnusableFile("wrong_file", "The download folder is a symbolic link.")
    try:
        entries = list(folder.iterdir())
    except FileNotFoundError:
        return None
    if not entries:
        return None
    regular = len(entries) == 1 and not entries[0].is_symlink() and entries[0].is_file()
    size = entries[0].stat().st_size if regular else None
    if regular and size < job["pick"]["size"] and not past(job["since"], FILE_LIMIT):
        # slskd can still be copying the file from its folder for unfinished downloads.
        return None
    if size != job["pick"]["size"]:
        raise UnusableFile("wrong_file", "The download folder does not hold exactly the requested file.")
    return entries[0]


def check_file(audio: Path, advertised: str, duration_ms: int | None) -> None:
    """Confirm that a stranger's file is the FLAC they offered and is undamaged."""
    # A file that can't be opened says nothing about the peer's copy, so this error isn't caught below.
    audio.open("rb").close()
    try:
        info = FLAC(audio).info
        if quality(info.sample_rate, info.bits_per_sample) not in ("cd", advertised):
            raise UnusableFile("wrong_quality", "The file has another sample rate or bit depth than offered.")
        validate_audio(audio, duration_ms)
        samples = "pcm_s16le" if info.bits_per_sample == 16 else "pcm_s24le"
        output = subprocess.run(
            ["nice", "-n", "15", "ffmpeg", "-nostdin", "-v", "error", "-xerror", "-protocol_whitelist", "file,pipe",
             "-i", f"file:{audio}", "-map", "0:a:0", "-c:a", samples, "-f", "md5", "pipe:1"],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=True, timeout=DECODE_TIMEOUT, text=True,
        ).stdout.strip()
    except DurationMismatch:
        raise
    except FLACNoHeaderError as error:
        raise UnusableFile("not_flac", "The file is not a FLAC.") from error
    except (MutagenError, RuntimeError, subprocess.CalledProcessError) as error:
        if isinstance(error, subprocess.CalledProcessError) and error.returncode < 0:
            raise OSError("FFmpeg was stopped before it finished.") from error
        raise UnusableFile("damaged", "The file can't be decoded.") from error
    # A checksum of zero means that the encoder didn't save one.
    if info.md5_signature and output != f"MD5={info.md5_signature:032x}":
        raise UnusableFile("damaged", "The audio is damaged.")


def report(config_file: Path, state: dict, outcome: str | None = None, **details) -> None:
    """Save a failed attempt in the history, and wait before the next one."""
    job = state["job"]
    if outcome is not None:
        job["results"].append({"provider": PROVIDER, "outcome": outcome, **details})
    job["phase"] = "reporting"
    queue.save(state)
    track = {"spotify_track_id": job["track_id"], "title": job["title"], "artists": job["artists"]}
    if queue.is_wanted(job):
        # Its ID is only known here.
        del track["spotify_track_id"]
    kind = "wanted" if queue.is_wanted(job) else "missing" if queue.is_missing(job) else "replacement" if queue.is_incorrect(job) else "upgrade"
    try:
        with reconciliation_lock():
            with download_attempt(kind, track, config_file=config_file) as history:
                history.update(started_at=job["started_at"], providers=job["results"])
            if queue.is_incorrect(job):
                add_replacement_attempt(config_file, job["track_id"], job["replace_id"], history)
            elif queue.is_wanted(job):
                wanted_rounds.note_soulseek(job["track_id"], job["results"])
    except ReconciliationBusy:
        return
    finish_attempt(config_file, job, job["started_at"])
    drop_job(state)
    LOG.info("Soulseek has no usable file for %s", job["track_id"])


def discard(state: dict, *, refused: bool = False) -> None:
    """Hand the job's search or download to the cleanup. The caller saves the state."""
    job, now = state["job"], now_utc().isoformat()
    if "folder" not in job:
        state["cleanup"].append({"search_id": job["search_id"], "since": now})
    else:
        state["cleanup"].append({"batch_id": job["batch_id"], "folder": job["folder"], "refused": refused, "since": now})


def clean_up(config_file: Path, state: dict) -> None:
    """End BeetList's searches and transfers, and remove their folders. Anything left is tried again later."""
    if not state["cleanup"]:
        return
    remaining, keep = list(state["cleanup"]), download_sources.load_settings(config_file).keep_slskd_history
    for entry in state["cleanup"]:
        try:
            done = clean(entry, keep)
        except SlskdUnavailable:
            # Give up only after a day. The other entries would run into the same outage.
            if past(entry.get("since"), CLEANUP_LIMIT):
                remaining.remove(entry)
            break
        except (KeyError, TypeError):
            done = True
        if done or past(entry.get("since"), CLEANUP_LIMIT):
            remaining.remove(entry)
    if remaining != state["cleanup"]:
        state["cleanup"] = remaining
        queue.save(state)


def clean(entry: dict, keep: bool) -> bool:
    if "search_id" in entry:
        delete_search(entry["search_id"], keep_finished=keep)
        return True
    current, cut_off = transfer(entry["batch_id"]), cut_off_transfer(entry["batch_id"])
    if current is not None:
        end_transfer(current["username"], current["id"], keep=keep)
    elif cut_off is None and not entry["refused"] and not entry.get("removed") and not past(entry["since"], REQUEST_LIMIT):
        # slskd may still be asking the peer, and would add the transfer afterwards.
        return False
    if cut_off is not None:
        resumed = resumed_transfer(cut_off)
        if resumed is not None:
            end_transfer(resumed["username"], resumed["id"], keep=keep)
        elif not entry.get("removed") and not past(entry["since"], REQUEST_LIMIT):
            # slskd starts the download again after its next login.
            return False
    entry["removed"] = True
    return remove_folder(entry["folder"])


def remove_folder(name: str) -> bool:
    folder = download_root() / name
    if not FOLDER.fullmatch(name) or folder.is_symlink():
        return True
    try:
        shutil.rmtree(folder)
    except FileNotFoundError:
        return True
    except OSError as error:
        LOG.warning("Could not remove a finished Soulseek download folder (%s)", type(error).__name__)
        return False
    return True


def remove_stray_folders(state: dict) -> None:
    known = {entry.get("folder") for entry in state["cleanup"]}
    try:
        names = [path.name for path in download_root().iterdir() if FOLDER.fullmatch(path.name) and path.name not in known]
    except OSError:
        return
    for name in names:
        remove_folder(name)
