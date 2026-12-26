"""Work out the names of a song from the page it is on, and write them into the downloaded file."""

import re
import unicodedata
from pathlib import Path

from mediafile import Image, ImageType, MediaFile

from own_music_prepare import NO_NAME
from track_ids import write_link


LONGEST = 500
DASH = re.compile(r"\s+[-–—]\s+")
NUMBER = re.compile(r"\d{1,3}\.?")
# Channels that YouTube or a label made for an artist.
CHANNEL = re.compile(r"\s+-\s+Topic$|(?<=\w)VEVO$")
BRACKET = re.compile(r"\s*[(\[]([^()\[\]]*)[)\]]\s*$")
# A bracket with only these words, and at least one of the first group, describes the video and not the song.
VIDEO_WORDS = {"video", "audio", "clip", "visualizer", "visualiser", "lyric", "lyrics", "hd", "hq", "uhd", "4k", "mv", "m/v", "download", "dl"}
OTHER_WORDS = {"official", "music", "full", "with", "free", "remaster", "remastered", "and", "&", "+"}
# Some uploads are named after the file.
FILE_ENDING = re.compile(r"(?<=\S)(?<!\s[-–—])\.(?:mp3|m4a|aac|ogg|opus|flac|wav|aiff?|wma)$", re.IGNORECASE)
NOT_IN_NAMES = re.compile(r'[/\\:*?"<>|]')
LONGEST_NAME = 180


def text(value: object) -> str:
    if not isinstance(value, str):
        return ""
    return " ".join("".join(" " if unicodedata.category(letter) in NO_NAME else letter for letter in value).split())[:LONGEST].strip()


def names(value: object) -> str:
    return text(", ".join(filter(None, map(text, value)))) if isinstance(value, list) else ""


def without_video_notes(title: str) -> str:
    title = FILE_ENDING.sub("", title)
    while match := BRACKET.search(title):
        words, rest = set(match[1].casefold().split()), title[:match.start()].strip()
        if not words & VIDEO_WORDS or words - VIDEO_WORDS - OTHER_WORDS or not rest or rest[-1] in "-–—":
            return title
        title = FILE_ENDING.sub("", rest)
    return title


def split_title(title: str, uploader: str) -> tuple[str, str]:
    """Return the title and the artist of a name such as “Artist - Title”. The artist can be missing."""
    parts = list(DASH.finditer(title))
    if parts and NUMBER.fullmatch(title[:parts[0].start()]):
        title = title[parts[0].end():]
        parts = list(DASH.finditer(title))
    if not parts:
        return title, ""
    first, last = title[:parts[0].start()], title[parts[-1].end():]
    if uploader and last.casefold() == uploader.casefold() != first.casefold():
        return title[:parts[-1].start()], last
    return title[parts[0].end():], first


def from_page(page: dict) -> dict:
    """Return the details of a song, and where the artist comes from: the page, the title or the uploader."""
    artist, album = names(page.get("artists")) or text(page.get("artist")), text(page.get("album"))
    title, source = text(page.get("track")) or text(page.get("title")), "page"
    if artist:
        start = DASH.search(title)
        if start and title[:start.start()].casefold() == artist.casefold():
            title = title[start.end():]
    else:
        uploader = CHANNEL.sub("", text(page.get("uploader")) or text(page.get("channel")))
        title, artist = split_title(without_video_notes(title), uploader)
        source = "title"
        if not artist:
            artist, source = uploader, "uploader" if uploader else None
    year, date, track = page.get("release_year"), page.get("release_date"), page.get("track_number")
    if type(year) is not int and isinstance(date, str) and re.fullmatch(r"\d{8}", date):
        year = int(date[:4])
    genres = page.get("genres")
    return {"title": title, "artist": artist, "album": album, "albumartist": (names(page.get("album_artists")) or text(page.get("album_artist"))) if album else "",
            "track": track if album and type(track) is int and 0 < track <= 9999 else None, "year": year if type(year) is int and 0 < year <= 9999 else None,
            "genre": text(page.get("genre")) or (text(genres[0]) if isinstance(genres, list) and genres else ""), "artist_from": source}


def file_name(details: dict, suffix: str) -> str:
    """Return a name for the import folder that works on every disk."""
    name = " - ".join(filter(None, (details["artist"], details["title"])))
    name = NOT_IN_NAMES.sub("_", name).encode()[:LONGEST_NAME].decode(errors="ignore").strip(" .")
    return (name or "Song") + suffix


def write_tags(path: Path, details: dict, link: str) -> None:
    """Replace all tags. The ones from the download include the day of the upload and long descriptions."""
    audio = MediaFile(path)
    pictures = sorted((image for image in audio.images or () if image.data), key=lambda image: image.type != ImageType.front)
    audio.delete()
    audio = MediaFile(path)
    audio.update({name: details[name] for name in ("title", "artist", "album", "albumartist", "track", "year", "genre") if details[name]})
    audio.images = [Image(image.data, type=ImageType.front) for image in pictures[:1]]
    audio.save()
    write_link(path, link)
