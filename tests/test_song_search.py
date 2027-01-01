import importlib
import json
import os
import sys
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import requests


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import lrclib
import musicbrainz_search
import song_search
import song_search_worker
import spotify_search
import state_store
from search_service import Unavailable


NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
SPOTIFY_ID, RECORDING = "0VR6D8voTii804KGuO3nQR", "868917b2-5cd4-44d0-ac7d-7dec64c4775a"


def answer(status=200, body=None, **headers):
    response = requests.Response()
    response.status_code = status
    response._content = json.dumps(body).encode() if not isinstance(body, bytes) else body
    response._content_consumed = True
    response.headers.update(headers)
    return response


def spotify_track(title="Song", artist="Artist", *, identifier=SPOTIFY_ID, album="Album", length=200_000, **more):
    return {"id": identifier, "name": title, "artists": [{"name": artist}], "duration_ms": length, "track_number": 3, "disc_number": 1,
            "album": {"name": album, "release_date": "2009-08-12", "artists": [{"name": "Various Artists"}]}, **more}


def recording(title="Song", artist="Artist", **more):
    return {"id": RECORDING, "title": title, "length": 200_400, "artist-credit": [{"name": artist, "joinphrase": " & "}, {"name": "Guest"}],
            "releases": [
                {"title": "Best of", "status": "Official", "date": "2001", "release-group": {"primary-type": "Album", "secondary-types": ["Compilation"]}},
                {"title": "Bootleg", "status": "Bootleg", "date": "1999", "release-group": {"primary-type": "Album"}},
                {"title": "Album", "status": "Official", "date": "2009-08-12", "release-group": {"primary-type": "Album"},
                 "artist-credit": [{"name": artist}], "media": [{"position": 2, "track-offset": 4, "track": [{"number": "B5"}]}]},
                {"title": "Album again", "status": "Official", "date": "2015", "release-group": {"primary-type": "Album"}}], **more}


class SearchCase(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.requests, self.state = root / "requests", root / "state"
        self.requests.mkdir()
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests)}))
        self.enterContext(patch.object(state_store, "STATE_DIR", self.state))
        with patch.dict(os.environ, {"SPOTIFY_CLIENT_ID": "fixture", "SPOTIFY_CLIENT_SECRET": "fake"}):
            settings = importlib.import_module("spotify_settings")
            with patch.object(settings, "SPOTIFY_ENV_FILE", root / "unused.env"):
                self.api = importlib.import_module("spotify_api")
        self.enterContext(patch.object(self.api, "get_valid_access_token", return_value="token"))
        self.get = self.enterContext(patch.object(self.api.requests, "get"))
        self.clock = [NOW]
        for module in (spotify_search, song_search, song_search_worker):
            self.enterContext(patch.object(module, "now_utc", side_effect=lambda: self.clock[0]))


