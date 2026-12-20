"""Exercise an unused YTPTube instance with a CC0 Wikimedia audio fixture."""

import os
import secrets
import time
from pathlib import Path
from tempfile import TemporaryDirectory

import requests
from mutagen.oggopus import OggOpus


BASE_URL = "http://ytptube-web:8081"
# https://commons.wikimedia.org/wiki/File:440_Sine_wave.ogg
AUDIO_URL = "https://upload.wikimedia.org/wikipedia/commons/9/91/440_Sine_wave.ogg"
FAILED_URL = AUDIO_URL.removesuffix(".ogg") + "-beetlist-fixture-unavailable.ogg"
PRESET = "beetlist-opus"


def prepare_instance() -> str:
    with requests.Session() as session:
        session.trust_env = False
        session.headers["Origin"] = BASE_URL
        for _ in range(30):
            try:
                status = session.get(f"{BASE_URL}/api/auth/status", timeout=4)
                if status.ok:
                    break
            except requests.ConnectionError:
                pass
            time.sleep(2)
        else:
            raise RuntimeError("The rehearsal YTPTube instance did not start.")

        if not status.json().get("setup_required"):
            raise RuntimeError("The rehearsal requires an unused YTPTube instance.")
        if session.get(f"{BASE_URL}/api/history/", timeout=5).status_code != 401:
            raise RuntimeError("YTPTube allowed signed-out access to its history.")
        setup = session.post(f"{BASE_URL}/api/auth/setup", timeout=15, json={
            "username": "beetlist-rehearsal", "password": secrets.token_urlsafe(24),
        })
        setup.raise_for_status()
        preset = session.post(f"{BASE_URL}/api/presets/", timeout=10, json={
            "name": PRESET,
            "template": "%(id)s.%(ext)s",
            "cli": "--extract-audio --audio-format opus --proxy http://web-egress:4750 "
                   "--user-agent 'BeetList connector rehearsal (github.com/M4zeRain/beetlist)'",
        })
        preset.raise_for_status()
        key = session.post(f"{BASE_URL}/api/auth/api-keys", timeout=10, json={"name": "BeetList rehearsal"})
        key.raise_for_status()
        return key.json()["key"]


def check_connector(root: Path) -> None:
    key = root / "api-key"
    key.touch(mode=0o600)
    key.write_text(prepare_instance())
    for directory in ("state", "requests", "downloads"):
        (root / directory).mkdir()
    os.environ.update({
        "BEETLIST_STATE_DIR": str(root / "state"),
        "BEETLIST_SNAPSHOT_REQUEST_DIR": str(root / "requests"),
        "BEETLIST_DOWNLOAD_DIR": str(root / "downloads"),
        "BEETLIST_YTPTUBE_ALLOW_WEB_URLS": "1",
        "BEETLIST_YTPTUBE_WEB_URL": BASE_URL,
        "BEETLIST_YTPTUBE_WEB_API_KEY_FILE": str(key),
        "BEETLIST_YTPTUBE_WEB_PRESET": PRESET,
    })
    from fallback_reviews import queue_missing_source, requested_source, review_candidate, stage_requested_source
    from state_store import save_playlist_state

    config = root / "playlists.yaml"
    config.write_text("playlists: [{name: Rehearsal, playlist_id: fixture, m3u_name: fixture.m3u8}]")
    good_id, bad_id = "a" * 22, "b" * 22
    save_playlist_state("fixture", {"missing": [
        {"spotify_track_id": track_id, "title": "Rehearsal tone", "artists": ["Fixture"], "duration_ms": 10000}
        for track_id in (good_id, bad_id)
    ]})

    if not queue_missing_source(config, "fixture", good_id, AUDIO_URL):
        raise RuntimeError("BeetList did not queue the CC0 audio fixture.")
    stage_requested_source(config)
    candidate = review_candidate(good_id)
    if candidate is None:
        raise RuntimeError("The CC0 fixture did not reach review.")
    audio = OggOpus(candidate)
    if abs(audio.info.length - 10) > 0.5 or audio.get("BEETLIST_UPGRADE_NEEDED") != ["1"]:
        raise RuntimeError("The Opus review candidate had unexpected duration or tags.")
    print("Signed-out YTPTube access denied. BeetList staged the 10-second Opus file for review.")

    if not queue_missing_source(config, "fixture", bad_id, FAILED_URL):
        raise RuntimeError("BeetList did not queue the unavailable URL.")
    stage_requested_source(config)
    if requested_source(bad_id).get("status") != "failed" or review_candidate(bad_id) is not None:
        raise RuntimeError("The unavailable URL did not become a failed request.")
    print("The unavailable URL remained available to edit or retry and did not enter review.")


if __name__ == "__main__":
    with TemporaryDirectory(prefix="beetlist-web-rehearsal-") as directory:
        check_connector(Path(directory))
