#!/usr/bin/env python3
"""Run the Mornye CLI as a BeetList single-track downloader."""

import argparse
import json
import os
import re
import selectors
import subprocess
import sys
import time
from collections.abc import Collection, Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory, TemporaryFile
from typing import TextIO

from mornye_bundles import configured_providers
from mornye_version import REPORT_SCHEMA, mornye_command
from provider_outcomes import (
    MAX_OUTPUT, MAX_PROVIDER_COVER_BYTES, OUTCOMES_FILENAME, OUTPUT_FILENAME, PROVIDER_COVER_FILENAME, PROVIDERS_FILENAME, validated_outcomes,
)


PROGRESS_FILENAME = ".download-progress.json"
TRACK_URL = re.compile(r"https://open\.spotify\.com/track/([A-Za-z0-9]{22})")


class NoProviderResults(RuntimeError):
    """Mornye finished without a result from any provider it tried."""


def reported_tracks(stdout: str, track_id: str) -> list[dict]:
    # Mornye can print notices, such as a provider timeout, in front of its indented report.
    start = stdout.rfind("\n{\n") + 1
    try:
        report = json.loads(stdout[start:])
    except ValueError as error:
        raise RuntimeError("Mornye did not return valid JSON") from error

    if not isinstance(report, dict) or type(report.get("schema_version")) is not int:
        raise RuntimeError("Invalid Mornye report schema")
    if report["schema_version"] != REPORT_SCHEMA:
        raise RuntimeError("Unsupported Mornye report schema")

    tracks = report.get("tracks")
    if tracks == []:
        raise NoProviderResults("Mornye did not report a result from any provider")
    if not isinstance(tracks, list) or not all(isinstance(row, dict) for row in tracks):
        raise RuntimeError("Invalid Mornye track results")
    if any(row.get("id") != track_id for row in tracks):
        raise RuntimeError("Mornye reported a different Spotify track")

    return tracks


def reported_wait(text: str) -> int | None:
    """Read a wait such as "45 s", "5 min" or "1 h 05 min"."""
    if wait := re.match(r"([0-9]{1,3}) h(?: ([0-9]{1,2}) min)?\b", text):
        return int(wait[1]) * 3600 + int(wait[2] or 0) * 60
    if wait := re.match(r"([0-9]{1,6}) (s(?:ec(?:ond)?s?)?|min(?:ute)?s?)\b", text):
        return int(wait[1]) * (60 if wait[2].startswith("min") else 1)
    return None


def with_verification(row: dict, seconds: int | None) -> dict:
    """Name a failed verification when the provider gave no better answer, and keep the pause that follows it."""
    if seconds is None or row["outcome"] not in ("timed_out", "failed", "verification_failed"):
        return row
    return {"provider": row["provider"], "outcome": "verification_failed", "cooldown_seconds": seconds}


def failure_row(provider: str, error: str) -> dict:
    """Name a provider's failure without keeping its text, which can hold private addresses."""
    row = {"provider": provider, "outcome": "failed"}
    detail = error.casefold()
    http = re.search(r"\bhttp(?:\s+status)?\s+([45]\d{2})\b", detail)
    if http:
        row.update(outcome="http_error", http_status=int(http[1]))
    elif "verification paused" in detail:
        row["outcome"] = "verification_paused"
        wait = reported_wait(detail.partition("next try in ")[2])
        if wait is not None:
            row["cooldown_seconds"] = wait
    elif "verification" in detail or "turnstile" in detail:
        row["outcome"] = "verification_failed"
    elif "timed out" in detail:
        row["outcome"] = "timed_out"
    elif "not found" in detail or "not_found" in detail:
        row["outcome"] = "not_found"
    elif "not available" in detail or "unavailable" in detail:
        row["outcome"] = "unavailable"
    return row


def save_provider_outcomes(
    tracks: list[dict], providers: list[str], output_dir: Path, *, cooldowns: dict[str, int] | None = None,
    timed_out: Collection[str] = (), verifications: dict[str, int] | None = None,
) -> None:
    rows = [{"provider": provider, "outcome": "timed_out"} for provider in timed_out if provider in providers]
    for track in tracks:
        provider, status = track.get("provider"), track.get("status")
        if provider not in providers or status not in ("failed", "downloaded", "skipped"):
            continue
        error = track.get("error")
        row = {"provider": provider, "outcome": status}
        if status == "failed" and isinstance(error, str):
            row = failure_row(provider, error)
        rows.append(row)
    rows = [with_verification(row, (verifications or {}).get(row["provider"])) for row in rows]
    if cooldowns:
        reported = {row["provider"] for row in rows if row["outcome"] != "skipped"}
        cooling = {provider: seconds for provider, seconds in cooldowns.items()
                   if provider in providers and provider not in reported}
        rows = [row for row in rows if row["provider"] not in cooling]
        rows.extend({"provider": provider, "outcome": "provider_cooldown", "cooldown_seconds": seconds}
                    for provider, seconds in cooling.items())
    rows.sort(key=lambda row: providers.index(row["provider"]))
    if outcomes := validated_outcomes(rows):
        try:
            (output_dir / OUTCOMES_FILENAME).write_text(json.dumps(outcomes), encoding="utf-8")
        except OSError:
            pass