class SpotifyTests(SearchCase):
    def found(self, *tracks):
        self.get.return_value = answer(body={"tracks": {"items": list(tracks)}})
        return spotify_search.search("song artist")

    def test_a_search_returns_what_a_file_can_hold(self):
        self.assertEqual(self.found(spotify_track()), [{
            "id": f"spotify:{SPOTIFY_ID}", "title": "Song", "artist": "Artist", "artists": ["Artist"], "album": "Album", "albumartist": "Various Artists",
            "year": 2009, "track": 3, "disc": 1, "length": 200.0, "note": "", "cover": None}])
        url, options = self.get.call_args.args[0], self.get.call_args.kwargs
        self.assertTrue(url.endswith("/v1/search"))
        self.assertEqual(options["params"], {"q": "song artist", "type": "track", "limit": 10})

    def test_damaged_results_are_left_out(self):
        damaged = [None, "text", {}, spotify_track(title=None), spotify_track(identifier=None), spotify_track(identifier="../x"), spotify_track(artists=None)]
        bare = spotify_track(album=None, duration_ms="long", track_number=True)
        [song] = self.found(*damaged, {**bare, "album": None})
        self.assertEqual((song["album"], song["year"], song["track"], song["length"]), ("", None, None, None))
        for body in ({}, [], {"tracks": None}, {"tracks": {"items": None}}, b"<html>"):
            with self.subTest(body=body):
                self.get.return_value = answer(body=body)
                with self.assertRaises(Unavailable) as error:
                    spotify_search.search("song")
                self.assertEqual(error.exception.code, "unreachable")

    def test_one_song_by_its_id(self):
        self.get.return_value = answer(body=spotify_track())
        self.assertEqual(spotify_search.song(SPOTIFY_ID)["title"], "Song")
        self.assertTrue(self.get.call_args.args[0].endswith(f"/v1/tracks/{SPOTIFY_ID}"))
        for status in (400, 404):
            self.get.return_value = answer(status, {})
            with self.assertRaises(Unavailable) as error:
                spotify_search.song(SPOTIFY_ID)
            self.assertEqual(error.exception.code, "gone")

    def test_a_wait_is_shared_with_the_playlist_checks(self):
        until = NOW + timedelta(hours=1)
        state_store.save_spotify_backoff(until, "QUOTA_EXCEEDED")
        with self.assertRaises(Unavailable) as error:
            spotify_search.search("song")
        self.assertEqual((error.exception.code, error.exception.until), ("waiting", until.isoformat()))
        self.get.assert_not_called()

        self.clock[0] = until
        self.get.return_value = answer(429, {}, **{"Retry-After": "600"})
        with self.assertRaises(Unavailable) as error, self.assertLogs(spotify_search.LOG, "WARNING"):
            spotify_search.search("song")
        expected = (until + timedelta(seconds=600)).isoformat()
        self.assertEqual((error.exception.code, error.exception.until), ("waiting", expected))
        self.assertEqual(state_store.load_spotify_backoff()["retry_until"], expected)

    def test_a_wait_is_never_shortened_and_never_missing(self):
        def limited(*_args, **_kwargs):
            # A playlist check was told to wait longer in the meantime.
            state_store.save_spotify_backoff(NOW + timedelta(hours=5), "QUOTA_EXCEEDED")
            return answer(429, {}, **{"Retry-After": "10"})
        self.get.side_effect = limited
        with self.assertRaises(Unavailable) as error, self.assertLogs(spotify_search.LOG, "WARNING"):
            spotify_search.search("song")
        self.assertEqual(error.exception.until, (NOW + timedelta(hours=5)).isoformat())

        for header in ({}, {"Retry-After": "soon"}, {"Retry-After": "0"}, {"Retry-After": "-5"}, {"Retry-After": "9" * 30}):
            with self.subTest(header=header):
                (self.state / ".spotify-backoff.json").unlink()
                self.get.side_effect = [answer(429, {}, **header)]
                with self.assertRaises(Unavailable) as error, self.assertLogs(spotify_search.LOG, "WARNING"):
                    spotify_search.search("song")
                wait = datetime.fromisoformat(error.exception.until) - NOW
                self.assertTrue(timedelta(minutes=1) <= wait <= timedelta(days=7), wait)

    def test_problems_are_told_apart(self):
        cases = (
            (self.api.SignInNeeded("x"), "sign_in"), (answer(401, {}), "sign_in"), (answer(403, {}), "refused"), (answer(500, {}), "unreachable"),
            (requests.ConnectionError("https://api/?q=secret"), "unreachable"), (requests.Timeout(), "unreachable"))
        for problem, code in cases:
            with self.subTest(problem=problem):
                self.get.side_effect = [problem]
                with self.assertRaises(Unavailable) as error:
                    spotify_search.search("song")
                self.assertEqual(error.exception.code, code)

    def test_without_an_app_spotify_is_off(self):
        with patch.object(spotify_search.importlib, "import_module", side_effect=ValueError("SPOTIFY_CLIENT_ID must be set")):
            with self.assertRaises(Unavailable) as error:
                spotify_search.search("song")
        self.assertEqual(error.exception.code, "off")

    def test_links_to_a_song(self):
        for link in (f"https://open.spotify.com/track/{SPOTIFY_ID}", f"https://open.spotify.com/intl-de/track/{SPOTIFY_ID}?si=abc", f"spotify:track:{SPOTIFY_ID}"):
            self.assertEqual(spotify_search.link_id(link), SPOTIFY_ID, link)
        for other in (f"https://open.spotify.com/album/{SPOTIFY_ID}", f"https://example.com/track/{SPOTIFY_ID}", f"http://open.spotify.com.example/track/{SPOTIFY_ID}",
                      SPOTIFY_ID, "spotify", "https://open.spotify.com/track/short", "https://[bad/track"):
            self.assertIsNone(spotify_search.link_id(other), other)

    def test_artists_stay_apart_and_only_a_cover_from_spotify_counts(self):
        images = [{"url": "https://example.com/a.jpg"}, None, {"url": "https://i.scdn.co/image/large"}, {"url": "https://i.scdn.co/image/small"}]
        track = spotify_track(artists=[{"name": "Tyler, The Creator"}, {"name": "Guest"}])
        track["album"]["images"] = images
        [found] = self.found(track)
        self.assertEqual((found["artist"], found["artists"], found["cover"]),
                         ("Tyler, The Creator, Guest", ["Tyler, The Creator", "Guest"], "https://i.scdn.co/image/large"))


