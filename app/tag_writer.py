import logging
from pathlib import Path

from mutagen import File as MutagenFile

import lyrics
import lyrics_settings


LOG = logging.getLogger(__name__)


def _first_artist(track: dict) -> str:
    artists = track.get("artists", [])
    return artists[0] if artists else ""


def _all_artists(track: dict) -> str:
    return ", ".join(track.get("artists", []))


def write_track_metadata(file_path: str | Path, track: dict) -> None:
    path = Path(file_path)
    try:
        settings = lyrics_settings.load_settings()
    except OSError:
        LOG.warning("Could not read the lyrics settings, so %s keeps its lyrics", path.name)
    else:
        lyrics.fit_download(path, track.get("spotify_track_id", "") or "", settings)
    mf = MutagenFile(path, easy=False)
    if mf is None:
        raise ValueError(f"Unsupported audio file: {path}")

    title = track.get("title", "")
    artist = _all_artists(track)
    album = track.get("album", "")
    albumartist = _first_artist(track)
    date = track.get("date", "") or track.get("year", "")
    track_number = str(track.get("track_number", "") or "")
    disc_number = str(track.get("disc_number", "") or "")
    isrc = track.get("isrc", "") or ""
    spotify_track_id = track.get("spotify_track_id", "") or ""
    spotify_url = f"https://open.spotify.com/track/{spotify_track_id}" if spotify_track_id else ""

    tags = mf.tags
    if tags is None:
        mf.add_tags()
        tags = mf.tags

    suffix = path.suffix.lower()

    if suffix == ".mp3":
        from mutagen.id3 import (
            ID3,
            ID3NoHeaderError,
            TIT2,
            TPE1,
            TALB,
            TPE2,
            TDRC,
            TRCK,
            TPOS,
            TXXX,
            COMM,
            TSRC,
            WXXX,
        )

        try:
            id3 = ID3(path)
        except ID3NoHeaderError:
            id3 = ID3()

        id3.delall("TIT2")
        id3.delall("TPE1")
        id3.delall("TALB")
        id3.delall("TPE2")
        id3.delall("TDRC")
        id3.delall("TRCK")
        id3.delall("TPOS")
        id3.delall("TSRC")
        id3.delall("WXXX")
        id3.delall("TXXX")
        id3.delall("COMM")

        if title:
            id3.add(TIT2(encoding=3, text=title))
        if artist:
            id3.add(TPE1(encoding=3, text=[artist]))
        if album:
            id3.add(TALB(encoding=3, text=album))
        if albumartist:
            id3.add(TPE2(encoding=3, text=[albumartist]))
        if date:
            id3.add(TDRC(encoding=3, text=[date]))
        if track_number:
            id3.add(TRCK(encoding=3, text=[track_number]))
        if disc_number:
            id3.add(TPOS(encoding=3, text=[disc_number]))
        if isrc:
            id3.add(TSRC(encoding=3, text=[isrc]))
        if spotify_url:
            id3.add(WXXX(encoding=3, desc="Spotify", url=spotify_url))
        if spotify_track_id:
            id3.add(TXXX(encoding=3, desc="SPOTIFY_TRACK_ID", text=[spotify_track_id]))
        id3.add(COMM(encoding=3, lang="eng", desc="music-sync", text=["Tagged by music-sync"]))

        id3.save(path)

    elif suffix == ".flac":
        tags["TITLE"] = [title] if title else []
        tags["ARTIST"] = [artist] if artist else []
        tags["ALBUM"] = [album] if album else []
        tags["ALBUMARTIST"] = [albumartist] if albumartist else []
        tags["DATE"] = [date] if date else []
        tags["TRACKNUMBER"] = [track_number] if track_number else []
        tags["DISCNUMBER"] = [disc_number] if disc_number else []
        if isrc:
            tags["ISRC"] = [isrc]
        if spotify_track_id:
            tags["SPOTIFY_TRACK_ID"] = [spotify_track_id]
        if spotify_url:
            tags["URL"] = [spotify_url]
        mf.save()

    else:
        # Best-effort generic tags for formats mutagen supports
        try:
            tags["title"] = title
            tags["artist"] = artist
            tags["album"] = album
            tags["albumartist"] = albumartist
            if date:
                tags["date"] = date
            if track_number:
                tags["tracknumber"] = track_number
            if disc_number:
                tags["discnumber"] = disc_number
            if isrc:
                tags["isrc"] = isrc
            if spotify_track_id:
                tags["spotify_track_id"] = spotify_track_id
            if spotify_url:
                tags["url"] = spotify_url
            mf.save()
        except Exception as exc:
            raise ValueError(f"Could not write tags for {path}: {exc}")
