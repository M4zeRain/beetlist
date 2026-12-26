"""Read and write the names and numbers in audio files, in every format that beets knows."""

from pathlib import Path

from mediafile import MediaFile

from soulseek_match import words


TEXT_FIELDS = ("title", "artist", "album", "albumartist", "genre")
NUMBER_FIELDS = ("track", "disc", "year")
FIELDS = (*TEXT_FIELDS, *NUMBER_FIELDS)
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
# How beets keeps several values in one column.
SEPARATOR = "\\␀"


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
    # Without a year, the file loses the whole date.
    return {name: getattr(audio, name) or None for name in names + (["month", "day"] if "year" in names else [])}


def library_values(path: Path, names) -> dict:
    """Return tags as beets saves them."""
    audio, found = MediaFile(path), {}
    for name in names:
        value = getattr(audio, name)
        if isinstance(value, list):
            value = SEPARATOR.join(value)
        found[name] = value or (0 if name in (*NUMBER_FIELDS, "month", "day") else "")
    return found