def reported_audio(tracks: list[dict], staging: Path, providers: list[str]) -> Path:
    downloaded = [row for row in tracks if row.get("status") == "downloaded"]
    if not downloaded:
        for row in reversed(tracks):
            detail = row.get("error")
            if isinstance(detail, str) and detail.strip():
                summary = " ".join(detail.split())[:300]
                raise RuntimeError(f"Mornye did not report a new download: {summary}")
        raise RuntimeError("Mornye did not report a new download")

    if len(downloaded) != 1 or any(row.get("status") not in ("failed", "downloaded") for row in tracks):
        raise RuntimeError("Mornye reported ambiguous download results")
    if any(row.get("provider") not in providers for row in tracks):
        raise RuntimeError("Mornye reported an unexpected provider")
    [track] = downloaded

    filename = track.get("file_path")
    if not isinstance(filename, str) or not filename:
        raise RuntimeError("Mornye did not report an audio path")
    path = staging / filename
    audio = path.resolve()
    if not audio.is_relative_to(staging) or path.is_symlink():
        raise RuntimeError("Mornye reported an audio path outside its staging files")
    if audio.suffix.lower() != ".flac" or not audio.is_file() or audio.stat().st_size == 0:
        raise RuntimeError("Mornye did not produce a non-empty FLAC")
    return audio


def move_provider_cover(audio: Path, output_dir: Path) -> None:
    cover_names = {audio.stem.casefold(), "cover", "front", "folder"}
    try:
        covers = [
            path for path in audio.parent.iterdir()
            if path.stem.casefold() in cover_names and path.suffix.casefold() in {".jpg", ".jpeg", ".png"}
            and not path.is_symlink() and path.is_file() and 0 < path.stat().st_size <= MAX_PROVIDER_COVER_BYTES
        ]
        if len(covers) == 1:
            covers[0].rename(output_dir / PROVIDER_COVER_FILENAME)
    except OSError:
        print("Could not carry the separate cover file into BeetList staging.", file=sys.stderr)


