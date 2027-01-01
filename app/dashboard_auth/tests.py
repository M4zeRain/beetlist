"""Regression tests for the native dashboard authentication boundary."""

import json
import logging
import os
import re
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from shutil import rmtree
from tempfile import TemporaryDirectory
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import Client, TestCase
from PIL import Image

import download_sources
from service_logs import LogFile


def csrf_token(response):
    match = re.search(rb'name="csrfmiddlewaretoken" value="([^"]+)"', response.content)
    return match.group(1).decode()


class DashboardAuthTests(TestCase):
    password = "strong-dashboard-test-passphrase"

    @classmethod
    def setUpTestData(cls):
        get_user_model().objects.create_user("operator", password=cls.password)

    def setUp(self):
        self.client = Client(enforce_csrf_checks=True, HTTP_ORIGIN="https://testserver")

    def post_login(self, password, **form):
        token = csrf_token(self.client.get("/login/", secure=True))
        return self.client.post("/login/", {
            "username": "operator", "password": password, "csrfmiddlewaretoken": token, **form,
        }, secure=True)

    def test_signed_out_dashboard_and_api(self):
        self.assertRedirects(self.client.get("/", secure=True), "/login/?next=/", fetch_redirect_response=False)
        response = self.client.get("/api/status", secure=True)
        self.assertEqual(response.status_code, 401)
        self.assertEqual(response.json(), {"error": "Sign in required"})
        self.assertIn("no-store", response.headers["Cache-Control"])
        missing = self.client.get("/api/playlists/fixture-playlist/missing", secure=True)
        self.assertEqual(missing.status_code, 401)
        self.assertIn("no-store", missing.headers["Cache-Control"])
        orphans = self.client.get("/api/orphans", secure=True)
        self.assertEqual(orphans.status_code, 401)
        for url in ("/api/lossy", "/api/playlists/fixture-playlist/lossy", "/api/audio-queue"):
            lossy = self.client.get(url, secure=True)
            self.assertEqual(lossy.status_code, 401)
            self.assertIn("no-store", lossy.headers["Cache-Control"])

    def test_the_import_folder_is_only_for_signed_in_users(self):
        import own_music

        root = Path(self.enterContext(TemporaryDirectory()))
        config, requests, folder = root / "playlists.yaml", root / "requests", root / "own"
        for path in (requests, folder):
            path.mkdir()
        config.write_text("playlists: [{name: One, playlist_id: one, m3u_name: One.m3u8}]")
        self.enterContext(patch("dashboard_auth.urls.CONFIG_FILE", config))
        self.enterContext(patch("state_store.STATE_DIR", root / "state" / "playlists"))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_DIR": str(folder), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}))
        own_music.create_folders()
        key = "a" * 32
        (folder / "work" / key).mkdir()
        (folder / "inbox" / "Song.aiff").write_bytes(b"sound")
        song = {"id": 1, "name": "Song.aiff", "file": "Song.aiff", "title": "Song", "artist": "Artist", "album": None, "problem": None, "length": 1}
        own_music.save_import({"key": key, "source": "Song.aiff", "kind": "file", "status": "waiting", "found_at": "2026-01-01", "problem": None,
                               "error": None, "decision": None, "songs": [song], "images": [], "ignored": []})
        reads = ["/api/own-music", "/api/own-music/tracks?q=song", f"/api/own-music/{key}", f"/api/own-music/{key}/songs/1?tracks=",
                 f"/api/own-music/{key}/songs/1/audio", "/api/settings/own-music"]
        for url in reads:
            response = self.client.get(url, secure=True)
            self.assertEqual(response.status_code, 401, url)
            self.assertIn("no-store", response.headers["Cache-Control"])
        token = csrf_token(self.client.get("/login/", secure=True))

        def post(url, body):
            return self.client.post(url, body, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)

        self.assertEqual(post(f"/api/own-music/{key}", {"action": "remove"}).status_code, 401)
        self.post_login(self.password)
        for url in reads:
            response = self.client.get(url, secure=True)
            self.assertEqual(response.status_code, 200, url)
            response.close()
        audio = self.client.get(f"/api/own-music/{key}/songs/1/audio?preview=1", secure=True)
        self.assertEqual((audio.headers["Content-Type"], b"".join(audio.streaming_content)), ("audio/aiff", b"sound"))
        self.assertEqual(self.client.post(f"/api/own-music/{key}", {"action": "remove"}, content_type="application/json", secure=True).status_code, 403)
        self.assertFalse(list(requests.iterdir()))
        token = csrf_token(self.client.get("/", secure=True))
        self.assertEqual(post(f"/api/own-music/{key}", "{").status_code, 400)
        self.assertEqual(post(f"/api/own-music/{key}", {"action": "remove"}).status_code, 202)
        self.assertEqual(post("/api/own-music/originals", {}).status_code, 202)
        # A YAML setup has no place for the settings.
        self.assertEqual(post("/api/settings/own-music", {}).status_code, 503)

    def test_music_can_only_be_uploaded_by_signed_in_users(self):
        import own_music

        root = Path(self.enterContext(TemporaryDirectory()))
        requests, folder = root / "requests", root / "own"
        for path in (requests, folder):
            path.mkdir()
        self.enterContext(patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_DIR": str(folder), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}))
        self.enterContext(patch("own_music_archive.free_bytes", return_value=100 * 1024 ** 3))
        own_music.create_folders()
        start = "/api/own-music/uploads"
        # More than Django keeps in memory for other requests.
        sound = b"sound" * 700_000
        files = {"files": [{"name": "Song.flac", "size": len(sound), "modified": 1}]}

        def post(url, body, kind="application/json"):
            return self.client.post(url, body, content_type=kind, secure=True, HTTP_X_CSRFTOKEN=token)

        token = csrf_token(self.client.get("/login/", secure=True))
        paths = [f"{start}/{'a' * 32}{end}" for end in ("/files/1?offset=0", "/finish", "/cancel")]
        for url in (start, *paths):
            self.assertEqual(post(url, "{}").status_code, 401, url)
        self.assertEqual(self.client.get(f"{start}/{'a' * 32}", secure=True).status_code, 401)
        self.assertEqual(self.client.get(f"/api/own-music/{'a' * 32}/songs/1/cover", secure=True).status_code, 401)
        self.post_login(self.password)
        for url in (start, *paths):
            self.assertEqual(self.client.post(url, "{}", content_type="application/json", secure=True).status_code, 403, url)
            self.assertEqual(self.client.put(url, "{}", content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token).status_code, 403)
        self.assertContains(self.client.get("/", secure=True), '<span id="music-uploads-enabled" hidden></span>')
        with patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_DIR": ""}):
            self.assertNotContains(self.client.get("/", secure=True), '<span id="music-uploads-enabled" hidden></span>')
        self.assertEqual(list((folder / "uploads").iterdir()), [])
        token = csrf_token(self.client.get("/", secure=True))
        self.assertEqual(post(start, "{").status_code, 400)
        response = post(start, files)
        self.assertEqual(response.status_code, 201)
        self.assertIn("no-store", response.headers["Cache-Control"])
        upload = f"{start}/{response.json()['id']}"
        self.assertEqual(post(f"{upload}/files/1?offset=0", sound, "application/octet-stream").json(), {"received": len(sound)})
        self.assertEqual(self.client.get(upload, secure=True).json()["received"], [len(sound)])
        refused = post(f"{upload}/files/1?offset=0", sound, "application/octet-stream")
        self.assertEqual((refused.status_code, refused.wsgi_request.read()), (409, b""))
        with patch("own_music_page.MAX_PIECE", len(sound) - 1):
            self.assertEqual(post(f"{upload}/files/1?offset=0", sound, "application/octet-stream").status_code, 413)
        self.assertEqual(post(f"{upload}/finish", "").status_code, 202)
        self.assertEqual(next((folder / "uploads").glob("*/1")).read_bytes(), sound)
        self.assertEqual(self.client.get(f"/api/own-music/{'a' * 32}/songs/1/cover", secure=True).status_code, 404)

    def test_links_can_only_be_added_by_signed_in_users(self):
        import own_music
        import own_music_link

        root = Path(self.enterContext(TemporaryDirectory()))
        requests, folder = root / "requests", root / "own"
        for path in (requests, folder):
            path.mkdir()
        self.enterContext(patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_DIR": str(folder), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}))
        own_music.create_folders()
        start, marker = "/api/own-music/links", '<span id="music-links-enabled" hidden></span>'
        cancel, song = f"{start}/{'a' * 32}/cancel", {"url": "https://soundcloud.com/artist/song"}

        def post(url, body, token):
            return self.client.post(url, body, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)

        token = csrf_token(self.client.get("/login/", secure=True))
        for url in (start, cancel):
            self.assertEqual(post(url, song, token).status_code, 401, url)
        self.post_login(self.password)
        self.assertNotContains(self.client.get("/", secure=True), marker)
        own_music_link.report_readiness(True)
        page = self.client.get("/", secure=True)
        self.assertContains(page, marker)
        for url in (start, cancel):
            self.assertEqual(post(url, song, "").status_code, 403, url)
        self.assertEqual(list(requests.iterdir()), [])
        token = csrf_token(page)
        self.assertEqual(post(start, "{", token).status_code, 400)
        response = post(start, song, token)
        self.assertEqual((response.status_code, len(list(requests.iterdir()))), (202, 1))
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(self.client.get(start, secure=True).status_code, 405)
        self.assertEqual(post(f"{start}/{response.json()['id']}/cancel", {}, token).status_code, 200)
        self.assertEqual(list(requests.iterdir()), [])

    def test_songs_are_only_looked_for_when_signed_in_with_a_token(self):
        folder, requests = (Path(self.enterContext(TemporaryDirectory())) for _ in range(2))
        (folder / "work").mkdir()
        self.enterContext(patch.dict("os.environ", {"BEETLIST_OWN_MUSIC_DIR": str(folder), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}))
        start, marker = "/api/own-music/songs", '<span id="music-songs-enabled" hidden></span>'
        body = {"names": {"title": "Song", "artist": "Artist", "album": "", "length": None}}

        def post(url, body, token):
            return self.client.post(url, body, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)

        token, changes = csrf_token(self.client.get("/login/", secure=True)), [f"{start}/{'a' * 32}/{action}" for action in ("cancel", "again")]
        for url in (start, *changes):
            self.assertEqual(post(url, body, token).status_code, 401, url)
        self.post_login(self.password)
        page = self.client.get("/", secure=True)
        self.assertContains(page, marker)
        for url in (start, *changes):
            self.assertEqual(post(url, body, "").status_code, 403, url)
        self.assertEqual(list(requests.iterdir()), [])
        token = csrf_token(page)
        self.assertEqual(post(start, "{", token).status_code, 400)
        self.assertEqual(self.client.get(start, secure=True).status_code, 405)
        response = post(start, body, token)
        self.assertEqual((response.status_code, len(list(requests.iterdir()))), (202, 1))
        self.assertIn("no-store", response.headers["Cache-Control"])
        name = response.json()["id"]
        self.assertEqual(post(f"{start}/{name}/again", {}, token).status_code, 202)
        self.assertEqual(post(f"{start}/{'a' * 32}/again", {}, token).status_code, 404)
        self.assertEqual(post(f"{start}/{name}/cancel", {}, token).status_code, 200)
        self.assertEqual(list(requests.iterdir()), [])

    def test_notices_are_shown_and_dismissed_only_when_signed_in(self):
        import service_problems

        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "accounts").mkdir()
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: One, playlist_id: one, m3u_name: One.m3u8}]")
        self.enterContext(patch("dashboard_auth.urls.CONFIG_FILE", config))
        self.enterContext(patch("state_store.STATE_DIR", root / "state" / "playlists"))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_DASHBOARD_AUTH_DB": str(root / "accounts" / "auth.sqlite3")}))
        service_problems.failed("spotify_sign_in")
        listing, dismissing = "/api/notices", "/api/notices/dismiss"

        def dismiss(body, token):
            return self.client.post(dismissing, body, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)

        token = csrf_token(self.client.get("/login/", secure=True))
        self.assertEqual(self.client.get(listing, secure=True).status_code, 401)
        self.assertEqual(dismiss({"keys": []}, token).status_code, 401)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        self.assertEqual(dismiss({"keys": []}, "").status_code, 403)
        token = csrf_token(self.client.get("/", secure=True))
        response = self.client.get(listing, secure=True)
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertNotIn(str(root), response.content.decode())
        [notice] = response.json()["notices"]
        self.assertEqual(notice["kind"], "spotify_sign_in")
        for body in ([], {}, {"keys": "all"}, "{"):
            self.assertEqual(dismiss(body, token).status_code, 400)
        self.assertEqual(self.client.get(dismissing, secure=True).status_code, 405)
        self.assertEqual(dismiss({"keys": notice["keys"]}, token).json(), {"notices": [], "incomplete": False})
        self.assertEqual(self.client.get(listing, secure=True).json()["notices"], [])
        self.assertTrue((root / "accounts" / ".dismissed-notices.json").is_file())

    def test_add_playlist_requires_authentication_and_csrf_and_uses_sqlite_defaults(self):
        from monitor import scheduled_playlists
        from playlist_config import import_playlist_settings, load_playlists

        root = Path(self.enterContext(TemporaryDirectory()))
        yaml_path = root / "playlists.yaml"
        yaml_path.write_text("playlists: []")
        config = root / "settings.sqlite3"
        import_playlist_settings(yaml_path, config)
        playlist_id = "0N7PZuc9c9b0ScwAFUoJEK"
        second_id = "1N7PZuc9c9b0ScwAFUoJEK"
        path = "/api/playlists"

        def add(token, **fields):
            return self.client.post(path, fields, content_type="application/json",
                                    secure=True, HTTP_X_CSRFTOKEN=token)

        with (
            patch("dashboard_auth.urls.CONFIG_FILE", config),
            patch("dashboard_auth.urls.PLAYLIST_DIR", root),
            patch("state_store.STATE_DIR", root / "state"),
        ):
            token = csrf_token(self.client.get("/login/", secure=True))
            self.assertEqual(add(token, source=playlist_id).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(self.client.post(path, {"source": playlist_id}, secure=True).status_code, 403)
            token = csrf_token(self.client.get("/", secure=True))

            url = f"https://open.spotify.com/intl-en/playlist/{playlist_id}?si=fixture"
            response = add(token, source=url)
            self.assertEqual(response.status_code, 201)
            self.assertEqual(response.json(), {"playlist_id": playlist_id})
            row, = load_playlists(config)
            self.assertEqual(row, {"playlist_id": playlist_id, "name": playlist_id,
                                   "m3u_name": f"{playlist_id}.m3u8", "display_name": playlist_id,
                                   "library_only": True})
            due, _ = scheduled_playlists(config, 1800, {}, 10.0, None)
            self.assertEqual(due, [row])
            self.assertEqual(add(token, source=f"spotify:playlist:{playlist_id}").status_code, 409)
            conflict = add(token, source=second_id, alias=playlist_id)
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(conflict.json()["suggested_alias"], f"{playlist_id}-2")
            self.assertEqual(len(load_playlists(config)), 1)
            self.assertEqual(add(token, source=second_id, export_name=playlist_id.lower()).status_code, 409)
            self.assertEqual(add(token, source=second_id, export_name="../music").status_code, 400)
            self.assertEqual(add(token, source=f"https://example.test/playlist/{second_id}").status_code, 400)
            (root / "Evening Mix.m3u8").write_text("#EXTM3U")
            self.assertEqual(add(token, source=second_id, export_name="Evening Mix").status_code, 409)
            response = add(token, source=second_id, export_name="New Mix", alias="new-mix")
            self.assertEqual(response.status_code, 201)
            _, added = load_playlists(config)
            self.assertEqual((added["name"], added["m3u_name"]), ("new-mix", "New Mix.m3u8"))
            status = self.client.get("/api/status", secure=True)
            self.assertEqual(status.json()["playlists"][1]["display_name"], "New Mix")
            self.assertEqual(add(token, source="2N7PZuc9c9b0ScwAFUoJEK", quality="best").status_code, 400)
            lossy = add(token, source="2N7PZuc9c9b0ScwAFUoJEK", quality="lossy", library_only=False)
            self.assertEqual(lossy.status_code, 201)
            entry = self.client.get("/api/status", secure=True).json()["playlists"][2]
            self.assertEqual((entry["quality"], entry["lossless_downloads"], entry["library_only"]), ("lossy", "convert", False))

    def test_delete_cover_queues_both_jpegs_without_changing_the_playlist(self):
        from playlist_cover_cache import cache_record_path, process_cover_deletions
        from snapshot_requests import cover_delete_request_file

        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Small, playlist_id: small, m3u_name: Small.m3u8, enabled: false}]")
        supplied = root / "supplied"
        supplied.mkdir()
        (supplied / "small.jpg").write_bytes(b"\xff\xd8\xffsupplied")
        other = supplied / "other.jpg"
        other.write_bytes(b"\xff\xd8\xffother")
        export = root / "Small.jpg"
        export.write_bytes((supplied / "small.jpg").read_bytes())
        m3u = root / "Small.m3u8"
        m3u.write_text("#EXTM3U\n")
        requests = root / "requests"
        requests.mkdir()
        endpoint = "/api/playlists/small/delete-cover"
        with (
            patch("dashboard_auth.urls.CONFIG_FILE", config),
            patch("playlist_writer.PLAYLIST_DIR", root),
            patch("playlist_writer.PLAYLIST_COVER_DIR", supplied),
            patch("state_store.STATE_DIR", root / "state"),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
        ):
            cache = cache_record_path("small")
            cache.parent.mkdir(parents=True)
            cache.write_text('{"m3u_name": "Small.m3u8"}')
            signed_out = csrf_token(self.client.get("/login/", secure=True))
            self.assertEqual(self.client.post(endpoint, secure=True, HTTP_X_CSRFTOKEN=signed_out).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(self.client.post(endpoint, secure=True).status_code, 403)
            csrf = csrf_token(self.client.get("/", secure=True))
            self.assertEqual(self.client.get(endpoint, secure=True).status_code, 405)
            self.assertEqual(self.client.post(endpoint, secure=True, HTTP_X_CSRFTOKEN=csrf).status_code, 202)
            self.assertTrue(export.exists())
            self.assertTrue(cover_delete_request_file("small").is_file())
            row, = self.client.get("/api/status", secure=True).json()["playlists"]
            self.assertEqual(row["local_cover"], {"available": True, "deletion": "pending"})

            process_cover_deletions(config, requests)

            self.assertFalse(export.exists())
            self.assertFalse((supplied / "small.jpg").exists())
            self.assertFalse(cache.exists())
            self.assertFalse(cover_delete_request_file("small").exists())
            self.assertTrue(other.is_file())
            self.assertEqual(m3u.read_text(), "#EXTM3U\n")
            row, = self.client.get("/api/status", secure=True).json()["playlists"]
            self.assertEqual(row["local_cover"], {"available": False, "deletion": None})
            self.assertEqual(self.client.post(endpoint, secure=True, HTTP_X_CSRFTOKEN=csrf).status_code, 409)

    def test_playlist_cover_requires_authentication_and_serves_the_export_jpeg(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Something, playlist_id: fixture, m3u_name: Something.m3u8}]")
        jpeg = b"\xff\xd8\xfftest-cover"
        (root / "Something.jpg").write_bytes(jpeg)
        path = "/api/playlists/fixture/cover"
        self.assertEqual(self.client.get(path, secure=True).status_code, 401)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        with (
            patch("dashboard_auth.urls.CONFIG_FILE", config),
            patch("playlist_writer.PLAYLIST_DIR", root),
            patch("state_store.STATE_DIR", root / "state"),
        ):
            status = self.client.get("/api/status", secure=True)
            cover_url = status.json()["playlists"][0]["cover_sidecar_url"]
            self.assertTrue(cover_url.startswith(path + "?v="))
            response = self.client.get(path, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Content-Type"], "image/jpeg")
            self.assertEqual(response.content, jpeg)
            self.assertEqual(self.client.get("/api/playlists/unknown/cover", secure=True).status_code, 404)

    def test_saved_track_routes_require_authentication(self):
        paths = (
            "/api/tracks?q=album&artist=Bjork&album=Debut&playlist=other&format=FLAC",
            "/api/playlists/fixture/tracks?offset=20&limit=20&status=incorrect",
        )
        with patch("dashboard_auth.urls.tracks_response", return_value=(200, {"tracks": []})) as reader:
            for path in paths:
                self.assertEqual(self.client.get(path, secure=True).status_code, 401)
            reader.assert_not_called()

            self.assertEqual(self.post_login(self.password).status_code, 302)
            for path in paths:
                response = self.client.get(path, secure=True)
                self.assertEqual(response.status_code, 200)
                self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(reader.call_args_list[0].args[1:], (None, "album", "0", "50", ""))
            self.assertEqual(reader.call_args_list[0].kwargs,
                             {"artist": "Bjork", "album": "Debut", "playlist": "other", "file_format": "FLAC"})
            self.assertEqual(reader.call_args_list[1].args[1:], ("fixture", "", "20", "20", "incorrect"))
            token = csrf_token(self.client.get("/", secure=True))
            self.assertEqual(self.client.post(paths[0], secure=True, HTTP_X_CSRFTOKEN=token).status_code, 405)

    def test_track_file_details_require_sign_in_and_accept_only_saved_relative_paths(self):
        from state_store import save_track_file_report

        endpoint = "/api/track-file"
        root = Path(self.enterContext(TemporaryDirectory()))
        with patch("state_store.STATE_DIR", root):
            save_track_file_report({"/private/song.opus": {
                "library_path": "Artist/song.opus", "format": "OPUS", "size_bytes": 1000,
                "fingerprint": [1, 2, 3], "metadata": {"codec": "Opus"},
            }})
            self.assertEqual(self.client.get(endpoint, {"path": "Artist/song.opus"}, secure=True).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            response = self.client.get(endpoint, {"path": "Artist/song.opus"}, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(response.json(), {"library_path": "Artist/song.opus", "format": "OPUS", "size_bytes": 1000, "lyrics": [],
                                               "metadata": {"codec": "Opus", "source": None}, "audio": None, "links": [], "edit": None})
            self.assertEqual(self.client.get(endpoint, {"path": "/private/song.opus"}, secure=True).status_code, 400)
            self.assertEqual(self.client.get(endpoint, {"path": "other.opus"}, secure=True).status_code, 404)

    def test_lyrics_and_their_settings_need_a_sign_in_and_a_token(self):
        from playlist_config import _write_playlist_settings
        from state_store import save_library_songs

        root = Path(self.enterContext(TemporaryDirectory()))
        config, requests, media = root / "settings.sqlite3", root / "requests", root / "media"
        requests.mkdir()
        media.mkdir()
        _write_playlist_settings([], config)
        for context in (patch("dashboard_auth.urls.CONFIG_FILE", config), patch("state_store.STATE_DIR", root / "state"),
                        patch("song_edit_page.MEDIA_DIR", media), patch("track_manager.MEDIA_DIR", media),
                        patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)})):
            self.enterContext(context)
        (media / "Song.lrc").write_text("[00:01.00] Line")
        save_library_songs({1: {"path": str(media / "Song.flac"), "title": "Song", "artist": "Artist", "album": ""}})
        settings, lyrics = "/api/settings/lyrics", "/api/songs/lyrics"
        chosen = {"keep": "both", "look_up": True, "songs": "all", "plain": False}

        def post(url, body, token):
            return self.client.post(url, body, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)

        token = csrf_token(self.client.get("/login/", secure=True))
        for url, body in ((settings, chosen), (lyrics, {"id": 1, "lyrics": ""})):
            self.assertEqual((self.client.get(url, secure=True).status_code, post(url, body, token).status_code), (401, 401))
        self.assertEqual(self.post_login(self.password).status_code, 302)
        for url in (settings, lyrics):
            self.assertEqual(self.client.post(url, {}, content_type="application/json", secure=True).status_code, 403)
        token = csrf_token(self.client.get("/", secure=True))

        self.assertEqual(self.client.get(settings, secure=True).json(), {
            "keep": "beside", "look_up": True, "songs": "playlists", "plain": True, "editable": True, "library_only": False})
        self.assertEqual(post(settings, {**chosen, "keep": "cloud"}, token).status_code, 400)
        self.assertEqual(post(settings, chosen, token).json(), {**chosen, "editable": True, "library_only": False})
        self.assertEqual(self.client.get(settings, secure=True).json()["keep"], "both")
        with patch("dashboard_auth.urls.CONFIG_FILE", root / "playlists.yaml"):
            self.assertFalse(self.client.get(settings, secure=True).json()["editable"])
            self.assertEqual(post(settings, chosen, token).status_code, 503)

        response = self.client.get(lyrics, {"id": 1}, secure=True)
        self.assertEqual(response.json(), {"beside": {"text": "[00:01.00] Line", "synced": True}, "inside": None, "removed": False,
                                           "instrumental": False})
        self.assertIn("no-store", response.headers["Cache-Control"])
        self.assertEqual(self.client.get(lyrics, {"id": 2}, secure=True).status_code, 404)
        for body in ("[" * 100_000, "{", '{"id": 1}'):
            self.assertEqual(self.client.post(lyrics, body, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token).status_code, 400)

    @contextmanager
    def library_songs(self, *names):
        """Save a file report for these songs and mount them as the dashboard's library."""
        from state_store import save_track_file_report

        root = Path(self.enterContext(TemporaryDirectory()))
        library, state = root / "library", root / "state"
        for name in names:
            (library / name).parent.mkdir(parents=True, exist_ok=True)
            (library / name).write_bytes(f"audio of {name}".encode())
        state.mkdir()
        with patch("state_store.STATE_DIR", state), patch("library_audio.MEDIA_DIR", library):
            save_track_file_report({name: {"library_path": name, "format": Path(name).suffix[1:].upper(), "size_bytes": 9,
                                           "metadata": {"codec": "FLAC"}} for name in names})
            yield library

    def test_library_audio_is_served_to_signed_in_users_from_the_saved_report(self):
        endpoint = "/api/track-audio"
        names = {"Artist/Song é.flac": "audio/flac", "Artist/song.MP3": "audio/mpeg", "Artist/song.m4a": "audio/mp4",
                 "Artist/song.opus": "audio/ogg", "Artist/song.wma": "application/octet-stream"}
        with self.library_songs(*names) as library:
            (library / "private.flac").write_bytes(b"not in the report")
            self.assertEqual(self.client.get(endpoint, {"path": "Artist/song.MP3"}, secure=True).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            for name, content_type in names.items():
                with self.subTest(name):
                    response = self.client.get(endpoint, {"path": name}, secure=True)
                    self.assertEqual((response.status_code, response["Content-Type"]), (200, content_type))
                    self.assertEqual(b"".join(response.streaming_content), f"audio of {name}".encode())
                    self.assertIn("no-store", response["Cache-Control"])
                    self.assertTrue(response["Content-Disposition"].startswith("inline"))
                    self.assertTrue(self.client.get("/api/track-file", {"path": name}, secure=True).json()["audio"])
            response = self.client.get(endpoint, {"path": "Artist/song.MP3"}, secure=True, HTTP_RANGE="bytes=0-4")
            self.assertEqual((response.status_code, b"".join(response.streaming_content)), (206, b"audio"))
            response = self.client.head(endpoint, {"path": "Artist/song.MP3"}, secure=True)
            self.assertEqual((response.status_code, response["Content-Length"], response.streaming), (200, "24", False))
            for path, code in (("private.flac", 404), ("Artist/../private.flac", 400), ("../state/.track-files.json", 400),
                               (str(library / "Artist/song.MP3"), 400), ("Artist", 404), ("", 400), ("a\0b", 400)):
                with self.subTest(path):
                    self.assertEqual(self.client.get(endpoint, {"path": path}, secure=True).status_code, code)
            token = csrf_token(self.client.get("/", secure=True))
            self.assertEqual(self.client.post(endpoint, secure=True, HTTP_X_CSRFTOKEN=token).status_code, 405)

    def test_library_audio_follows_no_links_and_needs_the_library(self):
        endpoint = "/api/track-audio"
        with self.library_songs("Artist/song.flac", "Linked/song.flac", "gone.flac", "folder.flac", "pipe.flac") as library:
            self.post_login(self.password)
            outside = library.parent / "outside"
            outside.mkdir()
            (outside / "song.flac").write_bytes(b"secret")
            (library / "Artist/song.flac").unlink()
            (library / "Artist/song.flac").symlink_to(outside / "song.flac")
            (library / "Linked/song.flac").unlink()
            (library / "Linked").rmdir()
            (library / "Linked").symlink_to(outside)
            for name in ("gone.flac", "folder.flac", "pipe.flac"):
                (library / name).unlink()
            (library / "folder.flac").mkdir()
            os.mkfifo(library / "pipe.flac")
            for name in ("Artist/song.flac", "Linked/song.flac", "gone.flac", "folder.flac", "pipe.flac"):
                with self.subTest(name):
                    self.assertEqual(self.client.get(endpoint, {"path": name}, secure=True).status_code, 404)
                    self.assertIs(self.client.get("/api/track-file", {"path": name}, secure=True).json()["audio"], False)
            (library / "gone.flac").write_bytes(b"back")
            self.assertTrue(self.client.get("/api/track-file", {"path": "gone.flac"}, secure=True).json()["audio"])
            with patch("library_audio.MEDIA_DIR", library.parent / "not mounted"):
                self.assertEqual(self.client.get(endpoint, {"path": "gone.flac"}, secure=True).status_code, 404)
                self.assertIsNone(self.client.get("/api/track-file", {"path": "gone.flac"}, secure=True).json()["audio"])

    def test_the_cover_in_a_library_song_is_served_as_a_picture_only(self):
        endpoint = "/api/track-cover"
        with self.library_songs("song.flac") as library, patch("own_music_page.embedded_picture", return_value=b"\xff\xd8\xffjpeg") as picture:
            (library / "private.flac").write_bytes(b"not in the report")
            self.assertEqual(self.client.get(endpoint, {"path": "song.flac"}, secure=True).status_code, 401)
            self.post_login(self.password)
            response = self.client.get(endpoint, {"path": "song.flac"}, secure=True)
            self.assertEqual((response.status_code, response["Content-Type"], response.content), (200, "image/jpeg", b"\xff\xd8\xffjpeg"))
            for path, code in (("private.flac", 404), ("../state/.track-files.json", 400), ("", 400)):
                self.assertEqual(self.client.get(endpoint, {"path": path}, secure=True).status_code, code)
            for data in (b"<svg onload=alert(1)>", b""):
                picture.return_value = data
                self.assertEqual(self.client.get(endpoint, {"path": "song.flac"}, secure=True).status_code, 404)

    def test_metadata_requires_sign_in_and_a_token_and_takes_large_covers(self):
        from state_store import save_library_songs

        requests = Path(self.enterContext(TemporaryDirectory()))
        image = BytesIO()
        Image.new("RGB", (20, 20)).save(image, format="JPEG")
        cover = image.getvalue() + bytes(4 * 1024 * 1024)
        change = json.dumps({"songs": {"1": {"title": "Better"}}})
        with (self.library_songs("song.flac") as library, patch("track_manager.MEDIA_DIR", library),
              patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)})):
            save_library_songs({1: {"path": str(library / "song.flac"), "title": "Song", "artist": "", "album": ""}})
            token = csrf_token(self.client.get("/login/", secure=True))
            self.assertEqual(self.client.get("/api/songs/metadata", {"ids": "1"}, secure=True).status_code, 401)
            for endpoint, body, kind in (("cover", cover, "application/octet-stream"), ("metadata", change, "application/json")):
                self.assertEqual(self.client.post(f"/api/songs/{endpoint}", body, kind, secure=True, headers={"X-CSRFToken": token}).status_code, 401)
            self.post_login(self.password)
            token = csrf_token(self.client.get("/", secure=True))
            self.assertEqual(self.client.post("/api/songs/cover", cover, "application/octet-stream", secure=True).status_code, 403)
            self.assertEqual(self.client.post("/api/songs/metadata", change, "application/json", secure=True).status_code, 403)
            self.assertEqual(list(requests.iterdir()), [])
            self.assertEqual(self.client.get("/api/songs/metadata", {"ids": "1"}, secure=True).json()["songs"][0]["name"], "song.flac")
            headers = {"X-CSRFToken": token}
            response = self.client.post("/api/songs/cover", cover, "application/octet-stream", secure=True, headers=headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual((requests / f"song-cover-{response.json()['cover']}").read_bytes(), cover)
            response = self.client.post("/api/songs/metadata", "[", "application/json", secure=True, headers=headers)
            self.assertEqual(response.status_code, 400)

    def test_a_song_search_requires_sign_in_and_a_token(self):
        requests = Path(self.enterContext(TemporaryDirectory()))
        search = json.dumps({"text": "Some song"})
        with patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}):
            headers = {"X-CSRFToken": csrf_token(self.client.get("/login/", secure=True))}
            self.assertEqual(self.client.post("/api/songs/search", search, "application/json", secure=True, headers=headers).status_code, 401)
            self.assertEqual(self.client.get("/api/songs/search", {"id": "0" * 32}, secure=True).status_code, 401)
            self.post_login(self.password)
            self.assertEqual(self.client.post("/api/songs/search", search, "application/json", secure=True).status_code, 403)
            self.assertEqual(list(requests.iterdir()), [])
            headers = {"X-CSRFToken": csrf_token(self.client.get("/", secure=True))}
            response = self.client.post("/api/songs/search", search, "application/json", secure=True, headers=headers)
            self.assertEqual(response.status_code, 202)
            waiting = self.client.get("/api/songs/search", {"id": response.json()["id"]}, secure=True)
            self.assertEqual((waiting.status_code, waiting.json()["done"]), (200, False))
            self.assertEqual(self.client.get("/api/songs/search", secure=True).status_code, 404)
            with patch("dashboard_auth.urls.wanted_songs.known_results", return_value=(200, {"done": True})) as known:
                self.assertEqual(self.client.get("/api/songs/search", {"id": "a" * 32, "known": "1"}, secure=True).json(), {"done": True})
            self.assertEqual(known.call_args.args[1], "a" * 32)
            self.assertEqual(self.client.post("/api/songs/search", "[", "application/json", secure=True, headers=headers).status_code, 400)
            self.assertEqual(len(list(requests.iterdir())), 1)

    def test_long_audio_is_sent_in_parts(self):
        with self.library_songs("song.flac") as library, patch("dashboard_auth.ranged_files.PART_SIZE", 10):
            self.post_login(self.password)
            audio = bytes(range(25))
            (library / "song.flac").write_bytes(audio)
            received = b""
            for start, end in ((0, 9), (10, 19), (20, 24)):
                response = self.client.get("/api/track-audio", {"path": "song.flac"}, secure=True, HTTP_RANGE=f"bytes={start}-")
                self.assertEqual((response.status_code, response["Content-Range"]), (206, f"bytes {start}-{end}/25"))
                self.assertEqual(response["Content-Length"], str(end - start + 1))
                received += b"".join(response.streaming_content)
            self.assertEqual(received, audio)

    def test_track_artwork_requires_sign_in_and_serves_only_cached_jpeg(self):
        from io import BytesIO

        from PIL import Image

        root = Path(self.enterContext(TemporaryDirectory()))
        directory = root / ".track-artwork"
        directory.mkdir()
        filename = "a" * 64 + ".jpg"
        artwork = BytesIO()
        Image.new("RGB", (10, 10), "blue").save(artwork, format="JPEG")
        (directory / filename).write_bytes(artwork.getvalue())
        (directory / ("b" * 64 + ".jpg")).symlink_to(directory / filename)
        endpoint = "/api/track-artwork/"
        with patch("state_store.STATE_DIR", root):
            self.assertEqual(self.client.get(endpoint + filename, secure=True).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            response = self.client.get(endpoint + filename, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Content-Type"], "image/jpeg")
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual(response.content, artwork.getvalue())
            self.assertEqual(self.client.get(endpoint + "b" * 64 + ".jpg", secure=True).status_code, 404)
            self.assertEqual(self.client.get(endpoint + "unknown.jpg", secure=True).status_code, 404)

    @contextmanager
    def service_log(self):
        """Use a folder of this test for the monitor's log and for the dashboard's own."""
        root = Path(self.enterContext(TemporaryDirectory()))
        [handler] = [handler for handler in logging.getLogger().handlers if isinstance(handler, LogFile)]
        with (
            patch("state_store.STATE_DIR", root / "state"),
            patch.dict("os.environ", {"BEETLIST_DASHBOARD_AUTH_DB": str(root / "accounts" / "auth.sqlite3")}),
            patch.object(handler, "directory", root / "accounts"), patch.object(handler, "repeats", {}), patch("sys.stderr"),
        ):
            (root / "accounts").mkdir()
            yield root

    def test_service_logs_need_a_sign_in_and_merge_the_dashboards_errors(self):
        with self.service_log() as root, patch("dashboard_auth.urls.status_response", return_value=(503, {"error": "The state is unreadable"})):
            LogFile(root / "state").handle(logging.LogRecord("monitor", logging.INFO, "", 0, "The monitor started", (), None))
            for endpoint in ("/api/service-logs", "/api/service-logs/download"):
                self.assertEqual(self.client.get(endpoint, secure=True).status_code, 401)
            # Without a sign-in nobody can fill the log.
            self.assertEqual(self.client.get("/api/status", secure=True).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(self.client.get("/api/status?token=private", secure=True).status_code, 503)

            response = self.client.get("/api/service-logs", secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertIn("no-store", response.headers["Cache-Control"])
            self.assertEqual([(row["part"], row["level"], row["text"], row.get("details")) for row in response.json()["entries"]], [
                ("dashboard", "error", ["GET /api/status failed (503)"], "The state is unreadable"),
                ("monitor", "info", ["The monitor started"], None)])
            self.assertNotIn("private", response.content.decode())
            rows = self.client.get("/api/service-logs?part=monitor&search=started", secure=True).json()["entries"]
            self.assertEqual(len(rows), 1)
            self.assertEqual(self.client.get("/api/service-logs?level=unknown", secure=True).status_code, 400)

    def test_the_log_can_be_downloaded_as_text(self):
        with self.service_log() as root:
            LogFile(root / "state").handle(logging.LogRecord("monitor", logging.INFO, "", 0, "The monitor started", (), None))
            self.post_login(self.password)
            response = self.client.get("/api/service-logs/download?level=info", secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Content-Type"], "text/plain; charset=utf-8")
            self.assertRegex(response.headers["Content-Disposition"], r'^attachment; filename="beetlist-log-\d{8}-\d{6}\.txt"$')
            self.assertIn("The monitor started", b"".join(response.streaming_content).decode())
            self.assertEqual(self.client.get("/api/service-logs/download?part=unknown", secure=True).status_code, 400)

    def test_an_unexpected_dashboard_error_is_logged_once_with_its_place(self):
        with self.service_log(), patch("dashboard_auth.urls.status_response", side_effect=RuntimeError("broken")):
            self.post_login(self.password)
            self.client.raise_request_exception = False
            self.assertEqual(self.client.get("/api/status", secure=True).status_code, 500)
            [row] = self.client.get("/api/service-logs", secure=True).json()["entries"]
            self.assertEqual((row["level"], row["text"]), ("error", ["GET /api/status failed"]))
            self.assertIn("RuntimeError: broken", row["details"])
            self.assertIn("urls.py", row["details"])

    def test_a_visitor_cannot_fill_the_log_with_wrong_host_names(self):
        with self.service_log():
            for number in range(3):
                self.assertEqual(self.client.get("/login/", secure=True, HTTP_HOST=f"wrong{number}.example").status_code, 400)
            self.post_login(self.password)
            self.assertEqual(self.client.get("/api/service-logs", secure=True).json()["entries"], [])

    def test_a_failing_log_view_does_not_fill_the_log(self):
        with self.service_log(), patch("dashboard_auth.urls.service_logs_response", return_value=(503, {"error": "unreadable"})):
            self.post_login(self.password)
            self.assertEqual(self.client.get("/api/service-logs", secure=True).status_code, 503)
        with self.service_log():
            self.assertEqual(self.client.get("/api/service-logs", secure=True).json()["entries"], [])

    def test_orphan_grace_period_uses_sqlite_and_requires_csrf(self):
        from orphan_settings import load_leaving_rule
        from playlist_config import import_playlist_settings

        root = Path(self.enterContext(TemporaryDirectory()))
        yaml_path = root / "playlists.yaml"
        yaml_path.write_text("playlists: []")
        config = root / "settings.sqlite3"
        import_playlist_settings(yaml_path, config)
        endpoint = "/api/settings/orphan-policy"

        self.assertEqual(self.client.get(endpoint, secure=True).status_code, 401)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        token = csrf_token(self.client.get("/", secure=True))

        report = {"maintenance_enabled": True, "tracks": []}
        with patch("dashboard_auth.urls.CONFIG_FILE", config), patch("orphan_settings.load_orphan_report", return_value=report):
            self.assertEqual(self.client.get(endpoint, secure=True).json()["grace_days"], 14)
            self.assertEqual(self.client.post(endpoint, {"grace_days": 21}, secure=True).status_code, 403)
            for value in (True, -1, "7", 1.5, 36501):
                response = self.client.post(endpoint, {"grace_days": value}, content_type="application/json",
                                            secure=True, HTTP_X_CSRFTOKEN=token)
                self.assertEqual(response.status_code, 400)
            for days in (21, 0):
                response = self.client.post(endpoint, {"grace_days": days}, content_type="application/json",
                                            secure=True, HTTP_X_CSRFTOKEN=token)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json()["grace_days"], days)
                self.assertEqual(load_leaving_rule(config).grace_days, days)

            policy = {"grace_days": 14, "orphan_trash_days": 30, "incorrect_copy_days": None,
                      "superseded_copy_days": 60}
            response = self.client.post(endpoint, policy, content_type="application/json",
                                        secure=True, HTTP_X_CSRFTOKEN=token)
            self.assertEqual(response.status_code, 200)
            self.assertEqual({key: response.json()[key] for key in policy}, policy)
            response = self.client.post(endpoint, {"grace_days": 15}, content_type="application/json",
                                        secure=True, HTTP_X_CSRFTOKEN=token)
            self.assertEqual(response.json()["orphan_trash_days"], 30)
            self.assertEqual(response.json()["incorrect_copy_days"], None)
            for invalid in (False, 0, "20"):
                response = self.client.post(endpoint, {**policy, "incorrect_copy_days": invalid},
                                            content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)
                self.assertEqual(response.status_code, 400)
            self.assertEqual(self.client.get(endpoint, secure=True).json()["grace_days"], 15)

        with patch("dashboard_auth.urls.CONFIG_FILE", yaml_path):
            self.assertFalse(self.client.get(endpoint, secure=True).json()["editable"])
            response = self.client.post(endpoint, {"grace_days": 21}, content_type="application/json",
                                        secure=True, HTTP_X_CSRFTOKEN=token)
            self.assertEqual(response.status_code, 503)

    def test_the_choice_for_songs_that_leave_the_playlists(self):
        import state_store
        from datetime import datetime, timedelta, timezone
        from orphan_settings import load_leaving_rule
        from playlist_config import import_playlist_settings

        root = Path(self.enterContext(TemporaryDirectory()))
        (root / "playlists.yaml").write_text("playlists: []")
        config = root / "settings.sqlite3"
        import_playlist_settings(root / "playlists.yaml", config)
        self.enterContext(patch.object(state_store, "STATE_DIR", root / "state"))
        self.enterContext(patch("dashboard_auth.urls.CONFIG_FILE", config))
        self.assertEqual(self.post_login(self.password).status_code, 302)
        token = csrf_token(self.client.get("/", secure=True))

        def save(code=200, **values):
            response = self.client.post("/api/settings/orphan-policy", {
                "orphan_trash_days": 30, "incorrect_copy_days": None, "superseded_copy_days": None, **values},
                content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)
            self.assertEqual(response.status_code, code, response.content)
            return response.json()

        def publish(automatic=True, *removed):
            now = datetime.now(timezone.utc)
            state_store.save_orphan_report({"maintenance_enabled": automatic, "tracks": [
                {"file": f"{days}.flac", "status": "waiting", "orphaned_at": (now - timedelta(days=days)).isoformat()} for days in removed]
                + [{"file": "x.flac", "status": "in_trash", "orphaned_at": (now - timedelta(days=99)).isoformat()}]})

        policy = self.client.get("/api/settings/orphan-policy", secure=True).json()
        self.assertEqual((policy["choice"], policy["days"], policy["grace_days"]), ("days", 14, 14))
        for wrong in ({"choice": "later", "days": 3}, {"choice": "days", "days": 0}, {"choice": "keep"}, {"choice": "keep", "days": 3, "earlier": "maybe"},
                      {"choice": "keep", "days": 3, "other": 1}):
            save(400, **wrong)
        publish(True, 1, 6, 10, 20)
        # Only songs that the new choice moves, and the old one didn't, are worth a question.
        self.assertEqual(save(409, choice="now", days=14)["due"], 3)
        self.assertEqual(save(409, choice="days", days=5)["due"], 2)
        self.assertEqual(load_leaving_rule(config).choice, "days")
        self.assertEqual(save(choice="days", days=20)["days"], 20)
        # A page from before the choices has to ask too.
        response = self.client.post("/api/settings/orphan-policy", {"grace_days": 5}, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)
        self.assertEqual((response.status_code, response.json()["due"]), (409, 2))
        saved = save(choice="now", days=14, earlier="keep")
        self.assertEqual((saved["choice"], saved["days"], saved["grace_days"]), ("now", 14, 0))
        self.assertIsNotNone(load_leaving_rule(config).stays_before)
        self.assertEqual(save(choice="keep", days=14)["choice"], "keep")
        # The songs that were kept get the whole time, so there is nothing to ask.
        self.assertEqual(save(choice="days", days=5)["choice"], "days")
        save(choice="keep", days=14)
        # An unreadable report can't say what would move, but the settings can still be seen.
        (state_store.STATE_DIR / ".orphan-report.json").write_text("{")
        save(503, choice="now", days=14)
        self.assertEqual(self.client.get("/api/settings/orphan-policy", secure=True).json()["choice"], "keep")
        state_store.save_orphan_report({"maintenance_enabled": True, "leaving_known": False, "tracks": []})
        self.assertIsNone(save(409, choice="now", days=14)["due"])
        publish(False, 20)
        self.assertEqual(save(choice="now", days=14)["choice"], "now")

    def test_recent_playlist_changes_reuse_retained_history_and_require_sign_in(self):
        import state_store
        from download_history import record_audio_successes, success_entry, success_playlists

        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Something, playlist_id: something}, {name: Other, playlist_id: other}]")
        media = root / "media"
        track = {"title": "Shared recording", "artists": ["Artist"], "spotify_track_id": "shared"}
        path = str(media / "Shared.flac")
        removed = str(media / "Removed.flac")
        endpoint = "/api/playlists/something/recent-changes"

        with (
            patch("dashboard_auth.urls.CONFIG_FILE", config),
            patch("playlist_activity.MEDIA_DIR", media),
            patch("state_store.STATE_DIR", root / "state"),
        ):
            state_store.save_playlist_state("something", {"resolved": [{**track, "path": path}],
                "resolved_history": {removed: {"memberships": {"old": "2026-12-01T10:00:00+00:00"}}}})
            state_store.save_playlist_state("other", {"resolved": [{**track, "path": str(media / "Other copy.flac")}]})
            self.assertEqual(success_playlists(config, {"shared"}, library_path=path), {"shared": ["something"]})
            state_store.save_orphan_report({"tracks": [
                {"file": "Removed.flac", "title": "Removed track", "artists": [], "status": "in_trash",
                 "orphaned_at": "2026-12-08T10:00:00+00:00"},
                {"file": "other.flac", "title": "Other orphan", "orphaned_at": "2026-12-09T10:00:00+00:00"},
                {"file": "upgraded-lossy/Shared.mp3", "replacement_file": "Shared.flac",
                 "archive_reason": "superseded_by_upgrade"},
            ]})
            record_audio_successes([
                success_entry("missing", "missing:shared:p", track, "2026-12-05T10:00:00+00:00"),
                success_entry("upgrade", "superseded_by_upgrade:upgraded-lossy/Shared.mp3", track,
                              "2026-12-07T10:00:00+00:00"),
                success_entry("replacement", "mine", track, "2026-12-09T10:00:00+00:00", playlist_ids=["something"]),
                success_entry("upgrade", "theirs", track, "2026-12-09T11:00:00+00:00", playlist_ids=["other"]),
            ], config)
            self.assertEqual(self.client.get(endpoint, secure=True).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            changes = self.client.get(endpoint, secure=True).json()["changes"]
            self.assertEqual([row["kind"] for row in changes], ["replacement", "orphaned", "upgrade", "missing"])
            self.assertEqual(changes[1]["title"], "Removed track")
            self.assertEqual(set(changes[0]), {"title", "artists", "kind", "completed_at"})
            self.assertEqual(self.client.get("/api/playlists/unknown/recent-changes", secure=True).status_code, 404)
            record_audio_successes([
                success_entry("missing", f"fixture-{hour}", track, f"2026-12-10T{hour:02d}:00:00+00:00",
                              playlist_ids=["something"])
                for hour in range(12)
            ], config)
            changes = self.client.get(endpoint, secure=True).json()["changes"]
            self.assertEqual(len(changes), 10)
            self.assertEqual(changes[-1]["completed_at"], "2026-12-10T02:00:00+00:00")

    def test_earlier_playlist_changes_are_limited_to_40_events_in_the_last_30_days(self):
        from datetime import datetime, timedelta, timezone

        from playlist_activity import recent_playlist_changes

        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Fixture, playlist_id: fixture}]")
        now = datetime(2026, 12, 21, tzinfo=timezone.utc)
        entries = [
            {"id": str(index), "kind": "missing", "title": f"Track {index}", "artists": [],
             "playlist_ids": ["fixture"], "completed_at": (now - timedelta(hours=index)).isoformat()}
            for index in range(55)
        ]
        cutoff = {**entries[-1], "completed_at": (now - timedelta(days=30)).isoformat()}
        old = {**cutoff, "id": "older", "completed_at": (now - timedelta(days=30, seconds=1)).isoformat()}
        with (
            patch("state_store.STATE_DIR", root / "state"),
            patch("playlist_activity.now_utc", return_value=now),
            patch("playlist_activity.successful_audio_response", return_value=(200, {"entries": entries})) as history,
        ):
            status, result = recent_playlist_changes(config, "fixture")
            self.assertEqual(status, 200)
            self.assertEqual([row["title"] for row in result["changes"]], [f"Track {i}" for i in range(10)])
            self.assertEqual([row["title"] for row in result["earlier_changes"]], [f"Track {i}" for i in range(10, 50)])
            history.return_value = (200, {"entries": [*entries[:10], old, cutoff]})
            status, result = recent_playlist_changes(config, "fixture")
            self.assertEqual(status, 200)
            self.assertEqual([row["completed_at"] for row in result["earlier_changes"]], [cutoff["completed_at"]])

    def test_fallback_review_and_settings_require_sign_in_and_csrf(self):
        from fallback_reviews import pending_approvals, rejected_sources, review_candidate, stage_review, stage_soulseek_review
        from playlist_config import import_playlist_settings
        from state_store import save_playlist_state

        root = Path(self.enterContext(TemporaryDirectory()))
        yaml_path = root / "playlists.yaml"
        yaml_path.write_text("playlists: [{name: Something, playlist_id: something, m3u_name: Something.m3u8}]")
        config = root / "settings.sqlite3"
        import_playlist_settings(yaml_path, config)
        requests = root / "requests"
        requests.mkdir()
        track_id = "1" + "T" * 21
        track = {"spotify_track_id": track_id, "title": "Title", "artists": ["Artist"]}
        audio = b"opus fixture"
        source = "https://www.youtube.com/watch?v=abcdefghijk"
        candidate = root / "download.opus"
        candidate.write_bytes(audio)
        settings = "/api/settings/downloads"
        reviews = "/api/fallback-reviews"
        endpoint = f"/api/tracks/{track_id}/fallback-review"
        with (
            patch("dashboard_auth.urls.CONFIG_FILE", config),
            patch("state_store.STATE_DIR", root / "playlists"),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
        ):
            stage_review(track, candidate, source)
            save_playlist_state("something", {"missing": [track]})
            for url in (settings, reviews, endpoint, "/api/review-queue"):
                self.assertEqual(self.client.get(url, secure=True).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(self.client.post(endpoint, {"decision": "reject"}, secure=True).status_code, 403)
            csrf = csrf_token(self.client.get("/", secure=True))

            def post(url, payload):
                return self.client.post(url, payload, content_type="application/json",
                                        secure=True, HTTP_X_CSRFTOKEN=csrf)

            defaults = self.client.get(settings, secure=True).json()
            steps = {kind: [{"source": source, "enabled": (kind, source) != ("incorrect", "web")} for source in sources]
                     for kind, sources in download_sources.SOURCES.items()}
            self.assertEqual(defaults, {
                "steps": steps, "upgrades": "automatic", "import_web": False, "review_soulseek": True, "review_soulseek_upgrades": True,
                "keep_slskd_history": False, "downloads": True, "providers": [], "mornye": None,
                "connected": {"lossless": None, "soulseek": None, "web": None}, "editable": True})
            (root / "playlists" / ".download-sources.json").write_text(
                '{"lossless": false, "soulseek": true, "web": true, "automatic_upgrades": false, "providers": ["ext:deezer"],'
                ' "mornye": {"version": "2.3.7", "problem": "options"}}')
            shown = self.client.get(settings, secure=True).json()
            self.assertEqual((shown["upgrades"], shown["connected"], shown["providers"]),
                             ("ask", {"lossless": False, "soulseek": True, "web": True}, ["ext:deezer"]))
            steps["missing"].reverse()
            choices = {"steps": steps, "upgrades": "never", "import_web": True}
            # An older page doesn't send the reviews, and they stay on.
            self.assertEqual(post(settings, choices).json(), {**shown, **choices})
            choices.update(review_soulseek=False, review_soulseek_upgrades=False, keep_slskd_history=True)
            self.assertEqual(post(settings, choices).json(), {**shown, **choices})
            self.assertEqual(self.client.get(settings, secure=True).json(), {**shown, **choices})
            for wrong in ({}, [], {**choices, "upgrades": "sometimes"}, {**choices, "review_soulseek": "no"}, {**choices, "steps": {"missing": []}}):
                self.assertEqual(post(settings, wrong).status_code, 400)
            with patch.dict("os.environ", {"BEETLIST_LIBRARY_ONLY": "1"}):
                self.assertFalse(self.client.get(settings, secure=True).json()["downloads"])
            [row] = self.client.get(reviews, secure=True).json()["tracks"]
            self.assertEqual(row["playlists"], ["Something"])
            self.assertTrue(row["can_approve"])
            response = self.client.get(endpoint, secure=True)
            self.assertEqual(b"".join(response.streaming_content), audio)
            self.assertIn("no-store", response.headers["Cache-Control"])

            pending = self.client.get("/api/review-queue", secure=True)
            self.assertIn("no-store", pending.headers["Cache-Control"])
            self.assertEqual(pending.json()["count"], 1)
            item, = pending.json()["tracks"]
            self.assertEqual((item["kind"], item["download_url"], item["approve_url"]), ("fallback", endpoint, endpoint))
            self.assertEqual(item["source"], source)
            self.assertEqual(item["reject_url"], endpoint)
            preview = self.client.get(endpoint + "?preview=1", secure=True)
            self.assertTrue(preview["Content-Disposition"].startswith("inline"))
            self.assertEqual(b"".join(preview.streaming_content), audio)
            self.assertEqual(post(endpoint, {"decision": "reject"}).status_code, 202)
            self.assertEqual(self.client.get("/api/review-queue", secure=True).json(), {"tracks": [], "count": 0})
            self.assertEqual(post(endpoint, {"decision": "approve"}).status_code, 409)
            self.assertEqual(pending_approvals(config), {})
            self.assertIsNone(review_candidate(track_id))
            self.assertEqual(rejected_sources(track_id), {"abcdefghijk"})

            # A file from Soulseek for the same track is a FLAC.
            save_playlist_state("something", {"missing": [{**track, "duration_ms": 60}]})
            flac = root / "download.flac"
            # The smallest header that counts as FLAC: 44.1 kHz, stereo, 16 bits and no samples.
            flac.write_bytes(b"fLaC" + bytes([0x80, 0, 0, 34, 16, 0, 16, 0, *bytes(6), 0x0A, 0xC4, 0x42, 0xF0, *bytes(20)]))
            with patch("fallback_reviews.DOWNLOAD_DIR", root / "downloads"):
                self.assertTrue(stage_soulseek_review(
                    config, track_id, flac, key="peer-key", original_file="peer / Title.flac", found_as=None,
                    results=[{"provider": "slskd", "outcome": "downloaded"}], started_at="2026-12-24T20:00:00+00:00"))
            item, = self.client.get("/api/review-queue", secure=True).json()["tracks"]
            self.assertEqual((item["source"], item["provider"], item["original_file"]), (None, "slskd", "peer / Title.flac"))
            response = self.client.get(endpoint, secure=True)
            self.assertEqual(response["Content-Type"], "audio/flac")
            self.assertIn(f'filename="{track_id}.flac"', response["Content-Disposition"])
            self.assertEqual(b"".join(response.streaming_content), review_candidate(track_id).read_bytes())
            self.assertEqual(post(endpoint, {"decision": "approve"}).status_code, 202)
            self.assertEqual({key: set(ids) for key, ids in pending_approvals(config).items()}, {"something": {track_id}})

    def test_lossless_upgrade_candidate_download_is_authenticated_and_matches_the_lossy_copy(self):
        from state_store import save_audio_quality_report, save_playlist_state

        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Something, playlist_id: something}]")
        track_id = "1" + "U" * 21
        original = root / "What If.mp3"
        endpoint = f"/api/tracks/{track_id}/upgrade-review"
        approval_url = f"/api/tracks/{track_id}/upgrade-approval"
        requests = root / "requests"
        requests.mkdir()
        folder = root / "lossless-upgrades" / track_id
        folder.mkdir(parents=True)
        candidate = folder / "candidate.flac"
        audio = b"fLaCfixture candidate"
        candidate.write_bytes(audio)
        record_path = folder / "retry.json"
        record = {"status": "staged", "spotify_track_id": track_id,
                  "current_path": str(original), "candidate": candidate.name}
        record_path.write_text(json.dumps(record))

        with (
            patch("dashboard_auth.urls.CONFIG_FILE", config),
            patch("state_store.STATE_DIR", root / "playlists"),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
        ):
            save_playlist_state("something", {"resolved": [{"spotify_track_id": track_id, "path": str(original)}]})
            save_audio_quality_report({"tracks": [{"title": "What If?", "path": str(original), "format": "MP3"}]})
            self.assertEqual(self.client.get(endpoint, secure=True).status_code, 401)
            signed_out = csrf_token(self.client.get("/login/", secure=True))
            self.assertEqual(self.client.post(approval_url, secure=True, HTTP_X_CSRFTOKEN=signed_out).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(self.client.post(approval_url, secure=True).status_code, 403)
            csrf = csrf_token(self.client.get("/", secure=True))
            for view in ("/api/lossy", "/api/playlists/something/lossy"):
                [row] = self.client.get(view, secure=True).json()["tracks"]
                self.assertEqual(row["upgrade_review_url"], endpoint)
                self.assertEqual(row["upgrade_approve_url"], approval_url)
                self.assertNotIn("path", row)
            response = self.client.get(endpoint, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.headers["Content-Type"], "audio/flac")
            self.assertIn("What If (upgrade review).flac", response.headers["Content-Disposition"])
            self.assertEqual(b"".join(response.streaming_content), audio)
            self.assertIn("no-store", response.headers["Cache-Control"])

            pending = self.client.get("/api/review-queue", secure=True).json()
            self.assertEqual(pending["count"], 1)
            item, = pending["tracks"]
            self.assertEqual((item["kind"], item["download_url"], item["approve_url"]), ("upgrade", endpoint, approval_url))
            # Another song of the same file has to be decided about first.
            songs = [{"spotify_track_id": key, "title": "What If?", "path": str(original)} for key in (track_id, "1" + "V" * 21)]
            save_playlist_state("something", {"resolved": songs})
            [item] = self.client.get("/api/review-queue", secure=True).json()["tracks"]
            self.assertEqual((item["scopes"], [song["title"] for song in item["shared_with"]]), (["all", "one"], ["What If?"]))
            for body in ({}, {"scope": "both"}, {"scope": ["all"]}):
                response = self.client.post(approval_url, body, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=csrf)
                self.assertEqual((response.status_code, "Choose which songs" in response.json()["error"]), (409, True))
            self.assertEqual(list(requests.glob("approve-upgrade-*.json")), [])
            save_playlist_state("something", {"resolved": songs[:1]})
            for _ in range(2):
                response = self.client.post(approval_url, secure=True, HTTP_X_CSRFTOKEN=csrf)
                self.assertEqual(response.status_code, 202)
            self.assertEqual(self.client.get("/api/review-queue", secure=True).json(), {"tracks": [], "count": 0})
            [approval] = requests.glob("approve-upgrade-*.json")
            self.assertEqual(json.loads(approval.read_text())["original_path"], str(original))
            self.assertEqual(candidate.read_bytes(), audio)
            [row] = self.client.get("/api/lossy", secure=True).json()["tracks"]
            self.assertEqual(row["upgrade_status"], "approved")
            self.assertNotIn("upgrade_approve_url", row)

            record_path.write_text(json.dumps({**record, "current_path": str(root / "Other.mp3")}))
            self.assertEqual(self.client.post(approval_url, secure=True, HTTP_X_CSRFTOKEN=csrf).status_code, 409)
            self.assertEqual(self.client.get(endpoint, secure=True).status_code, 404)
            self.assertNotIn("upgrade_review_url", self.client.get("/api/lossy", secure=True).json()["tracks"][0])

            record_path.write_text(json.dumps(record))
            outside = root / "outside.flac"
            candidate.rename(outside)
            candidate.symlink_to(outside)
            self.assertEqual(self.client.get(endpoint, secure=True).status_code, 404)

    def staged_reviews_fixture(self):
        """Stage one review of each kind and return their folders and URLs."""
        from state_store import save_playlist_state
        from track_replacements import library_copy_id

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        media, requests, state = root / "media", root / "requests", root / "state"
        for folder in (media, requests):
            folder.mkdir()
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Something, playlist_id: something}]")
        upgrade, replacement, fallback = "1" + "U" * 21, "1" + "R" * 21, "1" + "F" * 21
        originals = {upgrade: media / "What If.mp3", replacement: media / "Wrong.flac"}
        for context in (
            patch("dashboard_auth.urls.CONFIG_FILE", config),
            patch("state_store.STATE_DIR", state / "playlists"),
            patch("track_replacements.STATE_ROOT", state),
            patch("track_replacements.MEDIA_DIR", media),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
        ):
            self.enterContext(context)
        save_playlist_state("something", {
            "resolved": [{"spotify_track_id": key, "title": path.stem, "path": str(path), "duration_ms": 168800}
                         for key, path in originals.items()],
            "missing": [{"spotify_track_id": fallback, "title": "Missing", "duration_ms": 168800}],
        })
        copy_id = library_copy_id(originals[replacement])
        candidates = {
            "upgrade": state / "lossless-upgrades" / upgrade / "candidate.flac",
            "replacement": state / "track-replacements" / copy_id / replacement / "candidate.flac",
            "fallback": state / "fallback-reviews" / fallback / "candidate.opus",
        }
        for kind, path in candidates.items():
            path.parent.mkdir(parents=True)
            path.write_bytes(f"0123456789 {kind}".encode())
        (candidates["upgrade"].parent / "retry.json").write_text(json.dumps({
            "status": "staged", "spotify_track_id": upgrade, "candidate": "candidate.flac",
            "current_path": str(originals[upgrade]),
            "providers": [{"provider": "ext:tidal-web", "outcome": "not_found"}, {"provider": "ext:deezer", "outcome": "downloaded"}],
        }))
        (candidates["fallback"].parent / "record.json").write_text(json.dumps({
            "sha256": "0" * 64, "title": "Missing", "artists": [], "source": "https://www.youtube.com/watch?v=abcdefghijk",
            "staged_at": "2026-01-01T00:00:00+00:00",
        }))
        (requests / f"replacement-{copy_id}.json").write_text(json.dumps({
            "track_id": replacement, "status": "staged",
            "review_file": candidates["replacement"].relative_to(state).as_posix(),
            "attempts": [{"status": "staged", "providers": [{"provider": "ytptube", "outcome": "downloaded"}]}],
        }))
        return state, candidates, {
            "upgrade": (f"/api/tracks/{upgrade}/upgrade-rejection", {}),
            "replacement": (f"/api/tracks/{replacement}/replacement", {"action": "reject", "copy_id": copy_id}),
        }

    def review_queue(self):
        response = self.client.get("/api/review-queue", secure=True)
        self.assertEqual(response.status_code, 200, response.content)
        return {track["kind"]: track for track in response.json()["tracks"]}

    def test_rejecting_an_upgrade_or_replacement_requires_sign_in_and_removes_the_review(self):
        _, candidates, rejections = self.staged_reviews_fixture()

        def post(url, body, **headers):
            return self.client.post(url, body, content_type="application/json", secure=True, **headers)

        signed_out = csrf_token(self.client.get("/login/", secure=True))
        for url, body in rejections.values():
            self.assertEqual(post(url, body, HTTP_X_CSRFTOKEN=signed_out).status_code, 401)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        token = csrf_token(self.client.get("/", secure=True))
        self.assertEqual(set(self.review_queue()), {"upgrade", "replacement", "fallback"})
        for kind, (url, body) in rejections.items():
            with self.subTest(kind):
                self.assertEqual(self.client.get("/api/tracks/" + "1" + "U" * 21 + "/upgrade-rejection", secure=True).status_code, 405)
                self.assertEqual(post(url, body).status_code, 403)
                review = self.review_queue()[kind]
                self.assertEqual((review["reject_url"], review["rejection"]), (url, body))
                response = post(url, body, HTTP_X_CSRFTOKEN=token)
                self.assertEqual((response.status_code, response.json()), (202, {"status": "rejected"}))
                self.assertIn("no-store", response["Cache-Control"])
                self.assertNotIn(kind, self.review_queue())
                self.assertEqual(post(url, body, HTTP_X_CSRFTOKEN=token).status_code, 409)
                self.assertTrue(candidates[kind].is_file())

    def save_check(self, state, review_id, staged, **result):
        from audio_check_worker import review_key

        info = staged.stat()
        folder = state / "audio-checks" / review_key(review_id)
        folder.mkdir(parents=True)
        (folder / "result.json").write_text(json.dumps({
            "candidate_signature": [info.st_size, info.st_mtime_ns], "current_signature": None, **result,
        }))
        return folder

    def test_review_queue_describes_audio_checks_without_exposing_paths(self):
        from audio_check_worker import review_key

        state, candidates, _ = self.staged_reviews_fixture()
        measured = {
            "codec": "FLAC", "bit_depth": 16, "sample_rate_hz": 44100, "bitrate_bps": 821000, "size_bytes": 17248456,
            "seconds": 168.8, "content_up_to_hz": 21000, "rumble_db": -79.5, "cutoff_hz": None, "vinyl_tag": None,
            "bands": {"12000": -50.0},
        }
        warning = {"code": "different", "text": "Audio differs from your current copy (52% similar)."}
        upgrade_id = "upgrade:" + "1" + "U" * 21
        folder = self.save_check(state, upgrade_id, candidates["upgrade"], candidate=measured,
                                 current={**measured, "codec": "MP3", "bit_depth": None}, similarity=0.52, warnings=[warning])
        for name in ("candidate.png", "current.png"):
            (folder / name).write_bytes(b"\x89PNG " + name.encode())
        (folder / "current.mp3").write_bytes(b"current audio")
        os.utime(candidates["fallback"], (0, 0))
        self.post_login(self.password)
        response = self.client.get("/api/review-queue", secure=True)
        self.assertNotIn(str(state.parent), response.content.decode())
        queue = self.review_queue()

        self.assertEqual((queue["upgrade"]["provider"], queue["replacement"]["provider"]), ("ext:deezer", "ytptube"))
        comparison = queue["upgrade"]["comparison"]
        base = f"/api/reviews/{folder.name}"
        shown = {key: value for key, value in measured.items() if key not in ("bands", "cutoff_hz", "vinyl_tag")}
        self.assertEqual(comparison, {
            "state": "ready", "expected_seconds": 168.8, "similarity": 0.52, "warnings": [warning],
            "candidate": {**shown, "spectrum_url": f"{base}/candidate/spectrum",
                          "audio_url": queue["upgrade"]["download_url"] + "?preview=1"},
            "current": {**shown, "codec": "MP3", "bit_depth": None, "spectrum_url": f"{base}/current/spectrum",
                        "audio_url": f"{base}/current/audio"},
        })
        self.assertEqual(queue["replacement"]["comparison"]["state"], "checking")
        self.assertEqual(queue["fallback"]["comparison"]["state"], "unavailable")
        self.assertEqual(queue["fallback"]["comparison"]["warnings"], [])
        self.save_check(state, queue["replacement"]["id"], candidates["replacement"], error=True)
        self.assertEqual(self.review_queue()["replacement"]["comparison"]["state"], "unavailable")

        # An incorrect track should sound different, but the other warnings still count.
        vinyl = {"code": "vinyl", "text": "Possible vinyl: the file's tags say “Vinyl”."}
        rmtree(state / "audio-checks" / review_key(queue["replacement"]["id"]))
        self.save_check(state, queue["replacement"]["id"], candidates["replacement"], candidate=measured, current=measured,
                        similarity=0.52, warnings=[vinyl, warning])
        comparison = self.review_queue()["replacement"]["comparison"]
        self.assertEqual((comparison["warnings"], comparison["similarity"]), ([vinyl], 0.52))

        for url, body, content_type in (
            (f"{base}/candidate/spectrum", b"\x89PNG candidate.png", "image/png"),
            (f"{base}/current/audio", b"current audio", "audio/mpeg"),
        ):
            with self.subTest(url):
                self.assertEqual(self.client_class().get(url, secure=True).status_code, 401)
                served = self.client.get(url, secure=True)
                self.assertEqual((served.status_code, served["Content-Type"]), (200, content_type))
                self.assertEqual(b"".join(served.streaming_content), body)
                self.assertIn("no-store", served["Cache-Control"])
        self.assertEqual(self.client.get(f"{base}/candidate/audio", secure=True).status_code, 404)
        self.assertEqual(self.client.get("/api/reviews/" + "0" * 64 + "/current/audio", secure=True).status_code, 404)
        for name, url in (("candidate.png", "candidate/spectrum"), ("current.mp3", "current/audio")):
            (folder / name).unlink()
            (folder / name).symlink_to(candidates["upgrade"])
            self.assertEqual(self.client.get(f"{base}/{url}", secure=True).status_code, 404)

    def test_review_audio_supports_seeking(self):
        _, candidates, _ = self.staged_reviews_fixture()
        self.post_login(self.password)
        for kind, track in self.review_queue().items():
            url = track["comparison"]["candidate"]["audio_url"]
            audio = candidates[kind].read_bytes()
            size = len(audio)
            for header, start, end in (("bytes=0-3", 0, 3), ("bytes=4-", 4, size - 1), ("bytes=-4", size - 4, size - 1),
                                       ("bytes=2-9999", 2, size - 1)):
                with self.subTest(kind=kind, header=header):
                    response = self.client.get(url, secure=True, HTTP_RANGE=header)
                    self.assertEqual(response.status_code, 206)
                    self.assertEqual(response["Content-Range"], f"bytes {start}-{end}/{size}")
                    self.assertEqual(response["Content-Length"], str(end - start + 1))
                    self.assertEqual(b"".join(response.streaming_content), audio[start:end + 1])
                    self.assertIn("no-store", response["Cache-Control"])
            response = self.client.get(url, secure=True, HTTP_RANGE="bytes=999999-")
            self.assertEqual((response.status_code, response["Content-Range"]), (416, f"bytes */{size}"))
            for header in ("bytes=0-1,3-4", "bytes=5-2", "bytes=-", "items=0-1"):
                response = self.client.get(url, secure=True, HTTP_RANGE=header)
                self.assertEqual((response.status_code, response["Accept-Ranges"]), (200, "bytes"))
                self.assertTrue(response["Content-Disposition"].startswith("inline"))
                self.assertEqual(b"".join(response.streaming_content), audio)

    def test_incorrect_track_request_stages_review_copy_and_preserves_original(self):
        from audio_jobs import run_audio_jobs
        from lossless_upgrades import stage_due_upgrade
        from spotiflac_download import DurationMismatch
        from state_store import load_playlist_state, save_playlist_state
        from track_replacements import library_copy_id
        from ytptube_fallback import YTPTubeHTTPError

        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "playlists.yaml"
        source = "1" + "A" * 21
        endpoint = f"/api/tracks/{source}/replacement"
        config.write_text("playlists: [{name: First, playlist_id: first, library_only: true}, "
                          "{name: Second, playlist_id: second, enabled: false}]")
        media = root / "media"
        media.mkdir()
        original = media / "shared.flac"
        original.write_bytes(b"fixture original")
        review_url = f"{endpoint}/{library_copy_id(original)}/review"
        expected_source = "https://www.youtube.com/watch?v=abcdefghijk"
        requests = root / "requests"
        requests.mkdir()
        saved = {"title": "Incorrect audio", "spotify_track_id": source, "path": str(original), "duration_ms": 180000}

        def stage(track, duration, directory, *, provider_outcomes, artwork_source, was_reported):
            self.assertEqual((track, duration, was_reported), (saved, 180000, True))
            self.assertEqual(artwork_source, original)
            if download.call_count == 1:
                provider_outcomes.append({"provider": "ext:deezer", "outcome": "http_error", "http_status": 503})
                raise RuntimeError("Provider fixture failed")
            provider_outcomes.append({"provider": "ext:amazon", "outcome": "downloaded"})
            candidate = directory / "candidate.flac"
            candidate.write_bytes(b"fixture candidate")
            return candidate

        with (
            patch("dashboard_auth.urls.CONFIG_FILE", config),
            patch("state_store.STATE_DIR", root / "state" / "playlists"),
            patch("track_replacements.STATE_ROOT", root / "state"),
            patch("lossless_upgrades.STATE_ROOT", root / "state"),
            patch("lossless_upgrades.MEDIA_DIR", media),
            patch("track_replacements.MEDIA_DIR", media),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests), "BEETLIST_YTPTUBE_SOURCES_FILE": "",
                                      "BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader"}),
            patch("lossless_upgrades.stage_candidate", side_effect=stage) as download,
            patch("ytptube_fallback.download_approved_fallback", side_effect=YTPTubeHTTPError(503)) as fallback,
        ):
            save_playlist_state("first", {"resolved": [saved]})
            save_playlist_state("second", {"resolved": [{**saved, "spotify_track_id": "1" + "B" * 21}]})
            self.assertEqual(self.client.get(endpoint, secure=True).status_code, 401)
            self.assertEqual(self.client.get(review_url, secure=True).status_code, 401)
            history_path = "/api/download-history"
            self.assertEqual(self.client.get(history_path, secure=True).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(self.client.get(history_path, secure=True).json(), {"attempts": []})
            self.assertEqual(self.client.post(endpoint, secure=True).status_code, 403)

            token = csrf_token(self.client.get("/", secure=True))
            [copy] = self.client.get(endpoint, secure=True).json()["copies"]
            self.assertEqual(copy["playlists"], ["First", "Second"])
            self.assertEqual(copy["file"], "shared.flac")
            self.assertTrue(copy["waits_for_sync"])
            self.assertEqual(self.client.get(endpoint + "?playlist=second", secure=True).json()["copies"], [])
            retry = "/api/playlists/first/retry-replacements"
            headers = {"HTTP_X_CSRFTOKEN": token}
            self.assertEqual(self.client.post(retry, secure=True).status_code, 403)
            self.assertEqual(self.client.post("/api/playlists/second/retry-replacements",
                                              secure=True, **headers).status_code, 409)
            self.assertEqual(self.client.post(retry, secure=True, **headers).json(), {"queued": 0})
            def report(url):
                return self.client.post(
                    endpoint + "?playlist=first", {"copy_id": copy["copy_id"], "source_url": url},
                    content_type="application/json", secure=True, **headers,
                )

            for invalid in (
                "https://example.test/abcdefghijk", "https://www.youtube.com/playlist?list=fixture",
                "https://soundcloud.com/artist/sets/album", "https://soundcloud.com/artist/tracks",
                "https://soundcloud.com/artist/track/s-private-token", "https://artist.bandcamp.com/album/album",
                "https://artist.bandcamp.com.example.test/track/track", 123,
            ):
                self.assertEqual(report(invalid).status_code, 400)
            for _ in range(2):
                self.assertEqual(report("  https://youtu.be/abcdefghijk?si=fixture  ").status_code, 202)
            self.assertEqual(self.client.get(review_url, secure=True).status_code, 404)
            request = requests / f"replacement-{copy['copy_id']}.json"
            job = json.loads(request.read_text())
            self.assertEqual(job["source_url"], expected_source)
            job.pop("attempts")
            legacy_finished_at = "2026-01-01T08:30:00+00:00"
            request.write_text(json.dumps({**job, "status": "failed", "finished_at": legacy_finished_at}))
            self.assertEqual(self.client.post(retry, secure=True, **headers).json(), {"queued": 1})
            self.assertEqual(self.client.post(retry, secure=True, **headers).json(), {"queued": 0})
            run_audio_jobs(config, automatic=True, stage_upgrades=False)
            download.assert_not_called()
            self.assertEqual(self.client.get(endpoint, secure=True).json()["copies"][0]["status"], "waiting_for_sync")
            with patch("lossless_upgrades.tagged_fallback", return_value=True):
                stage_due_upgrade(config)
            download.assert_not_called()

            config.write_text(config.read_text().replace("playlist_id: second, enabled: false",
                                                         "playlist_id: second, library_only: false"))
            run_audio_jobs(config, automatic=False, stage_upgrades=False)
            download.assert_not_called()
            save_playlist_state("second", {"resolved": [saved]})
            [copy] = self.client.get(endpoint + "?playlist=first", secure=True).json()["copies"]
            self.assertEqual(copy["status"], "queued")
            self.assertEqual(copy["source_url"], expected_source)
            self.assertFalse(copy["waits_for_sync"])
            with self.assertLogs("track_replacements", "ERROR") as logged:
                run_audio_jobs(config, automatic=False, stage_upgrades=False)
            self.assertIn("Provider fixture failed", logged.output[0])
            run_audio_jobs(config, automatic=False, stage_upgrades=False)
            download.assert_called_once()
            [copy] = self.client.get(endpoint, secure=True).json()["copies"]
            self.assertEqual(copy["status"], "failed")
            fallback.assert_called_once_with(saved, on_status=None, source_url=expected_source)
            failed, legacy = copy["attempts"]
            self.assertLessEqual(failed["started_at"], failed["finished_at"])
            self.assertEqual(failed["providers"], [
                {"provider": "ext:deezer", "outcome": "http_error", "http_status": 503},
                {"provider": "ytptube", "outcome": "http_error", "http_status": 503},
            ])
            self.assertEqual(legacy, {"finished_at": legacy_finished_at, "status": "failed", "providers": []})
            self.assertEqual(self.client.post(retry, secure=True, **headers).json(), {"queued": 1})
            with patch("track_replacements.validate_audio", side_effect=DurationMismatch(180, 184.5)):
                run_audio_jobs(config, automatic=False, stage_upgrades=False)
            [copy] = self.client.get(endpoint, secure=True).json()["copies"]
            self.assertEqual(copy["status"], "staged")
            self.assertEqual(copy["duration_warning"], {"expected_seconds": 180, "received_seconds": 184.5})
            staged, *history = copy["attempts"]
            self.assertEqual(history, [failed, legacy])
            self.assertEqual(staged["providers"], [{"provider": "ext:amazon", "outcome": "downloaded"}])
            response = self.client.get(history_path, secure=True)
            self.assertIn("no-store", response.headers["Cache-Control"])
            entries = response.json()["attempts"]
            self.assertEqual(entries, [
                {**attempt, "kind": "replacement", "track_id": source, "title": "Incorrect audio", "artists": []}
                for attempt in [staged, failed]
            ])
            self.assertEqual(self.client.post(retry, secure=True, **headers).json(), {"queued": 0})
            self.assertTrue(copy["review_available"])
            pending = self.client.get("/api/review-queue", secure=True).json()
            self.assertEqual(pending["count"], 1)
            item, = pending["tracks"]
            self.assertEqual(item["kind"], "replacement")
            self.assertEqual(item["download_url"], review_url)
            self.assertEqual(item["approve_url"], endpoint)
            self.assertEqual(item["approval"], {"action": "approve", "copy_id": copy["copy_id"]})
            response = self.client.get(review_url, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "audio/flac")
            self.assertEqual(response["Content-Disposition"], 'attachment; filename="shared (review).flac"')
            self.assertIn("no-store", response["Cache-Control"])
            self.assertEqual(b"".join(response.streaming_content), b"fixture candidate")
            response.close()

            job = json.loads(request.read_text())
            candidate = root / "state" / job["review_file"]
            opus = candidate.with_suffix(".opus")
            job["review_file"] = opus.relative_to(root / "state").as_posix()
            request.write_text(json.dumps(job))
            opus.symlink_to(original)
            self.assertEqual(self.client.get(review_url, secure=True).status_code, 404)
            opus.unlink()
            opus.write_bytes(b"fixture opus")
            response = self.client.get(review_url, secure=True)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response["Content-Type"], "audio/ogg")
            self.assertEqual(response["Content-Disposition"], 'attachment; filename="shared (review).opus"')
            self.assertEqual(b"".join(response.streaming_content), b"fixture opus")
            response.close()
            edit = {"copy_id": copy["copy_id"], "action": "save_source",
                    "source_url": " https://soundcloud.com/example-artist/example-track?si=discard "}
            self.assertEqual(self.client.post(endpoint, edit, content_type="application/json",
                                              secure=True, **headers).json(), {"status": "saved"})
            self.assertEqual(self.client.get(endpoint, secure=True).json()["copies"][0]["source_url"],
                             "https://soundcloud.com/example-artist/example-track")
            approval = {"copy_id": copy["copy_id"], "action": "approve"}
            self.assertEqual(self.client.post(endpoint, approval, content_type="application/json",
                                              secure=True).status_code, 403)
            for _ in range(2):
                response = self.client.post(endpoint, approval, content_type="application/json", secure=True, **headers)
                self.assertEqual(response.status_code, 202)
            [approved] = self.client.get(endpoint, secure=True).json()["copies"]
            self.assertEqual(approved["status"], "approved")
            queued_approval = json.loads(request.read_text())
            self.assertEqual(queued_approval["original_path"], str(original))
            request.write_text(json.dumps({**queued_approval, "apply_retry_at": "2099-01-01T00:00:00+00:00",
                                           "apply_error": "library_db"}))
            self.assertEqual(self.client.post(retry, secure=True, **headers).json(), {"queued": 1})
            self.assertEqual(json.loads(request.read_text()), queued_approval)
            self.assertEqual(self.client.post(retry, secure=True, **headers).json(), {"queued": 0})
            self.assertEqual(original.read_bytes(), b"fixture original")
            self.assertEqual(load_playlist_state("first")["resolved"], [saved])

    def test_other_names_for_a_missing_track(self):
        from playlist_config import import_playlist_settings
        from snapshot_requests import missing_search_file
        from state_store import save_playlist_state

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        requests = root / "requests"
        requests.mkdir()
        yaml, config, track_id = root / "playlists.yaml", root / "settings.sqlite3", "1" + "T" * 21
        yaml.write_text("playlists: [{name: Something, playlist_id: something, m3u_name: Something.m3u8}]")
        import_playlist_settings(yaml, config)
        for context in (
            patch("dashboard_auth.urls.CONFIG_FILE", config), patch("state_store.STATE_DIR", root / "state" / "playlists"),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
        ):
            self.enterContext(context)
        save_playlist_state("something", {"missing": [
            {"spotify_track_id": track_id, "title": "Название", "artists": ["Группа"], "duration_ms": 1000}]})
        url = f"/api/tracks/{track_id}/names"
        self.assertEqual(self.client.get(url, secure=True).status_code, 401)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        headers = {"HTTP_X_CSRFTOKEN": csrf_token(self.client.get("/", secure=True))}

        def post(**names):
            return self.client.post(url, names, content_type="application/json", secure=True, **headers)

        saved = {"title": "Название", "artist": "Группа", "added_title": "", "added_artist": ""}
        self.assertEqual(self.client.get(url, secure=True).json(), saved)
        self.assertEqual(post(title="Name", artist="").json(), {"queued": True})
        self.assertTrue(missing_search_file(track_id).is_file())
        self.assertEqual(self.client.get(url, secure=True).json(), {**saved, "added_title": "Name"})
        missing_search_file(track_id).unlink()
        self.assertEqual(post(title="", artist="").json(), {"queued": False})
        self.assertFalse(missing_search_file(track_id).exists())
        save_playlist_state("something", {"missing": []})
        self.assertEqual(self.client.get(url, secure=True).status_code, 404)
        self.assertEqual(post(title="Name", artist="").status_code, 404)

    def test_other_names_are_saved_and_searched(self):
        import soulseek_queue
        from playlist_config import import_playlist_settings
        from snapshot_requests import claim_request_file, request_pending, requested_at, upgrade_retry_file
        from state_store import _write_json, save_audio_quality_report, save_playlist_state
        from track_replacements import library_copy_id

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        media, requests = root / "media", root / "requests"
        requests.mkdir()
        yaml, config, track_id, path = root / "playlists.yaml", root / "settings.sqlite3", "1" + "T" * 21, media / "Song.opus"
        yaml.write_text("playlists: [{name: Something, playlist_id: something, m3u_name: Something.m3u8}]")
        import_playlist_settings(yaml, config)
        for context in (
            patch("dashboard_auth.urls.CONFIG_FILE", config), patch("state_store.STATE_DIR", root / "state" / "playlists"),
            patch("status_api.MEDIA_DIR", media), patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
        ):
            self.enterContext(context)
        save_playlist_state("something", {"resolved": [
            {"spotify_track_id": track_id, "title": "Название", "artists": ["Группа"], "path": str(path), "duration_ms": 1000}]})
        save_audio_quality_report({"tracks": [{"path": "Song.opus", "title": "Название", "artist": "Группа", "format": "Opus"}]})
        copy_id = library_copy_id(path)
        url = f"/api/tracks/{track_id}/names/{copy_id}"

        def post(body, token, target=url):
            return self.client.post(target, body, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)

        token = csrf_token(self.client.get("/login/", secure=True))
        self.assertEqual(self.client.get(url, secure=True).status_code, 401)
        self.assertEqual(post({"title": "Name", "artist": ""}, token).status_code, 401)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        self.assertEqual(self.client.post(url, {}, content_type="application/json", secure=True).status_code, 403)
        token = csrf_token(self.client.get("/", secure=True))
        [row] = self.client.get("/api/lossy", secure=True).json()["tracks"]
        self.assertNotIn("names_url", row)
        _write_json(soulseek_queue.state_path(), {})
        [row] = self.client.get("/api/lossy", secure=True).json()["tracks"]
        self.assertEqual(row["names_url"], url)

        saved = {"title": "Название", "artist": "Группа", "added_title": "", "added_artist": ""}
        self.assertEqual(self.client.get(url, secure=True).json(), saved)
        for body in ({"title": "?!", "artist": ""}, {"title": "x" * 201, "artist": ""}, {"title": "Name"}, []):
            self.assertEqual(post(body, token).status_code, 400)
        self.assertEqual(self.client.get(url, secure=True).json(), saved)
        marker = upgrade_retry_file(track_id, copy_id)
        self.assertEqual(post({"title": "Name", "artist": "Band"}, token).json(), {"queued": True})
        self.assertTrue(request_pending(marker))
        self.assertEqual(self.client.get(url, secure=True).json(), {**saved, "added_title": "Name", "added_artist": "Band"})
        os.utime(marker, (1, 1))
        self.assertEqual(post({"title": "Better name", "artist": "Band"}, token).json(), {"queued": True})
        self.assertGreater(requested_at(marker).year, 2000)
        claimed = claim_request_file(marker)
        self.assertEqual(post({"title": "Best name", "artist": "Band"}, token).json(), {"queued": True})
        self.assertTrue(marker.is_file())
        claimed.unlink()
        marker.unlink()
        self.assertEqual(post({"title": "", "artist": ""}, token).json(), {"queued": False})
        self.assertFalse(request_pending(marker))
        for wrong in (url[:-1] + ("0" if url[-1] != "0" else "1"), url.replace(track_id, "1" + "U" * 21)):
            self.assertEqual(self.client.get(wrong, secure=True).status_code, 404)
            self.assertEqual(post({"title": "Name", "artist": ""}, token, wrong).status_code, 404)
        with patch("dashboard_auth.urls.CONFIG_FILE", yaml):
            self.assertNotIn("names_url", self.client.get("/api/lossy", secure=True).json()["tracks"][0])
            self.assertEqual(post({"title": "Name", "artist": ""}, token).status_code, 503)

    def test_possible_transcodes_need_sign_in_and_a_csrf_token(self):
        import better_copies
        import library_checks
        from playlist_config import import_playlist_settings
        from state_store import _write_json, save_playlist_state

        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        media, requests = root / "media", root / "requests"
        requests.mkdir()
        yaml, config, track_id = root / "playlists.yaml", root / "settings.sqlite3", "1" + "T" * 21
        yaml.write_text("playlists: [{name: Something, playlist_id: something, m3u_name: Something.m3u8}]")
        import_playlist_settings(yaml, config)
        for context in (
            patch("dashboard_auth.urls.CONFIG_FILE", config), patch("state_store.STATE_DIR", root / "state" / "playlists"),
            patch("possible_transcodes.MEDIA_DIR", media), patch("track_manager.MEDIA_DIR", media),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
        ):
            self.enterContext(context)
        save_playlist_state("something", {"resolved": [{"spotify_track_id": track_id, "title": "Fake", "path": str(media / "Fake.flac"), "duration_ms": 1000}]})
        _write_json(library_checks.report_path(), {"total": 1, "checked": 1, "complete": True, "generated_at": None, "files": {
            "Fake.flac": {"title": "Fake", "artist": "Artist", "digest": "flac:1", "signature": [1, 2],
                          "cutoff_hz": 16000, "content_up_to_hz": 16000, "vinyl_tag": None}}})
        key = library_checks.finding_id("Fake.flac", "flac:1")
        (library_checks.checks_root() / f"{key}.png").write_bytes(b"\x89PNG")
        listing, setting, spectrum = "/api/possible-transcodes", "/api/settings/library-check", f"/api/possible-transcodes/{key}/spectrum"
        judging, acting = "/api/settings/better-copies", "/api/manager/actions"

        def post(url, body, token):
            return self.client.post(url, body, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)

        token = csrf_token(self.client.get("/login/", secure=True))
        for url in (listing, spectrum, "/api/manager/tracks"):
            self.assertEqual(self.client.get(url, secure=True).status_code, 401)
        self.assertEqual(post(listing, {"action": "look", "ids": [key]}, token).status_code, 401)
        self.assertEqual(post(acting, {"action": "look", "ids": [key]}, token).status_code, 401)
        self.assertEqual(post(setting, {"enabled": True}, token).status_code, 401)
        self.assertEqual(post(judging, {"review_refused": True}, token).status_code, 401)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        for url in (listing, setting, judging):
            self.assertEqual(self.client.post(url, {}, content_type="application/json", secure=True).status_code, 403)
        token = csrf_token(self.client.get("/", secure=True))

        report = self.client.get(listing, secure=True).json()
        self.assertEqual((report["enabled"], report["editable"], report["tracks"][0]["id"]), (False, True, key))
        self.assertNotIn(str(root), json.dumps(report))
        response = self.client.get(spectrum, secure=True)
        self.assertEqual((response.headers["Content-Type"], b"".join(response.streaming_content)), ("image/png", b"\x89PNG"))
        self.assertEqual(self.client.get(f"/api/possible-transcodes/{'0' * 64}/spectrum", secure=True).status_code, 404)

        self.assertEqual(post(setting, {"enabled": "yes"}, token).status_code, 400)
        self.assertEqual(post(setting, {"enabled": True}, token).status_code, 200)
        self.assertTrue(self.client.get(listing, secure=True).json()["enabled"])
        self.assertEqual(post(judging, {"review_refused": 1}, token).status_code, 400)
        self.assertFalse(self.client.get(listing, secure=True).json()["review_refused"])
        self.assertEqual(post(judging, {"review_refused": True}, token).json(), {"review_refused": True})
        self.assertTrue(self.client.get(listing, secure=True).json()["review_refused"])
        for body in ({"action": "delete", "ids": [key]}, {"action": "look", "ids": "all"}, {"action": "look", "ids": [1]}, []):
            self.assertEqual(post(listing, body, token).status_code, 400)
        self.assertEqual(post(listing, {"action": "look", "ids": ["0" * 64]}, token).json(), {"statuses": {}})

        report = self.client.get("/api/manager/tracks?quality=transcode", secure=True).json()
        self.assertEqual([(row["title"], row["actions"]) for row in report["tracks"]], [("Fake", ["look", "fine", "report"])])
        self.assertNotIn(str(root), json.dumps(report))
        self.assertEqual(self.client.get("/api/manager/tracks?show=bad", secure=True).status_code, 400)
        self.assertEqual(post(acting, {"action": "fine", "ids": [report["tracks"][0]["id"]]}, "").status_code, 403)
        for body in ([], {"action": []}, {"action": [], "ids": ["x"]}, {"action": "fine", "ids": "all"},
                     {"action": "fine", "ids": ["x"], "playlist": ["something"]}):
            self.assertEqual(post(acting, body, token).status_code, 400)
        self.assertEqual(post(acting, {"action": "stop", "ids": [report["tracks"][0]["id"]]}, token).json()["skipped"],
                         {report["tracks"][0]["id"]: "changed"})
        scoped = {"action": "stop", "ids": [report["tracks"][0]["id"]], "playlist": "something"}
        self.assertEqual(post(acting, scoped, token).json()["tracks"][0]["position"], 1)
        self.assertEqual(better_copies.saved_marks(config), {})
        self.assertEqual(post(listing, {"action": "look", "ids": [key]}, token).json(), {"statuses": {key: "looking"}})
        self.assertEqual(list(better_copies.saved_marks(config)), [track_id])

        self.assertTrue(self.client.get(listing, secure=True).json()["tracks"][0]["retry_queued"])
        for request in requests.iterdir():
            request.unlink()
        self.assertEqual(post(listing, {"action": "again", "ids": [key]}, token).json(), {"statuses": {key: "looking"}})
        self.assertEqual({path.name.rsplit("-", 1)[0] for path in requests.iterdir()}, {"forget-refused", f"retry-lossless-{track_id}"})
        retry = self.client.get(listing, secure=True).json()["tracks"][0]["retry_url"]
        self.assertEqual(post(retry, {}, token).status_code, 202)
        self.assertTrue(self.client.get(listing, secure=True).json()["tracks"][0]["retry_queued"])
        post(listing, {"action": "reset", "ids": [key]}, token)
        self.assertEqual(post(retry, {}, token).status_code, 409)

        with patch("dashboard_auth.urls.CONFIG_FILE", yaml):
            self.assertEqual(post(listing, {"action": "look", "ids": [key]}, token).status_code, 503)
            self.assertEqual(post(setting, {"enabled": True}, token).status_code, 503)
            self.assertEqual(post(judging, {"review_refused": True}, token).status_code, 503)

    def test_a_flawed_upgrade_can_be_approved_while_the_search_goes_on(self):
        from better_copies import saved_marks
        from playlist_config import import_playlist_settings

        state, candidates, _ = self.staged_reviews_fixture()
        root = state.parent
        yaml, config = root / "with-exports.yaml", root / "settings.sqlite3"
        yaml.write_text("playlists: [{name: Something, playlist_id: something, m3u_name: Something.m3u8}]")
        import_playlist_settings(yaml, config)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        token = csrf_token(self.client.get("/", secure=True))
        warned = {"candidate": {}, "current": None, "similarity": None, "warnings": [{"code": "transcode", "text": "Possible transcode"}]}
        for settings, result, offered in ((config, warned, True), (config, {**warned, "warnings": []}, False),
                                          (root / "playlists.yaml", warned, False)):
            with self.subTest(settings=settings.name, warnings=result["warnings"]):
                with patch("dashboard_auth.urls.CONFIG_FILE", settings), patch("status_api.load_result", return_value=result):
                    self.assertEqual({kind: row.get("can_keep_looking", False) for kind, row in self.review_queue().items()},
                                     {"upgrade": offered, "replacement": False, "fallback": False})
        url = f"/api/tracks/{'1' + 'U' * 21}/upgrade-approval"
        requests = root / "requests"
        with patch("dashboard_auth.urls.CONFIG_FILE", config):
            self.assertEqual(self.client.post(url, {"keep_looking": True}, content_type="application/json", secure=True,
                                              HTTP_X_CSRFTOKEN=token).status_code, 503)
            self.assertEqual(list(requests.glob("approve-upgrade-*.json")), [])
            # A FLAC header is enough to identify the audio.
            candidates["upgrade"].write_bytes(b"fLaC\x80\0\0\x22\x10\0\x10\0" + bytes(6)
                                              + (44100 << 44 | 1 << 41 | 15 << 36 | 44100).to_bytes(8) + (7).to_bytes(16))
            for body in ([], {"keep_looking": "yes"}):
                self.assertEqual(self.client.post(url, body, content_type="application/json", secure=True,
                                                  HTTP_X_CSRFTOKEN=token).status_code, 400)
            # The review window approves an upgrade without details.
            for body in ("", {}):
                # Unlike a browser, the test client leaves out the content type of an empty body.
                self.assertEqual(self.client.post(url, body, content_type="application/json", CONTENT_TYPE="application/json",
                                                  secure=True, HTTP_X_CSRFTOKEN=token).status_code, 202)
                next(requests.glob("approve-upgrade-*.json")).unlink()
            self.assertEqual(self.client.post(url, {"keep_looking": True}, content_type="application/json", secure=True,
                                              HTTP_X_CSRFTOKEN=token).status_code, 202)
        self.assertEqual(len(list(requests.glob("approve-upgrade-*.json"))), 1)
        self.assertEqual(saved_marks(config), {"1" + "U" * 21: (root / "media" / "What If.flac", f"flac:{7:032x}")})

    def test_an_upgrade_can_be_rejected_while_the_current_file_is_marked_as_fine(self):
        from file_choices import requested
        from state_store import save_library_songs

        state, candidates, _ = self.staged_reviews_fixture()
        original = state.parent / "media" / "What If.mp3"
        self.assertEqual(self.post_login(self.password).status_code, 302)
        token = csrf_token(self.client.get("/", secure=True))
        current = self.review_queue()["upgrade"]
        self.assertFalse(current["can_keep_copy"])
        save_library_songs({3: {"path": str(original), "title": "What If", "artist": "", "album": ""}})
        self.assertTrue(self.review_queue()["upgrade"]["can_keep_copy"])
        self.assertNotIn("can_keep_copy", self.review_queue()["replacement"])

        def reject(body):
            return self.client.post(current["reject_url"], body, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token).status_code

        self.assertEqual((reject({"keep_copy": "yes"}), requested()), (400, {}))
        self.assertEqual((reject({"keep_copy": True}), requested()), (202, {3: (original, "fine")}))
        self.assertNotIn("upgrade", self.review_queue())

    def test_a_playlists_totals_need_a_sign_in(self):
        self.staged_reviews_fixture()
        self.assertEqual(self.client.get("/api/playlists/something/totals", secure=True).status_code, 401)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        self.assertEqual(self.client.get("/api/playlists/something/totals", secure=True).json()["files"], 2)
        self.assertEqual(self.client.get("/api/playlists/unknown/totals", secure=True).status_code, 404)

    def test_can_queue_lossless_retry_for_a_specific_enabled_lossy_copy(self):
        from runtime_paths import MEDIA_DIR
        from snapshot_requests import claimed_request_file, upgrade_retry_file
        from state_store import save_audio_quality_report, save_playlist_state
        from track_replacements import library_copy_id

        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Library, playlist_id: library, library_only: true, m3u_name: library.m3u8}]")
        track_id = "a" * 22
        copy = MEDIA_DIR / "fixture.opus"
        copy_id = library_copy_id(copy)
        url = f"/api/tracks/{track_id}/upgrade-retry/{copy_id}"
        with (
            patch("dashboard_auth.urls.CONFIG_FILE", config),
            patch("state_store.STATE_DIR", root / "state"),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(root)}),
        ):
            save_audio_quality_report({"tracks": [{"path": str(copy), "format": "Opus"}]})
            save_playlist_state("library", {"resolved": [{"spotify_track_id": track_id, "path": str(copy),
                                                          "duration_ms": 60000}]})
            marker = upgrade_retry_file(track_id, copy_id)
            token = csrf_token(self.client.get("/login/", secure=True))
            self.assertEqual(self.client.post(url, secure=True, HTTP_X_CSRFTOKEN=token).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            token = csrf_token(self.client.get("/", secure=True))
            self.assertEqual(self.client.post(url, secure=True).status_code, 403)
            self.assertFalse(marker.exists())
            headers = {"HTTP_X_CSRFTOKEN": token}
            [row] = self.client.get("/api/playlists/library/lossy", secure=True).json()["tracks"]
            self.assertEqual(row["upgrade_retry_url"], url)
            self.assertFalse(row["upgrade_retry_queued"])
            self.assertEqual(self.client.post(url, secure=True, **headers).status_code, 202)
            marker.rename(claimed_request_file(marker))
            self.assertTrue(self.client.get("/api/lossy", secure=True).json()["tracks"][0]["upgrade_retry_queued"])
            self.assertEqual(self.client.post(url, secure=True, **headers).status_code, 202)
            self.assertFalse(marker.exists())
            config.write_text(config.read_text().replace("library_only: true", "enabled: false"))
            self.assertEqual(self.client.post(url, secure=True, **headers).status_code, 409)

    def test_missing_source_requires_authenticated_playlist_and_retains_canonical_link(self):
        from state_store import save_playlist_state

        root = Path(self.enterContext(TemporaryDirectory()))
        config = root / "playlists.yaml"
        config.write_text("playlists: [{name: Library, playlist_id: library, m3u_name: library.m3u8}]")
        track_id = "a" * 22
        url = f"/api/playlists/library/missing/{track_id}/fallback"
        with (
            patch("dashboard_auth.urls.CONFIG_FILE", config),
            patch("state_store.STATE_DIR", root / "state"),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(root)}),
        ):
            track = {"spotify_track_id": track_id, "title": "Fixture", "artists": ["Artist"]}
            save_playlist_state("library", {"tracks": [track], "missing": [track]})
            token = csrf_token(self.client.get("/login/", secure=True))

            def post(source, csrf):
                return self.client.post(url, {"source_url": source}, content_type="application/json",
                                        secure=True, HTTP_X_CSRFTOKEN=csrf)

            source = "https://artist.bandcamp.com/track/title"
            self.assertEqual(post(source, token).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            token = csrf_token(self.client.get("/", secure=True))
            self.assertEqual(post(source, "").status_code, 403)
            self.assertEqual(post("https://example.test/track/title", token).status_code, 400)
            self.assertEqual(post(" " + source + "?extra=value ", token).status_code, 202)
            [row] = self.client.get("/api/playlists/library/missing", secure=True).json()["tracks"]
            self.assertEqual(row["fallback_source"], {"status": "queued", "url": source})
            [row] = self.client.get("/api/tracks?status=missing", secure=True).json()["tracks"]
            self.assertEqual(row["fallback_playlist_id"], "library")
            self.assertEqual(row["fallback_source"]["url"], source)
            with patch.dict("os.environ", {"BEETLIST_YTPTUBE_ALLOW_WEB_URLS": "1"}):
                web_source = "https://music.example.net/track?recording=fixture"
                self.assertContains(self.client.get("/", secure=True), 'id="manual-web-urls-enabled"')
                (root / f"missing-source-{track_id}.json").unlink()
                self.assertEqual(post(web_source, token).json(), {"queued": True, "source_url": web_source})
            config.write_text(config.read_text().replace("m3u_name", "enabled: false, m3u_name"))
            self.assertEqual(post(source, token).status_code, 409)

    def test_favicon_is_available_on_the_sign_in_screen(self):
        login = self.client.get("/login/", secure=True)
        self.assertContains(login, 'href="/favicon.svg"')
        icon = self.client.get("/favicon.svg", secure=True)
        self.assertContains(icon, "<svg")
        self.assertEqual(icon["Content-Type"], "image/svg+xml")

    def test_login_api_and_logout(self):
        response = self.post_login(self.password, next="https://elsewhere.test/")
        self.assertRedirects(response, "/", fetch_redirect_response=False)
        cookie = response.cookies["__Host-beetlist_session"]
        self.assertTrue(cookie["secure"])
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        dashboard = self.client.get("/", secure=True)
        self.assertContains(dashboard, "Sign out")
        self.assertIn("no-store", dashboard.headers["Cache-Control"])
        with patch("dashboard_auth.urls.status_response", return_value=(200, {"playlists": []})):
            self.assertEqual(self.client.get("/api/status", secure=True).json(), {"playlists": []})
        with patch("dashboard_auth.urls.missing_tracks_response", return_value=(200, {"tracks": []})):
            self.assertEqual(self.client.get("/api/playlists/fixture-playlist/missing", secure=True).json(), {"tracks": []})
        with patch("dashboard_auth.urls.lossy_tracks_response", return_value=(200, {"tracks": []})) as reader:
            self.assertEqual(self.client.get("/api/lossy", secure=True).json(), {"tracks": []})
            self.assertIsNone(reader.call_args.args[-1])
            self.assertEqual(self.client.get("/api/playlists/fixture-playlist/lossy", secure=True).json(), {"tracks": []})
            self.assertEqual(reader.call_args.args[-1], "fixture-playlist")
        self.assertEqual(self.client.get("/logout/", secure=True).status_code, 405)
        self.assertEqual(self.client.post("/logout/", secure=True).status_code, 403)
        logout = self.client.post("/logout/", {"csrfmiddlewaretoken": csrf_token(dashboard)}, secure=True)
        self.assertRedirects(logout, "/login/", fetch_redirect_response=False)
        self.assertEqual(self.client.get("/api/status", secure=True).status_code, 401)

    def test_spotify_check_requires_authentication_and_csrf_and_coalesces_requests(self):
        directory = self.enterContext(TemporaryDirectory())
        marker = Path(directory) / "check-spotify"
        with patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": directory}):
            token = csrf_token(self.client.get("/login/", secure=True))
            signed_out = self.client.post("/api/check-spotify", secure=True, HTTP_X_CSRFTOKEN=token)
            self.assertEqual(signed_out.status_code, 401)
            self.assertFalse(marker.exists())

            self.assertEqual(self.post_login(self.password).status_code, 302)
            dashboard = self.client.get("/", secure=True)
            self.assertContains(dashboard, "Check for track changes")
            self.assertEqual(self.client.get("/api/check-spotify", secure=True).status_code, 405)
            self.assertEqual(self.client.post("/api/check-spotify", secure=True).status_code, 403)
            self.assertFalse(marker.exists())
            token = csrf_token(dashboard)
            for _ in range(2):
                response = self.client.post("/api/check-spotify", secure=True, HTTP_X_CSRFTOKEN=token)
                self.assertEqual(response.status_code, 202)
            self.assertEqual(list(Path(directory).iterdir()), [marker])

    def test_spotify_check_only_queues_an_enabled_target(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        endpoint = "/api/playlists/fixture-playlist/check-spotify"
        with (
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(directory)}),
            patch("dashboard_auth.urls.load_playlists",
                  return_value=[{"name": "Fixture", "playlist_id": "fixture-playlist"}]),
        ):
            token = csrf_token(self.client.get("/login/", secure=True))
            self.assertEqual(self.client.post(endpoint, secure=True, HTTP_X_CSRFTOKEN=token).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(self.client.post(endpoint, secure=True).status_code, 403)

            token = csrf_token(self.client.get("/", secure=True))
            unknown = "/api/playlists/unknown/check-spotify"
            self.assertEqual(self.client.post(unknown, secure=True, HTTP_X_CSRFTOKEN=token).status_code, 404)
            self.assertEqual(self.client.post(endpoint, secure=True, HTTP_X_CSRFTOKEN=token).status_code, 202)
            self.assertEqual([path.name for path in directory.iterdir()], ["check-spotify-fixture-playlist"])

    def test_audio_requests_are_scoped_and_missing_downloads_respect_library_only(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        endpoint = "/api/playlists/fixture-playlist/"
        with (
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(directory)}),
            patch("dashboard_auth.urls.load_playlists",
                  return_value=[{"playlist_id": "fixture-playlist", "library_only": True}]),
        ):
            token = csrf_token(self.client.get("/login/", secure=True))
            self.assertEqual(self.client.post(endpoint + "upgrade", secure=True, HTTP_X_CSRFTOKEN=token).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(self.client.post(endpoint + "upgrade", secure=True).status_code, 403)

            token = csrf_token(self.client.get("/", secure=True))
            self.assertEqual(self.client.post(endpoint + "download", secure=True, HTTP_X_CSRFTOKEN=token).status_code, 409)
            self.assertEqual(self.client.post(endpoint + "upgrade", secure=True, HTTP_X_CSRFTOKEN=token).status_code, 202)
            self.assertEqual([path.name for path in directory.iterdir()], ["upgrade-fixture-playlist"])

    def test_spotify_schedule_saves_require_auth_and_csrf(self):
        from playlist_config import import_playlist_settings, load_default_interval, load_playlists

        directory = Path(self.enterContext(TemporaryDirectory()))
        database = directory / "settings.sqlite3"
        source = directory / "playlists.yaml"
        source.write_text(
            "playlists: [{name: Fixture, playlist_id: fixture, m3u_name: fixture.m3u8}, "
            "{name: 'Off', playlist_id: disabled, enabled: false}]"
        )
        import_playlist_settings(source, database)
        endpoint = "/api/settings/spotify-interval"

        def save(data, path=endpoint, **headers):
            return self.client.post(path, data, content_type="application/json", secure=True, **headers)

        with patch("dashboard_auth.urls.CONFIG_FILE", database):
            token = csrf_token(self.client.get("/login/", secure=True))
            self.assertEqual(save({"interval_seconds": 3600}, HTTP_X_CSRFTOKEN=token).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(save({"interval_seconds": 3600}).status_code, 403)

            token = csrf_token(self.client.get("/", secure=True))
            header = {"HTTP_X_CSRFTOKEN": token}
            for bad in (False, None, 0, "1800", 2**31):
                self.assertEqual(save({"interval_seconds": bad}, **header).status_code, 400)
            self.assertIsNone(load_default_interval(database))
            self.assertEqual(save({"interval_seconds": 3600}, **header).status_code, 200)
            self.assertEqual(load_default_interval(database), 3600)

            playlist_endpoint = "/api/playlists/fixture/spotify-interval"
            for seconds in (0, 86400, None):
                response = save({"interval_seconds": seconds}, playlist_endpoint, **header)
                self.assertEqual(response.status_code, 200)
                row = load_playlists(database)[0]
                self.assertEqual(row.get("poll_interval_seconds"), seconds)
            self.assertNotIn("poll_interval_seconds", row)
            self.assertEqual(save({"interval_seconds": 60}, "/api/playlists/disabled/spotify-interval",
                                  **header).status_code, 200)
            self.assertEqual(load_default_interval(database), 3600)

    def test_audio_automation_settings_and_history_limits(self):
        from download_history import trim_download_history, trim_success_history
        from playlist_config import import_playlist_settings, open_settings
        from state_store import _write_json
        from track_replacements import trim_replacement_history

        directory = Path(self.enterContext(TemporaryDirectory()))
        database = directory / "settings.sqlite3"
        source = directory / "playlists.yaml"
        source.write_text("playlists: [{name: Fixture, playlist_id: fixture, m3u_name: fixture.m3u8}]")
        import_playlist_settings(source, database)
        with open_settings(database, mode="rw") as db, db:
            db.execute("CREATE TABLE audio_settings (id INTEGER PRIMARY KEY, interval_seconds INTEGER, "
                       "download_history_limit INTEGER, replacement_history_limit INTEGER)")
            db.execute("INSERT INTO audio_settings VALUES (1, 1800, 100, 10)")
        requests = directory / "requests"
        requests.mkdir()
        state = directory / "state"
        global_log = state / ".download-history.json"
        success_log = state / ".audio-success-history.json"
        report = requests / ("replacement-" + "0" * 64 + ".json")
        attempts = [{"status": "staged"}, {"status": "failed"}, {"status": "failed"}]
        _write_json(global_log, {"attempts": attempts})
        successes = [{"id": "new"}, {"id": "old"}]
        _write_json(success_log, {"entries": successes, "archives_seeded": True})
        _write_json(report, {"attempts": attempts})
        endpoint = "/api/settings/audio-automation"
        settings = {"interval_seconds": 7200, "download_history_limit": 2, "replacement_history_limit": 1,
                    "success_history_limit": 1}
        saved = {**settings, "retry_limit_days": 14}

        with (
            patch("dashboard_auth.urls.CONFIG_FILE", database),
            patch("state_store.STATE_DIR", state),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
        ):
            self.assertEqual(self.client.get(endpoint, secure=True).status_code, 401)
            self.assertEqual(self.client.get("/api/successful-audio", secure=True).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(self.client.get(endpoint, secure=True).json(), {
                "interval_seconds": 1800, "download_history_limit": 100, "replacement_history_limit": 10,
                "success_history_limit": 100, "retry_limit_days": 7, "editable": True,
            })
            self.assertEqual(self.client.post(endpoint, settings, content_type="application/json", secure=True).status_code, 403)
            token = csrf_token(self.client.get("/", secure=True))

            def post(values):
                return self.client.post(endpoint, values, content_type="application/json", secure=True, HTTP_X_CSRFTOKEN=token)

            self.assertEqual(post({**settings, "interval_seconds": 0}).status_code, 400)
            self.assertEqual(post({**settings, "download_history_limit": 1001}).status_code, 400)
            for days in (0, 91, 2.5, True):
                self.assertEqual(post({**settings, "retry_limit_days": days}).status_code, 400)
            self.assertEqual(post(saved).json(), {**saved, "editable": True})
            # A page opened before the update doesn't send the new field.
            self.assertEqual(post(settings).json(), {**saved, "editable": True})
            self.assertEqual(self.client.get(endpoint, secure=True).json(), {**saved, "editable": True})
            with open_settings(database) as db:
                # An older image passes every column of this table to its settings class.
                self.assertEqual([row[1] for row in db.execute("PRAGMA table_info(audio_settings)")],
                                 ["id", "interval_seconds", "download_history_limit", "replacement_history_limit",
                                  "success_history_limit"])
            self.assertEqual(self.client.get("/api/download-history", secure=True).json(), {"attempts": attempts[:2]})
            trim_download_history(settings["download_history_limit"])
            trim_replacement_history(settings["replacement_history_limit"])
            self.assertEqual(json.loads(global_log.read_text())["attempts"], attempts[:2])
            self.assertEqual(json.loads(report.read_text())["attempts"], attempts[:1])

    def test_downloads_start_when_a_playlist_is_synced_or_becomes_lossy(self):
        from playlist_config import import_playlist_settings
        from snapshot_requests import audio_request_file, request_pending

        directory = Path(self.enterContext(TemporaryDirectory()))
        source, database, requests = directory / "playlists.yaml", directory / "settings.sqlite3", directory / "requests"
        source.write_text("playlists: [{name: Fixture, playlist_id: fixture, m3u_name: fixture.m3u8, library_only: true}]")
        import_playlist_settings(source, database)
        requests.mkdir()
        self.enterContext(patch("dashboard_auth.urls.CONFIG_FILE", database))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}))
        self.assertEqual(self.post_login(self.password).status_code, 302)
        header = {"HTTP_X_CSRFTOKEN": csrf_token(self.client.get("/", secure=True))}
        marker = audio_request_file("download", "fixture")
        for changes, starts in (
            ({"quality": "lossy"}, False),  # It isn't synced yet.
            ({"enabled": True, "library_only": False}, True),
            ({"enabled": True, "library_only": False}, False),
            ({"alias": "Other"}, False),
            ({"quality": "lossless"}, False),
            ({"quality": "lossy"}, True),
            ({"lossless_downloads": "skip"}, True),
            ({"enabled": False}, False),
            ({"enabled": True}, True),
            ({"enabled": True, "library_only": True}, False),
        ):
            with self.subTest(changes):
                marker.unlink(missing_ok=True)
                response = self.client.post("/api/playlists/fixture/settings", changes, content_type="application/json", secure=True, **header)
                self.assertEqual((response.status_code, response.json()), (200, {"saved": True, "downloads_start": starts}))
                self.assertEqual(request_pending(marker), starts)
        marker.unlink(missing_ok=True)
        with patch("download_sources.download_order.load", return_value={"web": False}):
            # Without YTPTube, a playlist that skips lossless files has nobody to ask.
            response = self.client.post("/api/playlists/fixture/settings", {"library_only": False}, content_type="application/json", secure=True, **header)
        self.assertEqual((response.json()["downloads_start"], request_pending(marker)), (False, False))
        self.client.post("/api/playlists/fixture/settings", {"library_only": True}, content_type="application/json", secure=True, **header)
        with patch("dashboard_auth.urls.request_snapshot", side_effect=OSError):
            response = self.client.post("/api/playlists/fixture/settings", {"library_only": False}, content_type="application/json", secure=True, **header)
        # The settings are saved. The next audio check starts the downloads.
        self.assertEqual((response.status_code, response.json()), (200, {"saved": True, "downloads_start": False}))

    def test_playlist_edit_preserves_identity_and_rejects_a_duplicate_alias(self):
        from playlist_config import configured_playlist_id, import_playlist_settings, load_playlists

        directory = Path(self.enterContext(TemporaryDirectory()))
        database = directory / "settings.sqlite3"
        source = directory / "playlists.yaml"
        source.write_text(
            "playlists: [{name: Fixture, spotify_url: 'https://open.spotify.com/playlist/fixture', "
            "m3u_name: fixture.m3u8, poll_interval_seconds: 86400, library_only: true}, "
            "{name: Reserved, playlist_id: reserved, enabled: false}, "
            "{name: Reserved-2, playlist_id: reserved2, enabled: false}]"
        )
        import_playlist_settings(source, database)
        endpoint = "/api/playlists/fixture/settings"

        def save(changes, **headers):
            return self.client.post(endpoint, changes, content_type="application/json", secure=True, **headers)

        with patch("dashboard_auth.urls.CONFIG_FILE", database):
            token = csrf_token(self.client.get("/login/", secure=True))
            self.assertEqual(save({"alias": "Example", "library_only": False}, HTTP_X_CSRFTOKEN=token).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(save({"library_only": False}).status_code, 403)

            token = csrf_token(self.client.get("/", secure=True))
            header = {"HTTP_X_CSRFTOKEN": token}
            conflict = save({"alias": "Reserved", "interval_seconds": 0}, **header)
            self.assertEqual(conflict.status_code, 409)
            self.assertEqual(conflict.json()["suggested_alias"], "Reserved-3")
            before = load_playlists(database)[0]
            self.assertEqual(before["poll_interval_seconds"], 86400)
            self.assertEqual(save({"alias": "   "}, **header).status_code, 400)
            self.assertEqual(save({"alias": "Example", "interval_seconds": False}, **header).status_code, 400)
            self.assertEqual(save({"alias": " Reserved-3 "}, **header).status_code, 200)
            renamed = load_playlists(database)[0]
            self.assertEqual(renamed, dict(before, name="Reserved-3"))
            self.assertEqual(configured_playlist_id(renamed), "fixture")

            for invalid in ("false", 0, None):
                self.assertEqual(save({"library_only": invalid, "interval_seconds": 0}, **header).status_code, 400)
            self.assertEqual(load_playlists(database)[0], renamed)

            self.assertEqual(save({"library_only": False}, **header).status_code, 200)
            self.assertEqual(load_playlists(database)[0], dict(renamed, library_only=False))

            response = save({"alias": "Final", "interval_seconds": 0, "library_only": True}, **header)
            self.assertEqual(response.status_code, 200)
            final = dict(renamed, name="Final", poll_interval_seconds=0)
            self.assertEqual(load_playlists(database)[0], final)

            for invalid in ({"quality": "best"}, {"quality": "lossy", "lossless_downloads": True}):
                self.assertEqual(save(invalid, **header).status_code, 400)
            self.assertEqual(load_playlists(database)[0], final)
            self.assertEqual(save({"quality": "lossy", "lossless_downloads": "keep"}, **header).status_code, 200)
            self.assertEqual(load_playlists(database)[0], dict(final, quality="lossy", lossless_downloads="keep"))

    def test_disabling_and_reenabling_playlist_pauses_actions_without_erasing_settings(self):
        from playlist_config import import_playlist_settings, load_enabled_playlists, load_playlists

        directory = Path(self.enterContext(TemporaryDirectory()))
        database = directory / "settings.sqlite3"
        source = directory / "playlists.yaml"
        source.write_text(
            "playlists: [{name: Fixture, playlist_id: fixture, m3u_name: fixture.m3u8, "
            "poll_interval_seconds: 3600, library_only: true}]"
        )
        import_playlist_settings(source, database)
        endpoint = "/api/playlists/fixture/"
        requests = directory / "requests"
        requests.mkdir()

        with (
            patch("dashboard_auth.urls.CONFIG_FILE", database),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}),
        ):
            self.assertEqual(self.post_login(self.password).status_code, 302)
            headers = {"HTTP_X_CSRFTOKEN": csrf_token(self.client.get("/", secure=True))}
            before = load_playlists(database)[0]
            response = self.client.post(endpoint + "settings", {"enabled": False},
                                        content_type="application/json", secure=True, **headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(load_playlists(database), [dict(before, enabled=False)])
            self.assertEqual(load_enabled_playlists(database), [])

            for action in ("check-spotify", "refresh-spotify", "download", "upgrade"):
                self.assertEqual(self.client.post(endpoint + action, secure=True, **headers).status_code, 409)
            self.assertEqual(list(requests.iterdir()), [])

            response = self.client.post(endpoint + "settings", {"enabled": True},
                                        content_type="application/json", secure=True, **headers)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(load_enabled_playlists(database), [dict(before, enabled=True)])

    def test_full_refresh_requests_require_csrf_and_use_distinct_markers(self):
        directory = Path(self.enterContext(TemporaryDirectory()))
        bulk = "/api/refresh-spotify"
        single = "/api/playlists/fixture/refresh-spotify"
        with (
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(directory)}),
            patch("dashboard_auth.urls.load_playlists",
                  return_value=[{"playlist_id": "fixture"}]),
        ):
            token = csrf_token(self.client.get("/login/", secure=True))
            self.assertEqual(self.client.post(bulk, secure=True, HTTP_X_CSRFTOKEN=token).status_code, 401)
            self.assertEqual(self.post_login(self.password).status_code, 302)
            self.assertEqual(self.client.post(bulk, secure=True).status_code, 403)
            self.assertEqual(list(directory.iterdir()), [])
            token = csrf_token(self.client.get("/", secure=True))
            for endpoint in (bulk, single, bulk):
                self.assertEqual(self.client.post(endpoint, secure=True, HTTP_X_CSRFTOKEN=token).status_code, 202)
            self.assertEqual({path.name for path in directory.iterdir()},
                             {"refresh-spotify", "refresh-spotify-fixture"})

    def test_own_songs_need_sign_in_and_a_csrf_token(self):
        from playlist_config import import_playlist_settings
        from state_store import save_playlist_state

        root = Path(self.enterContext(TemporaryDirectory()))
        yaml, config = root / "playlists.yaml", root / "settings.sqlite3"
        yaml.write_text("playlists: [{name: One, playlist_id: one, m3u_name: One.m3u8}]")
        import_playlist_settings(yaml, config)
        self.enterContext(patch("dashboard_auth.urls.CONFIG_FILE", config))
        self.enterContext(patch("state_store.STATE_DIR", root / "state"))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(root)}))
        track = {"spotify_track_id": "a", "title": "First", "artists": ["A"], "album": "", "isrc": None}
        save_playlist_state("one", {"name": "One", "tracks": [track], "resolved": [], "missing": [track], "local_tracks": [], "local_places": []})
        url = "/api/playlists/one/version"

        def post(body, token=None):
            headers = {"HTTP_X_CSRFTOKEN": token} if token else {}
            return self.client.post(url, body, content_type="application/json", secure=True, **headers)

        token = csrf_token(self.client.get("/login/", secure=True))
        remove = {"action": "remove", "entries": ["unknown"]}
        self.assertEqual(self.client.get(url, secure=True).status_code, 401)
        self.assertEqual(post(remove, token).status_code, 401)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        view = self.client.get(url, secure=True)
        self.assertEqual(view.status_code, 200)
        self.assertIn("no-store", view.headers["Cache-Control"])
        self.assertEqual([(row["title"], row["marks"]) for row in view.json()["rows"]], [("First", ["missing"])])
        self.assertEqual(self.client.get("/api/playlists/other/version", secure=True).status_code, 404)

        token = csrf_token(self.client.get("/", secure=True))
        self.assertEqual(post(remove).status_code, 403)
        self.assertEqual(post(remove, token).status_code, 409)
        self.assertEqual(post("[" * 100_000, token).status_code, 400)
        self.assertEqual(self.client.put(url, secure=True, HTTP_X_CSRFTOKEN=token).status_code, 405)

    def test_the_playlist_order_needs_a_sign_in_and_a_csrf_token(self):
        from playlist_config import import_playlist_settings

        root = Path(self.enterContext(TemporaryDirectory()))
        yaml, config = root / "playlists.yaml", root / "settings.sqlite3"
        yaml.write_text("playlists: [{name: One, playlist_id: one, m3u_name: One.m3u8}, {name: Two, playlist_id: two, m3u_name: Two.m3u8}]")
        import_playlist_settings(yaml, config)
        self.enterContext(patch("dashboard_auth.urls.CONFIG_FILE", config))
        self.enterContext(patch("state_store.STATE_DIR", root / "state"))
        url = "/api/playlist-order"

        def post(body, token=None):
            headers = {"HTTP_X_CSRFTOKEN": token} if token else {}
            return self.client.post(url, body, content_type="application/json", secure=True, **headers)

        token = csrf_token(self.client.get("/login/", secure=True))
        self.assertEqual(post({"sort": "newest"}, token).status_code, 401)
        self.assertEqual(self.post_login(self.password).status_code, 302)
        token = csrf_token(self.client.get("/", secure=True))
        self.assertEqual(post({"sort": "newest"}).status_code, 403)
        for body in ("{", "[" * 100_000, {}, {"sort": "random"}):
            self.assertEqual(post(body, token).status_code, 400)
        self.assertEqual(self.client.get(url, secure=True).status_code, 405)
        response = post({"sort": "newest"}, token)
        self.assertEqual((response.status_code, response.json()), (200, {"sort": "newest", "custom": False, "order": ["two", "one"]}))
        status = self.client.get("/api/status", secure=True).json()
        self.assertEqual([row["playlist_id"] for row in status["playlists"]], ["two", "one"])

    def test_rejects_missing_csrf_token(self):
        response = self.client.post("/login/", {"username": "operator", "password": self.password}, secure=True)
        self.assertEqual(response.status_code, 403)

    def test_expired_session_cannot_read_api(self):
        self.assertEqual(self.post_login(self.password).status_code, 302)
        self.assertEqual(self.client.get("/", secure=True).status_code, 200)
        session = self.client.session
        session.set_expiry(-1)
        session.save()
        self.assertEqual(self.client.get("/api/status", secure=True).status_code, 401)

    def test_repeated_bad_passwords_lock_out_login(self):
        for _ in range(4):
            self.assertContains(self.post_login("wrong password"), "Sign-in failed")
        self.post_login("wrong password")
        response = self.post_login(self.password)
        self.assertContains(response, "Sign-in temporarily paused", status_code=429)
        self.assertEqual(self.client.get("/api/status", secure=True).status_code, 401)
