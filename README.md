# BeetList

BeetList is a self-hosted tool that keeps playlists in sync with your local music library. It matches tracks against a [beets](https://beets.io/) library and exports an M3U8 playlist file with relative paths to the tracks. [M3U8 playlists](https://en.wikipedia.org/wiki/M3U) are UTF-8 text files that many music players and servers can open, including VLC, Navidrome, and Jellyfin, when the paths resolve from the playlist's folder.

![The Playlists tab: each playlist with its cover, its last sync, and how many tracks are resolved, missing or lossy](docs/images/playlists.png)

Spotify is the first supported playlist source. The optional downloader uses [Mornye-Python](https://github.com/mornyeapp/Mornye-Python), part of [Mornye](https://github.com/mornyeapp/Mornye), formerly SpotiFLAC.

- **Sync your playlists.** Keep playlist order, reuse music you already own, and see what’s missing.
- **Add your own songs.** Put any song of your library in a synced playlist. It keeps its place when the playlist changes.
- **Bring your own music.** Drop songs, albums or ZIP files that you bought or ripped into a folder or on the dashboard, and decide what fills a gap, replaces a file or joins a playlist.
- **Manage your library.** Browse saved matches and audio formats, edit metadata, and find lyrics. Choose what happens to songs that leave your playlists, and restore files from the trash.
- **Find and fix weak spots.** Filter your tracks by missing, lossy, or possibly transcoded files, and act on several at once.
- **Add downloads when you need them.** Connect a downloader for missing tracks and lossless upgrades. Review fallback downloads or replacements before applying them.
- **See what happened.** The optional web dashboard shows playlist status, active transfers, and recent work.

## A look at the dashboard

| Tracks, worst quality first | Find a song that no playlist has |
| --- | --- |
| [![The Tracks tab with filters such as Missing, Lossy and Possible transcodes above the list of songs](docs/images/tracks.png)](docs/images/tracks.png) | [![Search results for a song, each with a Download button](docs/images/find-a-song.png)](docs/images/find-a-song.png) |
| **A playlist beside your own version of it** | **A new file beside the current one** |
| [![Spotify's list next to BeetList's, where two songs are marked as added by you](docs/images/compare.png)](docs/images/compare.png) | [![The review of a lossless upgrade: a switch to listen to both files, their format, bitrate and size, and buttons to reject or approve](docs/images/review.png)](docs/images/review.png) |

The songs, artists and covers in these pictures are made up.

## Why BeetList exists

BeetList started with one wish: keep Spotify playlists in a local library, song by song and always up to date. The tools at the time each covered a part of that.

- [Lidarr](https://lidarr.audio/) can follow playlists, but it works with whole albums. A playlist of 100 songs can turn into 100 albums.
- SpotiFLAC could download the songs of a playlist, but not very reliably, and it had no way to keep the playlist in sync.

BeetList fetches only the songs that a playlist needs, keeps trying when a source fails, and follows the playlist as it changes.

## Start here

Install from the [latest release](https://github.com/M4zeRain/beetlist/releases/latest). Download the source archive for the Compose files and use the matching [runtime image](https://github.com/M4zeRain/beetlist/pkgs/container/beetlist-runtime) and [dashboard image](https://github.com/M4zeRain/beetlist/pkgs/container/beetlist-dashboard) references listed in the release notes.

Use the [Compose starter](docs/getting-started.md) to export a playlist from existing audio. It runs once and uses your beets library or creates a new index.

For continuous library sync and the authenticated dashboard, run the [library-only Compose stack](docs/deployment.md#run-the-library-only-stack).

To download missing tracks, [pick a setup](docs/deployment.md#which-setup-do-i-need). You can use slskd or YTPTube without Mornye, and choose the sources and their order in the dashboard.

The [full Docker Compose example](compose.full-example.yaml) adds the Mornye downloader and [Gluetun](https://github.com/qdm12/gluetun) using a WireGuard profile you supply. It includes a [sample environment file](examples/full-deployment.env.example). [Full-stack setup](docs/deployment.md#full-stack-example)

## Documentation

| Guide | What it covers |
| --- | --- |
| [Getting started](docs/getting-started.md) | First export, Spotify authorization, and credential files |
| [Deployment](docs/deployment.md) | Continuous sync, the web dashboard, and optional Compose overlays |
| [Playlists and library](docs/playlists-and-library.md) | Sync modes, schedules, covers, lyrics, and retention |
| [Downloads and review](docs/downloads-and-review.md) | Providers, fallback sources, approvals, and retries |
| [Development](docs/development.md) | Tests, isolated rehearsals, and release portability |

## Other projects to consider

[MusicHoarder](https://github.com/Jeffreyyvdb/MusicHoarder) covers similar ground in a different way, and may suit you better if you want to:

- Clean up an untidy collection. It recognizes files by their sound, tags them, and writes an organized copy to a second folder.
- Listen in the same app, on the web or on your phone. BeetList has no player and leaves listening to servers such as Navidrome and Jellyfin.

It can also sync Spotify playlists and download missing songs.

[Lidarr](https://lidarr.audio/) suits you better if you collect whole albums and want new releases of your artists to arrive by themselves.

[Mornye](https://github.com/mornyeapp/Mornye) is a player and downloader you run on your own device instead of a server. It has apps for Android and iOS, and a separate [desktop app](https://github.com/mornyeapp/Mornye-Desktop) for Windows, macOS, and Linux. BeetList's optional downloader is built on the same project.

BeetList fits better if you already use beets, or mainly want M3U8 playlists that stay in sync with your own library.

## Development

BeetList was developed with extensive assistance from AI

## License

BeetList is available under the GNU General Public License, version 3 or any later version (`GPL-3.0-or-later`). See [LICENSE](LICENSE). Third-party components retain their own licenses.
