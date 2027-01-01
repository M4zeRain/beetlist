"""How a wanted song is looked for, one source after the other, and how its file gets into the import folder."""

import json
import os
from datetime import datetime, timedelta, timezone
from io import BytesIO
from unittest.mock import patch

from mediafile import FileTypeError, MediaFile
from mutagen.flac import FLAC, Picture
from PIL import Image

from fake_slskd import FakeSlskd
from own_music_case import OwnMusicCase, write_song
from stub_downloader import SILENCE_FLAC, SILENCE_OPUS

import download_sources
import failure_backoff
import own_music
import own_music_archive
import own_music_match
import own_music_prepare
import playlist_config
import provider_cooldowns
import soulseek_queue
import soulseek_upgrades
import state_store
import wanted_arrivals
import wanted_rounds
import song_links
import wanted_songs
import ytptube_fallback
from download_history import download_history_response
from song_source import read_source
from track_ids import read_ids


NOW = datetime(2026, 12, 27, 12, tzinfo=timezone.utc)
SPOTIFY_ID = "0VR6D8voTii804KGuO3nQR"
SONG = {"id": f"spotify:{SPOTIFY_ID}", "title": "Track", "artist": "Artist, Guest", "artists": ["Artist", "Guest"], "album": "Album",
        "albumartist": "Artist", "year": 2009, "track": 3, "disc": 2, "length": 0.06, "cover": None}
LINK = "https://artist.bandcamp.com/track/track"


class RoundCase(OwnMusicCase):
    def setUp(self):
        super().setUp()
        self.requests, self.downloads = self.root / "requests", self.root / "downloads"
        self.requests.mkdir()
        self.fake = self.enterContext(FakeSlskd(self.root))
        self.enterContext(patch.dict(os.environ, {
            **self.fake.environment(), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests), "BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader",
            "BEETLIST_YTPTUBE_URL": "http://ytptube.example", "BEETLIST_YTPTUBE_API_KEY_FILE": "/run/key"}))
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists: [{name: One, playlist_id: one, m3u_name: One.m3u8}]")
        self.config = self.root / "settings.sqlite3"
        playlist_config.import_playlist_settings(yaml, self.config)
        self.now = NOW
        for module in (failure_backoff, wanted_songs, wanted_rounds, wanted_arrivals, soulseek_queue, soulseek_upgrades):
            self.enterContext(patch.object(module, "now_utc", side_effect=lambda: self.now))
        self.enterContext(patch.object(soulseek_upgrades, "_outage", False))
        self.enterContext(patch.object(wanted_rounds, "clear_download_dir"))
        self.enterContext(patch.object(own_music_match, "MEDIA_DIR", self.root / "media"))
        self.lossless = self.enterContext(patch.object(wanted_rounds, "download_track", side_effect=self.not_found))
        self.web = self.enterContext(patch.object(wanted_rounds, "download_discovered_fallback", side_effect=self.nothing_on_the_web))
        self.guess = self.enterContext(patch.object(wanted_rounds, "likely_length", return_value=None))
        self.cover = self.enterContext(patch.object(wanted_arrivals, "download_cover", side_effect=ValueError))

    # Stand-ins

    def not_found(self, *_args, provider_outcomes, **_options):
        provider_outcomes.append({"provider": "ext:qobuz-web", "outcome": "not_found"})
        raise RuntimeError("No lossless copy")

    def on_qobuz(self, *_args, provider_outcomes, **_options):
        provider_outcomes.append({"provider": "ext:qobuz-web", "outcome": "downloaded"})
        folder = self.downloads / "attempt-ready"
        folder.mkdir(parents=True)
        return [write_song(folder / "x.flac", title="Other name", genre="Noise", isrc="CODE")]

    def paused(self, *_args, provider_outcomes, **_options):
        provider_outcomes.append({"provider": "ext:qobuz-web", "outcome": "provider_cooldown", "cooldown_seconds": 300})
        raise provider_cooldowns.ProvidersPaused(self.now + timedelta(minutes=5))

    def with_odd_cover(self, *args, **options):
        [audio] = self.on_qobuz(*args, **options)
        flac, picture = FLAC(audio), Picture()
        picture.type, picture.mime, picture.data = 3, "-->", b"http://example.com/cover.jpg"
        flac.add_picture(picture)
        flac.save()
        return [audio]

    def nothing_on_the_web(self, _track, outcomes, **_options):
        outcomes.append({"provider": "ytptube", "outcome": "no_search_match"})

    def on_bandcamp(self, track, outcomes, **_options):
        outcomes.append({"provider": "ytptube:bandcamp", "outcome": "downloaded"})
        folder = self.downloads / "ytptube-ready"
        folder.mkdir(parents=True)
        audio = folder / f"{track['spotify_track_id']}.opus"
        audio.write_bytes(SILENCE_OPUS)
        return audio, LINK

    def offer(self, *peers, length=1, **changes):
        self.fake.responses = [{"username": f"peer-{name}", "queueLength": place, "files": [{
            "filename": f"Music\\Artist\\{name}\\Track.flac", "size": len(SILENCE_FLAC), "length": length,
            "sampleRate": 44100, "bitDepth": 16, **changes}]} for place, name in enumerate(peers)]

    # Helpers

    def want(self, playlist=None, **changes):
        song = {**SONG, **changes}
        search = os.urandom(16).hex()
        folder = wanted_songs.answer_file(search)
        folder.parent.mkdir(parents=True, exist_ok=True)
        state_store._write_json(folder, {"done": True, "more": [], "parts": [{"service": "spotify", "name": "Spotify", "songs": [song], "problem": None}]})
        status, answer = wanted_songs.start_song({"search": search, "part": 0, "number": 0, **({"playlist": playlist} if playlist else {})})
        self.assertEqual(status, 202, answer)
        return answer["id"]

    def choose(self, missing):
        """Save the sources for missing tracks in this order. A leading minus turns one off."""
        steps = {kind: [{"source": source, "enabled": True} for source in sources] for kind, sources in download_sources.SOURCES.items()}
        steps["missing"] = [{"source": name.removeprefix("-"), "enabled": not name.startswith("-")} for name in missing.split()]
        download_sources.save_settings(self.config, {"steps": steps, "upgrades": "ask", "import_web": False})

    def go_on(self):
        wanted_rounds.search_wanted_songs(self.config)

    def soulseek(self, steps=1):
        for _ in range(steps):
            self.now += timedelta(seconds=15)
            soulseek_upgrades.step(self.config, automatic_upgrades=False)

    def soulseek_file(self):
        """Let Soulseek search, choose a peer and receive its file."""
        self.soulseek(2)
        self.fake.deliver(SILENCE_FLAC)
        self.soulseek()

    def song(self):
        [song] = wanted_songs.load_songs()
        return song

    def outcomes(self):
        return [(row["provider"], row["outcome"]) for row in self.song()["outcomes"]]

    def imports(self):
        while wanted_arrivals.hand_over_next(self.scanner):
            pass
        return self.scan()