class TokenTests(unittest.TestCase):
    def test_two_threads_renew_the_sign_in_once(self):
        with TemporaryDirectory() as folder, patch.dict(os.environ, {"SPOTIFY_CLIENT_ID": "fixture", "SPOTIFY_CLIENT_SECRET": "fake"}):
            api = importlib.import_module("spotify_api")
            file = Path(folder) / "token.json"
            file.write_text('{"refresh_token": "fake"}')
            begun, both = threading.Event(), []

            def renew(*_args, **_kwargs):
                begun.set()
                threading.Event().wait(0.2)
                return answer(body={"access_token": "new", "expires_in": 3600})

            from dataclasses import replace
            with patch.object(api, "SETTINGS", replace(api.SETTINGS, token_file=file)), patch.object(api.requests, "post", side_effect=renew) as post:
                threads = [threading.Thread(target=lambda: both.append(api.get_valid_access_token())) for _ in range(2)]
                threads[0].start()
                begun.wait(5)
                threads[1].start()
                for thread in threads:
                    thread.join(5)
            self.assertEqual((both, post.call_count), (["new", "new"], 1))


class MusicBrainzTests(SearchCase):
    def setUp(self):
        super().setUp()
        self.seconds, self.slept = [1000.0], []
        self.enterContext(patch.object(musicbrainz_search, "monotonic", side_effect=lambda: self.seconds[0]))
        self.enterContext(patch.object(musicbrainz_search, "sleep", side_effect=self.sleep))
        self.enterContext(patch.object(musicbrainz_search, "next_request", 0.0))
        self.ask = self.enterContext(patch.object(musicbrainz_search.requests.Session, "get", autospec=True))

    def sleep(self, seconds):
        self.slept.append(round(seconds, 2))
        self.seconds[0] += seconds

    def test_a_search_picks_the_original_album(self):
        self.ask.return_value = answer(body={"recordings": [recording(disambiguation="live"), None, {"id": "x", "title": "No id"}, {"id": RECORDING}]})
        self.assertEqual(musicbrainz_search.search("song & artist"), [{
            "id": f"musicbrainz:{RECORDING}", "title": "Song", "artist": "Artist & Guest", "artists": ["Artist", "Guest"], "album": "Album", "albumartist": "Artist",
            "year": 2009, "track": 5, "disc": 2, "length": 200.4, "note": "live", "cover": None}])
        session, address = self.ask.call_args.args
        self.assertEqual(self.ask.call_args.kwargs["params"], {"query": "song & artist", "dismax": "true", "limit": 10, "fmt": "json"})
        self.assertIn("https://github.com/M4zeRain/beetlist", session.headers["User-Agent"])
        self.assertEqual((address, session.trust_env), ("https://musicbrainz.org/ws/2/recording", False))

    def test_a_recording_without_an_album(self):
        self.ask.return_value = answer(body={"recordings": [{"id": RECORDING, "title": "Song", "artist-credit": [{"name": "Artist"}]}]})
        [song] = musicbrainz_search.search("song")
        self.assertEqual((song["album"], song["albumartist"], song["year"], song["track"], song["length"]), ("", "", None, None, None))

    def test_one_recording_by_its_id(self):
        body = recording()
        body["releases"][2]["media"] = [{"position": 1, "tracks": [{"number": "7"}]}]
        self.ask.return_value = answer(body=body)
        self.assertEqual(musicbrainz_search.song(RECORDING)["track"], 7)
        self.assertTrue(self.ask.call_args.args[1].endswith(f"/recording/{RECORDING}"))
        self.ask.return_value = answer(404, {})
        with self.assertRaises(Unavailable) as error:
            musicbrainz_search.song(RECORDING)
        self.assertEqual(error.exception.code, "gone")

    def test_requests_keep_a_distance_of_a_second(self):
        self.ask.return_value = answer(body={"recordings": []})
        for _ in range(3):
            musicbrainz_search.search("song")
        self.assertEqual(self.slept, [1.1, 1.1])

    def test_a_busy_service_is_asked_three_times(self):
        self.ask.side_effect = [answer(503, {}), requests.ReadTimeout(), answer(body={"recordings": [recording()]})]
        self.assertEqual(len(musicbrainz_search.search("song")), 1)
        self.ask.side_effect = [answer(503, {})] * 3
        with self.assertRaises(Unavailable) as error:
            musicbrainz_search.search("song")
        self.assertEqual((error.exception.code, self.ask.call_count), ("busy", 6))

    def test_a_slow_service_doesnt_take_longer_than_half_a_minute(self):
        def slow(*_args, **options):
            self.seconds[0] += options["timeout"][1]
            raise requests.ReadTimeout()
        self.ask.side_effect = slow
        begun = self.seconds[0]
        with self.assertRaises(Unavailable):
            musicbrainz_search.search("song")
        self.assertLessEqual(self.seconds[0] - begun, 30)

    def test_links_to_a_recording(self):
        for link in (RECORDING, RECORDING.upper(), f"https://musicbrainz.org/recording/{RECORDING}", f"https://beta.musicbrainz.org/recording/{RECORDING}?tport=8000"):
            self.assertEqual(musicbrainz_search.link_id(link), RECORDING, link)
        for other in (f"https://musicbrainz.org/release/{RECORDING}", f"https://example.com/recording/{RECORDING}", "song"):
            self.assertIsNone(musicbrainz_search.link_id(other), other)


