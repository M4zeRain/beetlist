"""Read and write the names and numbers in audio files, in every format that beets knows."""

import unicodedata
from pathlib import Path

from mediafile import Image, ImageType, MediaFile

from library_artwork import ARTWORK_SOURCE, is_primary_artwork, set_artwork_source
from soulseek_match import words


TEXT_FIELDS = ("title", "artist", "album", "albumartist", "genre")
NUMBER_FIELDS = ("track", "disc", "year")
FIELDS = (*TEXT_FIELDS, *NUMBER_FIELDS)
# Control characters, line and paragraph separators, and halves of characters.
NO_NAME = {"Cc", "Zl", "Zp", "Cs"}
# Players prefer these to the visible name, so an old one would hide a change.
OTHER_SPELLINGS = {
    "artist": ("artists", "artist_sort", "artists_sort", "artist_credit", "artists_credit"),
    "albumartist": ("albumartists", "albumartist_sort", "albumartists_sort", "albumartist_credit", "albumartists_credit"),
}
# These stand for one artist or album, however it is spelled.
IDENTIFIERS = {
    "artist": ("mb_artistid", "mb_artistids"),
    "albumartist": ("mb_albumartistid", "mb_albumartistids"),
    "album": ("mb_albumid", "mb_releasegroupid", "mb_releasetrackid"),
}
# Without the first number, a file can lose the others too.
GO_ALONG = {"year": ("month", "day"), "track": ("tracktotal",), "disc": ("disctotal",)}
# How beets keeps several values in one column.
SEPARATOR = "\\␀"


def valid_tags(tags: object) -> dict:
    if not isinstance(tags, dict):
        raise ValueError("Invalid tags.")
    found = {}
    for name in TEXT_FIELDS:
        if name in tags:
            if not isinstance(tags[name], str) or len(tags[name]) > 500 or any(unicodedata.category(letter) in NO_NAME for letter in tags[name]):
                raise ValueError("A name has characters that can't be saved.")
            found[name] = tags[name].strip()
    for name in NUMBER_FIELDS:
        if tags.get(name) is not None:
            if type(tags[name]) is not int or not 0 <= tags[name] <= 9999:
                raise ValueError("A number is too large.")
            found[name] = tags[name] or None
    return found


def tags_to_write(audio: MediaFile, changes: dict) -> dict:
    """Return the tags for some new values, without what would contradict them."""
    tags = {}
    for name, value in changes.items():
        before = getattr(audio, name) or None
        if (value or None) == before:
            continue
        tags["genres" if name == "genre" else name] = [value] if name == "genre" and value else value
        tags.update(dict.fromkeys(OTHER_SPELLINGS.get(name, ())))
        if name in IDENTIFIERS and words(value or "") != words(before or ""):
            tags.update(dict.fromkeys(IDENTIFIERS[name]))
    return tags


def write_tags(path: Path, tags: dict) -> None:
    """Set these tags. An empty value removes the tag."""
    audio = MediaFile(path)
    for name, value in tags.items():
        if value:
            setattr(audio, name, value)
        else:
            delattr(audio, name)
    audio.save()


def edit_tags(path: Path, changes: dict) -> None:
    write_tags(path, tags_to_write(MediaFile(path), changes))


def earlier_tags(path: Path, changes: dict) -> dict:
    """Return what `write_tags` needs to take these changes back."""
    audio = MediaFile(path)
    names = list(tags_to_write(audio, changes))
    return {name: getattr(audio, name) or None for name in names + [other for name in names for other in GO_ALONG.get(name, ())]}


def library_values(path: Path, names) -> dict:
    """Return tags as beets saves them."""
    audio, found = MediaFile(path), {}
    for name in names:
        value = getattr(audio, name)
        if isinstance(value, list):
            value = SEPARATOR.join(value)
        found[name] = value or (0 if name in NUMBER_FIELDS or any(name in others for others in GO_ALONG.values()) else "")
    return found


def front_image(images: list[Image]) -> Image | None:
    images = [image for image in images if image.data and is_primary_artwork(image)]
    return min(images, key=lambda image: image.type != ImageType.front, default=None)


def front_cover(path: Path) -> bytes | None:
    front = front_image(MediaFile(path).images or [])
    return front and front.data


def embed_cover(path: Path, data: bytes | None, source: str | None = "user") -> None:
    """Replace the front cover, or remove it, and keep the other pictures."""
    audio = MediaFile(path)
    images = list(audio.images or [])
    front, new = front_image(images), [Image(data, type=ImageType.front)] if data else []
    place = next((number for number, image in enumerate(images) if image is front), 0)
    images[place:place + (front is not None)] = new
    audio.images = images
    if source:
        set_artwork_source(audio, source)
    elif ARTWORK_SOURCE in audio.mgfile:
        del audio.mgfile[ARTWORK_SOURCE]
    audio.save()


def cover_source(path: Path) -> str | None:
    """Return the note about where a cover came from. Automatic covers can be replaced by better ones."""
    value = MediaFile(path).mgfile.get(ARTWORK_SOURCE)
    return value[0] if isinstance(value, list) and value and isinstance(value[0], str) else None
