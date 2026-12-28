import io
import os
import re
import sqlite3
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

from mediafile import Image, ImageType, MediaFile
from mutagen.flac import FLAC

from own_music_case import FIRST, SECOND, write_song
from test_own_music_import import ImportCase
from test_own_music_intake import IntakeCase, picture

import download_sources
import local_playlist_tracks
import orphan_settings
import own_music
import own_music_link
import own_music_archive
import own_music_import
import own_music_page
import own_music_prepare
import own_music_settings
import own_music_upload
import own_songs
import playlist_additions
import playlist_config
import state_store
import track_manager
import wanted_songs


REAL_READ_SONG = own_music.read_song


class PageCase(ImportCase):
    def setUp(self):
        super().setUp()
        self.enterContext(patch.object(track_manager, "MEDIA_DIR", self.media))

    def page(self, code=200):
        answer, view = own_music_page.page_response(self.config)
        self.assertEqual(answer, code, view)
        return view

    def view(self, record, code=200):
        answer, view = own_music_page.import_response(self.config, record["key"])
        self.assertEqual(answer, code, view)
        return view

    def act(self, record, action, code=202, **body):
        answer, result = own_music_page.act(self.config, record["key"], {"action": action, **body})
        self.assertEqual(answer, code, result)
        return result

    def approval(self, view, **choices):
        """Accept what the page suggests."""
        songs = {str(song["id"]): {"tracks": song["match"]["chosen"], "choice": song["match"]["choice"],
                                   "replaces": [file["path"] for file in song["match"]["current"]]} for song in view["songs"] if not song["problem"]}
        songs.update(choices.pop("songs", {}))
        return {"songs": songs, "convert": False, "delete_originals": False, "upgrade": False, **choices}

    def add_to_playlist(self, *songs, place="end", code=200):
        answer, result = playlist_additions.change_additions(
            self.config, "road", {"action": "add", "songs": [song["place_id"] for song in songs], "place": place})
        self.assertEqual(answer, code, result)
        return result

    def compared(self):
        code, view = playlist_additions.playlist_version_response(self.config, "road")
        self.assertEqual(code, 200, view)
        return view["rows"]


