# Development

## Run the checks

Install the project requirements and put `app` on the Python import path using your shell or editor.

```bash
python -m pip install -r requirements.txt
python -m unittest discover -s tests
docker compose -f compose.smoke.yaml run --build --rm smoke
```

The smoke service uses synthetic audio and Spotify responses with a disposable beets library. It checks import, playlist order, retry, and snapshot reuse. The dashboard suite additionally uses `requirements-dashboard.txt` and temporary credentials, state, and account storage. See [Dashboard deployment](deployment.md#run-the-authenticated-dashboard) for the required environment variables.

## Inspect saved runs

The monitor and CLI write `runs/<playlist-id>.json` under the state directory. A completed run can include missing tracks. An abandoned run is shown as interrupted after the reconciliation lock is released. Missing-track history lives in saved playlist state and the logs. Use Python’s `logging` for messages in code that the monitor runs, with longer output in `extra={"details": …}`. Messages at `DEBUG` level only reach the dashboard’s log. The worker publishes available transfer samples inside its private attempt directory.

For local development, `python app/status_api.py` serves the unauthenticated preview and `GET /api/status` on `127.0.0.1:8766`. Keep it on loopback. The deployment guide uses the authenticated WSGI server for shared access.

## Add a streaming service

BeetList reads playlists from Spotify only, but the rest of the code doesn’t depend on it. To add another service:

1. Describe it in `SERVICES` in [music_services.py](../app/music_services.py): its name, its addresses, the form of its playlist links, and whether the lossless providers know its songs. Its letter must be new, and neither a digit nor one from `a` to `f`, because other IDs start with those.
2. Write a module that reads its playlists and name it in `READERS` in [playlist_services.py](../app/playlist_services.py), which lists the functions it needs. [spotify_playlists.py](../app/spotify_playlists.py) is the example. Raise `AskLater` when the service asks for a pause and `SignInNeeded` when it refuses the sign-in.
3. Run the tests. [test_other_services.py](../tests/test_other_services.py) takes a made-up service through the whole program.

**Song IDs.** Every song has an ID of 22 letters and digits. Spotify’s IDs are saved as they are. They start with a digit from 0 to 7. A song ID that starts with anything else, and whose letter no service has, comes from a newer version and is left alone. The IDs of another service become its letter and 21 characters that stand for the original ID, so the same checks, file names and addresses work for both. Check IDs with `TRACK_ID` or `is_song_id`, and don’t write the pattern again. In files, Spotify’s IDs are in the tag `SPOTIFY_TRACK_ID` and the others in `BEETLIST_TRACK_ID`.

**Older names.** Some internal names still say Spotify but hold the data of every service: the column `spotify_id` in the settings, `spotify_track_id` in saved playlists, `spotify_url`, and addresses such as `/api/refresh-spotify`. They stay, so that saved data, older versions and a rollback keep working. In texts for users, write the name of the service a song or playlist belongs to, and “the streaming service” in general explanations.

## Rehearse a deployment

| Recipe | Purpose |
| --- | --- |
| [compose.access.yaml](../compose.access.yaml) | Verify Spotify access with a test configuration and token. Set `BEETLIST_ACCESS_DIR` to a directory with `config/` and `state/`. |
| [compose.library.yaml](../compose.library.yaml) | Reconcile against a beets backup under `BEETLIST_LIBRARY_TEST_DIR`. Set `BEETLIST_LIBRARY_MEDIA_DIR` to the media to match against. Spotify token refreshes use a disposable copy. |
| [compose.playlist.yaml](../compose.playlist.yaml) | Capture a playlist and rehearse downloads in disposable staging. Set `BEETLIST_ACCESS_DIR`, `BEETLIST_MORNYE_BUNDLE_DIR`, and `BEETLIST_DOWNLOAD_VPN_CONTAINER`. To capture, set `BEETLIST_PILOT_PLAYLIST` to an enabled playlist name from the access configuration. |
| [compose.migration.yaml](../compose.migration.yaml) | Rehearse a migration. Set `BEETLIST_MIGRATION_MEDIA_DIR` and `BEETLIST_MIGRATION_DIR`. The latter contains the database backup, handoff, playlists, and `excluded-paths.txt`. Use an empty exclusions file if needed, or point `BEETLIST_MIGRATION_EXCLUSIONS_FILE` at another file. |

The staged playlist pilot retains results in its own project volume. Give each batch you want to keep a different Compose project name.

```bash
docker compose -p beetlist-review -f compose.playlist.yaml --profile staged build capture staged
docker compose -p beetlist-review -f compose.playlist.yaml --profile staged run --rm -T capture | docker compose -p beetlist-review -f compose.playlist.yaml --profile staged run --rm -T staged
```

The helper [scripts/enable-deployment-playlist.py](../scripts/enable-deployment-playlist.py) can capture a batch of missing entries from an existing Linux deployment with `--capture-missing`. Pass the source playlist configuration with `--access-config`. Use the Docker context for the host that owns the deployment files and an account with Docker and filesystem access. Use `--limit` to select up to 12 tracks and `--exclude-track-id` to defer particular tracks. Review candidate audio before importing it.

For a manual connector rehearsal, use a disposable review directory and the completed job’s `_id` from YTPTube history. The stage command checks the source and duration against the saved playlist data.

```text
python app/ytptube_fallback.py queue SOURCE_URL --preset OPUS_PRESET
python app/ytptube_fallback.py stage SAVED_PLAYLIST_JSON SPOTIFY_TRACK_ID COMPLETED_JOB_ID SOURCE_URL REVIEW_DIRECTORY
```

## Portability before a public release

The Compose starter supports custom host directories and an existing beets setup. It pins the internal layout of the Linux container. The following defaults still come from the original deployment or rehearsal workflows:

- **Host paths and legacy downloader.** [runtime_paths.py](../app/runtime_paths.py) and [spotify_settings.py](../app/spotify_settings.py) default to the original `/opt/appdata` and `/mnt/media` layout. Most runtime paths are configurable. Host use also relies on Unix file locking, and the worker uses a Unix socket. Document and test Docker Desktop separately from native Linux service execution.
- **Downloader networking.** The [deployment guide](deployment.md#run-the-monitor-and-downloader) uses an explicit Docker network mode. The download rehearsal uses an explicit network container. [compose.vpn.yaml](../compose.vpn.yaml) is the PIA-specific overlay from the original deployment.
- **Provider integration.** Every downloader is optional. [spotiflac_download.py](../app/spotiflac_download.py) runs the program in `BEETLIST_DOWNLOADER_EXECUTABLE`, and [compose.deploy.yaml](../compose.deploy.yaml) sets it to the Mornye worker. Without it, BeetList skips the lossless providers. [ytptube_fallback.py](../app/ytptube_fallback.py) is optional and uses YTPTube’s API. Supporting another yt-dlp service requires a connector or a custom executable.
- **Download stages.** [mornye_download.py](../app/mornye_download.py) reads these lines from Mornye’s standard error output: `[PROVIDER] Trying: `, `Download starting:`, `✗  [#1] PROVIDER  ·  ERROR`, the transfer percentage, and `[circuit] Skipping PROVIDER: failing, retried in N s`. Check them when you update Mornye. [mornye_version.py](../app/mornye_version.py) checks its options, report and extension format at every start, but not these lines. If they change, downloads still work, but **Live activity** no longer names the provider, and timeouts can be missing from the results.
- **Shipping the full stack.** Follow the [release packaging checks](releasing.md) for upstream dependencies, image architectures, and publishing. Verify both a clean install and a user-supplied beets library. Move remaining deployment-specific defaults into private overrides or replace them with explicit examples.

For host development, override `BEETLIST_PLAYLIST_CONFIG`, `BEETLIST_STATE_DIR`, `BEETLIST_BEETS_CONFIG`, `BEETLIST_BEET_EXECUTABLE`, `BEETLIST_MEDIA_DIR`, `BEETLIST_PLAYLIST_DIR`, and `BEETLIST_DOWNLOAD_DIR` as needed.
