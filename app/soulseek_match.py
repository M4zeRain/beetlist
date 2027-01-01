"""Choose a lossless file for a track from Soulseek search results."""

import hashlib
import re
import unicodedata
from collections import Counter

from audio_formats import AUDIO_EXTS
from spotiflac_download import duration_matches


MAX_PICKS = 3
# How far the listed length may be off for a file that somebody will review, in seconds.
REVIEWED_TOLERANCE = 5.0
# Files that are this close are the same recording, in seconds.
SAME_LENGTH = 3
# Artwork and tags come on top of the audio, which is never larger than uncompressed samples.
EXTRA_BYTES = 20_000_000
VERSIONS = {"extended", "remix", "cover", "instrumental", "live", "slowed", "nightcore", "karaoke", "reprise",
            "sped", "edit", "demo", "acoustic", "mix", "remixes", "tribute"}
VINYL = re.compile(r"\b(vinyl|vinylrip|needle ?drop|lp ?rip|lp|turntable|45 ?rpm|33 ?rpm|7 ?inch|12 ?inch)\b")
# These words in the folder name mean that the whole album is another version.
ALBUM_VERSIONS = {"live", "remixes", "karaoke", "tribute", "instrumental", "instrumentals", "acoustic", "demos", "nightcore"}
DISC = re.compile(r"(cd|dis[ck])? ?\d{1,2}")
EXTRA_WORDS = {"feat", "ft", "featuring", "with", "and", "remaster", "remastered", "explicit", "flac", "album", "version"}
REMASTER_YEAR = re.compile(r"\b(?:\d{4} (?=remaster(?:ed)?\b)|(?<=remaster )\d{4}\b|(?<=remastered )\d{4}\b)")
OTHER_AUDIO = AUDIO_EXTS | {".ape", ".m4b", ".mpc", ".wma", ".wv"}
NOTES = re.compile(r"\s*[(\[].*?[)\]]")
NAME_PARTS = re.compile(r"\s+[-–—]\s+|_-_")
SIDE = re.compile(r"([a-d]\d{1,2})(?=[\s._-])", re.IGNORECASE)


def words(value: str | None) -> str:
    base, kept = "", []
    for char in unicodedata.normalize("NFKD", value or "").casefold():
        # Drop accents from Latin letters only. In Japanese and Cyrillic the marks make a different letter.
        if not unicodedata.combining(char):
            base = char
        elif "LATIN" in unicodedata.name(base or " ", ""):
            continue
        kept.append(char)
    text = unicodedata.normalize("NFC", "".join(kept)).replace("&", " and ")
    return re.sub(r"[\W_]+", " ", re.sub(r"['’`]", "", text)).strip()


def core_title(title: str) -> str:
    """Drop remaster notes and featured artists, but keep words that name a version."""
    short = re.sub(r"\s*[(\[](?:feat|ft|with)\b[^)\]]*[)\]]", "", title, flags=re.IGNORECASE)
    short = re.sub(r"\s*[(\[][^)\]]*\bremaster(?:ed)?\b[^)\]]*[)\]]", "", short, flags=re.IGNORECASE)
    return re.sub(r"\s+-\s+[^-]*\bremaster(?:ed)?\b.*$", "", short, flags=re.IGNORECASE).strip() or title


def names(track: dict) -> tuple[str, str]:
    artists = track.get("artists") or [""]
    return words(artists[0]), words(core_title(track.get("title") or ""))


def without_and(name: str) -> str:
    """Leave out "and" between other words, because some people write "&" and some leave it out."""
    parts = name.split()
    return " ".join([*parts[:1], *(part for part in parts[1:-1] if part != "and"), *parts[1:][-1:]])


