#!/usr/bin/env python3
"""Receive single-track download requests over the private staging socket."""

import argparse
import fcntl
import json
import os
import re
import socket
import socketserver
import subprocess
import sys
from pathlib import Path

import mornye_version
from mornye_download import TRACK_URL, download, excluded_providers, paused_providers, write_diagnostic


EXCHANGE = Path(os.environ.get("BEETLIST_DOWNLOAD_EXCHANGE_DIR", "/exchange"))
SOCKET = EXCHANGE / "download.sock"
LOCK = EXCHANGE / "worker.lock"
STAGING = EXCHANGE / "staging"
ATTEMPT_NAME = re.compile(r"attempt-[a-zA-Z0-9_]+")
MAX_MESSAGE = 4096


def attempt_directory(name: str) -> Path:
    if not ATTEMPT_NAME.fullmatch(name):
        raise ValueError("Invalid download attempt name")
    attempt = STAGING / name
    if attempt.is_symlink() or not attempt.is_dir():
        raise ValueError("Download attempt directory is unavailable")
    return attempt


class DownloadHandler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        self.request.settimeout(5)
        try:
            packet = self.rfile.readline(MAX_MESSAGE + 1)
            if not packet:
                return
            if len(packet) > MAX_MESSAGE or not packet.endswith(b"\n"):
                raise ValueError("Invalid download request size")
            request = json.loads(packet)
            if not isinstance(request, dict):
                raise ValueError("Invalid download request")
            url = request.get("url")
            name = request.get("attempt")
            if not isinstance(url, str) or not TRACK_URL.fullmatch(url) or not isinstance(name, str):
                raise ValueError("Expected a Spotify track URL and attempt name")
            excluded = request.get("excluded", [])
            if not isinstance(excluded, list) or not all(isinstance(provider, str) for provider in excluded):
                raise ValueError("Expected a list of excluded providers")
            paused = request.get("paused", {})
            if not isinstance(paused, dict) or not all(type(seconds) is int for seconds in paused.values()):
                raise ValueError("Expected the remaining seconds of paused providers")
            attempt = attempt_directory(name)
            if self.server.problem:
                raise RuntimeError(mornye_version.DOES_NOT_FIT)
            download(url, attempt, progress=True, excluded=excluded, paused=paused)
            error = None
        except (OSError, RuntimeError, ValueError, subprocess.SubprocessError) as exc:
            error = str(exc)[:512]

        try:
            self.wfile.write(json.dumps({"error": error}, ensure_ascii=False).encode("utf-8") + b"\n")
        except OSError:
            # The requesting reconciliation may have stopped while downloading.
            pass


def serve() -> None:
    with LOCK.open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        SOCKET.unlink(missing_ok=True)
        found = mornye_version.check()
        if found["problem"]:
            print(f"{mornye_version.DOES_NOT_FIT}: {mornye_version.PROBLEMS[found['problem']]}.", file=sys.stderr, flush=True)
        else:
            print(f"Mornye {found['version'] or 'of an unknown version'} is ready.", flush=True)
        opening = EXCHANGE / "new.sock"
        opening.unlink(missing_ok=True)
        try:
            with socketserver.UnixStreamServer(str(opening), DownloadHandler) as server:
                server.problem = found["problem"]
                opening.chmod(0o600)
                # The answer has to be there before anyone can find the socket.
                mornye_version.save(found, opening)
                opening.replace(SOCKET)
                server.serve_forever()
        finally:
            SOCKET.unlink(missing_ok=True)


def healthy() -> bool:
    if not SOCKET.is_socket():
        return False
    with LOCK.open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
    return False


def request_download(url: str, attempt: Path) -> None:
    if attempt.parent.resolve() != STAGING.resolve():
        raise ValueError("Download attempt is outside shared staging")
    if not TRACK_URL.fullmatch(url):
        raise ValueError("Expected a Spotify track URL")
    name = attempt_directory(attempt.name).name
    payload = json.dumps({"url": url, "attempt": name, "excluded": excluded_providers(),
                          "paused": paused_providers()}).encode("utf-8") + b"\n"
    with socket.socket(socket.AF_UNIX) as connection:
        connection.settimeout(510)
        connection.connect(str(SOCKET))
        connection.sendall(payload)
        with connection.makefile("rb") as response:
            packet = response.readline(MAX_MESSAGE + 1)
    if not packet.endswith(b"\n") or len(packet) > MAX_MESSAGE:
        raise RuntimeError("Mornye worker did not return a valid response")
    result = json.loads(packet)
    if not isinstance(result, dict) or "error" not in result:
        raise RuntimeError("Mornye worker did not return a valid response")
    if result["error"] is not None:
        raise RuntimeError(str(result["error"]))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--serve", action="store_true")
    mode.add_argument("--healthy", action="store_true")
    parser.add_argument("url", nargs="?")
    parser.add_argument("attempt", type=Path, nargs="?")
    args = parser.parse_args()
    if args.healthy:
        raise SystemExit(0 if healthy() else 1)
    if args.serve:
        serve()
        return
    if not args.url or not args.attempt:
        parser.error("Provide a Spotify track URL and an attempt directory")
    try:
        request_download(args.url, args.attempt)
    except (OSError, RuntimeError, ValueError) as error:
        message = f"Mornye worker download failed: {error}"
        write_diagnostic(message)
        parser.exit(1, f"{message}\n")


if __name__ == "__main__":
    main()
