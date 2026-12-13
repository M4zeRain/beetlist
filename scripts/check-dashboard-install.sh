#!/usr/bin/env bash
set -euo pipefail

cd -- "$1"
dashboard_image=$2
runtime_image=$3
project="beetlist-dashboard-rehearsal-$$-$RANDOM"
network=
proxy=
base=(docker compose --env-file /dev/null -p "$project" -f compose.yaml)
stack=("${base[@]}" -f compose.playlist-settings.yaml -f compose.offline.yaml)
cleanup() {
  local result=$?
  if (( result != 0 )); then
    if [[ -n "$proxy" ]]; then docker logs --tail 60 "$proxy" >&2 || true; fi
    "${stack[@]}" logs --tail 60 >&2 || true
  fi
  if [[ -n "$proxy" ]]; then docker container rm -f "$proxy" >/dev/null 2>&1 || true; fi
  "${stack[@]}" down --volumes --timeout 5 >/dev/null 2>&1 || true
  if [[ -n "$network" ]]; then docker network rm "$network" >/dev/null 2>&1 || true; fi
}

# Both services run as the runner's UID in this rehearsal.
mkdir -m 0700 dashboard-accounts
python3 -c 'from secrets import token_urlsafe; print(token_urlsafe(48))' > dashboard-secret
chmod 0600 dashboard-secret
password=$(python3 -c 'from secrets import token_urlsafe; print(token_urlsafe(24))')

export BEETLIST_DASHBOARD_IMAGE="$dashboard_image"
export BEETLIST_RUNTIME_IMAGE="$runtime_image"
export BEETLIST_UID="$(id -u)" BEETLIST_GID="$(id -g)"
export BEETLIST_DASHBOARD_HOSTS=beetlist.test
export BEETLIST_DASHBOARD_SECRET_HOST_FILE=./dashboard-secret
export BEETLIST_DASHBOARD_ACCOUNT_HOST_DIR=./dashboard-accounts
export BEETLIST_CONFIG_HOST_DIR=./beetlist-data/config
export BEETLIST_STATE_HOST_DIR=./beetlist-data/state
export BEETLIST_DASHBOARD_PROXY_NETWORK="$project"
trap cleanup EXIT

network=$(docker network create --internal "$project")

# Exercise the full example's settings mounts with the image's default UID.
# One-off commands leave the VPN and downloader stopped.
(
  unset BEETLIST_UID BEETLIST_GID
  export BEETLIST_BEETS_HOST_DIR=./beetlist-data/beets BEETLIST_MEDIA_HOST_DIR=./beetlist-data/media
  export BEETLIST_PLAYLIST_HOST_DIR=./beetlist-data/playlists BEETLIST_MORNYE_BUNDLE_DIR=./bundles
  export BEETLIST_WIREGUARD_HOST_FILE=./unused-wireguard.conf
  export BEETLIST_PLAYLIST_SETTINGS_HOST_DIR=./full-stack-settings
  mkdir -m 0777 full-stack-settings full-stack-settings/requests

  full=(docker compose --env-file /dev/null -p "$project" -f compose.full-example.yaml
        -f compose.playlist-settings.yaml -f compose.offline.yaml)
  "${full[@]}" run --rm --no-deps --pull never -T beetlist python app/playlist_config.py \
    --empty /playlist-settings/settings.sqlite3
  "${full[@]}" run --rm --no-deps --pull never -T dashboard python - <<'PYTHON'
from playlist_config import CONFIG_FILE, register_playlist, save_playlist_settings
from runtime_paths import PLAYLIST_DIR
from snapshot_requests import audio_request_file, request_snapshot

playlist = register_playlist(CONFIG_FILE, {"source": "ABCDEFGHIJKLMNOPQRSTUV"}, PLAYLIST_DIR)
assert save_playlist_settings(CONFIG_FILE, playlist, {"library_only": False})
request_snapshot(audio_request_file("download", playlist))
PYTHON
  "${full[@]}" run --rm --no-deps --pull never -T beetlist python - <<'PYTHON'
from playlist_config import CONFIG_FILE, load_playlists
from snapshot_requests import audio_request_file

[playlist] = load_playlists(CONFIG_FILE)
assert not playlist["library_only"]
assert audio_request_file("download", playlist["playlist_id"]).is_file()
print("The full-stack dashboard shares playlist settings and download requests with the monitor.")
PYTHON
)

mkdir -p -m 0700 beetlist-data/playlist-settings/requests
"${stack[@]}" run --rm --no-deps --pull never -T beetlist python app/playlist_config.py \
  /opt/appdata/music-sync/config/playlists.yaml /playlist-settings/migrated.sqlite3

"${base[@]}" run --rm --no-deps --pull never -T dashboard python - <<'PYTHON'
from playlist_config import CONFIG_FILE, load_playlists

assert [entry["playlist_id"] for entry in load_playlists(CONFIG_FILE)] == ["fixture-playlist"]
print("The dashboard can read the legacy YAML configuration.")
PYTHON

mv beetlist-data/config/{playlists.yaml,playlists.before-settings.yaml}
"${stack[@]}" run --rm --no-deps --pull never -T beetlist python app/playlist_config.py \
  --empty /playlist-settings/settings.sqlite3
touch beetlist-data/playlists/Unmanaged.m3u8

"${stack[@]}" up -d --no-build --pull never beetlist
for ((waited = 0; waited < 30; waited++)); do
  if [[ -s beetlist-data/state/playlists/.audio-quality.json ]]; then break; fi
  sleep 1
done
chmod 0644 beetlist-data/state/playlists/.audio-quality.json