def search_text(track: dict) -> str:
    """Return the words to search for. A search by title or album leaves out the artist, but the files still have to name them."""
    artist, title = names(track)
    if not artist or not title:
        return ""
    by = track.get("by")
    if by and not any(len(word) > 1 for word in title.split()):
        # Soulseek programs ignore single letters, so nothing would be left to search for.
        return ""
    return " ".join([*([] if by else [without_and(artist)]), without_and(title), *track.get("versions", []),
                     *([album_to_search(track)] if by == "album" else [])]).strip()


def album_to_search(track: dict) -> str:
    """Return the album's name without notes, or nothing if it names the artist or adds no word to the title."""
    artist, title = names(track)
    album = words(NOTES.sub("", track.get("album") or ""))
    return "" if contains_name(album, artist) or set(album.split()) <= set(title.split()) else without_and(album)


def naming_artist(responses: list[dict], track: dict) -> int:
    """Count the people whose files name the artist, spelled so that a search with the artist would find them."""
    artist, found = names(track)[0], 0
    searched = set(without_and(artist).split())
    for response in responses:
        try:
            # Other programs split words at an apostrophe.
            paths = [words(re.sub("['’`]", " ", file["filename"])) for file in response.get("files") or []]
            found += any(searched <= set(path.split()) and contains_name(path, artist) for path in paths)
        except (AttributeError, KeyError, TypeError):
            continue
    return found


def without(parts: list[str], name: str) -> list[str] | None:
    """Take a name out once. It must be whole words, wherever the spaces are and with or without "and" between them."""
    wanted = without_and(name).replace(" ", "")
    for start in range(len(parts)):
        joined = {""}
        for end, part in enumerate(parts[start:], start + 1):
            # An "and" can be left out, or start the next word, as in "Tom & Andy".
            joined = {text + part for text in joined if wanted.startswith(text + part)} | (joined - {""} if part == "and" else set())
            if wanted in joined:
                return parts[:start] + parts[end:]
            if not joined:
                break
    return None


def contains_name(text: str, name: str) -> bool:
    return without(text.split(), name) is not None


def own_words(track: dict) -> set[str]:
    return {*words(" ".join([track["title"], *track["artists"], track.get("album") or ""])).split(), *track.get("versions", [])}


def other_words(name: str, track: dict) -> list[str] | None:
    """Return the words beside the title, artists and album, or None without the title."""
    title, rest, found = names(track)[1], words(name).split(), False
    known = [title, *(words(value) for value in (*track["artists"], track.get("album")))]
    # Longer names go first, so "One Republic" doesn't count as the title "One".
    for phrase in sorted(filter(None, known), key=len, reverse=True):
        shorter = without(rest, phrase)
        if shorter is not None:
            rest, found = shorter, found or phrase == title
    return rest if found else None


def album_folder(path: str, album: str = "") -> str:
    """Return the closest folder that isn't just a disc number, unless that number is the album's name."""
    return next((part for part in map(words, reversed(path.split("/")[:-1])) if part and part == album or not DISC.fullmatch(part)), "")


def album_words(text: str, artist: str) -> list[str]:
    """Leave out the artist, and numbers and notes around the album's name."""
    parts = words(text).split()
    shorter = without(parts, artist) if artist else None
    parts = parts if shorter is None else shorter
    while parts and (parts[0].isdigit() or parts[0] in EXTRA_WORDS):
        parts = parts[1:]
    while parts and (parts[-1].isdigit() or parts[-1] in EXTRA_WORDS):
        parts = parts[:-1]
    return parts


def without_album(path: str, name: str, track: dict) -> str:
    """Leave out the album before the title, as in "Artist - Album - 03 - Title". It can be another one than the playlist's."""
    artist = names(track)[0]
    folder = album_words(album_folder(path), artist)
    *parts, last = NAME_PARTS.split(name)
    kept = []
    for part in parts:
        found = album_words(NOTES.sub("", part), artist)
        # The folder's name often goes on with an edition or a format.
        if not found or folder[:len(found)] != found:
            kept.append(part)
    return " - ".join([*kept, last])