class PageTests(PageCase):
    def test_an_older_version_keeps_imported_songs_too(self):
        orphan_settings.save_orphan_grace_days(self.config, 5)
        self.album(songs=1)
        [record] = self.scan()
        self.act(record, "approve", **self.approval(self.view(record)))
        # It knows only this number, and would move the song some days after its playlist dropped it.
        self.assertEqual((orphan_settings.load_orphan_grace_days(self.config), orphan_settings.load_leaving_rule(self.config).days), (orphan_settings.MAX_GRACE_DAYS, 5))

    def test_the_page_explains_a_missing_folder(self):
        with patch.dict(os.environ):
            del os.environ["BEETLIST_OWN_MUSIC_DIR"]
            self.assertEqual(self.page(), {"set_up": False})
        with patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_DIR": str(self.root / "nowhere")}):
            self.assertEqual(self.page()["set_up"], False)

    def test_the_page_lists_imports_and_what_is_still_being_copied(self):
        self.album(songs=2)
        [record] = self.scan()
        write_song(self.inbox / "New.flac", title="New", artist="Artist")
        self.scanner.scan()
        (self.own / "imported" / "Old.zip").write_bytes(b"12345")
        with patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_LABEL": "/srv/own-music"}):
            view = self.page()
        self.assertEqual((view["set_up"], view["folder"], view["copying"], view["can_change"]), (True, "/srv/own-music/inbox", ["New.flac"], True))
        self.assertEqual(view["kept"], {"files": 1, "size": 5, "deleting": False, "failed": False})
        self.assertEqual(view["settings"], {"convert": False, "delete_originals": False, "upgrade": False, "editable": True})
        [row] = view["imports"]
        self.assertEqual((row["key"], row["source"], row["status"], row["songs"], row["requested"]), (record["key"], "Some Album", "waiting", 2, None))

    def test_a_waiting_import_shows_what_each_song_would_do(self):
        old = self.owned("Artist/Old.mp3.flac", 7, title="Song 1")
        self.saved(tracks=[(FIRST, "Song 1"), (SECOND, "Song 2")], files={FIRST: old})
        self.album(songs=2)
        [record] = self.scan()
        view = self.view(record)
        first, second = view["songs"]
        self.assertEqual([file["library_path"] for file in first["match"]["current"]], ["Artist/Old.mp3.flac"])
        # The saved track is a minute long, so this is only a suggestion.
        self.assertEqual((second["match"]["chosen"], second["match"]["current"]), ([], []))
        self.assertEqual([(track["track_id"], track["playlists"], track["missing"]) for track in second["match"]["tracks"]], [(SECOND, ["Road trip"], True)])
        self.assertNotIn("digest", first)
        self.assertEqual(view["can_replace"], False)

    def test_the_comparison_names_the_library_file_it_is_about(self):
        old = self.owned("Artist/Old.flac", 7, title="Song 1")
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        self.album(songs=2)
        [record] = self.scan()
        first, second = record["songs"]
        own_music.save_import({**record, "songs": [{**first, "current_file": str(old)}, second]})
        first, second = self.view(record)["songs"]
        self.assertEqual((first["compared"], first["match"]["current"][0]["path"]), (str(old), str(old)))
        self.assertEqual(first["comparison"]["candidate"]["audio_url"], f"/api/own-music/{record['key']}/songs/1/audio?preview=1")
        self.assertNotIn("compared", second)

    def test_the_comparison_says_where_the_library_file_came_from(self):
        old, other = self.owned("Artist/Old.flac", 7, title="Song 1"), self.owned("Artist/Other.flac", 8, title="Song 2")
        self.saved(tracks=[(FIRST, "Song 1"), (SECOND, "Song 2")], files={FIRST: old, SECOND: other})
        source = {"name": "Qobuz", "date": "2026-12-27T12:00:00+00:00"}
        state_store.save_track_file_report({str(old): {"library_path": "Artist/Old.flac", "metadata": {"codec": "FLAC", "source": None}, "history_source": source},
                                            str(other): {"library_path": "Artist/Other.flac", "metadata": {"codec": "FLAC"}}})
        self.album(songs=2)
        [record] = self.scan()
        first, second = self.view(record)["songs"]
        self.assertEqual([song["match"]["current"][0]["source"] for song in (first, second)], [source, None])

    def test_a_comparison_of_an_old_file_can_still_be_running(self):
        old = self.owned("Artist/Old.flac", 7, title="Song 1")
        folder = self.album(songs=1)
        os.utime(folder / "01 Song 1.flac", (1, 1))
        [record] = self.scan()
        own_music.save_import({**record, "songs": [{**record["songs"][0], "current_file": str(old)}]})
        self.assertEqual(self.view(record)["songs"][0]["comparison"]["state"], "checking")

    def test_an_import_that_is_read_again_is_not_offered(self):
        folder = self.album(songs=1)
        [record] = self.scan()
        write_song(folder / "02 Song 2.flac", title="Song 2", artist="Artist")
        self.scanner.scan()
        self.assertEqual(self.page()["imports"], [])
        self.view(record, code=404)

    def test_another_track_can_be_chosen(self):
        old = self.owned("Artist/Other.flac", 7, title="Other name")
        self.saved(tracks=[(FIRST, "Other name")], files={FIRST: old})
        self.album(songs=1)
        [record] = self.scan()
        self.assertEqual(self.view(record)["songs"][0]["match"]["tracks"], [])
        code, found = own_music_page.track_search(self.config, "road other")
        self.assertEqual((code, found["tracks"]), (200, []))
        code, found = own_music_page.track_search(self.config, "artist OTHER")
        self.assertEqual([(track["track_id"], track["missing"]) for track in found["tracks"]], [(FIRST, False)])
        code, match = own_music_page.match_response(self.config, record["key"], 1, [FIRST])
        self.assertEqual((code, match["chosen"], match["current"][0]["path"]), (200, [FIRST], str(old)))
        for number, tracks, expected in ((9, [FIRST], 404), (1, ["no"], 400), (1, [SECOND], 409)):
            self.assertEqual(own_music_page.match_response(self.config, record["key"], number, tracks)[0], expected)

    def test_a_library_song_without_a_playlist_can_be_chosen(self):
        self.enterContext(patch.object(own_music_page, "trash_is_managed", return_value=True))
        old = self.owned("Artist/Old.mp3", 7, title="Radio rip")
        used = self.owned("Artist/Used.mp3", 8, title="Radio hit")
        self.saved(tracks=[(FIRST, "Radio hit")], files={FIRST: used})
        self.album(songs=1)
        [record] = self.scan()
        code, found = own_music_page.track_search(self.config, "radio")
        self.assertEqual((code, found["total"], [track["track_id"] for track in found["tracks"]], [file["path"] for file in found["files"]]),
                         (200, 2, [FIRST], [str(old)]))
        code, match = own_music_page.match_response(self.config, record["key"], 1, [], [str(old)])
        self.assertEqual((code, match["choice"], match["current"][0]["path"]), (200, "use", str(old)))
        for files, expected in (([str(self.media / "gone.mp3")], 409), ([str(old)] * 21, 400)):
            self.assertEqual(own_music_page.match_response(self.config, record["key"], 1, [], files)[0], expected)
        view = self.view(record)
        choice = {"tracks": [], "files": [str(old)], "choice": "use", "replaces": [str(old)]}
        self.act(record, "approve", code=400, **self.approval(view, songs={"1": {**choice, "files": "x"}}))
        self.act(record, "approve", code=409, **self.approval(view, songs={"1": {**choice, "files": []}}))
        self.act(record, "approve", **self.approval(view, songs={"1": choice}))
        own_music_prepare.process_requests(self.config)
        self.assertEqual(own_music.load_import(record["key"])["decision"]["songs"]["1"], choice)

    def test_an_approval_reaches_the_library(self):
        self.saved(tracks=[(FIRST, "Song 1")])
        self.album(songs=2)
        [record] = self.scan()
        self.act(record, "approve", **self.approval(self.view(record)))
        self.assertEqual(self.page()["imports"][0]["requested"], "approve")
        self.act(record, "cancel", code=409)
        own_music_prepare.process_requests(self.config)
        own_music_prepare.prepare_next(self.config)
        own_music_import.import_next(self.config)
        own_music_prepare.finish_next()
        [row] = self.page()["imports"]
        self.assertEqual((row["status"], row["imported"], row["originals"]), ("done", 2, "kept"))

    def test_an_approval_that_does_not_fit_is_refused_at_once(self):
        old = self.owned("Artist/Old.flac", 7, title="Song 1")
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: old})
        self.album(songs=1)
        [record] = self.scan()
        view = self.view(record)
        replace = {"tracks": [FIRST], "choice": "use", "replaces": [str(old)]}
        self.act(record, "approve", code=409, **self.approval(view))
        self.act(record, "approve", code=400, **self.approval(view, songs={"1": {"tracks": "x"}}))
        self.act(record, "approve", code=409, **self.approval(view, songs={"1": {**replace, "choice": "skip"}}))
        without_trash = self.act(record, "approve", code=409, **self.approval(view, songs={"1": replace}))
        self.assertIn("trash", without_trash["error"])
        with patch.object(own_music_page, "trash_is_managed", return_value=True):
            self.act(record, "approve", code=409, **self.approval(view, songs={"1": {**replace, "replaces": []}}))
            self.act(record, "approve", **self.approval(view, songs={"1": replace}))
        self.act(record, "nonsense", code=400)
        self.assertEqual(own_music_page.act(self.config, "0" * 32, {"action": "remove"})[0], 404)
        self.assertEqual(own_music_page.act(self.config, "../x", {"action": "remove"})[0], 404)

    def test_names_are_checked_before_they_are_sent(self):
        write_song(self.inbox / "Track.flac")
        [record] = self.scan()
        for songs in ({}, {"9": {"title": "A"}}, {"1": {"title": "a\nb"}}, {"1": {"track": -1}}, [1]):
            self.act(record, "tags", code=400, songs=songs)
        self.act(record, "tags", songs={"1": {"title": "Name", "artist": "Artist"}})
        own_music_prepare.process_requests(self.config)
        self.assertEqual(self.view(record)["songs"][0]["title"], "Name")

    def test_originals_are_deleted_on_request(self):
        (self.own / "imported" / "Old.zip").write_bytes(b"12345")
        self.assertEqual(own_music_page.delete_originals()[0], 202)
        self.assertTrue(self.page()["kept"]["deleting"])
        own_music_prepare.process_requests(self.config)
        self.assertEqual(self.page()["kept"], {"files": 0, "size": 0, "deleting": False, "failed": False})

    def test_a_song_of_an_import_can_be_played_but_nothing_behind_a_link(self):
        folder = self.album(songs=2)
        [record] = self.scan()
        file, name = own_music_page.open_import_song(record["key"], 1)
        self.assertEqual(name, "01 Song 1.flac")
        with file:
            self.assertEqual(file.read(), (folder / "01 Song 1.flac").read_bytes())
        secret = self.root / "secret.flac"
        secret.write_bytes(b"secret")
        (folder / "01 Song 1.flac").unlink()
        (folder / "01 Song 1.flac").symlink_to(secret)
        self.assertIsNone(own_music_page.open_import_song(record["key"], 1))
        self.assertIsNone(own_music_page.open_import_song(record["key"], 9))
        self.assertIsNone(own_music_page.open_import_song("0" * 32, 1))
        folder.rename(self.root / "elsewhere")
        (self.root / "elsewhere/02 Song 2.flac").write_bytes(b"secret")
        folder.symlink_to(self.root / "elsewhere")
        self.assertIsNone(own_music_page.open_import_song(record["key"], 2))


