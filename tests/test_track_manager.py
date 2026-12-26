import json
import os
import sys
import unittest
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import better_copies
import download_sources
import fallback_reviews
import library_checks
import notices
import possible_transcodes
import soulseek_queue
import state_store
import status_api
import track_manager
import upgrade_review
from playlist_config import import_playlist_settings
from snapshot_requests import upgrade_retry_file
from track_replacements import library_copy_id


def track_id(letter):
    return letter * 22


class TrackManagerTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.media, self.requests = self.root / "media", self.root / "requests"
        self.requests.mkdir()
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists:\n  - {name: One, playlist_id: one, m3u_name: One.m3u8}\n"
                        "  - {name: Two, playlist_id: two, m3u_name: Two.m3u8}\n"
                        "  - {name: Paused, playlist_id: paused, m3u_name: Paused.m3u8, enabled: false}\n")
        self.config = self.root / "settings.sqlite3"
        import_playlist_settings(yaml, self.config)
        self.enterContext(patch.object(state_store, "STATE_DIR", self.root / "state" / "playlists"))
        for module in (possible_transcodes, status_api, track_manager, upgrade_review):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.enterContext(patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests)}))
        state_store.save_library_songs({})
        self.checked, self.inventory, self.files = {}, [], {}

    # Saved reports

    def track(self, letter, file=None, **extra):
        return {"spotify_track_id": track_id(letter), "title": f"Song {letter}", "artists": [f"Artist {letter}"], "album": "Album",
                "duration_ms": 60000, **({"path": str(self.media / file)} if file else {}), **extra}

    def save(self, playlist, *resolved, missing=(), **extra):
        state_store.save_playlist_state(playlist, {"resolved": list(resolved), "missing": list(missing),
                                                   "tracks": [*resolved, *missing], **extra})

    def flag(self, file, cutoff=16000, vinyl=None):
        self.checked[file] = {"title": Path(file).stem, "artist": "Checked", "digest": f"flac:{file}", "signature": [1, 1],
                              "cutoff_hz": cutoff, "content_up_to_hz": cutoff, "vinyl_tag": vinyl, "tag_rule": library_checks.TAG_RULE}
        state_store._write_json(library_checks.report_path(), {"files": self.checked, "total": 9, "checked": 9, "complete": True})

    def lossy(self, file):
        self.inventory.append({"path": file, "title": Path(file).stem, "artist": "Lossy", "format": "MP3"})
        state_store._write_json(state_store.STATE_DIR / ".audio-quality.json", {"tracks": self.inventory})

    def details(self, file, kind="FLAC", bitrate=None):
        self.files[str(self.media / file)] = {"format": kind, "lyrics": ["lrc"], "library_path": file,
                                              "metadata": {"codec": kind, "bitrate_bps": bitrate}}
        state_store.save_track_file_report(self.files)

    def ask(self, **params):
        code, report = track_manager.manager_response(self.config, params)
        self.assertEqual(code, 200, report)
        return report

    def rows(self, **params):
        return {row["title"]: row for row in self.ask(**params)["tracks"]}

    def titles(self, **params):
        return [row["title"] for row in self.ask(**params)["tracks"]]

    # The list

    def test_songs_can_be_sorted_by_their_date(self):
        songs = {number: {"path": str(self.media / f"{name}.flac"), "title": name, "artist": "", "album": "", "added": added}
                 for number, (name, added) in enumerate((("old", 1000), ("new", 3000), ("undated", None), ("wrong", "x"), ("middle", 2000)), 1)}
        state_store.save_library_songs(songs)
        self.save("one", self.track("A", "middle.flac"), missing=[self.track("B")])
        self.assertEqual(self.titles(sort="added"), ["new", "Song A", "old", "Song B", "undated", "wrong"])
        self.assertEqual(self.rows()["Song A"]["added"], "1970-01-01T00:33:20+00:00")

    def test_new_findings_are_marked_until_their_notice_is_dismissed(self):
        accounts = self.root / "accounts"
        accounts.mkdir()
        self.enterContext(patch.object(notices, "MEDIA_DIR", self.media))
        self.flag("old.flac")
        notices.notices_response(self.config, accounts)
        self.save("one", self.track("A", "a.flac"), self.track("O", "old.flac"),
                  missing=[self.track("M"), self.track("N")], failures={track_id("M"): {"count": 3}, track_id("N"): {"count": 1}})
        self.flag("a.flac")
        self.flag("loose.flac")

        def ask(**params):
            code, report = track_manager.manager_response(self.config, params, accounts)
            self.assertEqual(code, 200)
            return report

        self.assertEqual({row["title"] for row in ask()["tracks"] if row["new"]}, {"Song A", "Song M", "loose"})
        report = ask(new="1", show="transcode")
        self.assertEqual(([row["title"] for row in report["tracks"]], report["counts"]["transcode"], report["counts"]["all"]), (["loose", "Song A"], 2, 3))
        self.assertEqual(len(ask(show="transcode")["tracks"]), 3)
        self.assertEqual([row["title"] for row in ask(new="1", show="missing")["tracks"]], ["Song M"])
        [notice] = [row for row in notices.notices_response(self.config, accounts)[1]["notices"] if row["kind"] == "library_check"]
        self.assertEqual(notice["count"], 2)
        notices.dismiss(self.config, accounts, notice["keys"])
        self.assertEqual(ask(new="1", show="transcode")["tracks"], [])
        # The page asks for the rows that it shows by their IDs, so they stay until the next search.
        listed = ask(new="1", show="transcode", ids=f"track:{track_id('A')}")["tracks"]
        self.assertEqual([(row["title"], row["new"]) for row in listed], [("Song A", False)])
        self.assertFalse(any(row["new"] for row in self.ask()["tracks"]))
        (accounts / notices.FILE_NAME).write_text("damaged")
        self.assertEqual([row["title"] for row in ask(new="1")["tracks"]], ["Song M"])

    def test_one_row_joins_every_source(self):
        self.save("one", self.track("A", "a.flac"))
        self.save("two", self.track("A", "a.flac"))
        self.details("a.flac", bitrate=900000)
        self.flag("a.flac", 19000)
        better_copies.mark(self.config, track_id("A"), self.media / "a.flac", "flac:a.flac")
        state_store._write_json(state_store.STATE_DIR / ".audio-upgrade-queue.json", {"generated_at": "2099-01-01T00:00:00+00:00", "tracks": [{
            "track_id": track_id("A"), "copy_id": library_copy_id(self.media / "a.flac"), "title": "Song A", "artists": ["Artist A"],
            "kind": "upgrade", "status": "retry_wait", "retry_at": "2099-01-02T00:00:00+00:00", "playlists": ["One"],
            "playlist_refs": [{"id": "one", "name": "One"}]}]})
        [row] = self.ask()["tracks"]
        self.assertEqual((row["id"], row["album"], row["artists"], row["status"]),
                         (f"track:{track_id('A')}", "Album", ["Artist A"], "resolved"))
        self.assertEqual([entry["name"] for entry in row["playlists"]], ["One", "Two"])
        self.assertEqual(row["flags"], ["transcode", "looking"])
        self.assertEqual((row["work"]["status"], row["work"]["retry_at"]), ("retry_wait", "2099-01-02T00:00:00+00:00"))
        [file] = row["files"]
        self.assertEqual((file["library_path"], file["format"], file["lyrics"], file["bitrate_bps"], file["warnings"]),
                         ("a.flac", "FLAC", ["lrc"], 900000, ["Possible transcode: content stops at 19 kHz."]))
        self.assertEqual(row["actions"], ["stop", "search", "report"])
        self.assertNotIn(str(self.root), str(row))

    def test_an_own_file_can_be_uploaded_for_tracks_that_need_one(self):
        self.save("one", self.track("A", "a.flac"), self.track("B", "b.mp3"), self.track("C", "c.flac"),
                  missing=[self.track("M"), {**self.track("L"), "spotify_track_id": None}])
        self.lossy("b.mp3")
        self.lossy("loose.mp3")
        self.flag("c.flac")
        self.assertFalse(any("own_file" in row["actions"] for row in self.rows().values()))
        (self.root / "own/uploads").mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"BEETLIST_OWN_MUSIC_DIR": str(self.root / "own")}))
        self.assertEqual({title for title, row in self.rows().items() if "own_file" in row["actions"]}, {"Song B", "Song C", "Song M"})

    def test_a_file_outside_playlists_is_listed_without_a_search(self):
        self.save("one", self.track("A", "a.flac"))
        self.flag("Loose/b.flac")
        self.lossy("Loose/c.mp3")
        rows = self.rows()
        self.assertEqual(set(rows), {"Song A", "b", "c"})
        for title, file, flags, actions in (("b", "Loose/b.flac", ["transcode", "unused"], ["fine"]), ("c", "Loose/c.mp3", ["lossy", "unused"], [])):
            row = rows[title]
            self.assertEqual(row["id"], "file:" + sha256(file.encode()).hexdigest()[:24])
            self.assertEqual((row["playlists"], row["flags"], row["actions"], row["reason"]), ([], flags, actions, "no_playlist"))
        self.assertEqual(self.titles(playlist="one"), ["Song A"])

    def test_a_shared_flac_has_one_search_from_either_song(self):
        self.save("one", self.track("A", "a.flac"), self.track("B", "a.flac"))
        self.flag("a.flac")
        rows = self.rows(show="transcode")
        self.assertEqual(set(rows), {"Song A", "Song B"})
        for title, other in (("Song A", "Song B"), ("Song B", "Song A")):
            row = rows[title]
            self.assertEqual((row["reason"], row["actions"]), (None, ["look", "fine", "report"]))
            self.assertEqual([(song["title"], song["playlists"]) for song in row["shared_with"]], [(other, ["One"])])

        # Nothing starts before the operator knows about the other song.
        question = self.act("look", f"track:{track_id('B')}", code=409)
        self.assertEqual([(row["title"], [song["title"] for song in row["shared_with"]]) for row in question["shared"]], [("Song B", ["Song A"])])
        self.assertEqual(better_copies.saved_marks(self.config), {})
        report = self.act("look", f"track:{track_id('B')}", shared=True)
        self.assertEqual((report["done"], report["skipped"]), (1, {}))
        self.assertEqual(better_copies.saved_marks(self.config), {track_id("B"): (self.media / "a.flac", "flac:a.flac")})
        rows = self.rows()
        self.assertEqual((rows["Song B"]["reason"], rows["Song B"]["actions"]), (None, ["stop", "report"]))
        self.assertIn("looking", rows["Song B"]["flags"])
        self.assertEqual((rows["Song A"]["reason"], rows["Song A"]["actions"]), ("shared_search", ["report"]))
        self.assertEqual(self.act("look", f"track:{track_id('A')}")["skipped"], {f"track:{track_id('A')}": "shared_search"})

    def test_two_songs_of_one_file_start_one_search(self):
        self.save("one", self.track("A", "a.flac"), self.track("B", "a.flac"), self.track("C", "c.flac"))
        self.flag("a.flac")
        self.flag("c.flac")
        ids = [f"track:{track_id(letter)}" for letter in "ABC"]
        self.assertEqual(len(self.act("look", *ids, code=409)["shared"]), 1)
        report = self.act("look", *ids, shared=True)
        self.assertEqual((report["done"], report["skipped"]), (2, {ids[1]: "shared_search"}))
        self.assertEqual(set(better_copies.saved_marks(self.config)), {track_id("A"), track_id("C")})

    def test_a_lossy_file_waits_for_the_review_of_its_other_song(self):
        self.save("one", self.track("A", "a.mp3"), self.track("B", "a.mp3"))
        self.lossy("a.mp3")
        self.assertIn("search", self.rows()["Song B"]["actions"])
        self.act("search", f"track:{track_id('B')}", code=409)
        self.assertEqual(self.queued(), [])
        self.act("search", f"track:{track_id('B')}", shared=True)
        self.assertEqual(self.queued(), ["retry-lossless-B"])
        folder = state_store.STATE_DIR.parent / "lossless-upgrades" / track_id("A")
        folder.mkdir(parents=True)
        (folder / "candidate.flac").write_bytes(b"new")
        state_store._write_json(folder / "retry.json", {"status": "staged", "spotify_track_id": track_id("A"),
                                                        "candidate": "candidate.flac", "current_path": str(self.media / "a.mp3")})
        row = self.rows()["Song B"]
        self.assertEqual((row["reason"], row["actions"]), ("shared_review", ["report"]))

    def test_only_the_marked_track_of_a_file_is_looked_for(self):
        self.save("one", self.track("A", "a.flac"))
        self.flag("a.flac")
        better_copies.mark(self.config, track_id("A"), self.media / "a.flac", "flac:a.flac")
        self.save("two", self.track("B", "a.flac"))
        self.assertEqual({title: "looking" in row["flags"] for title, row in self.rows().items()}, {"Song A": True, "Song B": False})
        self.assertIn("stop", self.rows()["Song A"]["actions"])
        self.assertNotIn("stop", self.rows()["Song B"]["actions"])

    def test_missing_in_one_playlist_only(self):
        self.save("one", self.track("A", "a.flac"))
        self.save("two", missing=[self.track("A")])
        [row] = self.ask(show="missing")["tracks"]
        self.assertEqual((row["status"], [file["library_path"] for file in row["files"]]), ("mixed", ["a.flac"]))
        self.assertEqual(self.titles(show="missing", playlist="one"), [])
        self.assertEqual(self.titles(show="missing", playlist="two"), ["Song A"])

    def test_a_missing_track_takes_other_names_once_soulseek_is_used(self):
        def offered(playlist=""):
            [row] = self.ask(show="missing", playlist=playlist)["tracks"]
            return "names" in row["actions"], row.get("names_url")

        self.save("one", missing=[self.track("A")])
        self.assertEqual(offered(), (False, None))
        state_store._write_json(soulseek_queue.state_path(), {"queue": [{"track_id": track_id("A"), "kind": "missing"}]})
        self.assertEqual(offered(), (True, f"/api/tracks/{track_id('A')}/names"))
        [row] = self.ask(show="missing")["tracks"]
        self.assertEqual(row["work"]["soulseek"], {"phase": "queued", "percent": None})
        self.save("one", missing=[self.track("A", duration_ms=None)])
        self.assertEqual(offered(), (False, None))
        self.save("one")
        self.save("paused", missing=[self.track("A")])
        self.assertEqual(offered(), (False, None))

    def test_a_missing_track_shows_its_next_retry(self):
        failure = {"count": 3, "last_attempt": "2026-01-01T00:00:00+00:00"}
        self.save("one", missing=[self.track("A")], failures={track_id("A"): failure})
        self.save("paused", missing=[self.track("A")])
        [row] = self.ask()["tracks"]
        self.assertEqual(row["missing"]["retry"]["failed_attempts"], 3)
        self.assertEqual((row["fallback_playlist_id"], row["fallback_source"]["status"]), ("one", None))
        self.assertIn("source", row["actions"])
        [row] = self.ask(playlist="paused")["tracks"]
        self.assertEqual((row["missing"]["paused"], "source" in row["actions"]), ("disabled", False))

    def test_the_playlist_that_tries_next_decides_the_retry(self):
        now = datetime.now(timezone.utc)
        later, sooner = ({"count": count, "last_attempt": now.isoformat(), "next_retry_after": (now + timedelta(hours=hours)).isoformat()}
                         for count, hours in ((5, 3), (2, 1)))
        for first, second, attempts in ((later, sooner, 2), (sooner, later, 2), (later, None, None), (None, later, None)):
            with self.subTest(first=first, second=second):
                for playlist, failure in (("one", first), ("two", second)):
                    self.save(playlist, missing=[self.track("A")], failures={track_id("A"): failure} if failure else {})
                [row] = self.ask()["tracks"]
                self.assertEqual((row["missing"]["retry"] or {}).get("failed_attempts"), attempts)
                self.assertEqual(row["work"]["status"], "retry_wait" if attempts else "next_pass")

    def test_a_lossy_file_can_be_searched_until_its_search_is_queued(self):
        self.save("one", self.track("A", "a.mp3"))
        self.lossy("a.mp3")
        self.assertEqual(self.rows()["Song A"]["actions"], ["search", "report"])
        upgrade_retry_file(track_id("A"), library_copy_id(self.media / "a.mp3")).touch()
        row = self.rows()["Song A"]
        self.assertEqual((row["actions"], row["work"]["status"]), (["report"], "queued"))
        self.save("one")
        self.save("paused", self.track("A", "a.mp3"))
        self.assertEqual((self.rows()["Song A"]["actions"], self.rows()["Song A"]["reason"]), (["report"], "no_playlist"))

    def test_a_waiting_file_can_be_reviewed(self):
        self.save("one", self.track("A", "a.mp3"))
        self.lossy("a.mp3")
        folder = state_store.STATE_DIR.parent / "lossless-upgrades" / track_id("A")
        folder.mkdir(parents=True)
        (folder / "candidate.flac").write_bytes(b"fLaC")
        state_store._write_json(folder / "retry.json", {"status": "staged", "spotify_track_id": track_id("A"),
                                                        "current_path": str(self.media / "a.mp3"), "candidate": "candidate.flac"})
        [row] = self.ask(show="review")["tracks"]
        self.assertEqual((row["review_ids"], row["actions"]), ([f"upgrade:{track_id('A')}"], ["report"]))

    def test_a_copy_marked_as_fine_leaves_the_warnings(self):
        self.save("one", self.track("A", "a.flac"))
        self.flag("a.flac")
        better_copies.accept(self.config, self.media / "a.flac", "flac:a.flac")
        [row] = self.ask()["tracks"]
        self.assertEqual((row["flags"], row["actions"]), (["fine"], ["undo", "report"]))

    # Filters, counts and order

    def library(self):
        self.save("one", *(self.track(letter, f"{letter}.{kind}") for letter, kind in
                           (("A", "mp3"), ("B", "mp3"), ("C", "flac"), ("D", "flac"), ("E", "flac"), ("F", "flac"))),
                  missing=[self.track("M")])
        self.save("two", self.track("F", "F.flac"), self.track("C", "C.flac"))
        self.details("A.mp3", "MP3", 320000)
        self.details("B.mp3", "MP3", 128000)
        for letter in "AB":
            self.lossy(f"{letter}.mp3")
        self.flag("C.flac", 19000)
        self.flag("D.flac", 16000)
        self.flag("E.flac", None, "vinyl rip")

    def test_counts_equal_the_filtered_totals(self):
        self.library()
        better_copies.mark(self.config, track_id("C"), self.media / "C.flac", "flac:C.flac")
        better_copies.accept(self.config, self.media / "D.flac", "flac:D.flac")
        for scope in ({}, {"q": "song c"}, {"playlist": "two"}, {"artist": "artist"}, {"format": "mp3"}):
            counts = self.ask(**scope)["counts"]
            self.assertEqual(set(counts), {"all", *track_manager.FILTERS})
            for show, count in counts.items():
                with self.subTest(scope=scope, show=show):
                    report = self.ask(**scope, show="" if show == "all" else show)
                    self.assertEqual((report["total"], len(report["tracks"])), (count, count))
        self.assertEqual(self.ask()["counts"], {"all": 7, "missing": 1, "incorrect": 0, "lossy": 2, "transcode": 1, "vinyl": 1,
                                                "looking": 1, "review": 0, "fine": 1, "added": 0, "unused": 0})

    def test_worst_quality_first(self):
        self.library()
        self.assertEqual(self.titles(sort="quality"),
                         ["Song B", "Song A", "Song D", "Song C", "Song E", "Song F", "Song M"])

    def test_playlist_order_and_position(self):
        self.library()
        report = self.ask(playlist="two", sort="playlist")
        self.assertEqual([(row["position"], row["title"]) for row in report["tracks"]], [(1, "Song F"), (2, "Song C")])
        self.assertEqual(self.titles(sort="playlist"), [f"Song {letter}" for letter in "ABCDEFM"])
        self.assertIsNone(self.ask()["tracks"][0]["position"])

    def test_paging_and_ids(self):
        self.save("one", *(self.track(letter, f"{letter}.flac") for letter in "ABCDEFGHIJKL"))
        page = self.ask(limit="10", offset="10")
        self.assertEqual(([row["title"] for row in page["tracks"]], page["total"]), (["Song K", "Song L"], 12))
        self.assertEqual(self.ask(limit="10", offset="50")["tracks"], [])
        report = self.ask(ids_only="1", q="song k")
        self.assertEqual((report["actions"], report["total"]), ({}, 1))
        self.assertNotIn("tracks", report)

    def test_every_matching_row_says_what_several_rows_can_do(self):
        self.save("one", self.track("A", "a.flac"), self.track("B", "b.mp3"), self.track("C", "c.flac"))
        self.flag("a.flac")
        self.lossy("b.mp3")
        self.assertEqual(self.ask(ids_only="1")["actions"], {f"track:{track_id('A')}": ["look", "fine"], f"track:{track_id('B')}": ["search"]})
        self.assertEqual(list(self.ask(ids_only="1", show="lossy")["actions"]), [f"track:{track_id('B')}"])

    def test_the_track_that_is_being_worked_on(self):
        self.save("one", self.track("A", "a.mp3"), self.track("B", "b.mp3"), missing=[self.track("C")])
        self.lossy("a.mp3")
        for active, expected in (
            ({"kind": "applying_upgrade", "track_id": track_id("A")}, {"Song A": "applying_upgrade"}),
            ({"kind": "missing", "batch": [{"track_id": track_id("C")}, {"track_id": track_id("B")}]}, {"Song B": "missing", "Song C": "missing"}),
            ({"kind": "missing", "track_id": 7, "batch": "x"}, {}),
        ):
            with self.subTest(active), patch.object(state_store, "load_active_audio", return_value=active):
                rows = self.rows()
                self.assertEqual({title: row["work"]["activity"] for title, row in rows.items() if row["work"] and row["work"]["status"] == "active"},
                                 expected)

    def test_ids_return_rows_that_left_the_filter(self):
        self.library()
        report = self.ask(show="lossy", ids=f"track:{track_id('F')},track:{track_id('A')},track:gone")
        self.assertEqual([row["title"] for row in report["tracks"]], ["Song F", "Song A"])

    def test_a_track_without_an_id_and_a_playlist_that_repeats_a_track(self):
        nameless = {"title": "Local", "artists": ["Someone"], "album": ""}
        self.save("one", self.track("A", "a.flac"), self.track("A", "a.flac"), missing=[nameless])
        rows = self.ask()["tracks"]
        self.assertEqual([row["id"] for row in rows], ["entry:one:3", f"track:{track_id('A')}"])
        self.assertEqual(len(self.ask(playlist="one")["tracks"]), 2)

    def test_a_broken_report_only_disables_its_filters(self):
        self.library()
        library_checks.report_path().write_text("{")
        counts = self.ask()["counts"]
        self.assertEqual([counts[name] for name in ("transcode", "vinyl", "fine")], [None] * 3)
        self.assertEqual((counts["all"], counts["lossy"], counts["missing"]), (7, 2, 1))
        (state_store.STATE_DIR / ".audio-quality.json").write_text("{")
        self.assertEqual(self.ask()["counts"]["lossy"], 2)
        (state_store.STATE_DIR / ".track-files.json").write_text("{")
        counts = self.ask()["counts"]
        self.assertEqual((counts["all"], counts["lossy"]), (7, None))
        with patch.object(track_manager, "listed_findings", side_effect=OSError), \
                patch.object(track_manager, "review_queue_response", return_value=(503, {})), \
                patch.object(track_manager, "audio_queue_response", return_value=(503, {})):
            counts = self.ask()["counts"]
        self.assertEqual((counts["looking"], counts["review"], counts["all"]), (None, None, 7))

    def test_one_damaged_file_does_not_close_the_list(self):
        self.library()
        state = state_store.state_file_for_playlist("two")
        queue = state_store.STATE_DIR / ".audio-upgrade-queue.json"
        replacement = self.requests / f"replacement-{library_copy_id(self.media / 'A.mp3')}.json"
        quality = state_store.STATE_DIR / ".audio-quality.json"
        saved = {path: path.read_text() for path in (state, quality)}
        for path, text, titles in (
            (state, '{"resol', "ABCDEFM"), (state, '{"resolved": null, "missing": []}', "ABCDEFM"), (state, '{"resolved": [7]}', "ABCDEFM"),
            (replacement, "{bad", "ABCDEFM"), (replacement, "[1]", "ABCDEFM"),
            (queue, '{"tracks": [{"status": "next_pass", "playlist_refs": []}]}', "ABCDEFM"), (queue, '{"tracks": [7]}', "ABCDEFM"),
            (quality, '{"tracks": [{"path": "x.mp3", "title": 5, "artist": 7, "format": 9}]}', "ABCDEFM"),
        ):
            with self.subTest(path=path.name[:20], text=text):
                path.write_text(text)
                for show in ("", *track_manager.FILTERS):
                    self.assertEqual(track_manager.manager_response(self.config, {"show": show, "sort": "quality", "format": "mp3"})[0], 200)
                self.assertLessEqual({f"Song {letter}" for letter in titles}, set(self.titles()))
                path.write_text(saved[path]) if path in saved else path.unlink()
        library_checks.report_path().unlink()
        library_checks.report_path().mkdir()
        counts = self.ask()["counts"]
        self.assertEqual((counts["all"], counts["lossy"], counts["transcode"], counts["looking"]), (7, 2, None, None))

    def test_a_damaged_replacement_only_blocks_its_own_file(self):
        self.save("one", self.track("A", "a.mp3"), self.track("B", "b.mp3"), self.track("C", "c.flac"), self.track("D", "d.flac"))
        for file in ("a.mp3", "b.mp3"):
            self.lossy(file)
        for file in ("c.flac", "d.flac"):
            self.flag(file)
        for file in ("a.mp3", "c.flac"):
            (self.requests / f"replacement-{library_copy_id(self.media / file)}.json").write_text("{bad")
        self.assertEqual({title: (row["reason"], row["actions"]) for title, row in self.rows().items()}, {
            "Song A": ("replacement", ["report"]), "Song B": (None, ["search", "report"]),
            "Song C": ("replacement", ["fine", "report"]), "Song D": (None, ["look", "fine", "report"])})

    def test_nothing_can_be_searched_while_a_playlist_is_unreadable(self):
        self.save("one", self.track("A", "a.mp3"), self.track("B", "b.flac"))
        self.lossy("a.mp3")
        self.flag("b.flac")
        state_store.state_file_for_playlist("two").write_text("{")
        rows = self.rows()
        self.assertEqual({title: (row["reason"], row["actions"]) for title, row in rows.items()},
                         {"Song A": ("unreadable", ["report"]), "Song B": (None, ["report"])})

    def test_an_unreadable_playlist_is_named_and_not_counted(self):
        self.save("one", self.track("A", "a.flac"))
        self.assertEqual(self.ask()["unreadable"], [])
        state = state_store.state_file_for_playlist("two")
        for text in ("", '{"resol', "[1]", '"x"'):
            with self.subTest(text):
                state.write_text(text)
                report = self.ask()
                self.assertEqual((report["unreadable"], report["counts"]["missing"], report["counts"]["incorrect"], report["counts"]["all"]),
                                 (["Two"], None, None, 1))
                self.assertEqual(self.ask(playlist="two")["unreadable"], ["Two"])
                report = self.ask(playlist="one")
                self.assertEqual((report["unreadable"], report["counts"]["missing"]), ([], 0))
        state.write_text('{"resolved": 5}')
        self.assertEqual(self.ask()["counts"]["all"], 1)

    def test_the_local_preview_serves_the_list(self):
        self.save("one", self.track("A", "a.flac"))
        application, answers = status_api.create_app(self.config), []
        for query in ("q=song&show=", "show=bad"):
            environ = {"REQUEST_METHOD": "GET", "PATH_INFO": "/api/manager/tracks", "QUERY_STRING": query}
            body = b"".join(application(environ, lambda status, headers: answers.append(status)))
            answers.append([row["title"] for row in json.loads(body).get("tracks", [])])
        self.assertEqual(answers, ["200 OK", ["Song A"], "400 Bad Request", []])

    def test_invalid_parameters_are_refused(self):
        for params in ({"show": "bad"}, {"sort": "bad"}, {"limit": "7"}, {"offset": "-1"}, {"q": "x" * 161},
                       {"playlist": "../x"}, {"ids": ",".join(["x"] * 101)}, {"format": "x" * 17}):
            with self.subTest(params):
                self.assertEqual(track_manager.manager_response(self.config, params)[0], 400)
        self.assertEqual(track_manager.manager_response(self.config, {"playlist": "gone"})[0], 404)

    # Actions

    def act(self, action, *ids, code=200, **scope):
        status, report = track_manager.manager_action(self.config, action, list(ids), **scope)
        self.assertEqual(status, code, report)
        return report

    def queued(self):
        return sorted(path.name[:16] for path in self.requests.glob("retry-lossless-*"))

    def test_looking_for_one_track_starts_and_for_several_only_marks(self):
        self.save("one", *(self.track(letter, f"{letter}.flac") for letter in "ABC"))
        for letter in "ABC":
            self.flag(f"{letter}.flac")
        report = self.act("look", f"track:{track_id('A')}")
        self.assertEqual((report["done"], report["skipped"]), (1, {}))
        [row] = report["tracks"]
        self.assertEqual((row["flags"], row["work"]["status"], row["actions"]), (["transcode", "looking"], "queued", ["stop", "report"]))
        self.assertEqual(self.queued(), ["retry-lossless-A"])
        self.assertEqual(self.act("look", *(f"track:{track_id(letter)}" for letter in "BC"))["done"], 2)
        self.assertEqual(self.queued(), ["retry-lossless-A"])
        self.assertEqual(self.act("stop", *(f"track:{track_id(letter)}" for letter in "AB"))["done"], 2)
        self.assertEqual((self.queued(), set(better_copies.saved_marks(self.config))), ([], {track_id("C")}))
        self.assertEqual(self.act("fine", f"track:{track_id('C')}")["skipped"], {f"track:{track_id('C')}": "changed"})
        self.act("stop", f"track:{track_id('C')}")
        self.assertEqual(self.act("fine", f"track:{track_id('C')}")["tracks"][0]["flags"], ["fine"])
        self.assertEqual(self.act("undo", f"track:{track_id('C')}")["tracks"][0]["flags"], ["transcode"])

    def two_files(self):
        """Save one track that has another file in each playlist."""
        self.save("one", self.track("A", "a.flac"))
        self.save("two", self.track("A", "b.flac"))
        self.flag("a.flac")
        self.flag("b.flac")
        return f"track:{track_id('A')}"

    def decided(self):
        return ({path.name for path, _ in better_copies.saved_marks(self.config).values()},
                {Path(path).name for path in better_copies.accepted_copies(self.config)})

    def test_an_action_only_changes_the_files_that_it_fits(self):
        key = self.two_files()
        better_copies.accept(self.config, self.media / "b.flac", "flac:b.flac")
        self.assertEqual(self.act("look", key)["tracks"][0]["actions"], ["stop", "undo", "report"])
        self.assertEqual((self.decided(), self.queued()), (({"a.flac"}, {"b.flac"}), ["retry-lossless-A"]))
        self.act("undo", key)
        self.assertEqual((self.decided(), self.queued()), (({"a.flac"}, set()), ["retry-lossless-A"]))
        self.act("fine", key)
        self.assertEqual((self.decided(), self.queued()), (({"a.flac"}, {"b.flac"}), ["retry-lossless-A"]))
        self.act("stop", key)
        self.assertEqual((self.decided(), self.queued()), ((set(), {"b.flac"}), []))

    def test_one_file_of_a_track_is_looked_for_at_a_time(self):
        key = self.two_files()
        [row] = self.act("look", key)["tracks"]
        self.assertEqual((row["actions"], row["reason"], row["work"]["status"]), (["fine", "stop", "report"], "other_copy", "queued"))
        self.assertEqual((self.decided(), self.queued()), (({"a.flac"}, set()), ["retry-lossless-A"]))
        self.assertEqual(self.act("look", key)["skipped"], {key: "other_copy"})
        [row] = self.ask(playlist="two")["tracks"]
        self.assertEqual((row["flags"], row["actions"], row["reason"]), (["transcode"], ["fine", "report"], "other_copy"))
        better_copies.save_review_refused(self.config, True)
        for request in self.requests.iterdir():
            request.unlink()
        self.assertEqual(self.act("again", key)["done"], 1)
        self.assertEqual(self.decided(), ({"a.flac"}, set()))

    def test_a_search_that_cannot_run_does_not_block_another_file(self):
        for case in ("another file", "paused playlist"):
            with self.subTest(case):
                self.save("paused")
                key = self.two_files()
                self.act("look", key, playlist="two")
                self.assertEqual(self.decided()[0], {"b.flac"})
                self.save("two")
                if case == "paused playlist":
                    self.save("paused", self.track("A", "b.flac"))
                self.assertIn("look", self.ask(playlist="one")["tracks"][0]["actions"])
                self.assertEqual(self.act("look", key, playlist="one")["done"], 1)
                self.assertEqual(self.decided()[0], {"a.flac"})
                self.act("stop", key)

    def test_approving_one_file_keeps_the_search_for_another(self):
        self.save("one", self.track("A", "a.flac"))
        self.save("two", self.track("A", "b.mp3"))
        self.flag("a.flac")
        folder = state_store.STATE_DIR.parent / "lossless-upgrades" / track_id("A")
        folder.mkdir(parents=True)
        (folder / "candidate.flac").write_bytes(b"fLaC")
        for current, left in (("b.mp3", {"a.flac"}), ("a.flac", set())):
            with self.subTest(current), patch("replacement_apply.audio_digest", return_value="0" * 64):
                better_copies.mark(self.config, track_id("A"), self.media / "a.flac", "flac:a.flac")
                state_store._write_json(folder / "retry.json", {"status": "staged", "spotify_track_id": track_id("A"),
                                                                "current_path": str(self.media / current), "candidate": "candidate.flac"})
                self.assertTrue(upgrade_review.approve_lossless_upgrade(self.config, track_id("A")))
                self.assertEqual(self.decided()[0], left)
                upgrade_review.upgrade_approval_path(track_id("A")).unlink()

    def test_an_action_stays_within_the_chosen_playlist(self):
        key = self.two_files()
        report = self.act("fine", key, playlist="two")
        self.assertEqual((self.decided(), report["tracks"][0]["position"]), ((set(), {"b.flac"}), 1))
        self.assertEqual([file["library_path"] for file in report["tracks"][0]["files"]], ["b.flac"])
        self.assertEqual(self.act("undo", key, playlist="one")["skipped"], {key: "changed"})
        for playlist in ("../x", 7, None, []):
            self.act("undo", key, code=400, playlist=playlist)
        self.assertEqual(self.act("undo", key, playlist="gone")["skipped"], {key: "changed"})

    def test_a_search_can_be_stopped_after_its_track_left(self):
        for others, title in (((), "a"), (("B",), "Song B"), (("B", "C"), "Song B")):
            with self.subTest(others):
                self.save("one", self.track("A", "a.flac"))
                self.flag("a.flac")
                self.act("look", f"track:{track_id('A')}")
                self.save("one", *(self.track(letter, "a.flac") for letter in others))
                self.assertEqual(self.ask()["counts"]["looking"], max(1, len(others)))
                row = self.rows()[title]
                self.assertEqual((row["flags"], row["reason"]), (["transcode", "looking", *([] if others else ["unused"])], "old_search"))
                self.assertEqual(row["actions"], ["stop", "report"] if others else ["stop"])
                self.assertEqual(self.act("stop", row["id"])["done"], 1)
                self.assertEqual((self.decided(), self.queued()), ((set(), set()), []))
                self.assertEqual("look" in self.rows()[title]["actions"], bool(others))

    def test_a_track_with_an_unusual_id_is_not_searched(self):
        self.save("one", self.track("A", "a.mp3", spotify_track_id="short"), self.track("B", "b.mp3"))
        self.save("two", self.track("C", "c.flac", spotify_track_id="odd"))
        self.lossy("a.mp3")
        self.lossy("b.mp3")
        self.flag("c.flac")
        self.assertEqual((self.rows()["Song A"]["actions"], self.rows()["Song C"]["actions"]), ([], ["fine"]))
        report = self.act("search", "track:short", f"track:{track_id('B')}")
        self.assertEqual((report["done"], report["skipped"]), (1, {"track:short": "changed"}))

    def test_searching_takes_lossy_and_marked_tracks(self):
        self.save("one", self.track("A", "a.mp3"), self.track("B", "b.flac"), self.track("C", "c.flac"))
        self.lossy("a.mp3")
        self.flag("b.flac")
        self.flag("c.flac")
        better_copies.mark(self.config, track_id("B"), self.media / "b.flac", "flac:b.flac")
        report = self.act("search", *(f"track:{track_id(letter)}" for letter in "ABC"))
        self.assertEqual((report["done"], report["skipped"]), (2, {f"track:{track_id('C')}": "changed"}))
        self.assertEqual(self.queued(), ["retry-lossless-A", "retry-lossless-B"])
        self.assertEqual(self.act("search", f"track:{track_id('A')}")["done"], 0)

    def test_allowing_refused_files_again(self):
        self.save("one", self.track("A", "a.flac"))
        self.flag("a.flac")
        better_copies.mark(self.config, track_id("A"), self.media / "a.flac", "flac:a.flac")
        self.assertEqual(self.act("again", f"track:{track_id('A')}")["done"], 0)
        better_copies.save_review_refused(self.config, True)
        self.assertEqual(self.act("again", f"track:{track_id('A')}")["done"], 1)
        self.assertTrue((self.requests / f"forget-refused-{track_id('A')}").is_file())

    def test_rows_that_no_longer_fit_are_left_out(self):
        self.save("one", self.track("A", "a.flac"), self.track("B", "b.flac"), self.track("C", "b.flac"))
        self.flag("a.flac")
        self.flag("b.flac")
        self.flag("loose.flac")
        ids = [f"track:{track_id(letter)}" for letter in "ABC"] + ["track:gone", "file:" + sha256(b"loose.flac").hexdigest()[:24]]
        report = self.act("look", *ids, ids[0], shared=True)
        self.assertEqual((report["done"], report["skipped"]), (2, {ids[2]: "shared_search", ids[3]: "changed", ids[4]: "no_playlist"}))
        self.assertEqual([row["id"] for row in report["tracks"]], [ids[0], ids[1], ids[2], ids[4]])

    def test_wrong_actions_are_refused(self):
        self.save("one", self.track("A", "a.mp3"))
        self.lossy("a.mp3")
        for action, ids in (("erase", ["x"]), ("report", ["x"]), ("look", []), ("look", "x"), ("look", [1]), ("look", ["x"] * 5001),
                            ("search", [f"track:{number}" for number in range(11)])):
            with self.subTest(action, ids=len(ids)):
                self.assertEqual(track_manager.manager_action(self.config, action, ids)[0], 400)
        with patch.dict(os.environ):
            del os.environ["BEETLIST_SNAPSHOT_REQUEST_DIR"]
            self.act("search", f"track:{track_id('A')}", code=503)

    def choose(self, mode="automatic", **enabled):
        """Save the upgrade mode, and which sources are on for some kinds. The others keep all of theirs."""
        steps = {kind: [{"source": source, "enabled": source in enabled.get(kind, sources)} for source in sources]
                 for kind, sources in download_sources.SOURCES.items()}
        download_sources.save_settings(self.config, {"steps": steps, "upgrades": mode, "import_web": False})

    def test_nothing_is_searched_while_upgrades_are_off(self):
        self.save("one", self.track("A", "a.flac"), self.track("B", "b.mp3"), self.track("C", "c.flac"))
        self.flag("a.flac")
        self.flag("c.flac")
        self.lossy("b.mp3")
        better_copies.mark(self.config, track_id("C"), self.media / "c.flac", "flac:c.flac")
        state_store._write_json(state_store.STATE_DIR / ".soulseek.json", {})
        before = {title: row["actions"] for title, row in self.rows().items()}
        self.assertEqual(before, {"Song A": ["look", "fine", "report"], "Song B": ["search", "names", "report"], "Song C": ["stop", "search", "report"]})
        for mode, sources in (("never", ("lossless", "soulseek")), ("automatic", ())):
            with self.subTest(mode):
                self.choose(mode, upgrade=sources)
                self.assertEqual({title: row["actions"] for title, row in self.rows().items()},
                                 {"Song A": ["fine", "report"], "Song B": ["report"], "Song C": ["stop", "report"]})
                self.assertEqual({title: row["work"] for title, row in self.rows().items()}, dict.fromkeys(before))
                for action in ("look", "search", "again"):
                    self.assertIn("Settings → Automation → Downloads", self.act(action, f"track:{track_id('A')}", code=409)["error"])
                self.assertEqual(list(self.requests.iterdir()), [])
        self.choose(upgrade=("lossless",))
        self.assertEqual(self.rows()["Song B"]["actions"], ["search", "report"])

    def test_a_missing_track_says_that_nothing_looks_for_it(self):
        self.save("one", missing=[self.track("A")])
        state_store._write_json(state_store.STATE_DIR / ".soulseek.json", {})
        self.assertIn("names", self.rows()["Song A"]["actions"])
        self.choose(missing=())
        row = self.rows()["Song A"]
        self.assertEqual((row["work"]["status"], row["missing"]["paused"]), ("no_source", "no_source"))
        self.assertNotIn("names", row["actions"])
        self.assertTrue(fallback_reviews.queue_missing_source(
            self.config, "one", track_id("A"), "https://artist.bandcamp.com/track/title"))
        self.assertEqual(self.rows()["Song A"]["work"]["status"], "queued")