class RoundTests(RoundCase):
    def test_a_lossless_file_arrives_with_the_chosen_names(self):
        self.lossless.side_effect = self.on_qobuz
        name = self.want(playlist="one")
        self.go_on()
        self.assertEqual(self.lossless.call_args.args, (SPOTIFY_ID,))
        self.assertEqual((self.song()["step"], self.song()["site"]), ("arrived", "Qobuz"))
        [record] = self.imports()
        self.assertEqual(record["goal"], {"playlist": "one", "song": {"id": name, "site": "Qobuz", "length_known": True}})
        self.assertEqual(record["source"], "Artist, Guest - Track.flac")
        path = self.inbox / record["source"]
        audio = MediaFile(path)
        self.assertEqual([getattr(audio, tag) for tag in ("title", "artist", "album", "albumartist", "year", "track", "disc", "genre", "isrc")],
                         ["Track", "Artist, Guest", "Album", "Artist", 2009, 3, 2, None, None])
        self.assertEqual((read_source(path)["name"], read_ids(path)[0]), ("Qobuz", []))
        self.assertEqual(list(self.downloads.iterdir()), [])
        self.assertEqual(list((self.own / "work").glob("*song-*")), [])
        [attempt] = download_history_response(self.config)[1]["attempts"]
        self.assertEqual((attempt["kind"], attempt["status"], attempt["title"], attempt["track_id"]), ("wanted", "staged", "Track", None))

    def test_the_sources_are_asked_in_the_chosen_order(self):
        self.want()
        self.go_on()
        self.assertEqual((self.lossless.call_count, self.web.call_count, self.song()["step"], self.song()["source"]), (1, 0, "searching", "soulseek"))
        self.go_on()
        self.assertEqual((self.lossless.call_count, self.web.call_count), (1, 0))
        self.soulseek(3)
        self.go_on()
        self.assertEqual((self.lossless.call_count, self.web.call_count), (1, 1))
        self.assertEqual(self.outcomes(), [("ext:qobuz-web", "not_found"), ("slskd", "no_search_match"), ("ytptube", "no_search_match")])
        self.assertEqual((self.song()["step"], self.song()["next_try"]), ("waiting", (self.now + timedelta(minutes=30)).isoformat()))
        self.go_on()
        self.assertEqual(self.lossless.call_count, 1)

    def test_a_file_from_soulseek_arrives(self):
        self.choose("soulseek -lossless -web")
        self.offer("one", "two")
        name = self.want()
        self.go_on()
        self.soulseek_file()
        self.assertEqual((self.song()["step"], self.song()["site"]), ("arrived", "Soulseek"))
        [record] = self.imports()
        self.assertEqual((record["songs"][0]["title"], record["goal"]["song"]["id"]), ("Track", name))
        [attempt] = download_history_response(self.config)[1]["attempts"]
        self.assertEqual((attempt["kind"], attempt["status"], attempt["track_id"]), ("wanted", "staged", None))
        self.assertNotIn("peer", json.dumps([record, attempt]))
        self.soulseek(3)
        self.assertEqual((soulseek_queue.load()["job"], list(self.fake.downloads.iterdir())), (None, []))

    def test_a_file_from_the_web_keeps_its_page_and_gets_the_album_picture(self):
        self.choose("web -lossless -soulseek")
        picture = BytesIO()
        Image.new("RGB", (20, 20)).save(picture, format="JPEG")
        self.cover.side_effect, self.web.side_effect = [picture.getvalue()], self.on_bandcamp
        self.want(cover="https://i.scdn.co/image/large")
        self.go_on()
        [record] = self.imports()
        path = self.inbox / record["source"]
        self.assertEqual((record["songs"][0]["format"], read_source(path)["url"], record["goal"]["song"]["url"]), ("Opus", LINK, LINK))
        self.assertEqual(([image.data for image in MediaFile(path).images], read_ids(path)[0]), ([picture.getvalue()], []))

    def test_songs_without_a_spotify_id_skip_the_lossless_providers(self):
        self.want(id="musicbrainz:868917b2-5cd4-44d0-ac7d-7dec64c4775a")
        self.go_on()
        self.lossless.assert_not_called()
        self.assertEqual(self.song()["source"], "soulseek")

    def test_without_a_connected_source_the_row_says_so(self):
        self.choose("-lossless -soulseek -web")
        self.want()
        self.go_on()
        self.assertEqual((self.song()["step"], self.song()["problem"]), ("waiting", "no_source"))
        self.choose("web -lossless -soulseek")
        self.go_on()
        self.assertEqual((self.song()["problem"], self.web.call_count), (None, 1))

    def test_paused_providers_do_not_stop_the_other_sources(self):
        self.lossless.side_effect = self.paused
        self.choose("lossless web -soulseek")
        self.want()
        self.go_on()
        self.assertEqual(self.outcomes(), [("ext:qobuz-web", "provider_cooldown"), ("ytptube", "no_search_match")])
        self.assertEqual(self.song()["next_try"], (self.now + timedelta(minutes=30)).isoformat())

    def test_a_round_with_only_paused_providers_ends_with_the_pause(self):
        self.lossless.side_effect = self.paused
        self.choose("lossless -web -soulseek")
        name = self.want()
        wanted_songs.try_again(name)
        for _ in range(3):
            self.go_on()
            self.assertEqual(self.song()["next_try"], (self.now + timedelta(minutes=5)).isoformat())
            self.go_on()
            self.now += timedelta(minutes=5)
        self.assertEqual(self.lossless.call_count, 3)
        self.lossless.side_effect = self.not_found
        self.go_on()
        # The pauses were no answers, so this is the first wait.
        self.assertEqual(self.song()["next_try"], (self.now + timedelta(minutes=30)).isoformat())

    def test_a_cover_that_is_no_picture_does_not_cost_the_song(self):
        self.lossless.side_effect = self.with_odd_cover
        self.want()
        self.go_on()
        [record] = self.imports()
        self.assertFalse(MediaFile(self.inbox / record["source"]).images)

    def test_a_file_whose_tags_can_not_be_saved_is_no_result(self):
        for source, other, answer in (("lossless", "web", self.on_qobuz), ("web", "lossless", self.on_bandcamp)):
            with self.subTest(source=source), patch.object(wanted_arrivals, "replace_tags", side_effect=FileTypeError("x")):
                self.lossless.side_effect = self.web.side_effect = answer
                self.choose(f"{source} -soulseek -{other}")
                name = self.want()
                self.go_on()
                self.assertEqual(self.song()["step"], "waiting")
                wanted_songs.cancel_song(name)

    def test_a_soulseek_file_whose_tags_can_not_be_saved_makes_room_for_the_next_one(self):
        self.choose("soulseek -lossless -web")
        self.offer("one", "two")
        self.want()
        self.go_on()
        with patch.object(wanted_arrivals, "replace_tags", side_effect=FileTypeError("x")):
            self.soulseek_file()
        self.soulseek()
        self.assertEqual(soulseek_queue.load()["job"]["pick"]["username"], "peer-two")

    def test_an_unexpected_error_counts_as_an_answer(self):
        self.lossless.side_effect = KeyError("x")
        self.choose("lossless web -soulseek")
        self.want()
        with self.assertLogs(wanted_rounds.LOG, "ERROR"):
            self.go_on()
        self.assertEqual((self.web.call_count, self.song()["step"]), (1, "waiting"))
        self.go_on()
        self.assertEqual(self.lossless.call_count, 1)

    def test_a_downloader_that_names_no_provider_can_bring_a_refused_file(self):
        def unnamed(*args, **options):
            return self.on_qobuz(*args, **{**options, "provider_outcomes": []})
        self.lossless.side_effect = unnamed
        self.choose("lossless web -soulseek")
        self.want()
        with patch.object(wanted_rounds, "is_rejected", return_value=True):
            self.go_on()
        self.assertEqual(self.outcomes(), [("lossless", "rejected_result"), ("ytptube", "no_search_match")])

    def test_a_song_waits_while_the_library_is_in_use(self):
        self.lossless.side_effect = self.on_qobuz
        self.choose("lossless web -soulseek")
        self.want()
        with state_store.reconciliation_lock(), self.assertRaises(state_store.ReconciliationBusy):
            self.go_on()
        self.assertEqual((self.song()["step"], self.song()["source"], self.web.call_count), ("searching", "lossless", 0))
        self.go_on()
        self.assertEqual(self.song()["step"], "arrived")

    def test_a_full_disk_is_named(self):
        self.lossless.side_effect = self.on_qobuz
        self.choose("lossless -web -soulseek")
        name = self.want()
        with patch.object(own_music_archive, "free_bytes", return_value=own_music_archive.KEEP_FREE - 1):
            self.go_on()
            wanted_songs.try_again(name)
            self.go_on()
            self.assertEqual((self.song()["step"], self.song()["problem"], self.song()["asked_again"]), ("waiting", "no_space", False))
        self.lossless.assert_not_called()
        # Here only the file itself doesn't fit, so it isn't downloaded again right away.
        with patch.object(own_music_archive, "free_bytes", return_value=own_music_archive.KEEP_FREE):
            self.go_on()
            self.go_on()
        self.assertEqual((self.lossless.call_count, self.song()["problem"]), (1, "no_space"))
        self.now += timedelta(minutes=30)
        self.go_on()
        self.assertEqual((self.song()["step"], self.song()["problem"]), ("arrived", None))

    def test_a_song_cancelled_during_a_download_asks_no_other_source(self):
        def cancelled(*args, **options):
            wanted_songs.cancel_song(name)
            return self.not_found(*args, **options)
        self.lossless.side_effect = cancelled
        name = self.want()
        self.go_on()
        self.assertEqual((soulseek_queue.load()["queue"], wanted_songs.load_songs()), ([], []))

    def test_soulseek_lets_go_of_a_song_when_the_import_folder_is_gone(self):
        self.choose("soulseek -lossless -web")
        self.offer("one")
        self.want()
        self.go_on()
        self.soulseek(2)
        self.fake.deliver(SILENCE_FLAC)
        with patch.object(own_music, "root", return_value=None):
            self.soulseek(3)
        self.assertEqual((soulseek_queue.load()["job"], list(self.fake.downloads.iterdir())), (None, []))

    def test_soulseek_can_be_turned_off_during_its_turn(self):
        self.want()
        self.go_on()
        self.choose("lossless web -soulseek")
        self.soulseek()
        self.go_on()
        self.assertEqual((self.web.call_count, self.song()["step"], soulseek_queue.load()["queue"]), (1, "waiting", []))

    def test_a_restart_goes_on_with_the_source_that_was_interrupted(self):
        self.choose("lossless web -soulseek")
        self.web.side_effect = KeyboardInterrupt
        self.want()
        with self.assertRaises(KeyboardInterrupt):
            self.go_on()
        self.assertEqual((self.song()["step"], self.song()["source"]), ("searching", "web"))
        self.web.side_effect = self.on_bandcamp
        self.go_on()
        self.assertEqual((self.lossless.call_count, self.song()["step"]), (1, "arrived"))

    def test_only_one_download_runs_in_an_audio_pass(self):
        self.choose("lossless -soulseek -web")
        self.want()
        self.want(id="spotify:" + "9" * 22, title="Other")
        self.go_on()
        self.assertEqual(self.lossless.call_count, 1)
        self.go_on()
        self.assertEqual(self.lossless.call_count, 2)


