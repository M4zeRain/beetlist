"""A made-up service for the tests. Its songs have short IDs with - and _, and neither albums nor ISRCs."""

import re
import sys
from types import ModuleType
from unittest.mock import patch

import music_services


MADE_UP = music_services.Service(
    key="tunes", name="Made-up Tunes", letter="t", lossless=False,
    playlist_address="https://tunes.example/list/", song_address="https://tunes.example/song/",
    playlist_source=re.compile(r"https://tunes\.example/list/([A-Za-z0-9_-]{2,64})"), cover_domains=(".tunes.example",),
)


def with_made_up_service(test, reader: dict | None = None) -> ModuleType:
    """Add the service for one test. The reader has the functions that read its playlists."""
    import playlist_services

    module = ModuleType("tunes_playlists")
    vars(module).update(reader or {})
    test.enterContext(patch.dict(music_services.SERVICES, {MADE_UP.key: MADE_UP}))
    test.enterContext(patch.dict(playlist_services.READERS, {MADE_UP.key: module.__name__}))
    test.enterContext(patch.dict(sys.modules, {module.__name__: module}))
    return module
