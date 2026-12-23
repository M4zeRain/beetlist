"""Choose a lossless file for a track from Soulseek search results."""

import hashlib
import re
import unicodedata

from spotiflac_download import duration_matches


MAX_PICKS = 3
# Artwork and tags come on top of the audio, which is never larger than uncompressed samples.
EXTRA_BYTES = 20_000_000
VERSIONS = {"extended", "remix", "cover", "instrumental", "live", "slowed", "nightcore", "karaoke", "reprise",
            "sped", "edit", "demo", "acoustic", "mix", "remixes", "tribute"}
VINYL = re.compile(r"\b(vinyl|vinylrip|needle ?drop|lp ?rip|lp|turntable|45 ?rpm|33 ?rpm|7 ?inch|12 ?inch)\b")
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
    text = unicodedata.normalize("NFC", "".join(kept))
    return re.sub(r"[\W_]+", " ", re.sub(r"['’`]", "", text)).strip()


def core_title(title: str) -> str:
    """Drop remaster notes and featured artists, but keep words that name a version."""
    short = re.sub(r"\s*[(\[](?:feat|ft|with)\b[^)\]]*[)\]]", "", title, flags=re.IGNORECASE)
    short = re.sub(r"\s*[(\[][^)\]]*\bremaster(?:ed)?\b[^)\]]*[)\]]", "", short, flags=re.IGNORECASE)
    return re.sub(r"\s+-\s+[^-]*\bremaster(?:ed)?\b.*$", "", short, flags=re.IGNORECASE).strip() or title


def names(track: dict) -> tuple[str, str]:
    artists = track.get("artists") or [""]
    return words(artists[0]), words(core_title(track.get("title") or ""))


def search_text(track: dict) -> str:
    artist, title = names(track)
    return f"{artist} {title}" if artist and title else ""


def contains_name(text: str, name: str) -> bool:
    """Match whole words, wherever the spaces are."""
    wanted, parts = name.replace(" ", ""), text.split()
    for start in range(len(parts)):
        joined = ""
        for part in parts[start:]:
            joined += part
            if joined == wanted:
                return True
            if not wanted.startswith(joined):
                break
    return False


def source_key(username: str, filename: str) -> str:
    return "slskd:" + hashlib.sha256(f"{username}\0{filename}".encode()).hexdigest()


def judge(file: dict, track: dict) -> str:
    """Return "cd", "high" or "hires" for a matching file, or why it is unsuitable."""
    path = file["filename"].replace("\\", "/")
    base = path.rsplit("/", 1)[-1]
    name, _, extension = base.rpartition(".")
    if extension.casefold() != "flac":
        return "not FLAC"
    artist, title = names(track)
    path_words, name_words = words(path), words(name)
    if not title or not contains_name(name_words, title):
        return "different title"
    if not artist or not contains_name(path_words, artist):
        return "different artist"
    own = set(words(" ".join([track["title"], *track["artists"], track.get("album") or ""])).split())
    if (set(name_words.split()) - own) & VERSIONS:
        return "different version"
    side = SIDE.match(base)
    if side and side[1].casefold() not in own or any(
        not set(marker[1].split()) <= own for marker in VINYL.finditer(path_words)
    ):
        return "vinyl"
    length, rate, depth, size = (file.get(key) for key in ("length", "sampleRate", "bitDepth", "size"))
    if not length or not duration_matches(track["duration_ms"] / 1000, length):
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


def choose(responses: list[dict], track: dict, refused: set[str]) -> tuple[list[dict], bool]:
    """Return the best file of up to three peers, and whether only higher sample rates matched."""
    found, hires = [], False
    for response in responses:
        try:
            username = response["username"]
            rank = (bool(response.get("hasFreeUploadSlot")), -(response.get("queueLength") or 0), response.get("uploadSpeed") or 0)
            files = response.get("files") or []
        except (AttributeError, KeyError, TypeError):
            continue
        for file in files if isinstance(username, str) and username else ():
            try:
                result = judge(file, track)
            except (AttributeError, KeyError, TypeError):
                continue
            hires = hires or result == "hires"
            if result in ("cd", "high"):
                pick = {"username": username, "filename": file["filename"], "size": file["size"], "quality": result,
                        "key": source_key(username, file["filename"])}
                found.append(((result == "cd", *rank), pick))
    usable = [row for row in found if row[1]["key"] not in refused]
    picks = {}
    for _, pick in sorted(usable, key=lambda row: row[0], reverse=True):
        picks.setdefault(pick["username"], pick)
    return list(picks.values())[:MAX_PICKS], hires and not found