class PlaceTests(PageCase):
    def setUp(self):
        super().setUp()
        self.saved(tracks=[(FIRST, "One"), (SECOND, "Two")])
        self.album(songs=2)
        with patch.object(own_music, "read_song", side_effect=self.read_with_digest):
            [self.record] = self.scan()
        self.songs = self.view(self.record)["songs"]

    def test_songs_wait_at_their_place_until_they_are_imported(self):
        result = self.add_to_playlist(*self.songs, place={"track_id": FIRST, "position": 1})
        self.assertEqual(result["numbers"], [2, 3])
        self.assertEqual([(row["title"], row.get("waiting"), row.get("file_missing")) for row in self.compared()],
                         [("One", None, None), ("Song 1", True, False), ("Song 2", True, False), ("Two", None, None)])
        self.assertEqual([(place["name"], place["number"]) for place in self.view(self.record)["songs"][1]["places"]], [("Road trip", 3)])
        self.act(self.record, "approve", **self.approval(self.view(self.record)))
        own_music_prepare.process_requests(self.config)
        own_music_prepare.prepare_next(self.config)
        own_music_import.import_next(self.config)
        [playlist] = playlist_config.load_playlists(self.config)
        self.assertEqual(sorted(entry["beets_id"] for entry in playlist["local_entries"]), [1, 2])

    def test_a_skipped_or_removed_song_loses_its_place(self):
        self.add_to_playlist(*self.songs)
        view = self.view(self.record)
        self.act(self.record, "approve", **self.approval(view, songs={"1": {"tracks": [], "choice": "skip", "replaces": []}}))
        self.assertEqual([row["title"] for row in self.compared()], ["One", "Two", "Song 2"])
        own_music_prepare.request_file(self.record["key"]).unlink()
        self.act(self.record, "remove")
        self.assertEqual([row["title"] for row in self.compared()], ["One", "Two"])

    def test_songs_keep_their_places_when_their_folder_changes(self):
        self.add_to_playlist(*self.songs, place={"track_id": FIRST, "position": 1})
        folder = self.inbox / "Some Album"
        write_song(folder / "01 Song 1.flac", title="Better", artist="Artist", album="Album", tracknumber=1, comment="longer than before")
        (folder / "02 Song 2.flac").rename(folder / "02 Renamed.flac")
        write_song(folder / "00 Intro.flac", title="Intro", artist="Artist", album="Album")
        with patch.object(own_music, "read_song", side_effect=self.read_with_digest):
            self.scanner.scan()
            self.assertEqual([row.get("waiting") for row in self.compared()], [None, True, True, None])
            self.clock += 61
            self.scanner.scan()
        [record] = own_music.load_imports()
        self.assertEqual([(row["title"], row.get("waiting")) for row in self.compared()],
                         [("One", None), ("Song 1", True), ("Song 2", True), ("Two", None)])
        songs = self.view(record)["songs"]
        self.assertEqual([(song["title"], [place["number"] for place in song["places"]]) for song in songs],
                         [("Intro", []), ("Better", [2]), ("Song 2", [3])])

    def read_with_digest(self, path):
        song = REAL_READ_SONG(path)
        return {**song, "digest": "same" if song["title"] == "Song 2" else None}

    def test_a_song_whose_import_is_gone_is_shown_as_missing(self):
        self.add_to_playlist(self.songs[0])
        own_music.forget_import(self.record["key"])
        [row] = [row for row in self.compared() if "entry_id" in row]
        self.assertEqual((row["title"], row["file_missing"], "waiting" in row), ("Song 1", False, False))
        state = state_store.load_playlist_state("road")
        [playlist] = playlist_config.load_playlists(self.config)
        entries = playlist["local_entries"]
        state_store.save_playlist_state("road", {**state, "local_places": own_songs.current_places(entries, state), "local_tracks": []})
        [row] = [row for row in self.compared() if "entry_id" in row]
        self.assertTrue(row["file_missing"])

    def test_a_waiting_song_is_no_missing_file(self):
        self.add_to_playlist(self.songs[0])
        state = state_store.load_playlist_state("road")
        [playlist] = playlist_config.load_playlists(self.config)
        entries = playlist["local_entries"]
        state_store.save_playlist_state("road", {**state, "local_places": own_songs.current_places(entries, state), "local_tracks": []})
        self.assertEqual(own_songs.without_file(entries, state_store.load_playlist_state("road")), set())

    def test_an_unknown_number_is_refused(self):
        self.add_to_playlist({"place_id": -5}, code=409)


