# Deployment

Use the [Compose starter](getting-started.md) for a one-time export. This guide covers continuous sync, download workers, and the optional authenticated dashboard.

## Which setup do I need?

| You want | Compose file | Also connect |
| --- | --- | --- |
| Playlists for the music you already have, without downloads | [compose.yaml](../compose.yaml). See [Run the library-only stack](#run-the-library-only-stack). | Nothing |
| A copy of your Spotify playlists in any quality | [compose.downloads.yaml](../compose.downloads.yaml). See [Download without Mornye](#download-without-mornye). | YTPTube, [your own](#connect-ytptube) or the [ready-made one](#run-ytptube-beside-beetlist) |
| Lossless files where Soulseek has them, without Mornye | [compose.downloads.yaml](../compose.downloads.yaml) | [slskd](#connect-slskd), and [YTPTube](#connect-ytptube) for the rest |
| Lossless files from the Mornye providers | [compose.full-example.yaml](../compose.full-example.yaml), or [compose.deploy.yaml](../compose.deploy.yaml) if you run the dashboard separately | Optionally [slskd](#connect-slskd) and [YTPTube](#connect-ytptube) |

Allow about this much disk space for the images on AMD64. The sizes are from December 2026 and count shared layers once. Your music, and the build cache if you build from source, come on top.

| Images | Size |
| --- | --- |
| Monitor and dashboard | 1.1 GB |
| With the ready-made YTPTube | 2.7 GB |
| With the Mornye downloader | 3.7 GB |
| With both | 5.4 GB |

slskd adds about 0.4 GB, and a Gluetun VPN container about 0.1 GB.

You can add a source later. Then choose which sources BeetList uses, and in which order, under **Settings → Automation → Downloads** in the dashboard. **Start from** on that form fills in the usual choices: **Any quality** for a plain copy of your playlists, **Lossless library** for the best files, or **Quick copy first** to play something soon and replace it later.

Keep the Compose files of a release together in one folder, because some of them build on others. For example, `compose.deploy.yaml` needs `compose.downloads.yaml` beside it.

For a published release, extract GitHub’s source archive and use the versioned image references from that release. For local builds, run the source commands from a repository checkout and leave the image variables unset.

## Run the library-only stack

The default [compose.yaml](../compose.yaml) starts the library monitor and authenticated dashboard in one Compose project. The monitor polls enabled playlists on their metadata schedules, updates M3U8 exports, and mounts the audio library read-only. The dashboard displays saved playlist results and audio information. Use the [full-stack example](#full-stack-example) if you also want a downloader.

1. Follow [Getting started](getting-started.md) to authorize Spotify and index your music. If you want to add your first playlists in the dashboard, skip the sample `playlists.yaml` and the one-time export. Use the [playlist editing setup](#enable-playlist-editing) before starting the stack.
2. Copy [the library environment example](../examples/library-deployment.env.example) to `deploy.env`. Keep the config and state paths pointed at the same starter directory for both services. Create `playlists/` and `runs/` inside the state directory, and prepare the dashboard account directory and secret file. The [dashboard guide](#run-the-authenticated-dashboard) gives the permissions and HTTPS proxy settings. Attach your proxy to the configured external Docker network.
3. Use `docker compose --env-file deploy.env build` from source. For release images, set `BEETLIST_RUNTIME_IMAGE` and `BEETLIST_DASHBOARD_IMAGE` to the versioned references and run `docker compose --env-file deploy.env pull`.
4. For YAML-based installs, start the monitor, initialize the dashboard accounts, and start the full project. For dashboard-managed installs, use both Compose files for these commands after creating the settings database.

   ```bash
   docker compose --env-file deploy.env config --quiet
   docker compose --env-file deploy.env up -d --no-build --pull never beetlist
   docker compose --env-file deploy.env run --rm --no-deps --pull never dashboard python -m django migrate
   docker compose --env-file deploy.env run --rm --no-deps --pull never dashboard python -m django createsuperuser
   docker compose --env-file deploy.env up -d --no-build --pull never
   ```

If you maintain an exclusion list, place it in the starter's `config/` directory and set `BEETLIST_EXCLUDED_PATHS_FILE=/opt/appdata/music-sync/config/excluded-paths.txt` in `deploy.env`.

To add playlists, edit schedules, and run metadata checks from the dashboard, enable the [playlist settings overlay](#enable-playlist-editing).

## Download without Mornye

[compose.downloads.yaml](../compose.downloads.yaml) runs the monitor and the dashboard. It downloads through slskd or YTPTube, so it needs no downloader image, provider bundles or VPN of its own.

1. Prepare the library, the Spotify login and the dashboard credentials as described in this guide. Create `playlists/` and `runs/` in the state directory, an empty `excluded-paths.txt` in the configuration directory, and the external proxy network.
2. Copy [the example environment file](../examples/downloads-deployment.env.example) to `deploy.env` and edit the paths and the dashboard hostname.
3. Connect [slskd](#connect-slskd), YTPTube, or both. If you don’t run YTPTube yet, use the [ready-made one](#run-ytptube-beside-beetlist). Otherwise [connect yours](#connect-ytptube).
4. To choose the sources and manage playlists in the dashboard, use the [playlist settings overlay](#enable-playlist-editing). Without it, BeetList uses every connected source in the default order.
5. Check the configuration, prepare the images, and start the stack. Add `-f` for each overlay you use, after the base file. This example connects slskd.

   ```bash
   beetlist() { docker compose --env-file deploy.env -f compose.downloads.yaml -f compose.playlist-settings.yaml -f compose.soulseek.yaml "$@"; }
   beetlist config --quiet
   beetlist build
   beetlist run --rm --no-deps beetlist python app/playlist_config.py --empty /playlist-settings/settings.sqlite3
   beetlist up -d beetlist
   beetlist run --rm --no-deps dashboard python -m django migrate
   beetlist run --rm --no-deps dashboard python -m django createsuperuser
   beetlist up -d
   ```

   If you keep your playlists in YAML, leave out the playlist settings overlay and the line with `--empty`. For release images, set `BEETLIST_RUNTIME_IMAGE` and `BEETLIST_DASHBOARD_IMAGE` in `deploy.env` and run `beetlist pull` in place of `beetlist build`.

6. Open **Settings → Automation → Downloads**. A source that BeetList can’t use says **Not connected**. The monitor reports its connections with each audio check. Choose your sources and select **Save download settings**.

To add Mornye later, replace the base file with [compose.full-example.yaml](../compose.full-example.yaml) and set the variables it needs. Your settings, library and overlays stay the same.

## Full-stack example

[compose.full-example.yaml](../compose.full-example.yaml) runs the monitor, downloader, and dashboard in one Compose project. The downloader uses Gluetun with a custom WireGuard profile. The dashboard shares a dedicated Docker network with your HTTPS reverse proxy, which forwards to `beetlist-dashboard:8766`. [Gluetun custom VPN configuration](https://github.com/qdm12/gluetun-wiki/blob/main/setup/providers/custom.md)

From a source checkout, copy [the example environment file](../examples/full-deployment.env.example) to `deploy.env` and edit the paths, provider selection, and dashboard hostname. Prepare the library, Spotify login, and dashboard credentials as described in this guide. Create the state `playlists/` and `runs/` directories and the external proxy network before starting. Use a WireGuard profile with an IP address for its endpoint and keep it in your private configuration directory.

To manage playlists from the dashboard, add `-f compose.playlist-settings.yaml` after `-f compose.full-example.yaml` in the commands below. On a fresh install, skip the sample `playlists.yaml` and the one-time export. Follow [Enable playlist editing](#enable-playlist-editing) to create or import the database after building and before starting the monitor.

```bash
docker compose --env-file deploy.env -f compose.full-example.yaml config --quiet
docker compose --env-file deploy.env -f compose.full-example.yaml build
docker compose --env-file deploy.env -f compose.full-example.yaml up -d beetlist
docker compose --env-file deploy.env -f compose.full-example.yaml run --rm dashboard python -m django migrate
docker compose --env-file deploy.env -f compose.full-example.yaml run --rm dashboard python -m django createsuperuser
docker compose --env-file deploy.env -f compose.full-example.yaml up -d dashboard
```

## Run the monitor and downloader

Authorize Spotify and prepare the playlist configuration as described in [Getting started](getting-started.md). The full deployment uses the same container paths for Spotify credentials, state, beets, media, and exports. It mounts media writable so approved audio can be imported.

Set these variables in a private deployment environment file such as `deploy.env`.

| Variable | Host directory or value |
| --- | --- |
| `BEETLIST_CONFIG_HOST_DIR` | Directory with `playlists.yaml`, `spotify.env`, any credential files, and `excluded-paths.txt`. Use an empty exclusion file if you have no exclusions. |
| `BEETLIST_STATE_HOST_DIR` | Writable BeetList state directory containing the Spotify token. |
| `BEETLIST_BEETS_HOST_DIR` | Writable beets data and configuration directory. BeetList moves finished downloads into the library `directory` set there, also if its `import` settings index files in place, as the starter configuration does. |
| `BEETLIST_BEETS_DB` | Optional path of the beets database inside the container, if it isn’t `/opt/appdata/beets/library.db`. |
| `BEETLIST_MEDIA_HOST_DIR` | Music directory managed by beets. |
| `BEETLIST_PLAYLIST_HOST_DIR` | Writable M3U8 output directory. |
| `BEETLIST_MORNYE_BUNDLE_DIR` | Verified bundles for your [selected download providers](downloads-and-review.md#mornye-worker). |
| `BEETLIST_DOWNLOAD_NETWORK_MODE` | Set a Docker network mode, such as `container:my-gateway` to share an existing container’s network or `bridge` for direct access. |

Choose a network mode explicitly or supply one in a Compose override. We recommend using a VPN for the downloader. Without a network choice, Compose starts the container disconnected and the downloader exits with a configuration message. If your deployment uses `BEETLIST_DOWNLOAD_VPN_CONTAINER`, BeetList still accepts that container name when `BEETLIST_DOWNLOAD_NETWORK_MODE` is unset. Set it explicitly if you previously relied on the legacy default container name. The monitor communicates with the downloader through a private socket on their shared staging volume. [Compose network modes](https://docs.docker.com/reference/compose-file/services/#network_mode)

The default container user is UID/GID 1000. Grant it the required access through your host’s permissions. See [credential files and permissions](getting-started.md#credential-files-and-permissions). To override the database path used by the lossy inventory and reviewed replacements, set `BEETLIST_BEETS_DB` to the beets database path inside the monitor and keep it consistent with the beets configuration.

```bash
docker compose --env-file deploy.env -f compose.deploy.yaml config --quiet
```

For release images, set `BEETLIST_RUNTIME_IMAGE` in `deploy.env` to the reference listed in the release notes. The downloader isn’t published. Build it from the source of the same release, set `BEETLIST_DOWNLOADER_IMAGE` to your own tag, and rebuild it with every update. An older downloader still works, but BeetList can’t tell why its downloads failed. Pull the runtime image and start both.

```bash
docker compose --env-file deploy.env -f compose.deploy.yaml build downloader
docker compose --env-file deploy.env -f compose.deploy.yaml pull beetlist
docker compose --env-file deploy.env -f compose.deploy.yaml up -d --no-build --pull never
```

For a source build, run the following command.

```bash
docker compose --env-file deploy.env -f compose.deploy.yaml up -d --build
```

Check the monitor logs after startup.

```bash
docker compose --env-file deploy.env -f compose.deploy.yaml logs --tail 100 beetlist
```

### Choose the Mornye version

BeetList builds the downloader from the Mornye version that it was tested with, currently 2.4.0. When a provider changes, a newer Mornye can fix it before the next BeetList version. [compose.mornye-version.yaml](../compose.mornye-version.yaml) builds the downloader on your machine from the version that you choose. You need the source of your BeetList release.

1. Set `BEETLIST_MORNYE_IMAGE` in `deploy.env`. `ghcr.io/mornyeapp/mornye-python:latest` is the newest one. For a fixed version, use the tag with the first seven characters of its commit, such as `sha-1cad2ad`, which is Mornye 2.4.0. [Mornye images](https://github.com/mornyeapp/Mornye-Python/pkgs/container/mornye-python)
2. Add the file after the base file, build the downloader, and start it. Keep your other overlays.

   ```bash
   beetlist() { docker compose --env-file deploy.env -f compose.deploy.yaml -f compose.mornye-version.yaml "$@"; }
   beetlist build --pull downloader
   beetlist up -d downloader
   ```

3. Open **Settings → Automation → Downloads**. After the monitor’s next check, the lossless providers show the version in use.

Repeat both `beetlist` commands to update Mornye later. To go back, leave the file out and run `up -d downloader` again. That uses your previous downloader image.

At every start, the downloader checks that this Mornye has the options, the report and the extension format that BeetList needs. If not, the dashboard says **This Mornye version doesn’t work with BeetList**. The lossless providers then count as not connected, and your other sources continue. The check can’t promise that every download works. The provider and transfer shown in **Live activity** come from Mornye’s log, so they can be missing with another version.

**Newer provider bundles.** BeetList refuses a bundle that doesn’t match its built-in checksum. If you want newer bundles, download them from the [Mornye extension registry](https://github.com/mornyeapp/Mornye-Extension), compare each file with the checksum there, and put a file named `bundles.sha256` beside them. It replaces all built-in checksums, so it must list `utilities.sflx` and the bundle of every provider you use:

```bash
sha256sum *.sflx > bundles.sha256
```

Bundles contain programs that the downloader runs. Only list files that you trust. Restart the downloader afterwards.

### Connect slskd

BeetList can look for [missing tracks, incorrect tracks and lossless upgrades on Soulseek](downloads-and-review.md#optional-soulseek-downloads) through an slskd that you already run.

1. In slskd, create an API key with the `readwrite` role. Limit its `cidr` to the Docker network that the monitor and slskd share. Save the key alone in a file that only the monitor’s user can read.
2. Create a `beetlist` folder inside slskd’s download directory. The monitor’s user must own it, because BeetList deletes finished downloads there. BeetList creates a subfolder for each download that only its own user and root can write to, so run slskd as root or as the monitor’s user.
3. Set these variables in your deployment environment file.

| Variable | Value |
| --- | --- |
| `BEETLIST_SLSKD_URL` | slskd’s address on the shared network, such as `http://slskd:5030`. If slskd uses a VPN container’s network, use that container’s name. |
| `BEETLIST_SLSKD_API_KEY_HOST_FILE` | Host path of the key file. |
| `BEETLIST_SLSKD_DOWNLOAD_HOST_DIR` | Host path of the `beetlist` folder. |
| `BEETLIST_SLSKD_NETWORK` | Name of the shared Docker network. |
| `BEETLIST_SLSKD_DESTINATION` | The folder’s path inside slskd’s download directory. Defaults to `beetlist`. |

4. Add [compose.soulseek.yaml](../compose.soulseek.yaml) after the base file, which is `compose.deploy.yaml` in this example. Keep any other overlays you use.

```bash
docker compose --env-file deploy.env -f compose.deploy.yaml -f compose.soulseek.yaml up -d
```

### Connect YTPTube

BeetList can search Bandcamp, SoundCloud and YouTube through [YTPTube](https://github.com/arabcoders/ytptube). YTPTube keeps yt-dlp up to date, so BeetList doesn’t need an update when a site changes. If you don’t run it yet, [run it beside BeetList](#run-ytptube-beside-beetlist) instead.

1. In YTPTube, create an API key. Save the key alone in a file that only the monitor’s user can read.
2. Save this overlay as `compose.my-ytptube.yaml` beside the other Compose files. Replace the address, the key’s host path and the network name.

   ```yaml
   services:
     beetlist:
       environment:
         BEETLIST_YTPTUBE_URL: http://ytptube:8081
         BEETLIST_YTPTUBE_API_KEY_FILE: /run/beetlist/ytptube-api-key
       networks:
         default:
         ytptube:
       volumes:
         - type: bind
           source: /path/to/ytptube-api-key
           target: /run/beetlist/ytptube-api-key
           read_only: true
           bind:
             create_host_path: false

   networks:
     ytptube:
       external: true
       name: your-ytptube-network
   ```

3. Add `-f compose.my-ytptube.yaml` after the base file.
4. BeetList needs a preset that makes Opus files. This command creates `beetlist-opus` in YTPTube. If you already have a preset with that name, it says how yours differs and changes nothing. Use your own files after `-f`.

   ```bash
   docker compose --env-file deploy.env -f compose.downloads.yaml -f compose.my-ytptube.yaml \
     run --rm --no-deps beetlist python app/ytptube_setup.py
   ```

[Optional yt-dlp fallback](downloads-and-review.md#optional-yt-dlp-fallback) lists the other settings, such as another preset name.

### Run YTPTube beside BeetList

[compose.ytptube.yaml](../compose.ytptube.yaml) adds the official YTPTube image to your BeetList project. It updates yt-dlp at every start and includes the PO token provider that YouTube downloads often need. Use it after `compose.downloads.yaml`, `compose.deploy.yaml` or `compose.full-example.yaml`.

1. Create an empty file for the API key that only the monitor’s user, UID 1000 by default, can read. Set `BEETLIST_YTPTUBE_API_KEY_HOST_FILE` in `deploy.env` to its path. If port 8081 is taken on the host, set `BEETLIST_YTPTUBE_PORT` to a free one.
2. Prepare the images and start YTPTube alone. Add your other overlays to the first line.

   ```bash
   beetlist() { docker compose --env-file deploy.env -f compose.downloads.yaml -f compose.ytptube.yaml "$@"; }
   beetlist up -d ytptube
   ```

3. Open `http://127.0.0.1:8081` on the host. Only the host itself can open this page. From another computer, run `ssh -L 8081:127.0.0.1:8081 you@your-server` there first and keep it open. If you chose another port in step 1, use it in the address and for both numbers in the command.
4. Create the YTPTube account, then create an API key in the account menu. Save the key alone in the file from step 1.
5. Create the preset that BeetList uses, then start everything.

   ```bash
   beetlist run --rm --no-deps beetlist python app/ytptube_setup.py
   beetlist up -d
   ```

BeetList deletes a finished download from this YTPTube once it has its own copy, so the music isn’t stored twice.

**Updates.** `beetlist restart ytptube` updates yt-dlp, and `beetlist pull ytptube` followed by `beetlist up -d ytptube` updates YTPTube. Neither needs a new BeetList version. To stay on one version, set `BEETLIST_YTPTUBE_IMAGE`. If downloads for three tracks fail over half an hour or longer, with none working in between, the dashboard shows [a notice](downloads-and-review.md#notifications).

**Network.** YTPTube uses the host’s internet connection, also beside the full-stack example, where only the downloader uses the VPN. Don’t point `BEETLIST_YTPTUBE_WEB_URL` at this YTPTube. Links from any website need the [isolated connector](downloads-and-review.md#isolated-connector-for-public-web-links).

## Run the authenticated dashboard

[compose.dashboard.yaml](../compose.dashboard.yaml) runs the Django dashboard separately. It provides its own accounts and sessions. Create a dedicated Docker network for the dashboard and its HTTPS reverse proxy. Forward the dashboard hostname to `beetlist-dashboard:8766`, preserve the incoming host, and have the proxy overwrite `X-Forwarded-Proto`. The Compose file keeps the backend on the private network.

Set these variables in a separate `dashboard.env` file.

| Variable | Value |
| --- | --- |
| `BEETLIST_DASHBOARD_HOSTS` | Comma-separated dashboard hostnames without schemes or ports. |
| `BEETLIST_DASHBOARD_SECRET_HOST_FILE` | Private file readable by the dashboard user and containing a generated secret of at least 50 characters. |
| `BEETLIST_DASHBOARD_ACCOUNT_HOST_DIR` | Private writable directory for the dashboard’s SQLite account and session database. |
| `BEETLIST_DASHBOARD_PROXY_NETWORK` | Name of the dedicated Docker network shared with the proxy. |
| `BEETLIST_CONFIG_HOST_DIR`, `BEETLIST_STATE_HOST_DIR` | The monitor’s configuration and state directories. The state directory needs `playlists/` and `runs/`. |
| `BEETLIST_EXCHANGE_VOLUME` | Shared volume containing `staging/`. Set this if the monitor uses a volume name other than `beetlist_exchange`. |

For a release image, set `BEETLIST_DASHBOARD_IMAGE` in `dashboard.env` to the reference listed in the release notes and run `docker compose --env-file dashboard.env -f compose.dashboard.yaml pull dashboard`. For a source build, run `docker compose --env-file dashboard.env -f compose.dashboard.yaml build dashboard`.

Initialize and start the dashboard using the prepared image.

```bash
docker compose --env-file dashboard.env -f compose.dashboard.yaml run --rm --pull never dashboard python -m django migrate
docker compose --env-file dashboard.env -f compose.dashboard.yaml run --rm --pull never dashboard python -m django createsuperuser
docker compose --env-file dashboard.env -f compose.dashboard.yaml up -d --no-build --pull never dashboard
```

The dashboard mounts saved playlist state and transfer samples read-only. When running WSGI outside Compose, set `BEETLIST_DASHBOARD_AUTH_DB` and `BEETLIST_DASHBOARD_SECRET_FILE` directly. Enable `BEETLIST_DASHBOARD_TRUST_PROXY_HTTPS` only when a trusted proxy controls the forwarded scheme.

### Enable playlist editing

Add [compose.playlist-settings.yaml](../compose.playlist-settings.yaml) after `compose.yaml` for the library-only stack, or after `compose.downloads.yaml` or `compose.full-example.yaml` if you download. The overlay gives the monitor and dashboard a shared SQLite settings database and request directory. The dashboard can read exported playlists and covers so it detects filename conflicts before adding a playlist. Use the same base file throughout setup.

1. If the stack is already running, stop it. Create `beetlist-data/playlist-settings/requests`. Give the stack UID/GID write access to that directory, its parent, and the dashboard account directory. The library-only stack uses `BEETLIST_UID` and `BEETLIST_GID`. With `compose.downloads.yaml` or the full-stack example, use the default UID and GID of 1000 for the shared settings and the download folder. Set `BEETLIST_PLAYLIST_SETTINGS_HOST_DIR` in `deploy.env` if you keep shared settings elsewhere.
2. On a fresh install, create an empty settings database with the prepared runtime image. The command refuses to overwrite an existing database.

   ```bash
   docker compose --env-file deploy.env -f compose.yaml -f compose.playlist-settings.yaml \
     run --rm --no-deps --pull never beetlist python app/playlist_config.py \
     --empty /playlist-settings/settings.sqlite3
   ```

   If you already have playlists in YAML, import them with this command instead. Keep the original file if you want to roll back to YAML.

   ```bash
   docker compose --env-file deploy.env -f compose.yaml -f compose.playlist-settings.yaml \
     run --rm --no-deps --pull never beetlist python app/playlist_config.py \
     /opt/appdata/music-sync/config/playlists.yaml /playlist-settings/settings.sqlite3
   ```

3. Use both Compose files for startup and future updates. For a new dashboard, run the account initialization commands from the [library-only setup](#run-the-library-only-stack) with both files before starting the dashboard.

   ```bash
   docker compose --env-file deploy.env -f compose.yaml -f compose.playlist-settings.yaml \
     up -d --no-build --pull never
   ```

Sign in and use **Playlists → Add playlist** or the edit button on an existing playlist. New playlists start in library-only mode unless you choose **Sync enabled**, which lets BeetList download missing tracks in the full stack. You can switch in the playlist settings later. Back up `settings.sqlite3` with the BeetList state. If you migrated from YAML and need to roll back, stop the stack and restart it with its base Compose file and the preserved YAML.

For separately deployed services, run `python app/playlist_config.py /path/to/playlists.yaml /path/to/settings/settings.sqlite3` with the project requirements installed. Mount the settings directory into both services and set `BEETLIST_PLAYLIST_CONFIG` to the database path inside each container. Give the dashboard write access to the SQLite directory.

### Enable dashboard actions

The playlist settings overlay already connects the request directory. For other Compose setups, mount the same writable request directory into both services. Keep it separate from library, credential, and status mounts. Add equivalent settings to each service’s Compose overrides and set the host path in its deployment environment.

```yaml
environment:
  BEETLIST_SNAPSHOT_REQUEST_DIR: /snapshot-requests
volumes:
  - ${BEETLIST_SNAPSHOT_REQUEST_HOST_DIR:?Set the shared request directory}:/snapshot-requests
```

Include the relevant overlays after the base Compose file.

| Capability | Overlay and mounts |
| --- | --- |
| Display exported covers on the dashboard | [compose.dashboard.covers.yaml](../compose.dashboard.covers.yaml) mounts `BEETLIST_PLAYLIST_HOST_DIR` read-only. |
| Listen to library songs and read their lyrics in **File details** | [compose.dashboard.library.yaml](../compose.dashboard.library.yaml) mounts `BEETLIST_MEDIA_HOST_DIR` read-only in the dashboard. Signed-in users can then play the songs that the **Tracks** page lists, and read their lyrics. |
| Delete manually supplied covers from the dashboard | [compose.playlist-cover-management.yaml](../compose.playlist-cover-management.yaml) makes the monitor’s `playlist-covers` directory writable when settings are otherwise mounted read-only. Set `BEETLIST_PLAYLIST_COVERS_HOST_DIR`. |
| Listen to and download candidates for review, and show the results of the library check | [compose.dashboard.review.yaml](../compose.dashboard.review.yaml) mounts `track-replacements`, `lossless-upgrades`, `fallback-reviews`, and `audio-checks` from the monitor’s state directory. Create them before applying the overlay. The user the monitor runs as must own them, or the audio checks can’t be saved. |
| Publish the orphan and trash report | [compose.orphan-report.yaml](../compose.orphan-report.yaml) mounts `BEETLIST_TRASH_HOST_DIR` read-only. |
| Apply reviewed lossless upgrades | Add [compose.lossless-approval.yaml](../compose.lossless-approval.yaml) after the report overlay. First create a writable `upgraded-lossy/` directory inside `BEETLIST_TRASH_HOST_DIR`. |
| Import music that you bought or ripped yourself | [compose.own-music.yaml](../compose.own-music.yaml) mounts the import folder in the monitor, and [compose.dashboard.own-music.yaml](../compose.dashboard.own-music.yaml) shows it read-only in the dashboard. See [Add an import folder](#add-an-import-folder). |
| Upload music in the browser | [compose.dashboard.own-music-uploads.yaml](../compose.dashboard.own-music-uploads.yaml) lets the dashboard write to `uploads/` in the import folder, and nowhere else. See [Allow uploads](#allow-uploads). |
| Look for missing tracks, incorrect tracks and lossless upgrades on Soulseek | [compose.soulseek.yaml](../compose.soulseek.yaml) connects the monitor to your slskd. See [Connect slskd](#connect-slskd). |
| Enable automatic orphan moves and archive expiry | Add [compose.trash-maintenance.yaml](../compose.trash-maintenance.yaml) after the report overlay. First create a writable `orphaned/` directory inside `BEETLIST_TRASH_HOST_DIR`. See [retention rules](playlists-and-library.md#orphans-and-retention). |

### Add an import folder

The import folder is for [music that you bought or ripped yourself](playlists-and-library.md#import-your-own-music). The monitor must be able to write to your music library, as in `compose.downloads.yaml`, `compose.deploy.yaml` and `compose.full-example.yaml`. The library-only stack and the starter mount the library read-only, so they can’t import.

1. Create an empty folder that the monitor’s user, UID 1000 by default, can write to. Choose a disk with room for the music, outside your library. If you copy files into it as another user, that user needs write access to `inbox/`, and the monitor’s user must be able to read and delete the files.
2. Set `BEETLIST_OWN_MUSIC_HOST_DIR` in `deploy.env` to its path.
3. Add `-f compose.own-music.yaml` to the monitor’s Compose files, and `-f compose.dashboard.own-music.yaml` to the dashboard’s. The dashboard also needs [the request directory](#enable-dashboard-actions) to pass on your decisions, and [compose.dashboard.library.yaml](../compose.dashboard.library.yaml) to play the files you have already.
4. Start both services. The monitor creates `inbox/`, `imported/`, `uploads/` and `work/`. Copy your music into `inbox/`, and leave `uploads/` and `work/` alone.

A file can have 2 GB and an import 10 GB. To change this, set `BEETLIST_OWN_MUSIC_MAX_FILE_GB` and `BEETLIST_OWN_MUSIC_MAX_IMPORT_GB` in `deploy.env`, and recreate both services.

### Allow uploads

With uploads, signed-in users can add music on the **Add music** page without access to the folder.

1. [Add an import folder](#add-an-import-folder), and start the monitor once. It creates `uploads/`. The dashboard’s user, UID 1000 by default, must be able to write to that directory.
2. Add `-f compose.dashboard.own-music-uploads.yaml` after `-f compose.dashboard.own-music.yaml` to the dashboard’s Compose files, and recreate the dashboard.

The browser sends files in pieces of up to 8 MB. If your reverse proxy allows only smaller requests, the pieces shrink to as little as 256 KB. An upload that nobody continues for a day is deleted. If you change the limits, recreate the monitor and the dashboard, because both check them.