def song(title="Song", artist="Artist", *, album="Album", length=200.0, service="spotify"):
    return {"id": f"{service}:{title}", "title": title, "artist": artist, "album": album, "albumartist": "", "year": None, "track": None, "disc": None,
            "length": length, "note": ""}


class ResultTests(unittest.TestCase):
    def judged(self, text, songs, length=None):
        return [(row["title"], row["fits"], row["same_length"]) for row in song_search.judge(songs, text, length)]

    def test_results_that_fit_come_first_and_keep_the_order_of_the_service(self):
        songs = [song("Summon the Choir", "Aviators"), song("Dragon Hunters", "The Cure"), song("Dragon Hunters (Live)", "The Cure")]
        self.assertEqual(self.judged("the cure dragon hunters", songs), [
            ("Dragon Hunters", True, False), ("Dragon Hunters (Live)", True, False), ("Summon the Choir", False, False)])

    def test_unrelated_songs_with_some_of_the_words_dont_fit(self):
        songs = [song("Pitied Be The Dragon Hunter", "The Buckinghams"), song("$4 Vic", "El-P", album="Cancer 4 Cure")]
        self.assertEqual([fits for _, fits, _ in self.judged("the cure dragon hunters", songs)], [False, False])

    def test_songs_that_share_only_some_words_dont_fit_beside_the_right_one(self):
        songs = [song("Dragon Hunters Theme", "The Cure"), song("Boolean Hunters", "The Henrys", album="Desert Cure"), song("Hunters", "the NIGHTCHILD"),
                 song("The Dragon/Final Log", "Blood Hunters"), song("The Dragon Hunters Song", "The Cure")]
        self.assertEqual([title for title, fits, _ in self.judged("The Dragon Hunters The Cure", songs) if fits], ["Dragon Hunters Theme", "The Dragon Hunters Song"])

    def test_a_repeated_word_counts_once(self):
        self.assertEqual(self.judged("The Dragon Hunters The Cure", [song("Hunters", "the NIGHTCHILD")]), [("Hunters", False, False)])
        self.assertEqual(self.judged("The The", [song("This Is the Day", "The The")]), [("This Is the Day", True, False)])

    def test_an_artist_in_another_script_still_fits(self):
        self.assertEqual(self.judged("Аквариум Капитан Африка", [song("Капитан Африка", "Aquarium")]), [("Капитан Африка", True, False)])

    def test_the_length_of_the_file_decides_between_versions(self):
        songs = [song("Song (Live)", length=320), song("Song", length=201.6), song("Song", length=None), song("Other", "Nobody", album="", length=200)]
        self.assertEqual(self.judged("song artist", songs, 200.0), [
            ("Song", True, True), ("Song (Live)", True, False), ("Song", True, False), ("Other", False, True)])

    def test_notes_in_the_title_of_a_file_dont_hide_the_song(self):
        for text in ("Song (Official Music Video) [HD] Artist", "Song [Remastered in 4K for the anniversary] Artist"):
            self.assertEqual(self.judged(text, [song(), song("Unrelated", "Nobody", album="")]), [("Song", True, False), ("Unrelated", False, False)])
        self.assertEqual(self.judged("(Song) Artist", [song()]), [("Song", True, False)])

    def test_only_signs_fit_nothing_instead_of_failing(self):
        self.assertEqual(self.judged("???", [song()]), [("Song", False, False)])


