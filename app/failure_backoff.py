from datetime import datetime, timedelta, timezone

from provider_outcomes import validated_outcomes


PROVIDER_RETRY_START = timedelta(minutes=30)
RETRY_LIMIT = timedelta(days=7)
# Enough doublings to reach the longest limit that can be chosen, 90 days.
MAX_PROVIDER_FAILURES = 14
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


def saved_time(value: object) -> datetime | None:
    try:
        parsed = parse_iso(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else None


def retry_time(attempted_at: str | None, next_at: str | None, limit: timedelta) -> datetime | None:
    """Apply a limit that was shortened after the wait was saved."""
    attempted, saved = saved_time(attempted_at), saved_time(next_at)
    return min(saved, attempted + limit) if attempted and saved else saved


def failure_retry_time(failure: dict, limit: timedelta) -> datetime | None:
    # A provider pause runs from when it was reported, not from the track's last failure.
    attempted = None if failure.get("waiting_for_provider") else failure.get("last_attempt")
    return retry_time(attempted, failure.get("next_retry_after"), limit)


def should_retry(track: dict, failures: dict, limit: timedelta = RETRY_LIMIT) -> bool:
    eligible = failure_retry_time(failures.get(track_key(track)) or {}, limit)
    return eligible is None or now_utc() >= eligible


def temporary_provider_retry(
    outcomes: object, previous: dict, limit: timedelta = RETRY_LIMIT,
) -> tuple[int, timedelta] | None:
    rows = validated_outcomes(outcomes)
    names = {row["outcome"] for row in rows}
    # A provider that ran out of time, was paused or failed its verification never answered, so ask again soon.
    unanswered = names & {"timed_out", "provider_cooldown", "verification_paused", "verification_failed"} and names.isdisjoint(
        {"downloaded", "not_better", "different_audio"})
    if not rows or not unanswered and any(row["outcome"] not in TEMPORARY_OUTCOMES and not (
        row["outcome"] == "http_error" and row.get("http_status") in TEMPORARY_HTTP_CODES
    ) for row in rows):
        return None
    saved_count = previous.get("provider_failures", 0)
    count = min(max(saved_count, 0) + 1, MAX_PROVIDER_FAILURES) if type(saved_count) is int else 1
    delay = min(PROVIDER_RETRY_START * 2 ** (count - 1), limit)
    reported_wait = max(row.get("cooldown_seconds", 0) for row in rows)
    return count, max(delay, timedelta(seconds=reported_wait))


def register_failure(
    track: dict, failures: dict, error: str, *, provider_outcomes: list[dict] | None = None,
    limit: timedelta = RETRY_LIMIT, repeated: bool = False,
) -> None:
    """Save a failure and when to try again. A repeated one replaces the failure from the same round's first part."""
    key = track_key(track)
    current = failures.get(key, {})
    now = now_utc()
    count = int(current.get("count", 0))
    if repeated and "provider_failures" not in current:
        count = max(0, count - 1)
    current["last_attempt"] = iso(now)
    current["last_error"] = error
    current.pop("waiting_for_provider", None)
    provider_retry = temporary_provider_retry(provider_outcomes, current, limit)
    if provider_retry is not None:
        current["provider_failures"], delay = provider_retry
    else:
        current.pop("provider_failures", None)
        count += 1
        delay = limit if count >= 3 else timedelta()
    current["count"] = count
    current["next_retry_after"] = iso(now + delay)

    failures[key] = current


def wait_for_provider(track: dict, failures: dict, until: datetime) -> None:
    """Try again when a paused provider returns. No provider was asked, so nothing failed."""
    failures[track_key(track)] = {
        **failures.get(track_key(track), {}), "next_retry_after": iso(until), "waiting_for_provider": True,
    }


def search_due(record: dict, limit: timedelta) -> bool:
    eligible = retry_time(record.get("last_search_at"), record.get("next_search_after"), limit)
    return eligible is None or now_utc() >= eligible


def record_search(record: dict, limit: timedelta) -> None:
    """Wait longer after each lossy search that found nothing, so short provider pauses don't repeat it."""
    saved_count = record.get("search_count", 0)
    count = min(max(saved_count, 0) + 1, MAX_PROVIDER_FAILURES) if type(saved_count) is int else 1
    now = now_utc()
    record.update(search_count=count, last_search_at=iso(now),
                  next_search_after=iso(now + min(PROVIDER_RETRY_START * 2 ** (count - 1), limit)))


def clear_failure(track: dict, failures: dict) -> None:
    key = track_key(track)
    failures.pop(key, None)