def is_right_album(path: str, name: str, track: dict) -> bool:
    artist, title = names(track)
    album = words(NOTES.sub("", track.get("album") or ""))
    if not album:
        return False
    folder = album_folder(path, album)
    if album in (folder, " ".join(album_words(folder, ""))):
        # In a self-titled album's folder, the artist has to be named once more to tell it from the artist's folder.
        others = without(words(path.rpartition("/")[0]).split(), album)
        if album != artist or others is not None and without(others, artist) is not None:
            return True
    rest = words(name).split()
    while len(rest) > 1 and DISC.fullmatch(rest[0]):
        rest = rest[1:]
    # The title can contain the album's name, so it doesn't count.
    for parts in (folder.split(), without(rest, title) or []):
        # The artist's name can contain the album's name too, as in a self-titled album.
        shorter = without(parts, artist) if contains_name(artist, album) else None
        parts = parts if shorter is None else shorter
        if without(parts, album) is not None:
            return True
    return False


def is_exact(name: str, track: dict) -> bool:
    title, own = names(track)[1], own_words(track) | EXTRA_WORDS
    rest = other_words(name, track)
    # A translation or transcription often follows a title in another script.
    return rest is not None and all(
        word in own or DISC.fullmatch(word) or word.isdigit() or (word.isascii() and not title.isascii()) for word in rest)


def has_exact_name(filename: str, track: dict) -> bool:
    """Return whether the file's name has nothing beside the track's own words."""
    path = filename.replace("\\", "/")
    return is_exact(without_album(path, path.rsplit("/", 1)[-1].rpartition(".")[0], track), track)


def is_plain(text: str, track: dict) -> bool:
    """Return whether a title names this version of the track for sure, so that nobody has to look at the file."""
    title, own = names(track)[1], (own_words(track) - VERSIONS) | EXTRA_WORDS
    rest, parts = other_words(text, track), REMASTER_YEAR.sub(" ", words(text)).split()
    starts = [start for start in range(len(parts)) if without(parts[start:], title) is not None]
    if rest is None or not starts:
        return False
    # A number before the title is the track's place on the album. After it, it can be another part or take.
    after = without(parts[starts[-1]:], title)
    return (all(word in own or DISC.fullmatch(word) or word.isdigit() for word in rest)
            and all(word in own or not (word.isdigit() or DISC.fullmatch(word)) for word in after))


def has_plain_name(filename: str, track: dict) -> bool:
    path = filename.replace("\\", "/")
    return is_plain(without_album(path, path.rsplit("/", 1)[-1].rpartition(".")[0], track), track)


def source_key(username: str, filename: str) -> str:
    return "slskd:" + hashlib.sha256(f"{username}\0{filename}".encode()).hexdigest()


def original_name(filename: str, username: str = "") -> str:
    """Return the last folder and the file name, which often show the edition, but nothing about the peer."""
    path = "".join(char for char in filename.replace("\\", "/") if char.isprintable())
    *folders, name = (part.strip() for part in path.split("/"))
    folder = folders[-1] if folders else ""
    if folder.startswith("@@"):
        folder = ""
    peer = username.casefold()
    return " / ".join(part for part in (folder, name) if part and not (peer and peer in part.casefold()))[:300]