SIZE = r"(\d{1,9}(?:\.\d{1,4})?)\s*(B|KB|MB|GB|KiB|MiB|GiB)"
TRANSFER = re.compile(r"⬇.*?·\s*\d+%\s*·\s*" + SIZE + r"\s*/\s*" + SIZE)
COOLDOWN_SKIP = re.compile(r"\[circuit\] Skipping ([A-Za-z0-9:_-]{1,64}): failing, retried in ([0-9]{1,6}) s\s*$")
TRYING = re.compile(r"\[([A-Za-z0-9:_-]{1,64})\] Trying: ")
VERIFICATION_FAILED = re.compile(r"\[signed_session:[^\]]{1,64}\].* no new verification for (.*)")
FAILED = re.compile(r"✗\s+\[#\d+\]\s+([A-Za-z0-9:_-]{1,64})\s+·\s+(.*)")
DOWNLOAD_LIMIT = 480
UNITS = {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3,
         "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3}


class StageReport:
    """Keep a small file that says which provider is being tried and how far its transfer is."""

    def __init__(self, path: Path, providers: list[str], *, paused: dict[str, int] | None = None):
        self.path = path
        self.providers = providers
        self.results = {provider: {"provider": provider, "outcome": "provider_cooldown", "cooldown_seconds": seconds}
                        for provider, seconds in (paused or {}).items()}
        self.provider = None
        self.verifications = {}
        self.transfer = {}
        self.last_sample = (time.monotonic(), 0)
        self.limit_ends_at = time.time() + DOWNLOAD_LIMIT
        self.enter("starting")

    def enter(self, stage: str) -> None:
        self.stage = stage
        self.stage_started_at = time.time()
        self.transfer = {}
        self.save()

    def read(self, message: str) -> None:
        if skipped := COOLDOWN_SKIP.search(message):
            if skipped[1] in self.providers:
                self.results[skipped[1]] = {"provider": skipped[1], "outcome": "provider_cooldown",
                                            "cooldown_seconds": int(skipped[2])}
                self.save()
        elif attempt := TRYING.search(message):
            if attempt[1] in self.providers:
                if self.provider not in (None, attempt[1]):
                    # Mornye moves on without a result when it stops a slow provider.
                    self.results.setdefault(self.provider, {"provider": self.provider, "outcome": "timed_out"})
                self.provider = attempt[1]
                self.results.pop(attempt[1], None)
                self.enter("checking")
        elif verification := VERIFICATION_FAILED.search(message):
            wait = reported_wait(verification[1])
            if self.provider and wait is not None:
                self.verifications[self.provider] = wait
                self.results[self.provider] = {"provider": self.provider, "outcome": "verification_failed",
                                               "cooldown_seconds": wait}
                self.save()
        elif failure := FAILED.search(message):
            if failure[1] in self.providers:
                self.results[failure[1]] = with_verification(
                    failure_row(failure[1], failure[2]), self.verifications.get(failure[1]))
                self.save()
        elif "Download starting:" in message:
            self.last_sample = (time.monotonic(), 0)
            self.enter("downloading")
        elif sample := TRANSFER.search(message):
            self.measure(*sample.groups())

    def measure(self, amount: str, unit: str, total: str, total_unit: str) -> None:
        downloaded = int(float(amount) * UNITS[unit])
        total_bytes = int(float(total) * UNITS[total_unit])
        if not 0 <= downloaded <= total_bytes or total_bytes == 0:
            return
        now = time.monotonic()
        previous_time, previous_bytes = self.last_sample
        elapsed = now - previous_time
        speed = None
        if elapsed >= 0.1 and downloaded >= previous_bytes:
            speed = int((downloaded - previous_bytes) / elapsed)
        self.last_sample = (now, downloaded)
        self.transfer = {"bytes_downloaded": downloaded, "total_bytes": total_bytes,
                         "bytes_per_second": speed, "sampled_at": time.time()}
        self.save()

    def save(self) -> None:
        progress = {"stage": self.stage, "count": len(self.providers), "stage_started_at": self.stage_started_at,
                    "limit_ends_at": self.limit_ends_at, "results": list(self.results.values()), **self.transfer}
        if self.provider:
            progress.update(provider=self.provider, position=self.providers.index(self.provider) + 1)
        try:
            pending_file = self.path.with_suffix(".tmp")
            pending_file.write_text(json.dumps(progress), encoding="utf-8")
            pending_file.replace(self.path)
        except OSError:
            # Progress is optional. The download result is still validated.
            pass


class SavedOutput:
    """Keep the lines of one download with their UTC times for BeetList's log. The monitor removes secrets when it takes them over."""

    LEFT_OUT = "The rest was left out.\n"

    def __init__(self, file: TextIO, limit: int = MAX_OUTPUT):
        self.file, self.left = file, limit - len(self.LEFT_OUT)

    def write(self, message: str) -> None:
        message = message.strip()
        if not message or self.left <= 0 or TRANSFER.search(message):
            return
        line = f"{time.strftime('%H:%M:%S', time.gmtime())} {message}\n"
        self.left -= len(line.encode("utf-8", "replace"))
        try:
            self.file.write(line if self.left > 0 else self.LEFT_OUT)
            self.file.flush()
        except OSError:
            self.left = 0


@contextmanager
def saved_output(output_dir: Path) -> Iterator[SavedOutput | None]:
    try:
        file = (output_dir / OUTPUT_FILENAME).open("w", encoding="utf-8", errors="replace")
    except OSError:
        # The download matters more than its log.
        yield None
        return
    try:
        yield SavedOutput(file)
    finally:
        try:
            file.close()
        except OSError:
            pass


def run_mornye(
    command: list[str], stages: StageReport | None, cooldowns: dict[str, int], tried: list[str],
    verifications: dict[str, int], output: SavedOutput | None = None,
) -> subprocess.CompletedProcess:
    deadline = time.monotonic() + DOWNLOAD_LIMIT
    pending = b""

    def report(line: bytes) -> None:
        message = line.decode("utf-8", errors="replace")
        sys.stderr.write(message)
        sys.stderr.flush()
        if output is not None:
            output.write(message)
        if cooldown := COOLDOWN_SKIP.search(message):
            cooldowns[cooldown[1]] = int(cooldown[2])
        if attempt := TRYING.search(message):
            tried.append(attempt[1])
        if tried and (verification := VERIFICATION_FAILED.search(message)):
            wait = reported_wait(verification[1])
            if wait is not None:
                verifications[tried[-1]] = wait
        if stages is not None:
            stages.read(message)

    with TemporaryFile() as stdout, subprocess.Popen(command, stdout=stdout, stderr=subprocess.PIPE) as process:
        assert process.stderr is not None
        with selectors.DefaultSelector() as selector:
            selector.register(process.stderr, selectors.EVENT_READ)
            try:
                while selector.get_map():
                    remaining = deadline - time.monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(command, DOWNLOAD_LIMIT)
                    chunk = os.read(process.stderr.fileno(), 65536)
                    if not chunk:
                        selector.unregister(process.stderr)
                        break
                    lines = (pending + chunk).splitlines(keepends=True)
                    pending = b""
                    if lines and not lines[-1].endswith((b"\r", b"\n")):
                        pending = lines.pop()
                    for line in lines:
                        report(line)
                if pending:
                    report(pending)
                code = process.wait(timeout=max(0, deadline - time.monotonic()))
            except BaseException:
                process.kill()
                raise
        stdout.seek(0)
        return subprocess.CompletedProcess(command, code, stdout.read().decode("utf-8"))


def excluded_providers() -> list[str]:
    return os.environ.get("BEETLIST_EXCLUDED_PROVIDERS", "").split()


def paused_providers() -> dict[str, int]:
    pairs = (item.rpartition("=") for item in os.environ.get("BEETLIST_PAUSED_PROVIDERS", "").split())
    return {provider: int(seconds) for provider, _, seconds in pairs if provider and seconds.isdecimal()}


def download(
    url: str, output_dir: Path, *, progress: bool = False, excluded: Collection[str] = (),
    paused: dict[str, int] | None = None,
) -> None:
    match = TRACK_URL.fullmatch(url)
    if not match:
        raise RuntimeError("Expected a single Spotify track URL")
    output_dir = output_dir.resolve()
    configured = configured_providers()
    try:
        (output_dir / PROVIDERS_FILENAME).write_text(json.dumps(configured), encoding="utf-8")
    except OSError:
        pass
    providers = [provider for provider in configured if provider not in excluded]
    if not providers:
        raise RuntimeError("No other provider is configured")
    cooldowns = {provider: seconds for provider, seconds in (paused or {}).items() if provider in providers}
    active = [provider for provider in providers if provider not in cooldowns]
    if not active:
        save_provider_outcomes([], providers, output_dir, cooldowns=cooldowns)
        raise RuntimeError("Every provider is paused")

    with TemporaryDirectory(prefix="mornye-", dir=output_dir) as directory:
        staging = Path(directory)
        command = [
            mornye_command(),
            url,
            str(staging),
            "--service", *active,
            "--quality", "LOSSLESS",
            "--no-fallback",
            "--json",
        ]
        if len(active) > 1:
            command.extend(("--timeout", "90"))
        tracks = []
        tried = []
        timed_out = []
        verifications = {}
        try:
            try:
                stages = StageReport(output_dir / PROGRESS_FILENAME, active, paused=cooldowns) if progress else None
                with saved_output(output_dir) as output:
                    result = run_mornye(command, stages, cooldowns, tried, verifications, output)
            except subprocess.TimeoutExpired as error:
                # Only the last provider was still running. The results of the others are lost with the report.
                timed_out = tried[-1:]
                raise RuntimeError(f"Mornye was stopped after {DOWNLOAD_LIMIT // 60} minutes") from error
            try:
                try:
                    tracks = reported_tracks(result.stdout, match[1])
                except NoProviderResults:
                    timed_out = list(dict.fromkeys(tried))
                    raise
                # Mornye leaves out a provider that it stopped for taking too long.
                answered = {track.get("provider") for track in tracks}
                timed_out = [provider for provider in dict.fromkeys(tried) if provider not in answered]
                audio = reported_audio(tracks, staging, active)
            except RuntimeError as error:
                if result.returncode:
                    raise RuntimeError(f"Mornye exited with status {result.returncode}: {error}") from error
                raise
        finally:
            save_provider_outcomes(tracks, providers, output_dir, cooldowns=cooldowns, timed_out=timed_out,
                                   verifications=verifications)
        if result.returncode:
            raise RuntimeError(f"Mornye exited with status {result.returncode}")

        for suffix in (".lrc", ".txt"):
            sidecar = audio.with_suffix(suffix)
            if not sidecar.is_symlink() and sidecar.is_file():
                sidecar.rename(output_dir / sidecar.name)
        move_provider_cover(audio, output_dir)
        audio.rename(output_dir / audio.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("url")
    parser.add_argument("output_dir", type=Path)
    args = parser.parse_args()
    try:
        download(args.url, args.output_dir, excluded=excluded_providers(), paused=paused_providers())
    except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        message = f"Mornye download failed: {error}"
        write_diagnostic(message)
        parser.exit(1, f"{message}\n")


def write_diagnostic(message: str) -> None:
    diagnostic = os.environ.get("BEETLIST_DOWNLOAD_ERROR_FILE")
    if diagnostic:
        try:
            Path(diagnostic).write_text(message, encoding="utf-8")
        except OSError:
            pass


if __name__ == "__main__":
    main()