class RequestTests(SearchCase):
    def setUp(self):
        super().setUp()
        self.spotify, self.musicbrainz = Mock(return_value=[song()]), Mock(return_value=[song(service="musicbrainz")])
        self.enterContext(patch.object(spotify_search, "search", self.spotify))
        self.enterContext(patch.object(musicbrainz_search, "search", self.musicbrainz))
        self.enterContext(patch.dict(song_search_worker.running, clear=True))
        # Other pages of the browser tests use the same process.
        self.enterContext(patch.object(song_search_worker, "tidy_due", 0.0))

    def ask(self, **body):
        code, data = song_search.start_search({"text": "song artist", **body})
        self.assertEqual(code, 202, data)
        return data["id"]

    def work(self):
        song_search_worker.look_for_requests()
        for thread in list(song_search_worker.running.values()):
            thread.join(5)

    def result(self, identifier):
        code, data = song_search.search_result(identifier)
        self.assertEqual(code, 200, data)
        return data

    def test_a_search_from_the_page_to_the_answer(self):
        identifier = self.ask(length=200.0)
        self.assertEqual(self.result(identifier), {"done": False, "parts": [], "more": []})
        self.work()
        data = self.result(identifier)
        self.assertEqual((data["done"], data["more"]), (True, [{"service": "musicbrainz", "name": "MusicBrainz"}]))
        [part] = data["parts"]
        self.assertEqual((part["service"], part["name"], part["problem"]), ("spotify", "Spotify", None))
        self.assertEqual((part["songs"][0]["fits"], part["songs"][0]["same_length"]), (True, True))
        self.spotify.assert_called_once_with("song artist")
        self.musicbrainz.assert_not_called()
        self.assertEqual(list(self.requests.iterdir()), [])

    def test_the_second_service_is_searched_when_asked(self):
        identifier = self.ask(service="musicbrainz")
        self.work()
        self.assertEqual([part["service"] for part in self.result(identifier)["parts"]], ["musicbrainz"])
        self.assertEqual(self.result(identifier)["more"], [])
        self.spotify.assert_not_called()

    def test_without_spotify_the_next_service_answers(self):
        for code in ("off", "sign_in", "waiting", "refused", "unreachable"):
            with self.subTest(code=code):
                self.spotify.side_effect = Unavailable(code, "2026-12-27T13:00:00+00:00" if code == "waiting" else None)
                identifier = self.ask()
                self.work()
                first, second = self.result(identifier)["parts"]
                self.assertEqual(first["problem"], {"code": code, "until": "2026-12-27T13:00:00+00:00" if code == "waiting" else None})
                self.assertEqual((first["songs"], len(second["songs"]), self.result(identifier)["more"]), ([], 1, []))

    def test_the_first_part_is_shown_while_the_second_is_searched(self):
        self.spotify.side_effect = Unavailable("sign_in")
        seen = []

        def look(_text):
            seen.append(self.result(identifier))
            return []
        self.musicbrainz.side_effect = look
        identifier = self.ask()
        self.work()
        self.assertEqual((seen[0]["done"], [part["service"] for part in seen[0]["parts"]]), (False, ["spotify"]))
        self.assertEqual(seen[0]["more"], [{"service": "musicbrainz", "name": "MusicBrainz"}])

    def test_a_link_asks_only_its_service_for_one_song(self):
        with patch.object(spotify_search, "song", return_value=song("Linked", "Someone")) as one:
            identifier = self.ask(text=f"https://open.spotify.com/track/{SPOTIFY_ID}", length=100)
            self.work()
        one.assert_called_once_with(SPOTIFY_ID)
        data = self.result(identifier)
        # The user chose this song, so there is nothing to sort out.
        self.assertEqual((data["more"], data["parts"][0]["songs"][0]["fits"]), ([], True))
        self.spotify.assert_not_called()
        with patch.object(spotify_search, "song", side_effect=Unavailable("gone")):
            identifier = self.ask(text=f"spotify:track:{SPOTIFY_ID}")
            self.work()
        self.assertEqual([part["problem"]["code"] for part in self.result(identifier)["parts"]], ["gone"])

    def test_what_cant_be_searched_is_refused(self):
        for body in ({"text": ""}, {"text": "  "}, {"text": "a" * 301}, {"text": 5}, {"text": "\u200b\u3000"}, {}, [], None,
                     {"text": "song", "service": "napster"}, {"text": "song", "service": []}, {"text": "song", "length": "3:20"},
                     {"text": "song", "length": True}, {"text": "song", "length": -1}, {"text": "song", "length": float("nan")},
                     {"text": "song", "length": 10 ** 400}):
            with self.subTest(body=body):
                self.assertEqual(song_search.start_search(body)[0], 400)
        for link in (f"https://open.spotify.com/album/{SPOTIFY_ID}", "https://soundcloud.com/a/b", "spotify:playlist:x"):
            code, data = song_search.start_search({"text": link})
            self.assertEqual((code, "link" in data["error"]), (400, True))
        self.assertEqual(list(self.requests.iterdir()), [])

    def test_links_can_be_longer_than_words(self):
        tail = "utm_source=" + "a" * 300
        status, answer = song_search.start_search({"text": f"https://soundcloud.com/a/b?{tail}"})
        self.assertEqual((status, answer.get("code")), (400, "other_site"))
        self.assertEqual(song_search.start_search({"text": f"https://open.spotify.com/track/{'1' * 22}?{tail}"})[0], 202)

    def test_a_link_to_another_site_is_told_apart_from_an_album(self):
        for text, code in (("https://soundcloud.com/a/b", "other_site"), ("HTTPS://artist.bandcamp.com/track/x", "other_site"),
                           ("https://open.spotify.com/album/" + "1" + "a" * 21, None), ("spotify:album:" + "1" + "a" * 21, None),
                           ("https://musicbrainz.org/release/x", None), ("https://[bad", None), ("", None)):
            with self.subTest(text=text):
                status, answer = song_search.start_search({"text": text})
                self.assertEqual((status, answer.get("code")), (400, code))

    def test_titles_with_colons_and_addresses_in_words_are_searched(self):
        for text in ("Operation: Mindcrime", "2:54", "www", "AC/DC T.N.T."):
            self.assertEqual(song_search.start_search({"text": text})[0], 202, text)

    def test_spaces_and_invisible_signs_of_a_file_are_tidied_up(self):
        self.ask(text="\u3000夜に\u00a0駆ける\u200b\u3000YOASOBI\n\ud800")
        self.work()
        self.spotify.assert_called_once_with("夜に 駆ける YOASOBI")

    def test_only_a_few_searches_wait(self):
        for _ in range(song_search.MAX_WAITING):
            self.ask()
        self.assertEqual(song_search.start_search({"text": "one more"})[0], 429)

    def test_foreign_files_and_folders_dont_hold_up_a_search(self):
        for number in range(song_search.MAX_WAITING):
            (self.requests / f"search-songs-{number}.json").write_text("{}")
            (self.requests / f"search-songs-{number:032x}.json").mkdir()
        (self.requests / f"search-songs-{'0' * 31}a.json").write_text(
            '{"text": "song", "length": 1' + "0" * 400 + f', "requested_at": "{NOW.isoformat()}"}}')
        identifier = self.ask()
        self.work()
        self.assertTrue(self.result(identifier)["done"])

    def test_a_request_that_cant_be_removed_is_answered_once(self):
        identifier = self.ask()
        with patch.object(Path, "unlink", side_effect=PermissionError("read-only")), self.assertLogs(song_search_worker.LOG, "WARNING"):
            self.work()
            self.work()
            self.clock[0] = NOW + timedelta(minutes=3)
            self.work()
        self.assertTrue(self.result(identifier)["done"])
        self.spotify.assert_called_once()

    def test_a_search_whose_last_part_cant_be_saved_has_failed(self):
        self.spotify.side_effect = Unavailable("sign_in")
        save, saved = song_search_worker._write_json, []

        def full(file, data):
            if saved:
                raise OSError("full")
            saved.append(data)
            save(file, data)
        identifier = self.ask()
        with patch.object(song_search_worker, "_write_json", side_effect=full), self.assertLogs(song_search_worker.LOG, "ERROR"):
            self.work()
        self.assertEqual(song_search.search_result(identifier), (503, {"error": "The search failed. Try again."}))

    def test_without_the_monitors_folder_nothing_is_searched(self):
        with patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": ""}):
            self.assertEqual(song_search.start_search({"text": "song"})[0], 503)

    def test_unknown_searches_are_gone(self):
        for identifier in ("0" * 32, "", "../../x", "0" * 31 + "\n"):
            self.assertEqual(song_search.search_result(identifier)[0], 404, identifier)

    def test_a_search_is_repeated_after_a_restart(self):
        identifier = self.ask()
        with patch.object(song_search_worker.threading.Thread, "start"):
            song_search_worker.look_for_requests()
            # It isn't started a second time while it runs.
            self.assertEqual(len(song_search_worker.running), 1)
            song_search_worker.look_for_requests()
            self.assertEqual(len(song_search_worker.running), 1)
        song_search_worker.running.clear()
        self.work()
        self.assertTrue(self.result(identifier)["done"])

    def test_old_and_damaged_requests_are_removed(self):
        old = self.ask()
        self.clock[0] = NOW + timedelta(minutes=3)
        (self.requests / f"search-songs-{'a' * 32}.json").write_text("[")
        (self.requests / f"search-songs-{'b' * 32}.json").write_text(json.dumps({"text": "x" * 400, "requested_at": NOW.isoformat()}))
        (self.requests / "search-songs-other.json").write_text("{}")
        self.work()
        self.assertEqual([file.name for file in self.requests.iterdir()], ["search-songs-other.json"])
        self.assertEqual(song_search.search_result(old)[0], 404)
        self.spotify.assert_not_called()

    def test_answers_are_deleted_after_an_hour(self):
        identifier = self.ask()
        self.work()
        [file] = song_search.answers().iterdir()
        os.utime(file, (NOW.timestamp(), NOW.timestamp()))
        self.clock[0] = NOW + timedelta(minutes=59)
        song_search_worker.tidy()
        self.assertEqual(song_search.search_result(identifier)[0], 200)
        self.clock[0] = NOW + timedelta(minutes=61)
        song_search_worker.tidy()
        self.assertEqual(song_search.search_result(identifier)[0], 404)

    def test_an_unexpected_error_ends_the_search(self):
        self.spotify.side_effect = KeyError("bug")
        identifier = self.ask()
        with self.assertLogs(song_search_worker.LOG, "ERROR"):
            self.work()
        self.assertEqual([part["problem"] and part["problem"]["code"] for part in self.result(identifier)["parts"]], ["error", None])

        identifier = self.ask()
        with patch.object(song_search_worker, "_write_json", side_effect=OSError("full")), self.assertLogs(song_search_worker.LOG, "ERROR"):
            self.work()
        self.assertEqual((song_search.search_result(identifier)[0], list(self.requests.iterdir()), song_search_worker.running), (404, [], {}))

    def test_searches_run_side_by_side_up_to_a_limit(self):
        for _ in range(song_search_worker.MAX_RUNNING + 1):
            self.ask()
        free = threading.Event()
        self.spotify.side_effect = lambda _text: free.wait(5) and []
        song_search_worker.look_for_requests()
        self.assertEqual(len(song_search_worker.running), song_search_worker.MAX_RUNNING)
        free.set()
        self.work()
        self.work()
        self.assertEqual(list(self.requests.iterdir()), [])