def shared_length(lengths: list[float]) -> float | None:
    """Return the length that most files have, for a song whose length nobody knows."""
    groups = [sorted(other for other in lengths if abs(other - length) <= SAME_LENGTH) for length in lengths]
    group = max(groups, key=len, default=None)
    return group and group[len(group) // 2]


def judge(file: dict, track: dict, *, tolerance: float = 3.0) -> str:
    """Return "cd", "high" or "hires" for a matching file, or why it is unsuitable. Without a length, any fits."""
    path = file["filename"].replace("\\", "/")
    base = path.rsplit("/", 1)[-1]
    name, _, extension = base.rpartition(".")
    if extension.casefold() != "flac":
        return "not FLAC"
    artist, title = names(track)
    path_words, rest = words(path), other_words(name, track) if title else None
    if rest is None or " " not in title and (track.get("versions") or set(rest).isdisjoint(VERSIONS)) and not is_exact(without_album(path, name, track), track):
        return "different title"
    if not artist or not contains_name(path_words, artist):
        return "different artist"
    own = own_words(track)
    folder = album_folder(path)
    # An added title can leave out that the track is a remix or a live recording. The file still has to say it.
    required = set(track.get("versions", []))
    if not required <= set(words(name).split()) or set(rest) & VERSIONS - required or (set(folder.split()) - own) & ALBUM_VERSIONS:
        return "different version"
    side = SIDE.match(base)
    if side and side[1].casefold() not in own or any(
        not set(marker[1].split()) <= own for marker in VINYL.finditer(path_words)
    ):
        return "vinyl"
    length, rate, depth, size = (file.get(key) for key in ("length", "sampleRate", "bitDepth", "size"))
    expected = track["duration_ms"]
    if not length or expected and not duration_matches(expected / 1000, length, minimum_seconds=tolerance):
        return "different length"
    if not rate or not depth:
        return "unknown quality"
    if not size or not 0 < size <= length * rate * depth / 8 * 2 + EXTRA_BYTES:
        return "unusual size"
    return quality(rate, depth)


def quality(rate: int, depth: int) -> str:
    if (rate, depth) == (44100, 16):
        return "cd"
    return "high" if rate in (44100, 48000) and depth in (16, 24) else "hires"


def fitting_lengths(responses: list[dict], track: dict) -> list[float]:
    lengths = []
    for response in responses:
        for file in (response.get("files") or [] if isinstance(response, dict) else ()):
            try:
                if judge(file, track) in ("cd", "high"):
                    lengths.append(file["length"])
            except (AttributeError, KeyError, TypeError):
                continue
    return lengths


def choose(responses: list[dict], track: dict, refused: set[str], *, other_lengths: bool = False) -> tuple[list[dict], dict[str, int]]:
    """Return the best file of up to three peers, and how many files were passed over for each reason.

    With other lengths, files that are a little too short or too long come after all others.
    If the track has no length, it is the one that most fitting files have.
    """
    found, reasons = [], Counter()
    if not track["duration_ms"]:
        track = {**track, "duration_ms": (shared_length(fitting_lengths(responses, track)) or 0) * 1000 or None}
    for response in responses:
        try:
            username = response["username"]
            rank = (bool(response.get("hasFreeUploadSlot")), -(response.get("queueLength") or 0), response.get("uploadSpeed") or 0)
            files = response.get("files") or []
        except (AttributeError, KeyError, TypeError):
            continue
        for file in files if isinstance(username, str) and username else ():
            try:
                result = judge(file, track, **({"tolerance": REVIEWED_TOLERANCE} if other_lengths else {}))
            except (AttributeError, KeyError, TypeError):
                continue
            if result not in ("cd", "high"):
                # Lyrics, covers and torrent parts say nothing about whether someone has the track.
                if file["filename"].casefold().endswith(tuple(OTHER_AUDIO)):
                    reasons[result] += 1
            elif source_key(username, file["filename"]) in refused:
                reasons["refused before"] += 1
            else:
                pick = {"username": username, "filename": file["filename"], "size": file["size"], "quality": result,
                        "key": source_key(username, file["filename"])}
                path = file["filename"].replace("\\", "/")
                name = path.rsplit("/", 1)[-1].rpartition(".")[0]
                right_length = not track["duration_ms"] or duration_matches(track["duration_ms"] / 1000, file["length"])
                found.append(((right_length, has_exact_name(path, track), is_right_album(path, name, track), result == "cd", *rank), pick))
    picks = {}
    for _, pick in sorted(found, key=lambda row: row[0], reverse=True):
        picks.setdefault(pick["username"], pick)
    return list(picks.values())[:MAX_PICKS], dict(reasons)
