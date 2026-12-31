"""Ask the chosen sources for one missing track, in the chosen order.

Soulseek takes its time, so a round stops there and another audio pass continues it with the sources after Soulseek.
"""

from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path

from download_history import SourcesSkipped
from download_sources import MissingSources
from failure_backoff import record_search, search_due
from fallback_reviews import TRACK_ID, approved_for_import, review_candidate
from provider_cooldowns import ProvidersPaused, every_provider_paused
import soulseek_queue
from state_store import playlist_track_ids


@dataclass
class Round:
    failure: dict  # What is saved about the track's earlier failures. Searches are noted here.
    limit: timedelta
    before: tuple[str, ...] = ()  # The sources that had their turn before Soulseek, when this continues a round.
    continues: bool = False
    in_review: bool = False
    waiting: bool = False  # Soulseek still has its turn from an earlier audio pass, and YTPTube had its own before that.
    requested: bool = False
    asked: set[str] = field(default_factory=set)
    waits: bool = False
    link_added: bool = False
    paused_until: datetime | None = None
    lossless_paused: bool = False
    lossless_outcomes: list[dict] = field(default_factory=list)
    errors: list[Exception] = field(default_factory=list)

    def __post_init__(self) -> None:
        self.lossless_paused = "lossless" in self.before and bool(self.failure.get("waiting_for_provider"))

    def run(self, sources: tuple[str, ...], ask: dict[str, Callable], outcomes: list[dict], has_link: Callable[[], bool]):
        """Return the first source with a file and what it found. Raise if this round has none, or has to wait."""
        for number, source in enumerate(sources):
            if has_link():
                self.link_added = True
                break
            if source == "soulseek":
                if not self.in_review and ask[source]():
                    self.waits = True
                    break
            elif source == "web":
                if self.in_review or self.waiting and not self.requested or not self.search_due(sources[number + 1:]):
                    continue
                if found := self.ask_web(ask[source]):
                    return source, found
            elif found := self.ask_lossless(ask[source], outcomes):
                return source, found
        else:
            # The operator can also add a link during the last search.
            self.link_added = has_link()
        self.give_up()

    def search_due(self, later: tuple[str, ...]) -> bool:
        """A short provider pause repeats the round, but not the lossy search each time."""
        paused = self.paused_until is not None or "lossless" in later and self.failure.get("waiting_for_provider")
        return not paused or self.requested or search_due(self.failure, self.limit)

    def ask_web(self, search: Callable):
        self.asked.add("web")
        try:
            found = search()
        except Exception as error:
            self.errors.append(RuntimeError(f"YTPTube fallback failed: {error}"))
            found = None
        if found is None:
            record_search(self.failure, self.limit)
        return found

    def ask_lossless(self, download: Callable, outcomes: list[dict]):
        asked_before = len(outcomes)
        try:
            files = download()
        except ProvidersPaused as paused:
            self.paused_until, self.lossless_paused = paused.until, True
        except Exception as error:
            self.asked.add("lossless")
            self.errors.append(error)
            self.lossless_paused = every_provider_paused(outcomes[asked_before:])
        else:
            self.asked.add("lossless")
            return files
        self.lossless_outcomes = outcomes[asked_before:]
        return None

    def give_up(self) -> None:
        if len(self.errors) == 1:
            raise self.errors[0]
        if self.errors:
            raise RuntimeError("; ".join(map(str, self.errors))) from self.errors[-1]
        if self.paused_until is not None:
            raise ProvidersPaused(self.paused_until)
        raise SourcesSkipped("No source had a file")

    def missed(self, source: str) -> bool:
        """Return whether a source had no chance to answer before the round found something else."""
        if source == "lossless" and self.lossless_paused:
            return True
        return source not in self.asked and not (self.continues and source in (*self.before, "soulseek"))

    def is_failure(self) -> bool:
        """The whole round counts as one failure, in the first part that asked anyone."""
        return not self.before if self.continues else bool(self.asked)


def askable_tracks(config_file: Path, missing: list[dict], sources: MissingSources, continued: Collection[str] = ()) -> set[str]:
    """Return the tracks that a round can do something for now."""
    waiting, found = None, set()
    for track_id in playlist_track_ids(missing):
        plan = sources.plan(track_id)
        # The lossless providers can have a file any time, but YTPTube already had its turn before Soulseek.
        before = plan[:plan.index("soulseek")] if "soulseek" in plan else ("lossless",)
        waits = "lossless" not in before
        if waits:
            waiting = soulseek_queue.waiting_tracks() if waiting is None else waiting
            waits = track_id in waiting
        if waits and before:
            # Its goal, and with it the order, can have changed since it joined the queue.
            asked = soulseek_queue.asked_before(track_id)
            waits = asked is None or asked.issuperset(before)
        reviewed = TRACK_ID.fullmatch(track_id) is not None and review_candidate(track_id) is not None
        if (track_id in continued or reviewed and approved_for_import(track_id, config_file)
                # While a file waits for review, only a lossless one is still worth looking for, unless a lossy one is wanted.
                or ("lossless" in plan and sources.handling(track_id) != "keep" if reviewed else plan and not waits)):
            found.add(track_id)
    return found
