# Playlists and library

## Add a playlist and choose a mode

With SQLite playlist settings, select **Playlists → Add playlist** and paste a Spotify playlist link, URI, or ID. Choose its [quality](#choose-lossless-or-lossy-files) and its mode, which you can change later in the playlist settings. **Library only** is the default, and **Lossy** selects **Sync enabled** for you. New playlists use the default metadata interval. With **Sync enabled**, the monitor reads a new playlist within about 15 seconds unless it is busy or Spotify asked it to wait, and its missing tracks go to the next audio round right after that. The original title appears after the first successful check. The export filename and CLI alias default to the playlist ID. You can set a custom alias or generate one from the title in playlist settings. If the title has no usable characters, the generator suggests `playlist`. When an alias is already in use, BeetList offers the first available numbered suffix starting at `-2`. Select the suggestion to fill the alias field, then save.

**Sort by** on **Playlists** lists playlists by **Oldest first** (the default), **Recently added**, **Name** or **My order**. With **My order**, select **Change order** to drag playlists or move them with the arrows, then **Save order**. New playlists go on top of your own order. The choice is saved in the SQLite settings for everyone who signs in, and the playlist menus on **Tracks** follow it. It doesn't change the order in which the monitor works through playlists.

| Mode | Checks and audio jobs |
| --- | --- |
| **Sync enabled** | Checks the source, matches local audio, and queues eligible missing downloads and replacements. |
| **Library only** | Checks the source and matches existing audio. Lossless upgrade checks can still run if configured. |
| **Disabled** | Pauses work for this playlist and retains its saved results and export. Work already running can finish. Other enabled playlists can still use and act on shared tracks. |

The [playlist YAML example](../examples/playlists.starter.yaml) works without SQLite. `enabled: false` disables a playlist and `library_only: true` selects library-only mode. The monitor and CLI share a lock. A busy reconciliation can defer a scheduled check or cause a CLI command to exit with a busy message.

Run `python app/monitor.py --library-only` in the configured runtime environment to apply library-only mode to every enabled playlist while following its metadata schedule. The monitor skips downloads, lyrics fetching, lossless upgrade checks, and queued audio replacements in this mode. Add `--once` to reconcile all enabled playlists immediately and exit.

After adding local music, run a library-only reconciliation for a single playlist by its alias:

```bash
docker compose --env-file deploy.env -f compose.deploy.yaml exec -T beetlist python app/sync_playlist.py PLAYLIST_ALIAS --library-only
```

`excluded-paths.txt` accepts one media-relative or in-container absolute path per line. Both indexed and fallback matching respect this file.

## Choose lossless or lossy files

**Quality** says which files a playlist should have. With **Lossless**, the default, BeetList prefers FLACs and upgrades lossy files if upgrades are on. With **Lossy**, it leaves lossy files as they are, and **Lossless downloads** says what happens when a source has a FLAC:

| Lossless downloads | What BeetList does |
| --- | --- |
| **Convert to Opus** (default) | Asks the lossless providers and YTPTube in your order, then Soulseek, and turns a FLAC into an Opus file of about 160 kbps during the import. Tags, cover and lyrics stay. If the conversion fails, BeetList keeps the FLAC and logs a warning. |
| **Keep as FLAC** | Asks YTPTube first. If it finds nothing, BeetList downloads a FLAC and keeps it. |
| **Don't download** | Only uses YTPTube. Tracks that it can't find stay missing. |

- A song that is also in a lossless playlist, or the same recording by its ISRC, stays lossless, also if that playlist is in **Library only**. Disabled playlists don't count. If BeetList can't read a saved playlist, it treats every song as lossless.
- A lossy playlist asks Soulseek last, because a search there can take hours. If the lossless providers are paused, YTPTube has its turn right away.
- Downloads start when you switch a playlist to **Sync enabled**, or change a synced one to **Lossy** or its **Lossless downloads**.
- If several lossy playlists have a song and disagree, **Keep as FLAC** goes before **Convert to Opus**, and that before **Don't download**.
- FLACs that you already have stay until you [convert them](#convert-flacs-that-you-already-have).
- A change counts at once, also for a download round that is running. FLACs from that round are converted at its end, if the playlist is still lossy then.
- A better copy that you ask for yourself stays a FLAC. Songs that you add from search results go through the import folder as before.
- Files from YTPTube and Soulseek wait for your review if the [download settings](downloads-and-review.md#choose-your-sources) say so. A FLAC that waits is converted after you approve it.

To have the songs of a lossless playlist quickly, use **Quick copy first** in the download settings. BeetList then replaces the lossy copies with FLACs over time.

In YAML, set `quality: lossy` and, if you want, `lossless_downloads: convert`, `keep` or `skip`.

### Convert FLACs that you already have

A FLAC that only lossy playlists use can become an Opus file of about 160 kbps. This needs [trash automation](deployment.md#enable-dashboard-actions), because the originals go to the trash.

- **A whole playlist:** select **Convert to Opus** in the pencil menu of a playlist that is saved as **Lossy**. BeetList first says how many files it converts and about how much space they take afterwards. It leaves out songs that you added yourself.
- **Single files:** select **Choose files** there, or open **Tracks → Quality → Can be converted**. Convert one file with its button, or tick several and use the bar at the bottom.

BeetList leaves a file alone while a lossless playlist has the song, a new file waits for your review, the track is reported as incorrect, or a search for a better copy runs. It checks this again right before it converts each file. If something is in the way, the row on **Tracks** says what.

The song keeps its metadata, cover, lyrics, beets entry and places in playlists. Only the file name's ending changes. The conversion runs in the monitor, one file after another, and goes on after a restart.

The originals are under **Tracks → In the trash** with the reason **Converted to Opus**. The space is only free once they are deleted, either by you or after the period for superseded copies. Until then, **Restore** puts a FLAC back into the place of its Opus file.

## Metadata schedules and request limits

The default metadata interval is 30 minutes. Use **Settings → Automation** for the default and a playlist’s pencil menu for its own schedule. In YAML, set `poll_interval_seconds: 86400` for daily checks or `0` for manual checks only. Omit the field to inherit the default. The monitor accepts `--interval SECONDS` when no saved default is configured.

- **Check for track changes** checks the snapshot and renews its temporary cover link. The monitor refreshes the track list when the snapshot changes.
- **Refresh metadata** rereads the full track list and cover information. **Refresh all playlists** queues this work for all enabled playlists, including manual-only ones. Manual metadata requests survive a monitor restart and still wait if the streaming service asks for a pause.
- `python app/snapshot_requests.py PLAYLIST_ALIAS` queues a change check from the monitor container when the shared request directory is configured.

Repeated manual requests coalesce. A manual check becomes eligible after the shorter of the playlist’s interval and 5 minutes have elapsed since the previous check. Manual-only playlists use 5 minutes. After you queue a check, the playlist settings show when it will start. When a streaming service asks for a pause, as Spotify does with HTTP 429, the dashboard shows it, and BeetList remembers its end and reason across restarts. Manual checks respect that pause. Each service has its own, so the playlists of others go on. Saved data and independent audio jobs remain available during the wait.

The header shows BeetList’s total Spotify Web API attempts in the past 24 hours, including 429 responses. Expand **Details** on a playlist to see attributed requests and its last check outcome. Token requests and traffic from other clients sit outside this counter.

## Exports, covers, and lyrics

M3U8 exports keep the source playlist order for matched tracks and include comments identifying the source. Keep the playlist and media directories in the same relative layout wherever your music server reads the export.

BeetList caches the current cover of a playlist beside the export, such as `Road Trip.jpg` beside `Road Trip.m3u8`. The dashboard and music server can use the same JPEG. The monitor revalidates an unchanged image URL after 12 hours and keeps the last good copy during fetch failures. A temporary link to the service or a placeholder can appear on the dashboard when a local cover is unavailable.

You can supply a JPEG beside the M3U8, or add `<source-playlist-id>.jpg` in `playlist-covers/` beside the settings file. Local covers take precedence. With the [cover management mounts](deployment.md#enable-dashboard-actions) available, **Delete local playlist cover** removes the supplied image and sidecar. Use **Refresh metadata** to fetch an updated cover.

Playlist cover sidecars and album artwork on individual tracks are separate. BeetList imports downloaded audio as beets singletons. Standard singleton imports preserve embedded artwork. Before import or review, BeetList can embed a front cover supplied as a separate image by the downloader. It can also reuse an unambiguous front cover from a matching library FLAC or a JPEG or PNG registered to one matching beets album. Local reuse matches the album and album artist, and requires the same MusicBrainz release ID when the incoming track has one. Existing back covers and booklet art stay embedded. A YTPTube thumbnail stays in place until BeetList has a better match. Singleton imports do not create an album record or fetch artwork from the web. A lossless upgrade or incorrect-track replacement can also carry over the previous copy’s front cover when the album matches. **Activity → View download history → Completed** shows the cover source when it was recorded.

If a track shows no artwork in your player, inspect its exact library copy and any matching beets album record first. Run the [artwork audit](../scripts/check-track-artwork.py) inside the monitor environment with `--track "Title" "Artist"`. Repeat `--track` to check multiple recordings. The audit opens the library database read-only and reports each matching copy, embedded images, registered beets album art, and common cover files beside the audio. Use `--coverage` for the whole library. It counts beets entries with an embedded front cover, with a tagged YTPTube thumbnail, with other embedded images only, with no embedded images, and with missing or unreadable audio. A YTPTube thumbnail has its own count even when the audio tags label it as a front cover. The report lists entries outside the front-cover count and includes any locally available album or folder art. The audit reads local files and makes no network requests.

For a singleton with a known MusicBrainz release ID, the [release artwork tool](../scripts/embed-release-artwork.py) verifies the album, track title, and artist against MusicBrainz, then retrieves the front cover from the Cover Art Archive. Run it in the monitor environment with a library-relative audio path and `--release RELEASE_ID`. It defaults to a dry run. Add `--apply --backup-dir DIRECTORY` to embed the cover and keep the original file outside the library. Use the same private `--receipt /path/to/receipt.json` in the dry run and apply to reuse the verified cover offline. A file change invalidates the receipt. Apply can wait up to two minutes for an active reconciliation to finish and keeps the receipt if the wait expires. The tool removes the receipt after a successful apply. With `--replace-ytptube-cover`, a verified cover can replace an embedded YTPTube thumbnail. Use the same option in both rehearsal and apply. Other existing artwork is preserved. For releases without a usable archive match, verify the release cover at its source and supply the image with `--image-file COVER --expect TITLE ARTIST ALBUM`. The same rehearsal checks the file’s tags and binds apply to that image. If the release ID is missing or points to a different edition, run the tool with the same library-relative path and `--find-release`. It searches MusicBrainz using the title, artist, album and ISRC when available. It lists release and recording IDs for review without changing the library. Choose the correct edition and use its release ID in a separate rehearsal. Add `--write-musicbrainz-ids` to a release-based rehearsal and apply to write the verified release and recording IDs into the audio tags. This requires a unique recording match and rejects conflicts with existing tags. The operation changes the file’s tags and leaves the beets database alone. Use `--find-release --alternate-release-cover` to include other editions in the search. If you choose one, pass `--alternate-release-cover` with its release ID in both rehearsal and apply. BeetList verifies the recording using its saved recording ID, ISRC, or exact title, artist, and compatible duration. It embeds the alternate cover while keeping the file’s album and MusicBrainz IDs. If the Cover Art Archive has no front cover for the verified edition, add `--allow-release-group-cover` to rehearsal and apply to allow its release group cover. That fallback runs only when the edition’s cover lookup returns HTTP 404.

BeetList also looks for [lyrics](#lyrics). The **Tracks** page shows the file format of each copy, its lyrics sidecars, and whether it has embedded lyrics.

### Find and filter tracks

The **Tracks** page lists every track in your saved playlists, and the songs of your library that no playlist uses. Search by title, artist, or album, and open a panel to tick what you want to see:

| Panel | Choices |
| --- | --- |
| **Status** | **Missing**, **Incorrect**, **No decision yet**, **Looking**, **To review**, **Marked as fine**, **Fine for a lossy playlist** |
| **Quality** | **Lossless**, and among those **Possible transcodes** and **Possible vinyl** from the [library check](downloads-and-review.md#find-possible-transcodes-in-your-library); **Lossy**; **Can be converted** |
| **Library** | **Added by you**, **Not in a playlist**, **Leaving the library** |
| **Playlist**, **File format** | What your library has |
| **Artist and album** | Two search fields |
| **Details** | Files with or without lyrics, without a cover, with only a thumbnail as cover, or without certain metadata |

- Several ticks in one panel show more tracks, and ticks in different panels show fewer. So you can list the files that are lossy or possible transcodes, and only those of two playlists. In **Details**, each heading counts as a panel.
- The number beside a choice says how many tracks it has with your ticks in the other panels.
- If a track has several files, everything about the file must be true for the same one.
- **No decision yet** has the lossy files and those with a warning from the library check that you haven’t marked as fine and that BeetList isn’t told to look for. If automatic upgrades are on, BeetList may still replace some of them.
- **Quality** is about the file itself, so a lossy file stays under **Lossy** after you mark it as fine.
- **Details** only covers files that BeetList has read, and the page says how many it hasn’t.
- The buttons below the panels are shortcuts. **Clear filters** unticks everything.

**Sort by** has the quality, the date, the file size, and the length too. **Browse tracks** in playlist settings opens the page for one playlist in its own order. With several playlists ticked, songs can’t be moved or sorted in playlist order. The address keeps the search and filters, so you can bookmark a list. Bookmarks from older versions still work. A long list has page controls above and below it. To open a certain page, type its number and press Enter.

Tick several tracks to look for better copies, mark files as fine, stop looking, or search now in one step. BeetList checks every track again before it acts, and says how many it skipped and why.

A track can use a different file in each playlist. With a playlist chosen, an action only changes the file that this playlist uses. BeetList looks for a better copy of one file of a track at a time.

Select **File details** on a row, or under **More**, to inspect a saved copy. BeetList shows its library-relative path, technical audio details, common embedded tags, artwork status, and a preview of supported embedded artwork. With more than one saved copy, choose **Library copy** in the dialog. To listen to the copy there, [give the dashboard read-only access to your library](deployment.md#enable-dashboard-actions). The monitor refreshes the details when the file changes. It shares small previews across copies with the same artwork and removes previews when no saved track refers to them. [**Edit metadata**](#edit-metadata) changes what the file says.

**Source** says where the file came from and when: a provider such as TIDAL, Soulseek, a site with a link to the song, or **Your own file** for an import. BeetList saves this in every file that it adds, in the tags `BEETLIST_SOURCE`, `BEETLIST_SOURCE_DATE` and, if there is a link, `BEETLIST_SOURCE_URL`. It never saves the name of a Soulseek user. For files from before BeetList saved this, it uses the history of applied downloads if that still has the song. Otherwise the source is **Unknown**.

**Links** opens the song’s entries on Spotify and MusicBrainz, as far as BeetList knows them:

- **Spotify:** the playlist tracks that use the file, and the result that you chose for it. If there are several, the album or **the result you chose** is beside each one, as far as it is known.
- **MusicBrainz:** the recording that the file names in its tags, or that you chose.
- When you choose a result in [**Find metadata**](#edit-metadata) or [**Find a song**](#find-a-song), BeetList saves its entry. MusicBrainz recordings go into the usual tag, which beets and many music servers read. Spotify links go into the tag `BEETLIST_LINKS`. They never decide which playlist track a file belongs to, so you can also choose a result only for its names.
- The links stay when you change names by hand, and an upgrade or a replacement gets them too. A file of your own that you import in its place keeps what you chose for it there.

Select **More → Copy file path** on a row to copy the path relative to the music library’s root. A track with several copies has one **Copy path** entry for each. Paths become available when the monitor next refreshes the track file report.

## Edit metadata

To correct what a library song is called, select **Edit metadata** in **File details**, or under **More** on **Tracks**. You can change the title, artist, album, album artist, track number, disc, year, genre and cover. For several songs, tick them and select **Edit metadata** in the bar at the bottom. A field that differs between the songs stays as it is unless you fill it in. You can edit up to 100 songs at once.

The dashboard only leaves a request. Within about 15 seconds, the monitor changes a copy of the file, checks that it sounds exactly the same, puts it in the place of the old one, and updates beets. It only writes the fields that you change. If the artist or album changes, it also removes hidden tags for the old one, such as the sort name and the MusicBrainz IDs, because players would keep showing the old name otherwise.

- **Playlists.** They keep the song. BeetList saves the ID of the playlist track in the file, so it still recognizes a song whose names no longer match.
- **Better copies.** BeetList remembers what you changed. A lossless upgrade or a replacement gets your fields too. The separate file that **Only for this song** creates keeps its own metadata.
- **Albums.** If a file doesn’t name an album artist, beets keeps the one it knows. A song on a compilation stays there when you correct its artist.
- **Find metadata** searches your streaming service for the song, with the title and artist in the window. You can change the words, or paste a Spotify or MusicBrainz link to the song. Results that fit come first, starting with those as long as your file. Selecting one fills in the fields. BeetList also saves the link to that result, unless you untick it. Each service has its own tick and can save one link. Nothing is saved before you select **Save**. It works for one song at a time, and also for imports. It doesn't change the genre.
  - Spotify is asked first. **Search MusicBrainz too** adds results from [MusicBrainz](https://musicbrainz.org), a free music database that is often busy. BeetList asks it by itself if Spotify can't answer.
  - BeetList sends only your words or the ID in your link. Each Spotify search counts as one request in the header, and a wait that Spotify asks for holds searches and playlist checks alike.
- **Use Spotify’s metadata**, named after the service of the playlist, fills in the title, artist, album, track, disc and year of a playlist track. Nothing is saved before you select **Save**.
- **Missing covers.** If the file has no cover, both buttons also fill in the album picture from Spotify. Your browser loads it from Spotify’s image server, and the file gets it when you select **Save**. A cover that is there stays. MusicBrainz results have no picture.
- **Restore earlier metadata** takes back the last change, with the cover, the links and the file name. BeetList keeps one earlier version for each song. If another file has the earlier name by now, the song keeps its present one.
- **Also rename the file** is off by default. It gives the file the name from the `paths` in your beets settings. Your playlists and lyrics files follow. Music players can treat a renamed file as a new one, and lose its play counts and ratings. On a disk that doesn’t tell upper and lower case apart, a name that differs only in that way stays as it is.

A song has to wait while a new file for it needs your review, while it is reported as incorrect, or while BeetList replaces or imports it. If a change fails, the song’s row says why, and your file stays as it was. If only the new file name fails, the metadata is saved and the file keeps its old name. The monitor needs write access to the library, which the [starter stack](../compose.starter.yaml) mounts read-only.

## Lyrics

BeetList looks for missing lyrics on [LRCLIB](https://lrclib.net), a free collection that needs no account. By default, it does this for the songs in playlists with **Sync enabled**, and saves them as a sidecar: a file beside the song with the same name, `.lrc` for synced lyrics and `.txt` for plain ones. Embedded lyrics are inside the audio file, together with its title and cover.

**Settings → Automation → Lyrics** has these choices. They require SQLite playlist settings.

| Save lyrics as | Sidecar | Embedded |
| --- | --- | --- |
| **Sidecar, and embedded if a download has them** (default) | Yes | What a download brings stays |
| **Sidecar only** | Yes | New downloads lose theirs. They become the sidecar if they are synced, or if LRCLIB has nothing better |
| **Embedded only** | No | Yes |
| **Sidecar and embedded** | Yes | Yes |
| **Don’t save lyrics** | No | New downloads lose theirs |

- **Look for missing lyrics on LRCLIB** can be turned off. **Also for songs that are in no playlist** extends it to the whole library, including songs that are only in **Library only** playlists.
- **Use plain lyrics if there are no synced ones** can be turned off if your player only shows synced lyrics.
- Lyrics that a song has already are never replaced or removed by a setting. Files that you import yourself keep theirs.
- With **Embedded only** or **Sidecar and embedded**, BeetList also adds lyrics to files that are in your library now. It changes a copy, checks that it sounds exactly the same, and puts it in the place of the old file. With both, BeetList copies the lyrics if a song has them in only one place. For the sidecar, it asks LRCLIB first.

**How songs are matched.** LRCLIB compares the title, the artist and the length, which can differ by up to two seconds. BeetList asks with the album first and then without it. After the names in your library, it tries those of the playlist, those you added under **Other names**, and those of MusicBrainz if the file has a MusicBrainz recording ID. A song without a match is tried again after a week, then after longer waits of up to 90 days, or as soon as its names change. Songs that LRCLIB lists as instrumental wait 90 days.

BeetList sends LRCLIB these names and the length, and its own name and public GitHub page. It waits between requests, and pauses when LRCLIB asks for it. The search runs beside syncs and downloads. The monitor saves the lyrics between its other work, so they can arrive a few minutes after a song.

**Lyrics of one song.** Select **File details → Lyrics** to read them. **Search** finds others with your own words, and **Use these lyrics** replaces the present ones. **Remove lyrics** deletes the sidecar and the embedded lyrics, and BeetList doesn't look for new ones by itself. Your choice stays when a better copy replaces the file. If another song in the folder has the same file name, both use the same sidecar, so BeetList doesn't replace or remove it. To read lyrics on the page, the dashboard needs [read-only access to your library](deployment.md#enable-dashboard-actions).

The lyrics plugin of beets isn't needed. During BeetList's imports, it saves lyrics only in the beets database and not in your files.

## Delete songs

On **Tracks**, songs under **Library → Not in a playlist** have **Delete file** in their **More** menu. For several songs, select them and use the bar at the bottom. BeetList removes the audio file, its own `.lrc` and `.txt` files, and the beets entry. The album entry goes with its last song.

With [trash automation](deployment.md#enable-dashboard-actions), deleted songs go to the `orphaned/` directory of the trash and appear under **Tracks → In the trash** as **Deleted by you**. They follow the deletion period for orphans in trash. Without it, songs can only be deleted permanently. Either way, the monitor needs write access to the library, which the [starter stack](../compose.starter.yaml) mounts read-only.

The dashboard only leaves a request. The monitor checks the playlists, also disabled ones, then replacements and reviews, and keeps a file that something still needs. A restart in the middle continues the deletion. To get a song back, [restore it](#restore-or-delete-files-in-the-trash).

## Orphans and retention

In **Settings → Automation → Orphans and trash**, choose what happens when a song is in no playlist any more:

| Choice | Result |
| --- | --- |
| **Keep it** | The song stays in the library and is listed under **Not in a playlist**. |
| **Move it to the trash after … days** | The default, with 14 days. The time starts when BeetList confirms that the song left its last playlist. |
| **Move it to the trash right away** | The song moves at the next check. |

The monitor moves songs only with [trash automation](deployment.md#enable-dashboard-actions). Disabling a playlist, importing unrelated audio, or losing a match leaves a file in place, and songs that you added yourself always stay.

A new choice doesn't move older songs without warning. Songs that were kept until now get the full number of days from the moment you save. If songs would move at the next check, the page asks first, and you can leave them in the library.

If you go back to an older version of BeetList, it doesn't know your choice or the songs you kept. As soon as you save a choice, keep, restore or import a song, BeetList also saves a grace period of 36,500 days for the older version, so that nothing moves there by itself until you change it. A song that you added to a playlist before its import had finished can be missing from the playlist file there. Its audio file stays in the library.

On **Tracks**, **Library → Leaving the library** lists the songs that were removed from their last playlist, with the day they move to the trash. Select **Keep in library** to keep a song without a playlist. If it later joins a playlist and is removed again, the setting applies again.

**In the trash** lists the files that left your library, with the reason, the size, and the day they are deleted. **Reason** narrows it down, and you can search and sort both lists. Files in the trash are in no other list, and only the filters for the file format, artist and album apply to them. Both lists appear once the monitor has saved a trash report. **Activity → View orphans and trash** opens the trash too.

### Restore or delete files in the trash

Select **Restore** or **Delete now** beside a file, or select several files and use the bar at the bottom.

- **An orphan or a song you deleted** goes back to its old place with its lyrics and metadata. It stays in the library without a playlist. BeetList checks the restored file before it removes the copy in the trash, and never overwrites a file that has the old name by now. If the library already has other lyrics under that name, those stay and the ones in the trash are deleted.
- **A FLAC that you converted to Opus** takes the place of its Opus file again, which is deleted. The song keeps what you changed in its metadata since. If you replaced the Opus file with another recording, or the library has a newer FLAC, the original goes to **Add music** instead, like the copies below.
- **Another copy that a file replaced** can't go straight back, because the newer file is in its place. BeetList puts a copy into [**Add music**](#import-your-own-music), where you compare both files and choose. The file you replace then goes to the trash. This needs the import folder.
- **Delete now** deletes the file for good after you confirm it.

A file has no buttons if BeetList has no record of it, or can't change that part of the trash. Songs that an older version of BeetList deleted come back without the mark for your own files.

### Permanent deletion

Under **Days before permanent deletion**, set a period for orphans and deleted songs, for replaced incorrect copies, and for superseded copies from upgrades, imports and conversions to Opus. Each group keeps its files until you set one. The time starts when the file moves to the trash. BeetList keeps an orphan that is back in the library or in a playlist, an archive with no history, and a superseded copy whose replacement is unavailable.

When an orphan expires, BeetList can also remove its exact standalone item and track attributes from the beets index. It keeps entries that point to restored files, belong to a beets album, or share an ambiguous path. If the beets database is temporarily unavailable, BeetList retries before it removes the archive's record.

### History and report

Playlist settings show how many songs of the playlist have a file, and how much space the files take. A file that several songs share counts once.

**Recent changes** in playlist settings shows the last ten downloads, upgrades, replacements, or orphan events for that playlist. When more events from the past 30 days are available, **View earlier changes** shows up to 40 more.

To inspect the report from an environment with the monitor’s configuration and mounts:

```bash
python app/orphan_status.py
python app/orphan_status.py --publish
```

The first command prints a preview. The second saves the read-only dashboard report. The report overlay also refreshes it during normal polling and while Spotify is paused. The separate `orphan_maintenance.py trash-expired` command can move eligible orphans and supports a one-time `--grace-days` override.

## Add your own songs to a playlist

You can put any song of your library at any place in BeetList’s version of a playlist, for example a song that the streaming service doesn’t have. The song appears in the M3U8 export. The playlist on the streaming service, its snapshot, and its track counts stay as they were.

1. On the **Tracks** page, tick **Library → Not in a playlist** or search for the song.
2. Open **More** beside it and select **Add to playlist**. To add several songs in a row, tick them first and use the bar at the bottom.
3. Choose the playlist, then the start, the end or the song that comes before yours, or type the number your song should have. The preview shows the new numbers.

You can also start from the playlist. Open **Compare with Spotify** in its pencil menu and select **Add songs**. Tick up to 100 songs on the **Tracks** page, then select **Choose their place**. They go into the playlist in the order you ticked them.

The monitor writes the new export within a few seconds, or after a download that is running.

A song you added follows the song before it:

- When songs are added or removed above it, it moves along with the song before it.
- When the song before it leaves the playlist, it goes after the nearest earlier song that is left.
- A song you placed at the start or the end stays there.

Numbers in the dashboard count songs without a file too, so they don’t change when BeetList finds the file. A player skips those songs, so its own numbers can be lower.

If the file of a song you added disappears, the export leaves it out and the bell shows a notice. The song returns to its place when the file is back. The monitor looks for such changes about every five minutes when it isn’t downloading. While a song is in a playlist, it isn’t an orphan. Removing it from the playlist leaves its file in the library. If the song also lost a streaming playlist earlier, your [setting for songs in no playlist](#orphans-and-retention) can apply once you remove it from the last playlist.

### Compare with Spotify

**Compare with Spotify** in a playlist’s pencil menu shows both versions beside each other. It uses the list from the last check, and **Check now** asks for a new one. The playlist card links to the same window when you have added songs. The window marks these differences. **Explain signs** explains them there too:

| Sign | Mark | Meaning |
| --- | --- | --- |
| + | **Added by you** | Only in BeetList’s version. Move or remove the song here. |
| – | **No file yet** | On the streaming service, but missing in your library or waiting for review. |
| ≠ | **Other version** | Your file holds another recording, for example a live version. Its recording code (ISRC) differs from the one on the streaming service, and so does the title, the artist, or the length by more than three seconds. What differs is underlined. The same recording from another release isn’t marked. |
| = | **Same file twice** | More than one song of the playlist uses this file. |

### Use the command line

Run the command in the monitor environment. It needs write access to the playlist settings, state, and exports, and read access to the beets database and media files.

```bash
python app/local_playlist_tracks.py add my-playlist 123 --after-position 7
python app/local_playlist_tracks.py list my-playlist
python app/local_playlist_tracks.py remove my-playlist ENTRY_ID
```

Use the beets item ID in place of `123`. `--after-position` counts the songs of the source playlist, including missing ones. Use 0 for the start, or omit it for the end.

Run `python app/local_playlist_tracks.py export my-playlist` to write the export again from saved data after a failure. The command doesn’t contact the streaming service.

## Import your own music

With an [import folder](deployment.md#add-an-import-folder), you can add music that you bought or ripped yourself. Copy songs, album folders or ZIP files into its `inbox/` directory. About a minute after the last file is copied, the import shows up on **Tracks → Add music**. Nothing goes into the library before you approve it.

BeetList imports FLAC, ALAC, MP3, AAC, Ogg Vorbis, Opus, WAV and AIFF. It refuses files with copy protection, damaged files, and whole CDs in one file with a cue sheet. An import can have up to 500 files and 10 GB, with 2 GB for one file. You can [change the sizes](deployment.md#add-an-import-folder). BeetList always leaves 5 GB of the disk free.

### Find a song

**Find a song** on **Tracks → Add music** gets a song that none of your playlists has. It needs the import folder and at least one [download source](downloads-and-review.md#choose-your-sources) that is turned on for missing tracks.

1. Enter the title and artist, or paste a link to the song on Spotify or MusicBrainz, and select **Find**. Songs that you have, that a playlist is missing, or that BeetList looks for already are marked.
2. Select **Download** beside the right result. **Search MusicBrainz too** adds results from there. If no result is right, open **Look for it with your own names** and enter a title and an artist.
3. **Looking for songs** shows which source is being asked. The first file that fits waits under **Waiting for you**. Listen to it, choose a place in a playlist if you want one, and add it to the library.

BeetList asks the sources that you chose for missing tracks, in the same order. If none has the song, it tries again after the same waiting times, until you select **Cancel**. **Try now** skips the wait, and **What the sources answered** says why each one had nothing.

- **Lossless providers** find a song by its Spotify ID, so they are only asked for results from Spotify. Soulseek and YTPTube are asked for all songs.
- **Names.** Title, artist, album, year and track number come from the result, not from the file. A file without a cover gets the album picture from Spotify.
- **Length.** Files with another length are refused. If the result or your own names have none, BeetList takes the length that most of the matching files share, and the import says that it couldn’t be checked.
- **Remove.** If you remove a file that BeetList found, the same one doesn’t come back. **Look for another** starts a new search.
- **For a playlist.** **Add songs → Find a song** in **Compare** looks for a song for that playlist. **Choose the place** on the import then opens the playlist.

A song outside your streaming playlists doesn’t get lossless upgrades later.

### Add a song from a link

If BeetList is [connected to YTPTube](deployment.md#connect-ytptube), the field **Find a song** also takes the link of one song on YouTube, SoundCloud or Bandcamp, and downloads it right away. If your installation allows [other web links](downloads-and-review.md#optional-yt-dlp-fallback), those work too. Playlists, albums and live streams don’t.

The monitor downloads the song, so you can close the page. **From links** shows how far it is. **Cancel** stops a download, and a failed one says why and offers **Try again**. A finished song waits under **Waiting for you**, like a file that you copied into the import folder.

- **Format.** BeetList keeps the format that the site gives, for example FLAC from Bandcamp or AAC from SoundCloud. Only WAV and AIFF become FLAC.
- **Names.** Title, artist, album, year and cover come from the page, as far as it has them. If it doesn’t name an artist, BeetList takes the artist from the title or the uploader and says so. Correct the names before you add the song.
- **For a playlist.** **Add songs → Find a song** in **Compare** takes a link for that playlist too.
- **The link.** It is saved in the file, and **File details** shows it under **Source**.

BeetList removes the download from YTPTube afterwards. YTPTube deletes the file only if `YTP_REMOVE_FILES` is `true` there. If YTPTube has an older finished entry for the same link, it drops that entry from its history, but its file stays.

### Upload in the browser

If [uploads are allowed](deployment.md#allow-uploads), you can drop songs, album folders or ZIP files on **Tracks → Add music**, or choose them there. Several songs that you upload together without a folder become one import. Other files are left out. BeetList drops dots at the start of file and folder names, and replaces characters that some disks can’t store. The names inside the files stay as they are.

Keep the page open until the upload has finished. After a lost connection it goes on by itself. If you reloaded or closed the page, choose the same files again within a day, and the upload goes on where it stopped.

If BeetList can’t take over a complete upload, for example because the disk is full, the row of the upload says why. BeetList keeps the files and tries again every minute until you select **Discard**.

You can also start from the place that needs a song:

- **More → Use my own file** beside a missing, incorrect or lossy track on **Tracks** uploads a file for that track. Its box is ticked when you decide about the import, also if the names differ.
- **Add songs → Upload a song file** in **Compare** uploads songs for that playlist. **Choose the place** on the import then opens the playlist.

**Edit metadata** on an import also changes the cover, with a JPEG or PNG image of up to 5 MB. BeetList saves it in the library copies.

### Decide about each song

| The page says | What you can do |
| --- | --- |
| **Use for the missing track** | Your file fills a track that a playlist is missing. BeetList ticks it when title, artist and length agree, or when the recording code (ISRC) is the same. Tick a less certain match yourself. **More → Match to another song** finds any other track of your playlists. |
| **You have this song already** | **Compare** plays both files and shows their quality. **Use my file** replaces the old file in every playlist and moves it to the trash, which needs [trash automation](deployment.md#enable-dashboard-actions). **Keep both** adds your file beside it, and playlists stay with the old one. **Skip this song** leaves yours out. |
| **Same song as … in your library** | The names are similar, but BeetList isn’t sure. Tick it if it’s the same song, and then choose as above. If the names differ more, **More → Match to another song** also finds library songs that no playlist uses. |
| **Your new file’s metadata is used** | With **Use my file**, the title, artist, album and cover come from your new file, and the page shows what would change. **Keep the library’s metadata** fills in the details of the old file, with its cover if uploads are allowed. Check them and select **Save**. |
| **This file has no title or artist yet** | **Enter names** suggests names from the file name. |

**Add to playlist** gives a song [its place in a playlist](#add-your-own-songs-to-a-playlist) before the import. The song joins the playlist as soon as its file is in the library.

BeetList works on copies. Names you enter and the track IDs it adds are saved in the library copy, and your own files stay as they are. beets chooses the file names with your `paths` settings, but doesn’t look up any tags.

If you add, change or rename files before the import, BeetList reads the folder again and asks for new decisions. Songs with the same file name or the same audio keep their places in playlists.

### If an import fails

A failed import is listed under **Needs your help** with the reason, and the **Logs** tab has the details. If BeetList hasn’t replaced a file yet, it takes back everything the import added to your library, and you can choose **Try again** or **Cancel import**. Once it has started to replace files, it can only go on with **Try again**.

While an import runs, your library has a hidden folder whose name starts with `.beetlist-import-`. BeetList puts the files there first and removes the folder afterwards. After a restart it does that before it starts the import again.

### Choose what happens to the files

Set the defaults in **Settings → Automation → Your own music**. Each import can differ.

| Setting | Options |
| --- | --- |
| **WAV and AIFF files** | Keep them, or convert them to FLAC. The FLAC sounds the same and takes less space. |
| **Originals after the import** | Keep them in the `imported/` directory, or delete them. **Delete originals** on the page removes everything that was kept. Originals stay if you left out a song, or if a ZIP file holds something besides music and pictures. A song [from a link](#add-a-song-from-a-link) has no original of yours, so BeetList deletes the download once the song is in the library. |
| **Lossy files** | Keep them, or let BeetList look for [lossless upgrades](downloads-and-review.md). It finds them by the Spotify track, so this only works for songs that stand for a track in a Spotify playlist. |

Imported files never become orphans, also when no playlist uses them. BeetList replaces one only if you ask for a better copy or allowed lossless upgrades during the import. To change that later, select [**Look for a better copy** or **This copy is fine**](downloads-and-review.md#decide-for-each-lossy-file) on **Tracks**. To remove a song, use [**Delete file**](#delete-songs).