class UpgradeChoiceTests(PageCase):
    def setUp(self):
        super().setUp()
        self.path = self.owned("Artist/Song.mp3", 7)
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute("INSERT INTO item_attributes (entity_id, key, value) VALUES (7, 'own_music', 'x')")
        local_playlist_tracks.publish_library_songs()
        state_store._write_json(state_store.STATE_DIR / ".track-files.json", {str(self.path): {"library_path": "Artist/Song.mp3", "format": "mp3"}})

    def row(self):
        code, report = track_manager.manager_response(self.config, {"limit": "50"})
        self.assertEqual(code, 200, report)
        [row] = [row for row in report["tracks"] if row.get("own")]
        return row

    def test_upgrades_of_an_own_file_can_be_allowed_on_the_tracks_page(self):
        track = {"spotify_track_id": "a" * 22, "title": "Song", "artists": ["Artist"], "album": "Album", "duration_ms": 1000}
        state_store.save_playlist_state("road", {"name": "Road trip", "tracks": [track], "resolved": [{**track, "path": str(self.path)}],
                                                 "missing": [], "m3u_path": "x"})
        row = self.row()
        self.assertEqual((row["own"], "allow_upgrades" in row["actions"]), ({"upgrades": False}, True))
        code, result = track_manager.manager_action(self.config, "allow_upgrades", [row["id"]])
        self.assertEqual((code, result.get("done")), (200, 1), result)
        row = self.row()
        self.assertEqual((row["own"], "keep_file" in row["actions"]), ({"upgrades": True}, True))
        track_manager.manager_action(self.config, "keep_file", [row["id"]])
        self.assertEqual(self.row()["own"], {"upgrades": False})

    def test_a_song_without_a_spotify_track_offers_no_upgrades(self):
        """BeetList looks for upgrades by the Spotify track, so the choice would do nothing."""
        row = self.row()
        self.assertEqual((row["own"], {"allow_upgrades", "keep_file"} & set(row["actions"])), ({"upgrades": None}, set()))


