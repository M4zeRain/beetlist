import json
import os
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import patch
from urllib.parse import parse_qs, unquote, urlsplit

import requests
from mediafile import MediaFile
from stub_downloader import SILENCE_FLAC
from test_own_music_prepare import PrepareCase

import own_music
import own_music_archive
import own_music_fetch
import own_music_intake
import own_music_link
import own_music_worker
import ytptube_fallback
from song_source import read_source


KEY = "ytp_fixture-key"
SONG = "https://soundcloud.com/artist/song"
PAGE = {"title": "Song", "artist": "Artist", "uploader": "Label", "release_year": 2020}


class LinkCase(PrepareCase):
    """The fake answers like the history API of YTPTube 2.8.4. A test decides when a download is finished."""

    def setUp(self):
        super().setUp()
        self.page, self.queue, self.done, self.posts, self.deleted = dict(PAGE), {}, {}, [], []
        self.file, self.refusal, self.status, self.cut = SILENCE_FLAC, None, 200, False
        # What the first page of the history leaves out, and how a request to add something ends without an answer.
        self.beyond_first_page, self.unanswered = False, None
        case = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, payload, code=200):
                data = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data[:-10] if case.cut and isinstance(payload, bytes) else data)

            def handle_any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                self.close_connection = True
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    return self.reply({"error": "Unauthorized"}, 401)
                if case.status != 200:
                    return self.reply({"error": "\x1b[0;31mERROR:\x1b[0m This track is private"}, case.status)
                url = urlsplit(self.path)
                query = {name: values[0] for name, values in parse_qs(url.query).items()}
                if url.path == "/api/yt-dlp/url/info":
                    return self.reply(case.page)
                if url.path.startswith("/api/download/beetlist/"):
                    case.asked_name = unquote(url.path.rsplit("/", 1)[1])
                    return self.reply(case.file)
                jobs = {"queue": case.queue, "done": case.done}
                if url.path == "/api/history/live":
                    return self.reply({"queue": case.queue, "queue_count": len(case.queue)})
                if self.command == "GET" and url.path != "/api/history/":
                    job = {**case.done, **case.queue}.get(url.path.rsplit("/", 1)[1])
                    return self.reply(job or {"error": "item not found."}, 200 if job else 404)
                if self.command == "GET":
                    # The queue in this list is what was saved at the start, without any progress.
                    items = [] if case.beyond_first_page else [
                        {name: value for name, value in job.items() if not name.endswith("_bytes")} for job in jobs[query["type"]].values()]
                    return self.reply({"items": items, "pagination": {"total_pages": 1}})
                data = json.loads(body)
                if self.command == "POST":
                    if case.refusal:
                        return self.reply([{"status": False, "msg": case.refusal}])
                    case.posts.append(data)
                    if case.unanswered == "lost":
                        return self.reply({}, 503)
                    if case.unanswered == "late":
                        return self.reply({}, 504)
                    case.queue[f"job{len(case.posts)}"] = {**data, "_id": f"job{len(case.posts)}", "status": None}
                    return self.reply([{"status": True, "msg": None}])
                for name in data["ids"]:
                    job = jobs[data["type"]].pop(name)
                    if data["type"] == "queue":
                        case.done[name] = {**job, "status": "cancelled"}
                    else:
                        case.deleted.append((name, data["remove_file"]))
                self.reply({"deleted": len(data["ids"])})

            do_GET = do_POST = do_DELETE = handle_any

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.key_file = self.root / "key"
        self.key_file.write_text(KEY)
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_YTPTUBE_URL": f"http://127.0.0.1:{self.server.server_port}", "BEETLIST_YTPTUBE_API_KEY_FILE": str(self.key_file)}))
        for name in ("BEETLIST_YTPTUBE_ALLOW_WEB_URLS", "BEETLIST_YTPTUBE_PRESET"):
            os.environ.pop(name, None)
        self.time, self.steady = 1e9, 0.0
        self.enterContext(patch.object(own_music_fetch.time, "time", side_effect=lambda: self.time))
        self.enterContext(patch.object(own_music_fetch, "monotonic", side_effect=lambda: self.steady))
        self.enterContext(patch.dict(own_music_fetch.later, clear=True))
        self.fetcher = own_music_fetch.Fetcher()

    def work(self, times=1):
        for _ in range(times):
            self.steady += own_music_fetch.TRY_AGAIN + 1
            self.fetcher.work()

    def only(self):
        [link] = own_music_link.load_links()
        return link

    def finish(self, suffix=".flac", **values):
        [(name, job)] = self.queue.items()
        self.queue.clear()
        self.done[name] = {**job, "status": "finished", "filename": job["template"].replace(".%(ext)s", suffix), **values}

    def failure(self):
        return self.only()["step"], self.only()["problem"], self.only()["detail"]

    def folder(self, link):
        return own_music_link.link_folder(link["id"])