class LengthTests(RoundCase):
    """Songs that nobody knows the length of."""

    def test_soulseek_takes_the_length_that_most_files_have(self):
        self.choose("soulseek -lossless -web")
        self.offer("one", "two", "three")
        # The first one would be the best choice otherwise.
        self.fake.responses[0]["files"][0]["length"] = 500
        self.want(length=None)
        self.go_on()
        self.soulseek(2)
        self.assertEqual(soulseek_queue.load()["job"]["pick"]["username"], "peer-two")
        self.fake.deliver(SILENCE_FLAC)
        self.soulseek()
        [record] = self.imports()
        self.assertFalse(record["goal"]["song"]["length_known"])

    def test_the_web_search_uses_a_likely_length(self):
        self.choose("web -lossless -soulseek")
        self.want(length=None)
        self.go_on()
        self.web.assert_not_called()
        self.assertEqual(self.outcomes(), [("ytptube", "no_search_match")])
        self.guess.return_value = 185.2
        self.now += timedelta(hours=1)
        self.go_on()
        self.assertEqual(self.web.call_args.args[0]["duration_ms"], 185_200)
        self.assertIsNone(self.song()["length"])


class LikelyLengthTests(OwnMusicCase):
    def test_other_versions_and_songs_do_not_count(self):
        videos = [{"title": title, "duration": seconds} for title, seconds in (
            ("The Cure - Dragon Hunters", 185), ("Dragon Hunters (Live)", 300), ("Dragon Hunters 1 hour", 3600), ("Something else", 185),
            ("Dragon Hunters 2", 90), ("Dragon Hunters", None))]
        answers = [[*videos, None], [{"title": "Dragon Hunters theme", "duration": 186.4}, {"title": "Dragon Hunters", "duration": 186}]]
        with (patch.object(ytptube_fallback, "connection_settings", return_value=("http://ytptube.example", "key")),
              patch.object(ytptube_fallback, "ytptube_search_entries", side_effect=answers) as search):
            self.assertEqual(ytptube_fallback.likely_length({"title": "Dragon Hunters", "artists": ["The Cure"]}), 186)
        self.assertEqual([call.args[2] for call in search.call_args_list], ["ytsearch8:The Cure Dragon Hunters", "scsearch8:The Cure Dragon Hunters"])


