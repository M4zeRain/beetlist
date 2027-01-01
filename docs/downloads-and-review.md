# Downloads and review

BeetList can download missing tracks, look for lossless upgrades, and replace incorrect tracks. These jobs use saved playlists and run independently of playlist checks.

## Choose your sources

BeetList knows three kinds of sources. All of them are optional.

| Source | What it gives you | Setup |
| --- | --- | --- |
| Lossless providers | FLAC from the services that Mornye supports | [Mornye worker](#mornye-worker) |
| Soulseek | FLAC from other people, through your own slskd | [Connect slskd](deployment.md#connect-slskd) |
| YTPTube | Lossy audio from Bandcamp, SoundCloud and YouTube | [Connect YTPTube](deployment.md#connect-ytptube) |

Open **Settings → Automation → Downloads** in the dashboard. Changing these settings needs the [playlist settings overlay](deployment.md#enable-playlist-editing). With settings in YAML, BeetList uses every connected source in the default order.

- **Start from** fills in the form for a common setup. Nothing changes until you save.

  | Setup | Missing tracks | Lossless upgrades | Incorrect tracks |
  | --- | --- | --- | --- |
  | **Lossless library** | Lossless providers, Soulseek, YTPTube. Files from Soulseek and YTPTube wait for your review. | Automatically | Lossless providers, Soulseek, YTPTube |
  | **Any quality** | Only YTPTube, imported without review | Never | Only YTPTube |
  | **Quick copy first** | YTPTube without review, then lossless providers, then Soulseek with review | Automatically | Lossless providers, Soulseek, YTPTube |

- **Missing tracks.** BeetList asks the ticked sources from top to bottom until one has a usable file. Move a source with **↑** and **↓**. A link that you saved for a track comes before all of them.
- **Lossless upgrades.** With **Automatically**, BeetList looks for a FLAC for your lossy files. With **Only when I ask**, it looks only for files that you pick with **Look for a better copy** or **Search now**, or when you select **Check lossless upgrades** for a playlist. **Never** turns these searches off. You can also [decide for each file](#decide-for-each-lossy-file). The lossless providers always come before Soulseek here, because a search on Soulseek can take hours.

  An automatic check tries one track. Lossy files that you chose with **Look for a better copy** come first, then fallback copies that wait for an upgrade, then your other lossy files in playlist order, and then the [possible transcodes](#find-possible-transcodes-in-your-library) you marked. A track that failed recently waits, so a transcode gets its turn while no lossy track is due. If you ask for a single track, its search starts right away.
- **Incorrect tracks.** BeetList asks the ticked sources in your order, as for missing tracks. A new file always waits for your review. A link that you saved takes the place of the YTPTube search and doesn’t wait for Soulseek.
- **Review.** Clear **Review YTPTube files before importing them** to import those files right away. Soulseek has [its own boxes](#use-soulseek-files-without-review).

A source that isn’t connected says **Not connected**. You can tick it anyway, and BeetList uses it once it is connected. If nothing is ticked or connected for missing tracks, they say **No download source can be used for it**. So do tracks of a lossy playlist that only takes files from YTPTube, while YTPTube isn't in use. Links that you add still work if YTPTube is connected.

Until you save this form, `BEETLIST_STAGE_LOSSLESS_UPGRADES=1` on the monitor means **Automatically**, and without it BeetList looks for upgrades only when you ask.

## Mornye worker

[The downloader Compose service](../compose.deploy.yaml) runs the Mornye worker. It is one of the [optional sources](#choose-your-sources). Set `BEETLIST_MORNYE_PROVIDERS` to a space-separated list in the order you want to try. It defaults to `ext:qobuz-web`. For example:

```dotenv
BEETLIST_MORNYE_PROVIDERS="ext:tidal-web ext:qobuz-web ext:deezer ext:amazon"
```

Put the selected extension bundles and `utilities.sflx` in `BEETLIST_MORNYE_BUNDLE_DIR`. The example order uses `tidal-web.sflx`, `qobuz-web.sflx`, `deezer.sflx`, and `amzn.sflx`. BeetList verifies the bundle checksums before starting the worker. To use a newer Mornye or newer bundles, see [Choose the Mornye version](deployment.md#choose-the-mornye-version). [Mornye extension registry](https://github.com/mornyeapp/Mornye-Extension/blob/main/registry-unified.json)

Mornye-Python can load Python extensions and compatible JavaScript extensions through Node.js. BeetList currently enables the four providers above and requires the worker to return FLAC. [Pinned Mornye-Python extension guide](https://github.com/mornyeapp/Mornye-Python/blob/1cad2ad4e1f0155753e0c345dbd4d4621d83910a/docs/guide/extensions.md)

To use another downloader for the lossless providers, set `BEETLIST_DOWNLOADER_EXECUTABLE` in the monitor’s environment or a Compose service override. The executable must be accessible to the monitor. It accepts a Spotify track URL and a private staging directory, and writes one readable audio file there. BeetList checks the result before importing it. Keep `BEETLIST_DOWNLOAD_DIR` as scratch space. Cleanup removes only staging directories that BeetList creates and marks.

### Planned providers

- **Beatport** is the next lossless provider we aim to add, primarily for electronic tracks and DJ mixes. Its Mornye extension offers FLAC and AAC through a third-party gateway. Review and pin the bundle, verify compatibility with the pinned Python worker, and test that an authorized download returns the correct full-length recording in source FLAC. Check the mix and ISRC when available before offering Beatport as an opt-in provider. [Beatport extension](https://github.com/mornyeapp/Mornye-Extension/blob/main/sources/beatport/README.md)
- **SoundCloud, YouTube Music, and JioSaavn** are possible lossy fallback providers if coverage needs expand. Any implementation should use the existing fallback review and lossless upgrade workflow. [Mornye extension registry](https://github.com/mornyeapp/Mornye-Extension)

## Optional yt-dlp fallback

BeetList uses yt-dlp through [YTPTube](https://github.com/arabcoders/ytptube), which runs as a separate service and keeps yt-dlp up to date. The connector uses YTPTube’s API, so other yt-dlp services need an adapter for their own API. The executable interface above is available for custom downloaders.

Follow [Connect YTPTube](deployment.md#connect-ytptube) if you already run it, or [run it beside BeetList](deployment.md#run-ytptube-beside-beetlist). With an [import folder](deployment.md#add-an-import-folder), the same connection also lets you [add songs from links](playlists-and-library.md#add-a-song-from-a-link). These are all the settings on the BeetList monitor:

| Variable | Value |
| --- | --- |
| `BEETLIST_YTPTUBE_URL` | Base URL reachable from the monitor container. |
| `BEETLIST_YTPTUBE_API_KEY_FILE` | Path inside the monitor to a private, read-only API key file. |
| `BEETLIST_YTPTUBE_PRESET` | Opus preset name if it differs from `beetlist-opus`. |
| `BEETLIST_YTPTUBE_REMOVE_FINISHED` | Set to `1` to delete a finished download from YTPTube once BeetList has its own copy. YTPTube deletes the file only with `YTP_REMOVE_FILES=true`, and otherwise just the history entry. The isolated connector keeps its downloads. Off by default. Songs that you add from a link are always removed, on both. |
| `BEETLIST_YTPTUBE_SOURCES_FILE` | Optional read-only JSON map of Spotify track IDs to verified individual source URLs. |
| `BEETLIST_YTPTUBE_ALLOW_WEB_URLS` | Set to `1` on both the monitor and dashboard to allow manual public HTTP(S) links from other sites. Defaults to off. |
| `BEETLIST_YTPTUBE_WEB_URL` | Required on the monitor for URLs outside the default list. Base URL of a separately isolated YTPTube instance. |
| `BEETLIST_YTPTUBE_WEB_API_KEY_FILE` | Required on the monitor for that instance. Mount its separate API key read-only. |
| `BEETLIST_YTPTUBE_WEB_PRESET` | Preset on the isolated instance. Defaults to `beetlist-opus`. |

### Isolated connector for public web links

Use the [standalone Compose example](../examples/ytptube-web/compose.yaml) with Docker Engine 28 or later and Compose 2.33.1 or later. Set pinned YTPTube and Stripe Smokescreen image references. The example uses Docker's isolated bridge mode for the API and proxy networks. YTPTube has no direct route to the internet, and its outbound HTTP and HTTPS go through Smokescreen. Connect the BeetList monitor to the API network only. Do not join the extractor or proxy to a general-purpose application network.

Set `BEETLIST_WEB_DENY_PUBLIC_ADDRESS` to the public IP address used to reach your LAN services. Add a `--deny-address` entry for each additional public LAN ingress address and a `--deny-range` entry for any internal subnet that uses public address space. The proxy also blocks private destinations. The web extractor requires its own YTPTube account, API key, and Opus preset. Set these up over a temporary local admin connection and remove that connection before enabling manual web URLs. Keep media, cookies, browser services, and solver services outside this example.

Rehearse the connector in isolation before enabling it in BeetList. Run the network check from the repository after setting the standalone stack's image and address variables.

```bash
docker compose -f examples/ytptube-web/compose.yaml up -d
docker compose -f examples/ytptube-web/compose.yaml exec -T ytptube-web python - \
  < examples/ytptube-web/check-egress.py
```

The check requires successful public HTTP and HTTPS through the proxy, a failed direct public connection, and explicit refusal of the proxy's private service alias. Also verify the actual YTPTube metadata and download API with audio you are authorized to download, including a failed link.

On the regular BeetList monitor, add the API network and the isolated service credentials through a Compose overlay. Set the key file's host path to the API key for the new account.

```yaml
services:
  beetlist:
    environment:
      BEETLIST_YTPTUBE_ALLOW_WEB_URLS: "1"
      BEETLIST_YTPTUBE_WEB_URL: http://ytptube-web:8081
      BEETLIST_YTPTUBE_WEB_API_KEY_FILE: /run/beetlist/ytptube-web-key
    volumes:
      - type: bind
        source: ${BEETLIST_YTPTUBE_WEB_KEY_HOST_FILE:?Set the isolated API key file path}
        target: /run/beetlist/ytptube-web-key
        read_only: true
        bind:
          create_host_path: false
    networks:
      default:
      ytptube-web-api:

networks:
  ytptube-web-api:
    external: true
    name: ${BEETLIST_YTPTUBE_WEB_NETWORK:-beetlist-ytptube-web-api}
```

Set `BEETLIST_YTPTUBE_ALLOW_WEB_URLS=1` for the dashboard's Compose configuration. The dashboard needs only this flag. Automatic discovery and URLs on the original list continue using their existing connector.


### How the search works

For a missing track, YTPTube searches Bandcamp, SoundCloud, then YouTube. By default this comes after the lossless providers and Soulseek, and you can [change the order](#choose-your-sources). It moves to the next service when there is no confident match or a download fails. Bandcamp uses the album to disambiguate when possible, SoundCloud requires a unique title, artist, and duration match, and YouTube requires agreement between two searches. The downloaded audio must be within five seconds or 1% of the saved duration, whichever is larger.

For a missing track in a sync-enabled playlist, open **Tracks → Missing** and use **Add fallback URL** to queue an individual HTTPS track link from Bandcamp, SoundCloud, YouTube, or YouTube Music. This uses the supplied link directly and always stages the result for review. A duration mismatch appears beside the candidate. A failed manual fallback keeps its URL available to edit or retry. With broader manual links enabled, BeetList passes other public web URLs to YTPTube, rejects collections, and reports when extraction or a download fails. BeetList uses the isolated connector for these links and rejects requests if its endpoint is missing. Automatic discovery continues to use its configured sources.

By default, the search is on when YTPTube is connected, and its files wait for your review. Under **Settings → Automation → Downloads**, you can turn the search off, or clear **Review YTPTube files before importing them** to import files for missing tracks right away. Open **Activity → Review tracks** or the header bell to listen, download, approve, or reject a fallback candidate. Rejection excludes its source from future searches. Imported fallback audio is flagged for a lossless upgrade.

For an incorrect-track report, paste an individual public track link from YouTube, YouTube Music, SoundCloud, or Bandcamp into **Fallback source URL**. With broader manual links enabled, this form also accepts other public web URLs. A supplied URL takes priority over an optional source map, such as:

```json
{"SPOTIFY_TRACK_ID": "https://www.youtube.com/watch?v=VIDEO_ID"}
```

When a supplied recording has a different duration, BeetList stages it with a warning for listening review. To search without a link, tick **YTPTube** under **Incorrect tracks** in the [download settings](#choose-your-sources). It is off by default. Incorrect-track replacements always require approval.

## Optional Soulseek downloads

BeetList can look for missing tracks, incorrect tracks and lossless upgrades on Soulseek through your own [slskd](https://github.com/slskd/slskd). It was built against slskd 0.26.2 and is off until you [connect slskd](deployment.md#connect-slskd).

When it is Soulseek’s turn for a track, the track joins a queue. By default that is after the lossless providers had no file, or while all of them are paused. For [lossy playlists](playlists-and-library.md#choose-lossless-or-lossy-files), it comes last. Tracks that you asked for go first, then missing tracks, incorrect tracks and upgrades. BeetList works on one track at a time and doesn’t hold up playlist syncs or other downloads. **View queued track actions** shows the search and the download. A restart continues the current download.

**Missing tracks.** By default, Soulseek comes before the search on Bandcamp, SoundCloud and YouTube, so you can get a FLAC with one review. The row under **Tracks → Missing** shows **Waiting for Soulseek**, **Searching Soulseek** or **Downloading from Soulseek**. If there is no usable file, BeetList asks the sources after Soulseek in the next audio pass. That also happens 2 hours after the track joined the queue, for example when slskd is offline, but a download that is still moving may finish. BeetList stops looking when the track turns up in the library, leaves every synced playlist, or gets a fallback URL from you. A track without a saved duration skips Soulseek. Files from Soulseek wait for your review by default. If you reject one, BeetList doesn’t offer the same audio again, and the sources after Soulseek come next.

**Incorrect tracks.** Soulseek comes after the lossless providers by default, and the same 2-hour limit applies. The report and **View queued track actions** show the search. BeetList refuses a file with the same recording and length as the copy that you reported, even in another encoding. If your copy is cut off or a longer edit, a file with the right length still waits for your review. A file that is up to about 5 seconds, or 1%, shorter or longer than the track is offered with a length warning, but files with the right length come first. Any other file waits in the usual replacement review, where you can switch between both copies. If you reject it, BeetList asks the sources after Soulseek. If you reject a file from YTPTube and Soulseek comes after it, Soulseek is next. A new report skips an earlier wait. To use a link instead, open the report and select **Add source URL**.

**How a file is chosen.** The file must be a FLAC whose name contains the title and whose path contains the first artist. For a one-word title, the name can’t contain other unknown words, except the name of its album folder in front of the title, as in “Artist - Album - 03 - Title”. The album can be another one than the playlist’s. Names without extra words come first, then files from the right album. Its length must be within 3 seconds or 1% of the saved duration, whichever is larger. CD quality (16-bit/44.1 kHz) comes next. Without a CD-quality match, BeetList accepts 16 or 24 bits at 44.1 or 48 kHz. It skips higher sample rates and names that suggest vinyl or another version, such as a live recording. Peers with a free slot come first, then short queues, then fast connections. BeetList tries up to three peers per attempt, or six when it searches by several names.

**What is checked after the download.** BeetList confirms the size, format, sample rate, bit depth and length, and decodes the whole file. It remembers a file that fails and doesn’t download it again. The attempt history gives the reason, for example that the file is damaged or that the same audio was already turned down. A file that passes waits for your approval, marked **Soulseek**, unless you [turned the review off](#use-soulseek-files-without-review). The [audio checks](#audio-checks) run on it too, but they can’t prove where a file came from.

**Limits.** BeetList leaves at least 10 seconds between searches and starts at most 30 per hour. A track without a usable file waits 30 minutes before the next attempt, then twice as long each time, up to **Longest wait between retries**. During that wait, a retry of a missing track skips Soulseek. A lossy copy that you import keeps the wait. For an upgrade, **Search now** skips it. BeetList removes only its own searches, downloads and folders from slskd.

**History in slskd.** BeetList normally removes its searches and downloads from slskd’s pages once it is done with them. To look at them there, tick **Keep BeetList’s searches and downloads in slskd’s history** under **Settings → Automation → Downloads**. BeetList still cancels downloads that it no longer wants, and still moves or deletes the files, so slskd can list a download without having its file. What BeetList removed earlier doesn’t come back, and turning the choice off later leaves the kept entries in slskd. slskd keeps them until you remove them, or until the periods under [`retention`](https://github.com/slskd/slskd/blob/master/docs/config.md#data-retention) in its own settings, such as `search` and `transfers.download`, have passed.

**If slskd restarts during a download**, it starts that download again outside BeetList’s folder. BeetList cancels it. A small file can finish before that and stay in slskd’s normal download folder.

If no file is suitable, the attempt history shows how many audio files other users offered and why BeetList passed them over. **No files offered** means that nobody online shared an audio file for the search at that moment, so a later attempt can still find it.

BeetList searches with the title and first artist from the playlist, and then with [names that you added](#search-by-other-names).

**Artists that Soulseek blocks.** The Soulseek server doesn’t answer searches for some artists, such as Adele or Kanye West. If nobody answers a search with the artist, BeetList searches by title alone. slskd stops after about 250 people, so for a common title BeetList also searches with the title and album. The rules for choosing a file stay the same, so it must still name the artist, by the name from the playlist or one that you added.

When at least two people have such files, BeetList remembers the artist as blocked for 30 days. It then starts with the title and tries the artist last. If someone answers that search, the artist no longer counts as blocked. If no file fits, the attempt history says that Soulseek blocks the name. While 30 or more missing tracks wait for Soulseek, BeetList leaves out the extra searches for artists that it doesn’t know as blocked. Some titles are blocked too, and BeetList can’t find those songs on Soulseek.

BeetList doesn’t use Soulseek for downloads that you start with `sync_playlist.py` on the command line.

### Use Soulseek files without review

> [!WARNING]
> Anyone can share a file on Soulseek under any name. BeetList checks the length, the audio and the tags, but it can still import a wrong song, another version or a poor copy.

The review is on by default. Under **Settings → Automation → Downloads**, clear **Review Soulseek files before importing them** for missing tracks, or **Review Soulseek files before replacing yours** for lossless upgrades. BeetList then uses a file right away when nothing about it is doubtful. A file still waits for your review when:

- BeetList found it under a name that you added.
- Its tags name another title, artist, album or recording code (ISRC) than the playlist.
- Its file name has other words beside the title, or a number after it, so it can be another version.
- It would replace a file that another track uses too.
- It can be a transcode of a lossy file, or its tags suggest vinyl.
- It doesn’t sound like the file that it would replace, or BeetList can’t compare the two.
- BeetList can’t check its audio, or it is too short for that.

The review says which of these applies. If an import without review fails, the file waits for you as well. Clipping isn’t one of them, because BeetList doesn’t measure it.

**Recently applied** and the download history say **without review** for these files. An upgrade still moves your old file to the trash, where you can [restore it](playlists-and-library.md#restore-or-delete-files-in-the-trash). If you turn the review on again, files that BeetList hasn’t started to import wait for you. Files for incorrect tracks always wait for your review.

### Search by other names

People may share a track under a romanized, translated or older name. Find the track under **Tracks → Missing** or **Tracks → Quality → Lossy**, select **More → Other names**, enter the title, the artist or both, and select **Save and search**. An artist name applies to every track by that artist. If the name from the playlist gives no usable file, BeetList tries both added names together, then each one alone. The same rules decide which files fit. When the playlist’s title says that the track is a remix, a live recording or another version, the file name must say it too, even if your title leaves it out. You can change the names while a search runs, and BeetList searches again afterwards. When one of your names finds the file, the review shows it as **Found as**. This needs settings in SQLite, and the button appears once BeetList has used slskd.

## Review a replacement or upgrade

- **Incorrect tracks.** Select **More → Report incorrect track** on the Tracks page, or **View report** for a track that you already reported. Choose the file, submit a replacement request, then listen to or download the staged candidate before selecting **Approve replacement**. A replacement needs at least one synced playlist using that exact copy for the track. If the original was already archived before an interruption, BeetList can finish applying the change after sync is paused.
- **Lossless upgrades.** Open **Tracks → To review** or the header bell. Compare the staged FLAC with your copy and select **Approve**. Choose whether BeetList looks for them automatically in the [download settings](#choose-your-sources). Upgrade checks can run for tracks in library-only playlists. A pending incorrect-track replacement takes priority over an upgrade for that copy. For an upgrade or replacement, a FLAC that falls outside the duration tolerance can still wait for review if its original tags match the title, artist and either the album or ISRC. The review shows both durations so you can listen before approving. If the file’s own tags name another ISRC than the playlist, the review shows a warning, because it can be another release or another recording. It also shows the album in the tags if that differs.

### Replace a file that two tracks share

Two playlist tracks can match the same library file, for example two editions of one song. When you approve a replacement for one of them:

- The reported track gets the new file, saved beside the current one with the track ID in its name.
- The other track keeps the current file. BeetList changes the track ID in that file’s tags to the other track, so both still match on the next sync.

If the current file is wrong for both tracks, report the other track after the first replacement is applied. BeetList can’t apply a replacement when more than two tracks share the file.

### What happens to the original

Unless another track still uses the file, BeetList keeps the beets item ID and updates playlist exports if the filename changes. An incorrect original is archived in `replacement-originals/` under the monitor’s state directory. A copy superseded by an upgrade goes into `upgraded-lossy/` in recoverable trash. Review mounts and upgrade approval setup are listed under [dashboard actions](deployment.md#enable-dashboard-actions). Archived audio and its retention dates appear in Activity.

The lossy inventory uses format, bit depth, and sample rate reported by beets for audio files present when the monitor publishes the report. To publish it manually, run `python app/audio_quality.py --library /path/to/library.db` in the monitor environment.

## Scheduling, retries, and history

Set the default audio interval, the longest wait between retries, and history limits under **Settings → Automation → Audio jobs**. The default interval is 30 minutes, or set `--audio-interval SECONDS` when running the monitor without an interval in SQLite. A newly added missing track in an enabled sync playlist is queued after its metadata check.

Use **Retry missing downloads**, **Retry incorrect tracks**, or **Check lossless upgrades** in playlist settings for a manual pass. You can also select **Retry missing downloads** on **Tracks** when you choose only **Missing** and one sync-enabled playlist. These actions skip the local wait for eligible work. Manual missing-download and upgrade requests survive a monitor restart until the monitor finishes handling them. A manual failure still counts toward the next retry window. Missing tracks return to the queue on the next audio pass after the first two track-specific failures and wait from the third onward. Track-specific upgrade failures wait too. **Longest wait between retries** under **Settings → Automation → Audio jobs** sets this wait, from 1 to 90 days, with a default of 7. A shorter limit also applies to tracks that are already waiting. A longer one applies from the next failure. When the lossless providers report only temporary failures and no alternate audio is staged or imported, BeetList starts with a 30-minute wait. Repeat temporary failures double that wait up to the same limit. BeetList also honors longer waits reported by the provider. The same 30-minute wait applies when a provider times out, even if the others answered. Temporary failures do not count toward a missing track’s three failures. A manual upgrade check tries one eligible track, starting with the least recently tried. To retry a specific copy, select **Search now** beside it under **Tracks → Quality → Lossy**. The requested copy must be used by at least one enabled playlist, including **Library only**. Successful downloads still wait for review.

### Paused providers

When a lossless provider asks BeetList to wait, BeetList leaves it out of later downloads until the pause ends and tries the others. The dashboard header shows when each paused provider returns.

While every lossless provider is paused:

- A missing track goes to your other [sources](#choose-your-sources), in their order. When you import a lossy copy, BeetList queues its lossless upgrade ahead of other automatic upgrades. It doesn’t with upgrades set to **Only when I ask** or **Never**.
- A missing track without a match waits for the first provider to return. This does not count as a failed attempt. If the pauses continue, BeetList repeats the search after 30 minutes, then doubles the time between searches up to **Longest wait between retries**. A manual retry searches right away.
- Upgrades wait. If Soulseek is ticked for them, each audio pass sends one due upgrade there instead.
- Replacements ask their other sources once and then wait. A replacement with a source URL starts right away. To add one while a replacement waits, open its report and select **Add source URL**.

BeetList starts an audio pass when the first provider returns. Queued upgrades run one per pass and still wait for your approval. A queued upgrade keeps its place if the providers give no answer or the monitor restarts.

When BeetList finds the same track resolved in another enabled playlist, it checks the local library and updates the missing entry and export if it finds a match. This also applies to playlists in **Library only** mode and tracks waiting out a download cooldown.

Under **Tracks → Missing**, expand **Latest recorded download** for provider outcomes from the latest retained attempt across playlists. The failed-attempt count and retry time belong to the playlist that tries next, or to the one you ticked under **Playlist**. **Provider verification failed** means the provider's check did not complete, with the pause that followed when it was reported. **Provider verification paused** means the downloader reported a temporary pause in verification. **Skipped during provider cooldown** includes the time remaining when the worker skipped the provider. With a playlist chosen, the page shows its queued and active downloads, then how the download check ended and how many tracks are still missing. If a refresh fails, the page keeps the last loaded rows and tries again.

Select **Live activity** in the header to see which provider BeetList is trying, how the others answered, and when the downloader will stop. One time limit of 8 minutes covers all lossless providers together. After that, BeetList asks the next source. Measured transfer data appears when the worker provides it. A Soulseek search or download has its own section, because it can run at the same time. In Activity:

| View | What it shows |
| --- | --- |
| **Queued track actions** | **In progress** shows what BeetList is processing. **Queued now** puts ready requests together across playlists. **Scheduled and waiting** groups automatic work, cooldowns, and review candidates by action and playlist. Sort the displayed rows by next eligible attempt or title. |
| **Download history → Attempts** | Attempt times, provider outcomes, and embedded artwork observed in incoming downloads. When Mornye supplies one matching JPEG or PNG alongside the track, BeetList can embed it if the file lacks a front cover and its existing images are tagged as secondary artwork or it has no images. Invalid or ambiguous cover files leave the audio available for the normal import or review flow. By default, BeetList keeps 100 across the library and 10 per incorrect-track report. Library-wide attempts stay visible after successful work until the configured limit removes them. |
| **Activity → Recently applied** | The latest 10 entries of **Download history → Completed**. **Show more** adds 20 at a time. |
| **Download history → Completed** | Confirmed imports and applied replacements or upgrades, with embedded artwork observed in the library file at completion. When the file records a cover source, the entry shows where the cover came from. The separate limit defaults to 100. |

The **Action** filter narrows either history view to downloads, upgrades, or replacements.

BeetList can reuse an unambiguous embedded FLAC cover from the same album when downloaded audio has no images, has only images tagged as secondary artwork, or has a YTPTube thumbnail. Existing back covers and booklet art stay embedded. If there is no embedded FLAC cover, it can use a JPEG or PNG registered to one matching beets album and stored in the library. When the incoming track already has a MusicBrainz release ID, the album must have the same ID.

After approving a review, open **View queued track actions** to follow it while it waits or applies. Failed approvals show the reason and any scheduled retry time. **Retry incorrect tracks** beside the playlist name requeues eligible failed replacements and retries applying approved copies for that playlist. Once a file is in your library, it leaves the queue and its attempt in the download history says **Applied**, or **Imported** for a missing track.

The bell beside **Help** opens the [notifications](#notifications). Under **To review**, select **Review** to open one track.

- **Player.** The **Current/New** switch moves between the library copy and the new file at the same position.
- **Comparison.** Shows the format, length, source and audio checks of both copies. **Show spectrums** adds their spectrograms. The source of your current copy can be **Unknown** if the file is from before [BeetList saved it](playlists-and-library.md#exports-covers-and-lyrics). **File** shows the library path of your current copy. For a new file from Soulseek, it shows the last folder and file name as the other user named them, which often tells you the edition.
- **Previous and Next** move between tracks. After you approve or reject a file, the next review opens.

### Audio checks

The monitor checks staged files in the background with FFmpeg and saves the results in `audio-checks` in its state directory. For an upgrade or replacement, it also keeps a copy of your current file there until you decide, so many waiting reviews need more space. The checks don't change library files or delay playlist syncs. Until they finish, the review shows **Checking audio…**. You can approve a file without waiting.

| Warning | Meaning | Limits |
| --- | --- | --- |
| **Possible transcode** | The level falls sharply at or below 20 kHz, as it does after lossy encoding. A smaller drop counts too if it is much steeper than the slope around it, because a loud lossy file adds noise above its cutoff. | Some genuine masters stop at 20 kHz. A high-bitrate or heavily distorted source may leave no clear cutoff. |
| **Possible vinyl** | The file's tags say that it comes from vinyl. Label and copyright tags don't count. A release format such as `MEDIA=Vinyl` counts only for files from Soulseek, because downloaders copy it from a matching release. | Untagged vinyl recordings aren't detected. **Rumble** is shown as a measurement and never causes a warning by itself. |
| **Audio differs** | The acoustic fingerprint is less than 85% similar to the current copy. This isn’t a warning for a track that you reported as incorrect, because a correct file should differ. | A different master can score low. A vinyl recording of the same track can score high. |

A warning is a reason to listen closely. It doesn't prove where a file came from. If the new file of an upgrade has a transcode or vinyl warning, **Approve and keep looking** uses it and continues the search for a better one. BeetList skips the frequency and rumble measurements for tracks under 10 seconds. For longer files it measures and draws the first 10 minutes.

### Decide for each lossy file

Files under **Tracks → Quality → Lossy** have the same choices as possible transcodes:

| Choice | What BeetList does |
| --- | --- |
| None | Follows **Lossless upgrades** under **Settings → Automation → Downloads**. It leaves files that you imported alone, unless you allowed upgrades for them during the import. |
| **Look for a better copy** | Looks for a FLAC before it turns to your other lossy files, also with **Only when I ask** and for files that you imported. With **Never**, you can’t select it, and files that you already chose wait until you turn upgrades on. |
| **This copy is fine** | Keeps the file and never looks for a better one. The file is then listed under **Status → Marked as fine** and no longer under **No decision yet**, and a running search ends. |

Files that are only in [lossy playlists](playlists-and-library.md#choose-lossless-or-lossy-files) aren't upgraded either. They are under **Status → Fine for a lossy playlist**. **Look for a better copy** and **Search now** still work for each of them.

**More → Look in the usual order** takes back a request while automatic upgrades go on. **Stop looking** and **Undo** also return a file to the setting. **Search now** starts a search at once, but not for a file that you marked as fine.

The choice belongs to the file. If several songs use it, BeetList names them before you mark it as fine. It survives new metadata, a new file name and a trip through the trash, and ends when another file takes the place of this one. A new file that already waits for review stays there until you decide.

### Find possible transcodes in your library

A FLAC made from an MP3 is no better than the MP3. Turn on **Settings → Automation → Library check** to look for such files. It needs settings in SQLite and is off by default. The dashboard shows the results only with [compose.dashboard.review.yaml](../compose.dashboard.review.yaml) and its folders, described in [Deployment](deployment.md).

The monitor measures one FLAC at a time, at low priority and after staged reviews. The first pass can take a few hours. Later passes only measure new files and files whose audio changed. If a BeetList update changes how cutoffs are found, all files are measured once more, after new ones. Until then, each file keeps its earlier result. A file that can't be read is tried again after a day. The check never changes your files and never marks anything by itself.

**Tracks → Quality → Possible transcodes** and **Possible vinyl** list the files with a warning. Tick **Status → No decision yet** as well to leave out those you already decided about. **Sort by → Worst quality first** starts with those that lose the most:

- **Look for a better copy** queues a search for the track. It starts within about 15 seconds unless other audio work is running.
- To replace several, tick them or **Select all**, then select **Look for a better copy** in the bar at the bottom. BeetList then searches for one track per automatic check, after the lossy tracks.
- **This copy is fine** lists the file under **Status → Marked as fine** until its audio changes.
- **Stop looking** ends the search. **Status → Looking** lists every file that you want a better copy of.
- **More → Show spectrum** draws its frequencies, which helps to tell a transcode from a recording that simply has little treble.

A better copy must sound at least 85% similar to yours and have no transcode or vinyl warning. BeetList passes over other files without asking you. The download history then says **No better copy found** and gives a reason for each file, such as **it is a possible transcode too**. If the audio differs from your copy, your copy may be the wrong recording. In that case, report it as an incorrect track.

BeetList searches again after the **Longest wait between retries**. **Search now** skips the wait, for up to 10 selected tracks at once. This also works with upgrades set to **Only when I ask**, but not with **Never**. A better file waits for your review unless you [turned that off for Soulseek](#use-soulseek-files-without-review). After approval, your earlier copy moves to recoverable trash.

BeetList can only look for a track in an enabled playlist.

#### Replace a file that several songs use

Streaming services often list the same recording on a single, an album and a compilation, and one file can serve all of them. If you look for a better copy of such a file, BeetList first shows the other songs and searches once for all of them. When the new file is ready, the review asks what it should replace:

- **Replace it for all songs that use it** gives every song the new file. This is the suggestion when the recordings match.
- **Only for this song** keeps the current file for the other song. BeetList offers it when two songs share the file and you haven't added the file to a playlist yourself.

A new file for a shared copy always waits for your review. If another song starts to use the file after you approved it, BeetList asks again.

#### Decide about refused files yourself

Under **Settings → Automation → Better copies**, set **When no clearly better copy is found** to **Let me decide**. The default is **Keep my copy**.

BeetList still tries every source first. If no file is clearly better, it offers the most promising one for review:

1. A file without a transcode or vinyl warning whose audio differs from your copy.
2. A file with such a warning whose frequencies reach higher than those of your copy.

The review says why the file was held back. Files with the same audio as yours, and files that measure no better, are never offered. The setting applies only to FLACs that you chose to replace. A new file for a track that you reported as incorrect always waits for your review.

BeetList remembers the files that it or you turned down for a track. While it is looking for that track, **More → Allow refused files again** on its row forgets them and searches again. The button appears when **Let me decide** is on.

### Reject a file

**Reject** discards the new file and keeps the current copy.

- **Upgrades and replacements:** BeetList remembers the audio itself, so it recognizes the same file with new tags or artwork. If a provider returns it again, BeetList asks the remaining providers in the same attempt. BeetList also skips the source link of a rejected fallback replacement in later searches.
- **Rejected upgrades** follow the normal retry schedule. To end the search instead, select **Reject and keep my copy**. It also marks your present copy as fine, for every song that uses it.
- **Rejected replacements** leave the report open until you retry it or add another link. The reported copy isn't eligible for lossless upgrades in the meantime.
- **Fallback downloads:** BeetList skips the rejected source in future searches.

Archive retention is independent of request and attempt history.

## Notifications

The bell counts the tracks waiting for review and the notices. The browser tab shows the same number. BeetList works out the notices from its saved state, so each one leaves when its cause is gone.

| Notice | Appears when | What to do |
| --- | --- | --- |
| **Spotify needs you to sign in again** | Spotify refuses the saved sign-in, or it is missing. | Repeat the [Spotify sign-in](getting-started.md). |
| **BeetList can’t reach slskd** | Soulseek work has been waiting for slskd for at least 30 minutes. | Check that slskd runs and that BeetList has the right address and API key. |
| **BeetList can’t read the music library** | Soulseek work has been waiting for the library folder for at least 30 minutes. | Check the mount and its permissions. |
| **The downloader isn’t working** | At least three Mornye downloads in a row ended without an answer from any provider. | Open **Logs** and choose **Downloader** to see why. |
| **This Mornye version doesn’t work with BeetList** | The downloader was built with a Mornye version that has other options, another report or another extension format. The lossless providers wait, and your other sources continue. | Go back to the usual version, [choose another one](deployment.md#choose-the-mornye-version), or update BeetList. |
| **YTPTube isn’t working** | Automatic downloads for at least three tracks failed in YTPTube over half an hour or longer, with none working in between. A track without a match doesn’t count. | Check that YTPTube runs, and that it still has the API key and the [preset](deployment.md#connect-ytptube) that BeetList uses. If so, restart it to update yt-dlp, or [update YTPTube](deployment.md#run-ytptube-beside-beetlist). |
| **Tracks are hard to find** | A missing track failed at least three times, and no file for it waits for review. BeetList keeps trying. | Under **Tracks → Missing**, add a fallback URL or another name. |
| **New possible transcodes or vinyl recordings** | A library check finished with files that you haven’t seen, marked as fine, or queued. | Select **Show tracks** and decide for each file. The list has only the new ones. They keep a **New** label on the **Tracks** page until you dismiss the notice. |

**Dismiss** hides a notice in all your browsers. It covers only what the notice showed. Another hard-to-find track, or a service that fails again later, brings a new notice. The dashboard saves dismissals in `.dismissed-notices.json` beside its account database.

For desktop pop-ups, turn on **Settings → Notifications → Show desktop pop-ups** and allow notifications when the browser asks. The setting is off by default and saved per browser. A pop-up appears for a new review or notice while BeetList is open in a tab that you aren’t looking at. The dashboard doesn’t use a push service, so nothing appears after you close the tab, and phones generally can’t show these pop-ups. Browsers allow them only over HTTPS or on `localhost`.

## Logs

The **Logs** tab shows what every part of BeetList is doing in one list, newest first. Filter by part or level, or search all saved entries. Select an entry to see its full text and details, such as what the downloader wrote during an attempt, or which tracks a playlist check didn’t find. Checks that had nothing to do are only listed under **Show → Everything**.

New entries wait behind a button, so the list doesn’t move while you read. **Download** saves the entries that match your filters as a text file, for example for a bug report. The file contains track names and folder paths, so read it before you share it.

BeetList removes known secrets before it saves an entry: the keys, tokens, and passwords in its own settings and secret files, sign-in headers, passwords in links, and everything after `?` in a link.

| File | Written by | Size |
| --- | --- | --- |
| `.service-log.jsonl` in the playlist state directory | Monitor | Up to 20 MB in four files |
| `.service-log.jsonl` beside the dashboard’s account database | Dashboard | Up to 5 MB in four files |

BeetList removes the oldest entries first. A problem that repeats within ten minutes, or within a minute in the dashboard, is saved once. If it comes back later, that entry says how often it repeated. If the disk is full, BeetList keeps working and notes later how many entries it couldn’t save.

The downloader’s own output appears in the details only if the downloader image is as new as the monitor’s. It’s lost if the monitor stops during a download. The logs of the slskd and YTPTube containers aren’t included. The container logs of BeetList still show the same entries, except the routine ones.