class LyricsSearchTests(SearchCase):
    def request(self, **body):
        code, answered = song_search.start_search({"text": "Song Artist", "length": 200, "lyrics": True, **body})
        self.assertEqual(code, 202, answered)
        name = answered["id"]
        song_search_worker.answer(name, song_search.saved_request(song_search.request_file(name)))
        return song_search.search_result(name)[1]

    def found(self, title="Song", length=200.0):
        return {"id": "lrclib:5", "title": title, "artist": "Artist", "artists": ["Artist"], "album": "", "length": length, "lyrics": "Line", "synced": False}

    def test_only_lrclib_is_asked_for_lyrics(self):
        with patch.object(lrclib, "search", return_value=[self.found(length=180.0), self.found()]) as search:
            answered = self.request()
        search.assert_called_once_with("Song Artist")
        self.get.assert_not_called()
        self.assertEqual((answered["done"], answered["more"]), (True, []))
        [part] = answered["parts"]
        self.assertEqual((part["service"], part["name"], part["problem"]), ("lrclib", "LRCLIB", None))
        self.assertEqual([(song["length"], song["same_length"], song["lyrics"]) for song in part["songs"]], [(200.0, True, "Line"), (180.0, False, "Line")])

    def test_a_problem_is_shown_without_asking_others(self):
        with patch.object(lrclib, "search", side_effect=Unavailable("unreachable")):
            answered = self.request()
        self.assertEqual((answered["done"], answered["parts"][0]["problem"]["code"], answered["more"]), (True, "unreachable", []))

    def test_a_link_is_no_search_for_lyrics(self):
        code, answered = song_search.start_search({"text": "https://open.spotify.com/track/" + SPOTIFY_ID, "lyrics": True})
        self.assertEqual((code, "title and artist" in answered["error"]), (400, True))
        for wrong in ({"lyrics": 1}, {"lyrics": True, "service": "spotify"}):
            self.assertEqual(song_search.start_search({"text": "Song", **wrong})[0], 400, wrong)
        self.assertEqual(song_search.start_search({"text": "Song", "lyrics": True, "service": "lrclib"})[0], 202)

if __name__ == "__main__":
    unittest.main()
