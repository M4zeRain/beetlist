from datetime import datetime, timedelta, timezone

from provider_outcomes import validated_outcomes


PROVIDER_RETRY_START = timedelta(minutes=30)
RETRY_LIMIT = timedelta(days=7)
TEMPORARY_OUTCOMES = {"provider_cooldown", "verification_paused", "verification_failed", "timed_out"}
TEMPORARY_HTTP_CODES = {408, 429, 500, 502, 503, 504}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime) -> str:
    return dt.isoformat()


def parse_iso(value: str) -> datetime:
    return datetime.fromisoformat(value)


def track_key(track: dict) -> str:
    return track["spotify_track_id"]


def should_retry(track: dict, failures: dict) -> bool:
    key = track_key(track)
    failure = failures.get(key)
    if not failure:
        return True

    next_retry_after = failure.get("next_retry_after")
    if not next_retry_after:
        return True

    return now_utc() >= parse_iso(next_retry_after)


def temporary_provider_retry(outcomes: object, previous: dict) -> tuple[int, timedelta] | None:
    rows = validated_outcomes(outcomes)
    names = {row["outcome"] for row in rows}
    # A provider that ran out of time or was paused never answered, so ask again soon whatever the others said.
    unanswered = names & {"timed_out", "provider_cooldown", "verification_paused"} and "downloaded" not in names
    if not rows or not unanswered and any(row["outcome"] not in TEMPORARY_OUTCOMES and not (
        row["outcome"] == "http_error" and row.get("http_status") in TEMPORARY_HTTP_CODES
    ) for row in rows):
        return None
    saved_count = previous.get("provider_failures", 0)
    count = min(max(saved_count, 0) + 1, 10) if type(saved_count) is int else 1
    delay = min(PROVIDER_RETRY_START * 2 ** (count - 1), RETRY_LIMIT)
    reported_wait = max(row.get("cooldown_seconds", 0) for row in rows)
    return count, max(delay, timedelta(seconds=reported_wait))


def register_failure(track: dict, failures: dict, error: str, *, provider_outcomes: list[dict] | None = None) -> None:
    key = track_key(track)
    current = failures.get(key, {})
    now = now_utc()
    count = int(current.get("count", 0))
    current["last_attempt"] = iso(now)
    current["last_error"] = error
    provider_retry = temporary_provider_retry(provider_outcomes, current)
    if provider_retry is not None:
        current["provider_failures"], delay = provider_retry
    else:
        current.pop("provider_failures", None)
        count += 1
        delay = RETRY_LIMIT if count >= 3 else timedelta()
    current["count"] = count
    current["next_retry_after"] = iso(now + delay)

    failures[key] = current


def wait_for_provider(track: dict, failures: dict, until: datetime) -> None:
    """Try again when a paused provider returns. No provider was asked, so nothing failed."""
    failures[track_key(track)] = {**failures.get(track_key(track), {}), "next_retry_after": iso(until)}


def clear_failure(track: dict, failures: dict) -> None:
    key = track_key(track)
    failures.pop(key, None)