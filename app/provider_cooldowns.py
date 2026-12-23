"""Remember how long each lossless provider asked BeetList to wait."""

import logging
from datetime import datetime, timedelta, timezone

import state_store
from provider_outcomes import PROVIDER_ID


LOG = logging.getLogger(__name__)
MAX_PAUSE = timedelta(hours=24)
PAUSE_OUTCOMES = {"provider_cooldown", "verification_paused"}


class ProvidersPaused(RuntimeError):
    """Every lossless provider was skipped because it is paused."""

    def __init__(self, until: datetime):
        self.until = until
        super().__init__(f"Every lossless provider is paused until {until.isoformat(timespec='minutes')}")


def is_pause(row: dict) -> bool:
    # A failed verification pauses the provider when it says for how long.
    return row["outcome"] in PAUSE_OUTCOMES or row["outcome"] == "verification_failed" and bool(row.get("cooldown_seconds"))


def every_provider_paused(outcomes: list[dict]) -> bool:
    lossless = [row for row in outcomes if not row["provider"].startswith("ytptube")]
    return bool(lossless) and all(is_pause(row) for row in lossless)


def _future(value: object, now: datetime) -> datetime | None:
    try:
        until = datetime.fromisoformat(value)
        return until if now < until <= now + MAX_PAUSE else None
    except (TypeError, ValueError):
        return None


def _load(now: datetime) -> tuple[dict[str, datetime], datetime | None]:
    try:
        data = state_store._read_json(state_store.STATE_DIR / ".provider-cooldowns.json")
    except (OSError, ValueError):
        return {}, None
    if not isinstance(data, dict) or not isinstance(data.get("providers"), dict):
        return {}, None
    pauses = {provider: until for provider, row in data["providers"].items()
              if isinstance(row, dict) and (until := _future(row.get("until"), now))}
    return pauses, _future(data.get("all_paused_until"), now)


def load_cooldowns(now: datetime | None = None) -> dict[str, datetime]:
    return _load(now or datetime.now(timezone.utc))[0]


def all_paused_until(now: datetime | None = None) -> datetime | None:
    return _load(now or datetime.now(timezone.utc))[1]


def public_pauses(now: datetime | None = None) -> dict | None:
    pauses, all_paused = _load(now or datetime.now(timezone.utc))
    rows = [{"provider": provider, "until": until.isoformat()}
            for provider, until in sorted(pauses.items(), key=lambda item: item[1]) if PROVIDER_ID.fullmatch(provider)]
    if not rows:
        return None
    return {"providers": rows, "all_paused_until": all_paused.isoformat() if all_paused else None}


def record_outcomes(
    outcomes: list[dict], sent: dict[str, datetime], now: datetime | None = None, *, partial: bool = False,
) -> None:
    """Save the pauses in one download report. A partial report left out providers for another reason."""
    now = now or datetime.now(timezone.utc)
    saved = _load(now)
    pauses, all_paused = dict(saved[0]), saved[1]
    for row in outcomes:
        provider, outcome = row["provider"], row["outcome"]
        if is_pause(row):
            if row.get("cooldown_seconds") and not (outcome == "provider_cooldown" and provider in sent):
                until = now + timedelta(seconds=row["cooldown_seconds"])
                pauses[provider] = max(until, pauses.get(provider, until))
        elif outcome not in ("skipped", "timed_out"):
            pauses.pop(provider, None)
    if not partial:
        ends = [pauses.get(row["provider"]) for row in outcomes]
        all_paused = min(ends) if every_provider_paused(outcomes) and all(ends) else None
    if (pauses, all_paused) == saved:
        return
    try:
        state_store._write_json(state_store.STATE_DIR / ".provider-cooldowns.json", {
            "providers": {provider: {"until": until.isoformat()} for provider, until in pauses.items()},
            "all_paused_until": all_paused.isoformat() if all_paused else None,
        })
    except OSError:
        LOG.warning("Could not save the provider pauses.", exc_info=True)