class RequestTests(LinkCase):
    def test_a_link_is_cleaned_and_not_added_twice(self):
        first = own_music_link.start(SONG + "?utm_source=x")
        self.assertEqual((first["url"], first["site"], first["step"], first["goal"]), (SONG, "SoundCloud", "new", None))
        self.assertEqual(own_music_link.start(SONG)["id"], first["id"])
        self.assertEqual(len(own_music_link.load_links()), 1)

    def test_a_failed_link_starts_anew_with_the_same_playlist(self):
        self.page = {"_type": "playlist", "entries": [{}]}
        first = own_music_link.start(SONG, {"playlist": "road"})
        self.work()
        self.assertEqual(self.failure(), ("failed", "several", None))
        second = own_music_link.start(SONG)
        self.assertNotEqual(second["id"], first["id"])
        self.assertEqual((second["step"], second["goal"], second["started_at"]), ("new", {"playlist": "road"}, first["started_at"]))
        self.work()
        self.assertFalse(self.folder(first).exists())

    def test_bad_links_and_goals_are_refused(self):
        for url in (None, "", "https://example.com/song", "file:///etc/passwd", "https://soundcloud.com/artist", "x" * 3000):
            with self.subTest(url=url), self.assertRaises(ValueError):
                own_music_link.start(url)
        for goal in ({}, {"playlist": 1}, {"playlist": "../x"}, {"track": "1" * 22}, []):
            with self.subTest(goal=goal), self.assertRaises(ValueError):
                own_music_link.start(SONG, goal)
        self.assertEqual(own_music_link.load_links(), [])

    def test_there_is_a_limit(self):
        for number in range(own_music_link.MAX_LINKS):
            own_music_link.start(f"{SONG}{number}")
        with self.assertRaises(own_music_link.TooManyLinks):
            own_music_link.start(SONG)

    def test_damaged_requests_are_left_out(self):
        for number, text in enumerate(("[]", "{", '{"url": 1}', '{"url": "x", "goal": {"playlist": "../x"}}')):
            (self.requests / f"own-music-link-{number:032}.json").write_text(text)
        self.assertEqual(own_music_link.load_requests(), [])

    def test_only_a_ready_monitor_enables_links(self):
        self.assertFalse(own_music_link.is_enabled())
        own_music_link.report_readiness(True)
        self.assertTrue(own_music_link.is_enabled())
        with patch.dict(os.environ):
            del os.environ["BEETLIST_YTPTUBE_URL"]
            self.assertIsNone(own_music_fetch.start())
        self.assertFalse(own_music_link.is_enabled())