class LinkPageTests(PageCase):
    def test_an_import_says_which_site_it_was_downloaded_from(self):
        for name in ("a", "b"):
            write_song(self.inbox / f"{name}.flac", title=name, artist="Artist")
        first, _ = self.scan()
        own_music.save_import({**first, "goal": {"link": {"url": "https://soundcloud.com/x/y", "site": "SoundCloud", "artist_from": "page"}}})
        self.assertEqual(sorted((row["source"], row["site"]) for row in self.page()["imports"]),
                         sorted([(first["source"], "SoundCloud"), ("b.flac" if first["source"] == "a.flac" else "a.flac", None)]))

    def start(self, url="https://soundcloud.com/artist/song", goal=None):
        return own_music_page.start_link({"url": url, "goal": goal})

    def test_the_page_offers_links_only_if_the_monitor_can_download_them(self):
        self.assertEqual(self.page()["links"], {"enabled": False, "help": own_music_page.manual_source_help(), "list": []})
        self.assertEqual(self.start()[0], 503)
        own_music_link.report_readiness(True)
        self.assertTrue(self.page()["links"]["enabled"])

    def test_links_are_listed_and_cancelled(self):
        own_music_link.report_readiness(True)
        code, link = self.start(goal={"playlist": "road"})
        self.assertEqual((code, link["step"], link["site"], link["problem"]), (202, "new", "SoundCloud", None))
        self.assertEqual(self.page()["links"]["list"], [link])
        self.assertEqual(own_music_page.cancel_link(link["id"]), (200, {"cancelled": True}))
        self.assertEqual(self.page()["links"]["list"], [])

    def test_refusals_say_what_to_do(self):
        own_music_link.report_readiness(True)
        for body in (None, [], {}, {"url": 1}, {"url": "https://soundcloud.com/artist/sets/album"}):
            with self.subTest(body=body):
                self.assertEqual(own_music_page.start_link(body), (400, {"error": own_music_page.manual_source_help()}))
        self.assertEqual(self.start(goal={"playlist": "../x"}), (400, {"error": "Invalid playlist."}))
        with patch.object(own_music_link, "MAX_LINKS", 0):
            self.assertEqual(self.start()[0], 409)

    def test_problems_are_explained(self):
        own_music_link.report_readiness(True)
        link = self.start()[1]
        used = set(re.findall(r'LinkFailure\("(\w+)"|problem="(\w+)"', (Path(own_music_page.__file__).parent / "own_music_fetch.py").read_text()))
        codes = {code for pair in used for code in pair if code} | {"refused", "busy", "name", "no_space", "failed"}
        self.assertLessEqual(codes, own_music_page.LINK_PROBLEMS.keys())
        for code in codes:
            own_music_link.save_state(link["id"], {"step": "failed", "problem": code, "detail": "The site said no"})
            [row] = self.page()["links"]["list"]
            self.assertEqual((row["problem"], row["detail"]), (own_music_page.LINK_PROBLEMS[code], "The site said no"))
        own_music_link.save_state(link["id"], {"step": "arrived", "problem": "no_space"})
        self.assertIn("every minute", self.page()["links"]["list"][0]["problem"])

    def test_an_import_says_where_it_came_from_until_its_names_are_checked(self):
        self.album(songs=1)
        [record] = self.scan()
        self.assertIsNone(self.view(record)["link"])
        link = {"url": "https://soundcloud.com/artist/song", "site": "SoundCloud", "artist_from": "uploader"}
        own_music.save_import({**record, "goal": {"link": link}})
        self.assertEqual((self.view(record)["link"], self.view(record)["goal"]), (link, None))
        record = own_music.load_import(record["key"])
        song = {**record["songs"][0], "edited": {"artist": "Someone"}}
        own_music.save_import({**record, "songs": [song]})
        self.assertEqual(self.view(record)["link"], {**link, "artist_from": "page"})


