"""The streaming services that playlists come from, and the form in which BeetList saves their song IDs.

Both the monitor and the dashboard use this, so it needs nothing but Python. What talks to a service is in `playlist_services`.

Everywhere in BeetList, a song has an ID of 22 letters and digits. Those of Spotify have this form already, and start with a digit from 0 to 7. The IDs of
another service start with its own letter, followed by the service's ID in a form that can be read back. So an ID alone says where a song comes from.
"""

import re
import string
from dataclasses import dataclass
from urllib.parse import quote


TRACK_ID_FORM = r"[A-Za-z0-9]{22}"
TRACK_ID = re.compile(TRACK_ID_FORM)
LONGEST_OWN_ID = 20
OWN_CHARACTERS = string.digits + string.ascii_letters + "-_"
SAVED_CHARACTERS = string.digits + string.ascii_letters
SAVED_LENGTH = 21


def is_song_id(value: object) -> bool:
    return isinstance(value, str) and TRACK_ID.fullmatch(value) is not None


@dataclass(frozen=True)
class Service:
    # In the settings and in file names. A service that this version doesn't know has none.
    key: str | None
    name: str
    # The first letter of its song IDs, which no other service has, and not one from a to f: the IDs of songs that someone asked for can start
    # with those. Spotify has none, because its IDs are saved as they are.
    letter: str | None = None
    playlist_address: str | None = None
    song_address: str | None = None
    # Recognizes a playlist's link, with the ID in the group that matches.
    playlist_source: re.Pattern | None = None
    cover_domains: tuple[str, ...] = ()
    # Whether the lossless providers can find a song by its ID.
    lossless: bool = False

    def saved_id(self, own: str) -> str:
        """Return the form in which BeetList saves the ID that the service gave a song."""
        if self.letter is None:
            if not is_song_id(own):
                raise ValueError(f"{self.name} gave a song an unknown kind of ID.")
            return own
        if not isinstance(own, str) or not 0 < len(own) <= LONGEST_OWN_ID or set(own) - set(OWN_CHARACTERS):
            raise ValueError(f"{self.name} gave a song an unknown kind of ID.")
        number = 0
        # Counting from 1 keeps IDs apart that only differ in zeros at the start.
        for character in own:
            number = number * len(OWN_CHARACTERS) + OWN_CHARACTERS.index(character) + 1
        saved = ""
        while number:
            number, place = divmod(number, len(SAVED_CHARACTERS))
            saved = SAVED_CHARACTERS[place] + saved
        return self.letter + saved.rjust(SAVED_LENGTH, "0")

    def own_id(self, saved: object) -> str | None:
        """Return the service's own ID of a song, or None if this isn't one of its songs."""
        if not is_song_id(saved):
            return None
        if self.letter is None:
            return saved
        if not saved.startswith(self.letter):
            return None
        number, own = 0, ""
        for character in saved[1:]:
            number = number * len(SAVED_CHARACTERS) + SAVED_CHARACTERS.index(character)
        while number:
            number, place = divmod(number - 1, len(OWN_CHARACTERS))
            own = OWN_CHARACTERS[place] + own
        return own if 0 < len(own) <= LONGEST_OWN_ID else None

    def song_link(self, saved: object) -> str | None:
        own = self.own_id(saved)
        return self.song_address + own if self.song_address and own else None

    def playlist_link(self, playlist_id: str) -> str | None:
        return self.playlist_address + quote(playlist_id, safe="") if self.playlist_address else None


SERVICES = {
    "spotify": Service(
        key="spotify", name="Spotify", lossless=True,
        playlist_address="https://open.spotify.com/playlist/", song_address="https://open.spotify.com/track/",
        playlist_source=re.compile(rf"(?:spotify:playlist:)?({TRACK_ID_FORM})"
                                   rf"|(?i:https://open\.spotify\.com)/(?:intl-[A-Za-z-]+/)?playlist/({TRACK_ID_FORM})/?(?:[?#].*)?"),
        cover_domains=(".scdn.co", ".spotifycdn.com", ".spotifycdn.net"),
    ),
}
DEFAULT = "spotify"
# After a rollback, a playlist or a song can come from a service that this version doesn't know.
UNKNOWN = Service(key=None, name="an unknown service")


def by_key(key: object) -> Service:
    return SERVICES.get(key, UNKNOWN) if isinstance(key, str) else UNKNOWN


def of_playlist(playlist: dict) -> Service:
    """Return the service of a playlist in the settings. Only those of other services than Spotify name it."""
    return by_key(playlist.get("service", DEFAULT))


def of_song(saved: object) -> Service:
    """Return the service that a song's ID belongs to.

    Spotify's IDs are 128-bit numbers, so none starts with more than 7. Another one comes from a service that this version doesn't know.
    """
    if isinstance(saved, str):
        for service in SERVICES.values():
            if service.letter and saved.startswith(service.letter):
                return service
        if is_song_id(saved) and saved[0] not in "01234567":
            return UNKNOWN
    return SERVICES[DEFAULT]


def song_link(saved: object) -> str | None:
    return of_song(saved).song_link(saved)


def playlist_link(key: object, playlist_id: str) -> str | None:
    return by_key(key).playlist_link(playlist_id)


def find_playlist(source: object) -> tuple[Service, str]:
    """Return the service and the ID of the playlist that someone entered."""
    if isinstance(source, str):
        for service in SERVICES.values():
            if service.playlist_source and (match := service.playlist_source.fullmatch(source.strip())):
                return service, match[match.lastindex]
    names = [service.name for service in SERVICES.values()]
    raise ValueError("Enter a Spotify playlist link or ID." if len(names) == 1 else
                     f"Enter the link of a playlist on {', '.join(names[:-1])} or {names[-1]}, or a Spotify ID.")