class FetchTests(LinkCase):
    def arrive(self, goal=None, suffix=".flac"):
        link = own_music_link.start(SONG, goal)
        self.work(2)
        self.finish(suffix)
        self.work(3)
        return link

    def test_a_song_goes_all_the_way_into_the_import_folder(self):
        link = own_music_link.start(SONG, {"playlist": "road"})
        self.work()
        self.assertEqual((self.only()["step"], self.only()["title"], self.only()["artist"]), ("add", "Song", "Artist"))
        self.work()
        [post] = self.posts
        self.assertEqual((post["url"], post["folder"], post["preset"]), (SONG, "beetlist", "beetlist-opus"))
        self.assertIn("--no-download-archive", post["cli"])
        next(iter(self.queue.values())).update(downloaded_bytes=50, total_bytes=200)
        self.work()
        self.assertEqual((self.only()["step"], self.only()["received"], self.only()["size"]), ("download", 50, 200))
        self.finish()
        self.work(3)
        self.assertEqual(self.only()["step"], "arrived")
        self.assertEqual((self.deleted, self.done, self.queue), ([("job1", True)], {}, {}))
        self.assertTrue(own_music_fetch.deliver_next(self.scanner))
        self.assertFalse(own_music_fetch.deliver_next(self.scanner))
        self.assertEqual((own_music_link.load_links(), self.folder(link).exists()), ([], False))
        path = self.inbox / "Artist - Song.flac"
        audio = MediaFile(path)
        self.assertEqual((audio.title, audio.artist, audio.year), ("Song", "Artist", 2020))
        self.assertEqual((read_source(path)["name"], read_source(path)["url"]), ("SoundCloud", SONG))
        self.assertEqual(own_music.load_goals()[path.name], {
            "playlist": "road", "link": {"url": SONG, "site": "SoundCloud", "artist_from": "page"}})
        while own_music_worker.step(self.scanner, self.config):
            pass
        [record] = own_music.load_imports()
        self.assertEqual((record["status"], record["songs"][0]["title"], record["goal"]["link"]["site"]), ("waiting", "Song", "SoundCloud"))

    def test_only_a_running_download_is_waited_for(self):
        own_music_link.start(SONG)
        self.assertEqual([self.fetcher.work() for _ in range(3)], [0, 0, own_music_fetch.POLL_SECONDS])
        self.finish()
        self.assertEqual([self.fetcher.work() for _ in range(3)], [0, 0, own_music_fetch.IDLE_SECONDS])

    def test_bandcamp_gets_another_browser_profile(self):
        own_music_link.start("https://artist.bandcamp.com/track/song")
        self.work(2)
        self.assertIn("--impersonate firefox", self.posts[0]["cli"])

    def test_a_restart_doesnt_add_the_song_twice(self):
        own_music_link.start(SONG)
        self.work(2)
        link = self.only()
        state = own_music_link.load_state(link["id"])
        own_music_link.save_state(link["id"], {**state, "step": "add"})
        self.fetcher = own_music_fetch.Fetcher()
        self.work()
        self.assertEqual((len(self.posts), self.only()["step"]), (1, "download"))

    def test_what_isnt_one_song_is_refused(self):
        for page, problem in (({"_type": "playlist"}, "several"), ({"entries": [1]}, "several"), ({"is_live": True}, "live"),
                              ({"live_status": "is_upcoming"}, "live"), ([], "page")):
            with self.subTest(page=page):
                self.page = page
                own_music_link.start(SONG)
                self.work()
                self.assertEqual(self.failure()[:2], ("failed", problem))
        self.assertEqual(self.posts, [])

    def test_the_site_can_say_why(self):
        self.status = 500
        own_music_link.start(SONG)
        self.work()
        self.assertEqual(self.failure(), ("failed", "page", "This track is private"))

    def test_a_wrong_key_is_named(self):
        self.key_file.write_text("other")
        own_music_link.start(SONG)
        with self.assertLogs(level="WARNING") as logs:
            self.work()
        self.assertEqual(self.failure()[:2], ("failed", "key"))
        self.assertNotIn("other", "".join(logs.output))

    def test_a_song_that_ytptube_has_already_is_busy(self):
        self.refusal = "'x' already in download queue."
        own_music_link.start(SONG)
        self.work(2)
        self.assertEqual(self.failure()[:2], ("failed", "busy"))

    def add_late(self):
        """YTPTube goes on with a request that nobody waits for any more."""
        self.queue["job1"] = {**self.posts[0], "_id": "job1", "status": None}
        self.unanswered = None

    def test_an_unanswered_request_isnt_repeated_at_once(self):
        self.unanswered = "late"
        own_music_link.start(SONG)
        self.work(4)
        self.assertEqual((len(self.posts), self.only()["step"]), (1, "add"))
        self.add_late()
        self.work()
        self.assertEqual((len(self.posts), self.only()["step"]), (1, "download"))

    def test_a_lost_request_is_repeated_and_then_given_up(self):
        self.unanswered = "lost"
        own_music_link.start(SONG)
        self.work(3)
        for asked in (2, 3):
            self.time += own_music_fetch.ASK_AGAIN + 1
            self.work(2)
            self.assertEqual(len(self.posts), asked)
        self.time += own_music_fetch.ASK_AGAIN + 1
        self.work(2)
        self.assertEqual((len(self.posts), self.failure()[:2]), (3, ("failed", "unreachable")))

    def test_our_own_download_isnt_somebody_elses(self):
        link = own_music_link.start(SONG)
        self.work()
        state = own_music_link.load_state(link["id"])
        service = own_music_fetch.YTPTube(link["id"], SONG)
        self.refusal = "Item 'x' is already in download queue."
        # The first request arrives between the look at the queue and the second request.
        with service, patch.object(service, "find", side_effect=[(None, None), ({"_id": "job1"}, None)]):
            self.assertEqual(own_music_fetch.add_job(own_music_link.load_requests()[0], state, service)["step"], "download")

    def test_cancelling_waits_for_an_unanswered_request(self):
        self.unanswered = "late"
        link = own_music_link.start(SONG)
        self.work(2)
        own_music_link.cancel(link["id"])
        self.work(2)
        self.assertTrue(self.folder(link).exists())
        self.add_late()
        self.work(3)
        self.time += own_music_fetch.ASK_AGAIN + 1
        self.work(2)
        self.assertEqual((self.queue, self.done, self.folder(link).exists()), ({}, {}, False))

    def test_many_newer_downloads_dont_hide_the_song(self):
        self.beyond_first_page = True
        own_music_link.start(SONG)
        self.work(3)
        self.finish()
        self.work(3)
        self.assertEqual((self.only()["step"], self.done), ("arrived", {}))

    def test_a_download_stopped_in_ytptube_says_so(self):
        own_music_link.start(SONG)
        self.work(2)
        self.finish(status="cancelled")
        self.work()
        self.assertEqual(self.failure()[:2], ("failed", "cancelled"))

    def test_one_link_that_cant_be_saved_doesnt_stop_the_others(self):
        bad, good = own_music_link.start(SONG), own_music_link.start(SONG + "2")
        save = own_music_fetch.save_state

        def saving(link_id, state):
            if link_id == bad["id"]:
                raise OSError(28, "full")
            return save(link_id, state)

        with patch.object(own_music_fetch, "save_state", side_effect=saving), self.assertLogs(own_music_fetch.LOG, "WARNING") as logs:
            for _ in range(4):
                self.steady += own_music_fetch.REST + 1
                self.fetcher.work()
        self.assertEqual(own_music_link.load_state(good["id"])["step"], "download")
        self.assertEqual(sum("can't go on" in line for line in logs.output), 1)

    def test_a_removal_is_tried_for_a_day_after_the_cancellation(self):
        link = own_music_link.start(SONG)
        self.work(2)
        self.time += 2 * own_music_fetch.KEEP_TRYING
        own_music_link.cancel(link["id"])
        self.status = 503
        self.work(2)
        self.assertTrue(self.folder(link).exists())
        self.time += own_music_fetch.KEEP_TRYING + 1
        self.work()
        self.assertFalse(self.folder(link).exists())

    def test_a_missing_key_is_logged_once(self):
        own_music_link.start(SONG)
        self.work(2)
        self.key_file.write_text("")
        with self.assertLogs(own_music_fetch.LOG, "WARNING") as logs:
            self.work(5)
        self.assertEqual((len(logs.output), self.failure()[1]), (1, "setup"))

    def test_messages_are_short_and_without_secrets(self):
        for message, shown in (("Failed to extract video info. [youtube] abc: Video unavailable", "Video unavailable"),
                               ("ERROR: Unsupported URL: https://example.com/a?token=x&y=1", "Unsupported URL: https://example.com/a"), (None, None)):
            self.assertEqual(own_music_fetch.readable(message), shown)

    def test_a_failed_download_is_removed(self):
        own_music_link.start(SONG)
        self.work(2)
        self.finish(status="error", error="ERROR: [soundcloud] 123: Requested format is not available")
        self.work()
        self.assertEqual(self.failure(), ("failed", "download", "Requested format is not available"))
        self.assertEqual((self.done, len(self.deleted)), ({}, 1))

    def test_a_download_that_vanished_fails_after_a_minute(self):
        own_music_link.start(SONG)
        self.work(2)
        self.queue.clear()
        self.work()
        self.assertEqual(self.only()["step"], "download")
        self.time += own_music_fetch.LOST_AFTER + 1
        self.work()
        self.assertEqual(self.failure()[:2], ("failed", "lost"))

    def test_ytptube_may_be_away_for_a_while(self):
        own_music_link.start(SONG)
        self.work(2)
        self.status = 503
        self.work()
        self.assertEqual((self.only()["step"], self.only()["waits"]), ("download", True))
        self.status = 200
        self.work()
        self.assertFalse(self.only()["waits"])
        self.status = 503
        self.work()
        self.time += own_music_fetch.PATIENCE + 1
        self.work()
        self.assertEqual(self.failure()[:2], ("failed", "unreachable"))
        self.status = 200
        self.work(2)
        self.assertEqual((self.queue, self.done), ({}, {}))

    def test_an_incomplete_file_is_fetched_again(self):
        own_music_link.start(SONG)
        self.work(2)
        self.finish()
        self.cut = True
        self.work(2)
        self.assertEqual((self.only()["step"], self.only()["waits"]), ("receive", True))
        self.cut = False
        self.work(2)
        self.assertEqual(self.only()["step"], "arrived")

    def test_a_song_isnt_lost_because_ytptube_cant_be_tidied(self):
        own_music_link.start(SONG)
        self.work(2)
        self.finish()
        self.work(2)
        self.status = 500
        self.work()
        self.assertEqual(self.only()["step"], "arrived")

    def test_files_that_cant_be_used(self):
        for change, problem in (({"suffix": ".webm"}, "format"), ({"file": b"no music"}, "format"),
                                ({"limit": 5}, "too_large"), ({"free": 5}, "no_space")):
            with self.subTest(change=change):
                self.file = change.get("file", SILENCE_FLAC)
                own_music_link.start(SONG)
                self.work(2)
                self.finish(change.get("suffix", ".flac"))
                with patch.object(own_music_archive, "MAX_FILE_BYTES", change.get("limit", 10 ** 9)), \
                        patch.object(own_music_archive, "free_bytes", return_value=change.get("free", 10 ** 12)):
                    self.work(2)
                self.assertEqual(self.failure()[:2], ("failed", problem))
                self.assertEqual((self.done, [path.name for path in self.folder(self.only()).iterdir()]), ({}, ["state.json"]))

    def test_cancelling_stops_the_download(self):
        link = own_music_link.start(SONG)
        self.work(2)
        own_music_link.cancel(link["id"])
        self.assertEqual(own_music_link.load_links(), [])
        self.work()
        self.assertTrue(self.folder(link).exists())
        self.work()
        self.assertEqual((self.queue, self.done, self.folder(link).exists()), ({}, {}, False))

    def test_cancelling_after_the_arrival_deletes_the_song(self):
        link = self.arrive()
        own_music_link.cancel(link["id"])
        self.work()
        self.assertTrue(own_music_fetch.deliver_next(self.scanner))
        self.assertEqual((self.folder(link).exists(), list(self.inbox.iterdir())), (False, []))

    def test_a_song_that_was_handed_over_just_now_isnt_downloaded_again(self):
        self.arrive()
        [request] = own_music_link.load_requests()
        own_music_fetch.deliver_next(self.scanner)
        self.fetcher.advance(request)
        self.assertFalse(self.folder(request).exists())

    def test_a_full_disk_delays_the_import(self):
        self.arrive()
        with patch.object(own_music_fetch, "put_into_inbox", side_effect=OSError(28, "full")):
            self.assertFalse(own_music_fetch.deliver_next(self.scanner))
        self.assertEqual((self.only()["step"], self.only()["problem"]), ("arrived", "no_space"))
        self.assertFalse(own_music_fetch.deliver_next(self.scanner))
        self.steady += own_music_fetch.DELIVER_AGAIN + 1
        self.assertTrue(own_music_fetch.deliver_next(self.scanner))
        self.assertEqual(len(list(self.inbox.iterdir())), 1)

    def test_the_playlist_can_be_added_later(self):
        first = own_music_link.start(SONG)
        self.work(2)
        again = own_music_link.start(SONG, {"playlist": "road"})
        self.assertEqual((again["id"], again["goal"]), (first["id"], {"playlist": "road"}))
        self.finish()
        self.work(3)
        own_music_link.start(SONG, {"playlist": "quiet"})
        own_music_fetch.deliver_next(self.scanner)
        self.assertEqual(own_music.load_goals()["Artist - Song.flac"]["playlist"], "quiet")

    def test_a_cancelled_copy_leaves_nothing_in_the_inbox(self):
        link = self.arrive()
        pending = own_music_intake.pending_copy(f"link-{link['id']}")
        pending.write_bytes(b"half")
        own_music_link.cancel(link["id"])
        own_music_fetch.deliver_next(self.scanner)
        self.assertEqual(list(self.inbox.iterdir()), [])

    def test_a_full_inbox_is_logged_once(self):
        self.arrive()
        with patch.object(own_music_fetch, "put_into_inbox", side_effect=OSError(28, "full")), self.assertLogs(own_music_fetch.LOG, "WARNING") as logs:
            for _ in range(3):
                self.steady += own_music_fetch.DELIVER_AGAIN + 1
                own_music_fetch.deliver_next(self.scanner)
        self.assertEqual(len(logs.output), 1)

    def test_the_playlist_downloads_leave_a_link_alone(self):
        own_music_link.start(SONG)
        self.work(2)
        with requests.Session() as session:
            session.headers["Authorization"] = f"Bearer {KEY}"
            look = lambda: ytptube_fallback.matching_jobs(session, os.environ["BEETLIST_YTPTUBE_URL"], "queue", "beetlist-opus", SONG)
            self.assertEqual(look(), [])
            self.queue["job1"]["template"] = "%(title)s.%(ext)s"
            self.assertEqual([job["_id"] for job in look()], ["job1"])

    def test_other_downloads_in_ytptube_are_left_alone(self):
        self.done["mine"] = {"_id": "mine", "url": SONG, "template": "%(title)s.%(ext)s", "status": "finished", "filename": "x.opus"}
        link = own_music_link.start(SONG)
        self.work(2)
        own_music_link.cancel(link["id"])
        self.work(2)
        self.assertEqual(list(self.done), ["mine"])


if __name__ == "__main__":
    unittest.main()