class WantedPageTests(PageCase):
    def start(self, code=202, **more):
        answer, song = own_music_page.start_song(self.config, {"names": {"title": "Song", "artist": "Artist", "album": "", "length": None}, **more})
        self.assertEqual(answer, code, song)
        return song

    def test_songs_that_are_looked_for_are_listed(self):
        self.assertEqual(self.page()["songs"], {"problem": None, "list": []})
        song = self.start(playlist="road")
        self.assertEqual((song["title"], song["step"], song["playlist"]), ("Song", "waiting", "road"))
        self.assertEqual(self.page()["songs"]["list"], [song])

    def test_a_song_that_waits_as_an_import_is_shown_once(self):
        song = self.start()
        wanted_songs.take_requests()
        wanted_songs.save_state(song["id"], {**wanted_songs.load_state(song["id"]), "step": "arrived"})
        self.assertEqual(len(self.page()["songs"]["list"]), 1)
        self.album(songs=1)
        [record] = self.scan()
        own_music.save_import({**record, "goal": {"song": {"id": song["id"], "site": "Soulseek", "length_known": True}}})
        self.assertEqual(self.page()["songs"]["list"], [])

    def test_nothing_is_looked_for_without_a_source_or_a_folder(self):
        with patch.object(download_sources, "usable", return_value=()):
            problem = self.page()["songs"]["problem"]
            self.assertIn("Settings", problem)
            self.assertEqual(self.start(409)["error"], problem)
        with patch.object(own_music_page.own_music, "root", return_value=None):
            self.start(503)
        self.assertEqual(self.page()["songs"]["list"], [])

    def test_an_import_says_which_source_it_came_from_and_what_nobody_checked(self):
        self.album(songs=1)
        [record] = self.scan()
        for song, expected in (
                ({"site": "Soulseek", "length_known": True}, {"site": "Soulseek", "url": None, "artist_from": "page", "length_known": True}),
                ({"site": "Bandcamp", "url": "https://a.bandcamp.com/track/b", "length_known": False},
                 {"site": "Bandcamp", "url": "https://a.bandcamp.com/track/b", "artist_from": "page", "length_known": False})):
            own_music.save_import({**record, "goal": {"playlist": "road", "song": {"id": "a" * 32, **song}}})
            view = self.view(record)
            self.assertEqual((view["link"], view["site"], view["goal"]["playlist_id"]), (expected, song["site"], "road"))


class SettingsTests(PageCase):
    def test_the_settings_are_the_defaults_of_the_next_import(self):
        own_music_settings.save_settings(self.config, {"convert": True, "delete_originals": False, "upgrade": True})
        self.assertEqual(self.page()["settings"], {"convert": True, "delete_originals": False, "upgrade": True, "editable": True})



