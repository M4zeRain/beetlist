# BeetList

BeetList is a self-hosted tool that keeps playlists in sync with your local music library. It matches tracks against beets and exports M3U8 playlists that music servers such as Navidrome and Jellyfin can read. Spotify is the first supported playlist source.

- **Sync your playlists.** Keep playlist order, reuse music you already own, and see what’s missing.
- **Manage your library.** Browse saved matches, lyrics sidecars, and audio formats. Set how long confirmed orphans and replaced files stay in recoverable trash.
- **Add downloads when you need them.** Connect a downloader for missing tracks and lossless upgrades. Review fallback downloads or replacements before applying them.
- **See what happened.** The optional web dashboard shows playlist status, active transfers, and recent work.

## Start here

Use the [Compose starter](docs/getting-started.md) to export a playlist from existing audio. It runs once and uses your beets library or creates a new index.

## Documentation

| Guide | What it covers |
| --- | --- |
| [Getting started](docs/getting-started.md) | First export, Spotify authorization, and credential files |
| [Deployment](docs/deployment.md) | Continuous sync, the web dashboard, and optional Compose overlays |
| [Playlists and library](docs/playlists-and-library.md) | Sync modes, schedules, covers, lyrics, and retention |
| [Downloads and review](docs/downloads-and-review.md) | Providers, fallback sources, approvals, and retries |
| [Development](docs/development.md) | Tests, isolated rehearsals, and release portability |

## License

BeetList is available under the GNU General Public License, version 3 or any later version (`GPL-3.0-or-later`). See [LICENSE](LICENSE). Third-party components retain their own licenses.
