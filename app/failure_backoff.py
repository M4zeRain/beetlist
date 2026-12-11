from datetime import datetime, timedelta, timezone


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


def register_failure(track: dict, failures: dict, error: str) -> None:
    key = track_key(track)
    current = failures.get(key, {})
    count = int(current.get("count", 0)) + 1

    current["count"] = count
    current["last_attempt"] = iso(now_utc())
    current["last_error"] = error

    if count >= 3:
        current["next_retry_after"] = iso(now_utc() + timedelta(days=7))
    else:
        current["next_retry_after"] = iso(now_utc())

    failures[key] = current


def clear_failure(track: dict, failures: dict) -> None:
    key = track_key(track)
    failures.pop(key, None)