class UploadPageTests(IntakeCase, PageCase):
    def start(self, code=201, goal=None, **files):
        answer, result = own_music_page.start_upload({"files": [{"name": name.replace("_", "."), "size": size, "modified": 1} for name, size in files.items()],
                                                      **({"goal": goal} if goal else {})})
        self.assertEqual(answer, code, result)
        return result

    def piece(self, upload, data, offset=0, number=1):
        return own_music_page.receive_piece(upload["id"], number, str(offset), io.BytesIO(data), len(data))

    def test_the_page_offers_uploads_only_if_they_work(self):
        view = self.page()["uploads"]
        self.assertEqual(view, {"enabled": True, "list": [], "max_file": 2 * 1024 ** 3, "max_total": 10 * 1024 ** 3, "max_files": 500,
                                "kinds": [".aif", ".aiff", ".cue", ".flac", ".jpeg", ".jpg", ".m4a", ".mp3", ".ogg", ".opus", ".png", ".wav", ".webp", ".zip"]})
        upload = self.start(a_flac=5)
        [row] = self.page()["uploads"]["list"]
        self.assertEqual((row["id"], row["name"], row["received"]), (upload["id"], "a.flac", [0]))
        (self.own / "uploads").chmod(0o555)
        view = self.page()["uploads"]
        (self.own / "uploads").chmod(0o755)
        self.assertEqual((view["enabled"], view["list"]), (False, []))
        with patch.object(own_music_upload, "is_enabled", return_value=False):
            self.assertEqual(self.start(503, a_flac=5), {"error": "Uploads aren't set up."})

    def test_an_upload_from_start_to_finish(self):
        upload = self.start(a_flac=5)
        self.assertEqual(self.piece(upload, b"abc"), (200, {"received": 3}))
        code, result = self.piece(upload, b"abc")
        self.assertEqual((code, result["code"], result["received"]), (409, "offset", 3))
        self.assertEqual(own_music_page.end_upload(upload["id"], "finish")[1]["code"], "incomplete")
        self.assertEqual(self.piece(upload, b"de", 3), (200, {"received": 5}))
        self.assertEqual(own_music_page.upload_response(upload["id"])[1]["received"], [5])
        self.assertEqual(own_music_page.end_upload(upload["id"], "finish"), (202, {"finished": True}))
        self.assertEqual(own_music_page.end_upload(upload["id"], "cancel")[0], 409)
        other = self.start(b_flac=5)
        self.assertEqual(own_music_page.end_upload(other["id"], "cancel"), (200, {"cancelled": True}))
        for answer in (self.piece(other, b"a"), own_music_page.end_upload(other["id"], "finish"), own_music_page.upload_response(other["id"])):
            self.assertEqual(answer[0], 404)

    def test_the_answers_say_what_is_wrong(self):
        for body in (None, [], {}, {"files": "x"}):
            self.assertEqual(own_music_page.start_upload(body)[0], 400)
        self.assertEqual(self.start(409, a_pdf=5)["code"], "kind")
        with patch.object(own_music_archive, "MAX_TOTAL_BYTES", int(1.5 * 1024 ** 3)):
            self.assertEqual(self.start(409, a_flac=2 * 1024 ** 3)["error"],
                             "An upload can have 1.5 GB, and a file 2 GB. Copy larger ones into the import folder.")
        upload = self.start(a_flac=5)
        for offset in ("", "-1", "x", "1.5"):
            self.assertEqual(own_music_page.receive_piece(upload["id"], 1, offset, io.BytesIO(b"a"), 1)[0], 400)
        for length in (0, own_music_page.MAX_PIECE + 1):
            self.assertIn(own_music_page.receive_piece(upload["id"], 1, "0", io.BytesIO(b""), length)[0], (400, 413))

        class Gone(io.BytesIO):
            def read(self, size=-1):
                raise OSError("request data read error")

        self.assertEqual(own_music_page.receive_piece(upload["id"], 1, "0", Gone(), 5)[0], 400)

    def test_a_file_for_a_track_is_ticked_for_it(self):
        self.saved(tracks=[(FIRST, "Quite another name")])
        self.upload({"Song.flac": self.song()}, {"track": FIRST})
        [record] = self.take()
        [song] = self.view(record)["songs"]
        self.assertEqual((song["match"]["chosen"], song["match"]["tracks"][0]["wanted"]), ([FIRST], True))
        code, match = own_music_page.match_response(self.config, record["key"], 1, [])
        self.assertEqual((code, match["chosen"], len(match["tracks"])), (200, [], 1))

    def test_a_song_for_a_playlist_names_it(self):
        self.saved(tracks=[(FIRST, "Song")])
        self.upload({"Song.flac": self.song()}, {"playlist": "road"})
        [record] = self.take()
        self.assertEqual(self.view(record)["goal"], {"playlist_id": "road", "name": self.view(record)["goal"]["name"]})
        own_music.save_import({**record, "goal": {"playlist": "gone"}})
        self.assertIsNone(self.view(record)["goal"])

    def test_the_page_says_why_an_upload_does_not_go_on(self):
        self.upload({"Song.flac": self.song()})
        with patch.object(own_music_archive, "MAX_FILE_BYTES", 2), self.assertLogs("own_music_intake", "WARNING"):
            self.take()
        [row] = self.page()["uploads"]["list"]
        self.assertEqual((row["name"], row["problem"]), ("Song.flac", own_music_page.TAKE_PROBLEMS["too_large"]))
        self.assertEqual(own_music_page.end_upload(row["id"], "cancel"), (200, {"cancelled": True}))
        self.assertEqual(self.page()["uploads"]["list"], [])
        self.take()
        self.assertEqual(list((self.own / "uploads").iterdir()), [])

    def test_the_answer_names_the_file_that_cannot_be_used(self):
        self.assertIn("“a\\b.flac”", own_music_page.start_upload({"files": [{"name": "a\\b.flac", "size": 1, "modified": 1}]})[1]["error"])
        twice = [{"name": name, "size": 1, "modified": 1} for name in ("Song.flac", "song.flac")]
        self.assertIn("“song.flac”", own_music_page.start_upload({"files": twice})[1]["error"])

    def test_a_cover_that_was_not_looked_for_yet(self):
        # Imports from before the uploads don't say whether their files have a cover.
        path = write_song(self.root / "source/own.flac", title="One", artist="Artist", album="A")
        audio = MediaFile(path)
        audio.images = [Image(picture(size=(5, 5)), type=ImageType.front)]
        audio.save()
        self.upload({"A/1.flac": path.read_bytes(), "A/2.flac": self.song(title="Two", album="A"), "A/cover.png": picture("PNG")})
        [record] = self.take()
        own_music.save_import({**record, "songs": [{name: value for name, value in song.items() if name != "has_cover"} for song in record["songs"]]})
        self.assertEqual(own_music_page.import_cover(record["key"], 1), (picture(size=(5, 5)), "image/jpeg"))
        self.assertEqual(own_music_page.import_cover(record["key"], 2), (picture("PNG"), "image/png"))
        self.assertTrue(all(song["cover"] for song in self.view(record)["songs"]))

    def test_the_cover_of_a_song(self):
        self.upload({"A/1.flac": self.song(title="One", album="A"), "A/2.flac": self.song(title="Two", album="A"), "A/cover.png": picture("PNG")})
        [record] = self.take()
        key = record["key"]
        self.assertEqual([song["cover"] for song in self.view(record)["songs"]], ["folder", "folder"])
        self.assertEqual(own_music_page.import_cover(key, 1), (picture("PNG"), "image/png"))
        self.upload({"mine.jpg": picture()}, {"cover": key, "songs": [1]})
        self.take()
        self.assertEqual([song["cover"] for song in self.view(record)["songs"]], ["chosen", "folder"])
        self.assertEqual(own_music_page.import_cover(key, 1), (picture(), "image/jpeg"))
        self.assertIsNone(own_music_page.import_cover(key, 9))
        self.assertIsNone(own_music_page.import_cover("b" * 32, 1))

    def test_the_cover_in_a_file(self):
        path = write_song(self.root / "source/own.flac", title="Song", artist="Artist")
        audio = MediaFile(path)
        audio.images = [Image(picture(), type=ImageType.front)]
        audio.save()
        self.upload({"Song.flac": path.read_bytes(), "Else/None.flac": self.song()})
        with_cover, without = sorted(self.take(), key=lambda record: record["source"], reverse=True)
        self.assertEqual([self.view(record)["songs"][0]["cover"] for record in (with_cover, without)], ["file", None])
        self.assertEqual(own_music_page.import_cover(with_cover["key"], 1), (picture(), "image/jpeg"))
        self.assertIsNone(own_music_page.import_cover(without["key"], 1))
        flac = FLAC(path)
        flac.pictures[0].data = b"<svg onload=alert(1)>"
        flac.save()
        (self.inbox / "Song.flac").write_bytes(path.read_bytes())
        self.assertIsNone(own_music_page.import_cover(with_cover["key"], 1))
