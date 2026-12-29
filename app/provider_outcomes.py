"""Read and validate the downloader's structured provider outcomes."""

import json
import re
from pathlib import Path


OUTCOMES_FILENAME = ".provider-outcomes.json"
PROVIDERS_FILENAME = ".providers.json"
OUTPUT_FILENAME = ".downloader-output"
MAX_OUTPUT = 64 * 1024
PROVIDER_COVER_FILENAME = ".provider-cover"
MAX_PROVIDER_COVER_BYTES = 5 * 1024 * 1024
PROVIDER_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9:_-]{0,63}")
ARTWORK_STATES = {"front", "other", "thumbnail", "none"}
OUTCOMES = {
    "downloaded", "not_found", "unavailable", "verification_failed", "verification_paused", "http_error", "failed", "skipped",
    "provider_cooldown", "not_configured", "no_approved_source", "no_search_match", "hires_only", "timed_out", "duration_mismatch", "rejected_result",
    "not_better", "different_audio",
}

PROVIDER_NAMES = {
    "ext:tidal-web": "TIDAL", "ext:qobuz-web": "Qobuz", "ext:deezer": "Deezer", "ext:amazon": "Amazon Music", "slskd": "Soulseek",
    "ytptube": "YouTube", "ytptube:bandcamp": "Bandcamp", "ytptube:soundcloud": "SoundCloud",
}
OUTCOME_WORDS = {
    "not_found": "not found", "verification_failed": "verification failed", "verification_paused": "verification paused", "http_error": "HTTP error",
    "provider_cooldown": "on pause", "not_configured": "not configured", "no_approved_source": "no approved source",
    "no_search_match": "no match", "hires_only": "only copies above 48 kHz", "timed_out": "timed out",
    "duration_mismatch": "different length", "rejected_result": "file rejected", "not_better": "no better than your copy",
    "different_audio": "different audio",
}

# Why Soulseek files were passed over. Only these fixed names are saved, never anything about a peer.
FILE_REASONS = {
    "not FLAC", "different title", "different artist", "different version", "vinyl", "different length",
    "unknown quality", "unusual size", "hires", "refused before",
}

# Why a file that arrived is no better than the current copy.
NOT_BETTER_REASONS = {"same", "transcode", "vinyl", "no_gain", "refused_before"}

# Why a file that arrived can't be used at all.
REJECTED_REASONS = {"rejected_audio", "same_recording", "damaged", "wrong_quality", "wrong_file", "not_flac", "could_not_compare"}

# What failed before a file arrived.
FAILED_REASONS = {"not_finished", "search"}
OUTCOME_REASONS = {"not_better": NOT_BETTER_REASONS, "rejected_result": REJECTED_REASONS, "failed": FAILED_REASONS}


def validated_outcomes(rows: object) -> list[dict]:
    if not isinstance(rows, list):
        return []
    results = []
    for row in rows[:16]:
        if not isinstance(row, dict):
            continue
        provider, outcome = row.get("provider"), row.get("outcome")
        if not isinstance(provider, str) or not PROVIDER_ID.fullmatch(provider):
            continue
        if not isinstance(outcome, str) or outcome not in OUTCOMES:
            continue
        result = {"provider": provider, "outcome": outcome}
        artwork = row.get("embedded_artwork")
        if outcome == "downloaded" and isinstance(artwork, str) and artwork in ARTWORK_STATES:
            result["embedded_artwork"] = artwork
        if outcome == "downloaded" and row.get("cover_file_embedded") is True:
            result["cover_file_embedded"] = True
        code = row.get("http_status")
        if outcome == "http_error" and type(code) is int and 400 <= code <= 599:
            result["http_status"] = code
        cooldown = row.get("cooldown_seconds")
        if outcome in ("provider_cooldown", "verification_paused", "verification_failed") and type(cooldown) is int and 0 <= cooldown <= 86400:
            result["cooldown_seconds"] = cooldown
        if outcome == "duration_mismatch":
            for key in ("expected_seconds", "received_seconds"):
                seconds = row.get(key)
                if type(seconds) in (int, float) and 0 < seconds < 86400:
                    result[key] = seconds
        if isinstance(row.get("reason"), str) and row["reason"] in OUTCOME_REASONS.get(outcome, ()):
            result["reason"] = row["reason"]
        reasons = row.get("file_reasons")
        if outcome in ("no_search_match", "hires_only") and isinstance(reasons, dict):
            result["file_reasons"] = {name: count for name, count in reasons.items()
                                      if name in FILE_REASONS and type(count) is int and 0 < count < 1_000_000}
        if outcome in ("no_search_match", "hires_only") and row.get("artist_blocked") is True:
            result["artist_blocked"] = True
        results.append(result)
    return results


def described(outcomes: object) -> str:
    """Return one readable line about what each provider answered."""
    return " · ".join(
        f"{PROVIDER_NAMES.get(row['provider'], row['provider'])}: {OUTCOME_WORDS.get(row['outcome'], row['outcome'])}"
        + (f" {row['http_status']}" if "http_status" in row else "") for row in validated_outcomes(outcomes))


def read_output(attempt: Path) -> str:
    """Return what the downloader wrote during the attempt."""
    report = attempt / OUTPUT_FILENAME
    try:
        if report.is_symlink() or not report.is_file():
            return ""
        with report.open("rb") as file:
            return file.read(MAX_OUTPUT).decode("utf-8", "ignore").strip()
    except OSError:
        return ""


def read_providers(attempt: Path) -> list[str]:
    """Return every provider the downloader is configured to use, in order. The outcomes leave out those without a turn."""
    report = attempt / PROVIDERS_FILENAME
    try:
        if report.is_symlink() or not report.is_file():
            return []
        with report.open(encoding="utf-8") as file:
            providers = json.loads(file.read(8192))
    except (OSError, ValueError):
        return []
    valid = isinstance(providers, list) and len(providers) <= 16 and all(
        isinstance(provider, str) and PROVIDER_ID.fullmatch(provider) for provider in providers)
    return providers if valid else []


def read_provider_outcomes(attempt: Path) -> list[dict]:
    report = attempt / OUTCOMES_FILENAME
    try:
        if report.is_symlink() or not report.is_file():
            return []
        with report.open(encoding="utf-8") as file:
            return validated_outcomes(json.loads(file.read(8192)))
    except (OSError, ValueError):
        return []