class ArrivalTests(RoundCase):
    def setUp(self):
        super().setUp()
        self.lossless.side_effect = self.on_qobuz
        self.choose("lossless web -soulseek")
        self.name = self.want()
        self.go_on()

    def test_an_imported_song_leaves_the_list(self):
        [record] = self.imports()
        self.go_on()
        self.assertEqual(self.song()["step"], "arrived")
        (self.inbox / record["source"]).unlink()
        own_music.save_import({**record, "status": "done"})
        self.scan()
        self.go_on()
        self.go_on()
        self.assertEqual((wanted_songs.load_songs(), list(wanted_songs.folder().iterdir())), ([], []))

    def test_the_file_remembers_the_result_that_was_chosen(self):
        [record] = self.imports()
        entry = self.song()["song"]
        self.assertEqual(song_links.read(self.inbox / record["source"]), song_links.of_result(entry))
        self.assertTrue(song_links.of_result(entry))

    def test_a_removed_file_waits_for_a_decision_and_does_not_come_back(self):
        self.go_on()
        self.assertEqual(self.song()["step"], "arrived")
        [record] = self.imports()
        own_music_prepare.remove_import(record)
        self.scan()
        for _ in range(2):
            self.go_on()
            self.now += timedelta(days=30)
        self.assertEqual((self.song()["step"], self.song()["site"], self.lossless.call_count), ("removed", "Qobuz", 1))
        wanted_songs.try_again(self.name)
        self.web.side_effect = self.on_bandcamp
        self.go_on()
        self.assertEqual(self.lossless.call_args.kwargs["excluded_providers"], ["ext:qobuz-web"])
        # Another provider had the same audio.
        self.assertEqual((self.song()["step"], self.song()["site"]), ("arrived", "Bandcamp"))

    def test_a_removed_file_from_soulseek_or_the_web_is_refused(self):
        self.choose("soulseek web -lossless")
        self.offer("one")
        for source, key in (("Soulseek", "slskd:"), ("Bandcamp", LINK)):
            [record] = self.imports()
            own_music_prepare.remove_import(record)
            self.scan()
            self.go_on()
            self.now += timedelta(minutes=1)
            wanted_songs.try_again(self.name)
            self.web.side_effect = self.on_bandcamp
            with patch.object(wanted_rounds, "is_rejected", return_value=False), patch("lossless_upgrades.is_rejected", return_value=False):
                self.go_on()
                if source == "Soulseek":
                    self.soulseek_file()
                else:
                    self.soulseek(3)
                    self.go_on()
            self.assertEqual((self.song()["step"], self.song()["site"]), ("arrived", source))
            wanted_arrivals.hand_over_next(self.scanner)
        [record] = self.imports()
        own_music_prepare.remove_import(record)
        self.scan()
        self.go_on()
        refused = wanted_rounds.rejected_sources(wanted_songs.short_id(self.name))
        self.assertEqual((LINK in refused, any(source.startswith("slskd:") for source in refused)), (True, True))

    def test_a_cancelled_song_leaves_nothing_behind(self):
        wanted_songs.cancel_song(self.name)
        self.assertEqual(self.imports(), [])
        self.go_on()
        self.assertEqual((list((self.own / "work").glob("*song-*")), list(self.inbox.iterdir()), list(wanted_songs.folder().iterdir())), ([], [], []))

    def test_a_restart_before_the_last_step_loses_no_file(self):
        folder = wanted_arrivals.ready_folder(self.name)
        folder.rename(wanted_arrivals.building_folder(self.name))
        self.go_on()
        self.assertEqual((self.song()["step"], len(self.imports())), ("arrived", 1))

    def test_a_restart_before_the_song_counts_as_arrived_downloads_it_again(self):
        self.want(title="Other", id="spotify:" + "9" * 22)
        with patch.object(wanted_arrivals, "_write_json", side_effect=KeyboardInterrupt), self.assertRaises(KeyboardInterrupt):
            self.go_on()
        self.go_on()
        self.assertEqual([song["step"] for song in wanted_songs.load_songs()], ["arrived", "arrived"])
        self.assertEqual(len(self.imports()), 2)

    def test_a_song_cancelled_during_its_download_does_not_arrive(self):
        name = self.want(title="Other", id="spotify:" + "9" * 22)

        def cancelled(*args, **options):
            wanted_songs.cancel_song(name)
            return self.on_qobuz(*args, **options)
        self.lossless.side_effect = cancelled
        self.go_on()
        self.assertEqual([song["id"] for song in wanted_songs.load_songs()], [self.name])
        self.assertFalse(wanted_arrivals.ready_folder(name).exists())

    def test_a_download_is_no_original_of_the_user(self):
        [record] = self.imports()
        self.assertTrue(own_music.is_download(record))
        self.assertFalse(own_music.is_download({"goal": {"playlist": "one"}}) or own_music.is_download({"goal": None}))


class QueueTests(RoundCase):
    def test_wanted_songs_go_before_missing_tracks_and_older_versions_drop_them(self):
        soulseek_queue.add("1" * 22, None, timedelta(days=7))
        soulseek_queue.add("2" * 22, "copy", timedelta(days=7))
        soulseek_queue.add_wanted("a" * 22)
        soulseek_queue.add_wanted("b" * 22)
        soulseek_queue.add_wanted("a" * 22)
        soulseek_queue.add("3" * 22, None, timedelta(days=7))
        rows = soulseek_queue.load()["queue"]
        self.assertEqual([row["track_id"][0] for row in rows], ["a", "b", "1", "3", "2"])
        # Version 0.8 keeps an entry without a kind that it knows only if it names a library copy.
        self.assertNotIn("copy_id", rows[0])
        self.assertEqual((soulseek_queue.waiting_tracks(), soulseek_queue.next_turns()), ({"1" * 22, "3" * 22}, set()))


if __name__ == "__main__":
    import unittest
    unittest.main()