"${stack[@]}" run --rm --no-deps --pull never -T dashboard python -m django migrate --noinput
DJANGO_SUPERUSER_PASSWORD="$password" "${stack[@]}" run --rm --no-deps --pull never -T \
  -e DJANGO_SUPERUSER_PASSWORD dashboard python -m django createsuperuser --noinput \
  --username fixture-admin --email fixture-admin@beetlist.test
"${stack[@]}" up -d --no-build --pull never

mkdir -m 0700 dashboard-tls
(
  umask 077
  openssl req -x509 -newkey rsa:2048 -noenc -days 1 \
    -subj /CN=beetlist.test -addext subjectAltName=DNS:beetlist.test \
    -keyout dashboard-tls/key.pem -out dashboard-tls/cert.pem 2>/dev/null
)
chmod 0644 dashboard-tls/cert.pem
cat > dashboard-tls/default.conf <<'NGINX'
server {
    listen 443 ssl;
    server_name beetlist.test;
    ssl_certificate /tls/cert.pem;
    ssl_certificate_key /tls/key.pem;

    location / {
        proxy_pass http://beetlist-dashboard:8766;
        proxy_set_header Host $host;
        proxy_set_header X-Forwarded-Proto $scheme;
    }
}
NGINX
proxy=$(docker run -d --network "$network" --network-alias beetlist.test \
  --mount "type=bind,src=$PWD/dashboard-tls,dst=/tls,readonly" \
  --mount "type=bind,src=$PWD/dashboard-tls/default.conf,dst=/etc/nginx/conf.d/default.conf,readonly" \
  nginx:1.30.9-alpine@sha256:f4d899d80aace5e118306956588eb256be0a1bcac97058d98e4788cd1c9082d5)

DJANGO_SUPERUSER_PASSWORD="$password" docker run --rm -i --pull never --read-only \
  --network "$network" -e DJANGO_SUPERUSER_PASSWORD \
  --mount "type=bind,src=$PWD/dashboard-tls/cert.pem,dst=/fixture-cert.pem,readonly" \
  --entrypoint python "$dashboard_image" - <<'PYTHON'
import http.client
import json
import os
import ssl
import time
from http.cookies import SimpleCookie
from urllib.parse import urlencode

cookies = SimpleCookie()
tls = ssl.create_default_context(cafile="/fixture-cert.pem")


def request(path, method="GET", body=None, headers=None):
    headers = {
        # A conflicting client header must be replaced with the proxy's scheme.
        "X-Forwarded-Proto": "http",
        "Cookie": "; ".join(f"{key}={value.coded_value}" for key, value in cookies.items()),
        **(headers or {}),
    }
    connection = http.client.HTTPSConnection("beetlist.test", context=tls, timeout=3)
    try:
        connection.request(method, path, body=body, headers=headers)
        response = connection.getresponse()
        for key, value in response.getheaders():
            if key.lower() == "set-cookie":
                cookies.load(value)
        return response.status, response.headers, response.read()
    finally:
        connection.close()


deadline = time.monotonic() + 30
while True:
    try:
        status, _, page = request("/login/")
        if status != 502 or time.monotonic() >= deadline:
            break
    except ssl.SSLError:
        raise
    except OSError:
        if time.monotonic() >= deadline:
            raise
    time.sleep(0.5)

assert status == 200 and b"Sign in" in page, status
status, _, _ = request("/api/status")
assert status == 401, status
status, headers, icon = request("/favicon.svg")
assert status == 200 and headers.get_content_type() == "image/svg+xml" and b"<svg" in icon, status

body = urlencode({
    "username": "fixture-admin",
    "password": os.environ["DJANGO_SUPERUSER_PASSWORD"],
    "csrfmiddlewaretoken": cookies["__Host-beetlist_csrf"].value,
})
status, headers, _ = request("/login/", "POST", body, {
    "Content-Type": "application/x-www-form-urlencoded",
    "Origin": "https://beetlist.test",
})
assert status == 302 and headers["Location"] == "/", status
assert cookies["__Host-beetlist_session"]["secure"]

status, _, page = request("/")
assert status == 200 and b"Sign out" in page, status
status, _, payload = request("/api/status")
assert status == 200, status
status_data = json.loads(payload)
assert status_data["lossy_tracks"] == 0, status_data
assert status_data["playlists"] == [], status_data
write_headers = {
    "Content-Type": "application/json",
    "Origin": "https://beetlist.test",
    "X-CSRFToken": cookies["__Host-beetlist_csrf"].value,
}
source = "ABCDEFGHIJKLMNOPQRSTUV"
status, _, _ = request("/api/playlists", "POST", json.dumps({"source": source, "export_name": "Unmanaged"}), write_headers)
assert status == 409, status
status, _, added = request("/api/playlists", "POST", json.dumps({"source": source}), write_headers)
assert status == 201 and json.loads(added)["playlist_id"] == source, (status, added)
status, _, queued = request(f"/api/playlists/{source}/check-spotify", "POST", "{}", write_headers)
assert status == 202 and json.loads(queued)["queued"], (status, queued)
print("The dashboard signed in over HTTPS, added a playlist, and queued a metadata check.")
PYTHON

"${stack[@]}" exec -T beetlist python - <<'PYTHON'
from playlist_config import CONFIG_FILE, load_playlists
from snapshot_requests import snapshot_request_file

playlists = load_playlists(CONFIG_FILE)
assert [entry["playlist_id"] for entry in playlists] == ["ABCDEFGHIJKLMNOPQRSTUV"], playlists
migrated = load_playlists(CONFIG_FILE.with_name("migrated.sqlite3"))
assert [entry["playlist_id"] for entry in migrated] == ["fixture-playlist"], migrated
assert snapshot_request_file() is not None
print("The library-only monitor sees the shared settings and request directory.")
PYTHON
