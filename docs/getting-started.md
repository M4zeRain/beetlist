# Getting started

Use the Compose starter to match a Spotify playlist against music you already have. You’ll get an M3U8 export and a saved count of missing tracks. The starter runs once per invocation and uses a single Linux container.

## Set up the starter

For a published release, download **Source code (zip)** or **Source code (tar.gz)** from the same [GitHub release](https://github.com/M4zeRain/beetlist/releases) as the image. Extract it and open the directory containing `compose.starter.yaml`. For a local build, use a source checkout. Create a `beetlist-data` folder with these subfolders.

| Folder | Contents |
| --- | --- |
| `config` | Copy [the playlist example](../examples/playlists.starter.yaml) here as `playlists.yaml`. Add your Spotify configuration in the next section. |
| `beets` | Copy [the starter beets configuration](../examples/beets.starter.yaml) here as `config.yaml`. The library database is created here. |
| `media` | Put your music here, or set `BEETLIST_MEDIA_HOST_DIR` to an existing music directory in your Compose environment. |
| `playlists` | BeetList writes its exports here. |
| `state` | BeetList saves the Spotify token, playlist snapshots, and run status here. |

Compose reads variable overrides from a local `.env` file. On hosts that use numeric ownership, set `BEETLIST_UID` and `BEETLIST_GID` to run the starter as a user other than the default UID/GID 1000. The container needs to read `config` and `media`, and write to `beets`, `state`, and `playlists`.

Run `docker compose -f compose.starter.yaml config --quiet` to check the Compose configuration. If release images are available, set `BEETLIST_RUNTIME_IMAGE` in `.env` to the versioned runtime image reference listed in the release notes, then run `docker compose -f compose.starter.yaml pull beetlist`. The starter also accepts `BEETLIST_STARTER_IMAGE`, which takes precedence.

To build from source, leave the image variables unset and run `docker compose -f compose.starter.yaml build`. The authorization and export commands below use the prepared image in either case.

## Authorize Spotify

1. Create a Spotify developer app and register `http://127.0.0.1:8765/callback` exactly as a redirect URI. [Spotify redirect URI requirements](https://developer.spotify.com/documentation/web-api/concepts/redirect_uri)
2. Save your app secret in `beetlist-data/config/spotify-client-secret.txt`. Create `beetlist-data/config/spotify.env` with these settings. The secret file path is the path inside the container.

   ```dotenv
   SPOTIFY_CLIENT_ID=your_client_id
   SPOTIFY_CLIENT_SECRET_FILE=/opt/appdata/music-sync/config/spotify-client-secret.txt
   SPOTIFY_REDIRECT_URI=http://127.0.0.1:8765/callback
   ```

3. Run this command and open the printed URL in a browser. The callback listens on host loopback. If Docker runs on a remote host, use SSH to forward your local port 8765 to port 8765 on that host before opening the URL.

   ```bash
   docker compose -f compose.starter.yaml run --rm --pull never --publish 127.0.0.1:8765:8765 beetlist python app/spotify_auth.py --bind-host 0.0.0.0 --no-browser
   ```

Authorization saves `spotify_token.json` in the state folder.

### Credential files and permissions

Use the host’s permissions to restrict who can read credential files and token storage. On Linux and macOS, `chmod 600` can make a file readable and writable only by its owner. On Windows, use the file or folder’s **Properties → Security** permissions. Give the container user the access it needs through the ownership, permissions, and file sharing appropriate to your Docker setup.

BeetList supports file-based secrets such as `SPOTIFY_CLIENT_SECRET_FILE`. Point it to a private, read-only bind mount as in the starter, or to a Compose secret mounted at `/run/secrets/<name>`. Protect the source file on the host in either case. Existing configurations can use `SPOTIFY_CLIENT_SECRET` in `spotify.env`. Keep credentials and tokens out of Git and Docker images. [Docker Compose secrets](https://docs.docker.com/compose/how-tos/use-secrets/)

## Index music and export the playlist

1. Replace `YOUR_SPOTIFY_PLAYLIST_ID` in `beetlist-data/config/playlists.yaml` and set `enabled: true`.
2. Index the audio, then run BeetList.

   ```bash
   docker compose -f compose.starter.yaml run --rm --pull never beetlist beet import -A -s /mnt/media/library/music/beets/media
   docker compose -f compose.starter.yaml run --rm --pull never beetlist
   ```

The sample beets configuration indexes files in place with their existing tags. The starter mounts audio read-only. You can use your own beets configuration or an existing database if its paths resolve under the configured media directory inside the container. [beets configuration reference](https://beets.readthedocs.io/en/stable/reference/config.html)

If you’re reusing an existing database, back it up before running the starter. The beets version in the image can migrate an older database on first use. Keep the backup if you plan to use the previous beets version again. [beets migration notes](https://beets.readthedocs.io/en/v2.14.1/changelog.html)

The example writes `beetlist-data/playlists/Example.m3u8`. Keep `media` and `playlists` as siblings wherever a player reads those exports. If you change the mounts, preserve the same relative paths.

For ongoing sync and the web dashboard, see [Deployment](deployment.md).
