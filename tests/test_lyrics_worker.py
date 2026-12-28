import sqlite3
import unittest
from contextlib import closing
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

from mutagen.flac import FLAC

from test_song_lyrics import PLAIN, SYNCED, LyricsCase

import lyrics
import lyrics_worker
import song_deletion
import song_edit_page
import song_edit_worker
import state_store
import track_files
import track_names
from search_service import Unavailable


NOW = datetime(2026, 12, 28, 12, tzinfo=timezone.utc)
FIRST = "1" * 22
INSTRUMENTAL = "no words"


class WorkerCase(LyricsCase):
    def setUp(self):
        super().setUp()
        self.time = NOW
        self.enterContext(patch.object(lyrics_worker, "now_utc", side_effect=lambda: self.time))
        self.enterContext(patch.object(lyrics, "now_utc", side_effect=lambda: self.time))
        self.enterContext(patch.multiple(lyrics_worker, found={}, resting={}, unanswered={}, out_of_reach=False))
        # The songs of the tests are shorter than a second.
        read = track_files.audio_metadata
        self.length = 200.0
        self.enterContext(patch.object(track_files, "audio_metadata", side_effect=lambda path: {**read(path), "duration_seconds": self.length}))
        # What LRCLIB has: the lyrics by title, artist and album.
        self.known, self.asked, self.problem = {}, [], None
        self.enterContext(patch.object(lyrics_worker.lrclib, "find", side_effect=self.find))
        self.recording = self.enterContext(patch.object(lyrics_worker.musicbrainz_search, "song", side_effect=Unavailable("gone")))

    def find(self, title, artist, album, length):
        self.asked.append((title, artist, album))
        if self.problem:
            raise self.problem
        self.assertGreater(length, 0)
        text = self.known.get((title, artist, album))
        if text == INSTRUMENTAL:
            return {"synced": "", "plain": "", "instrumental": True}
        return text and {"synced": text if lyrics.is_synced(text) else "", "plain": text, "instrumental": False}

    def song(self, number, *, playlist=True, track_id=None, artists=("Artist",), title=None, album="Album", **tags):
        """Add a library song, usually one from a streaming playlist."""
        path = self.library_song(number, f"Artist/Song {number}.flac", album=album, **tags)
        if playlist:
            self.tracks = getattr(self, "tracks", []) + [
                {"spotify_track_id": track_id or f"{number:022}", "title": title or f"Song {number}", "artists": list(artists), "album": album, "path": str(path)}]
            self.save_playlist()
        return path

    def save_playlist(self):
        state_store.save_playlist_state("road", {"playlist_id": "road", "name": "Road trip", "snapshot_id": "s", "missing": [], "resolved": self.tracks,
                                                 "tracks": [{name: value for name, value in track.items() if name != "path"} for track in self.tracks]})

    def work(self):
        """Do what the thread and the monitor do between them."""
        lyrics_worker.publish(self.config)
        lyrics_worker.look_up(self.config)
        return lyrics_worker.save_found(self.config)


class LookUpTests(WorkerCase):
    def test_a_playlist_song_gets_its_lyrics_beside_the_file(self):
        song = self.song(1)
        self.song(2, playlist=False)
        self.known["Song 1", "Artist", "Album"] = SYNCED
        self.assertEqual((self.work(), self.found(song), self.asked), (1, (SYNCED, None), [("Song 1", "Artist", "Album")]))
        self.assertEqual((self.work(), len(self.asked)), (0, 1))

    def test_songs_outside_the_playlists_when_they_are_wanted(self):
        self.keep(songs="all")
        song = self.song(2, playlist=False)
        self.known["Song 2", "Artist", "Album"] = PLAIN
        self.assertEqual((self.work(), self.found(song), song.with_suffix(".txt").is_file()), (1, (PLAIN, None), True))

    def test_nothing_is_asked_when_it_is_turned_off(self):
        self.song(1)
        for keep, look_up in (("beside", False), ("none", True)):
            self.keep(keep, look_up=look_up, songs="all")
            self.assertEqual((self.work(), self.asked), (0, []))

    def test_a_playlist_without_downloads_has_no_lyrics_either(self):
        self.song(1)
        with closing(sqlite3.connect(self.config)) as db, db:
            db.execute("UPDATE playlists SET config = json_set(config, '$.library_only', json('true'))")
        self.assertEqual((self.work(), self.asked), (0, []))
        self.keep(songs="all")
        self.work()
        self.assertEqual(len(self.asked), 2)

    def test_the_album_does_not_have_to_fit(self):
        song = self.song(1)
        self.known["Song 1", "Artist", ""] = SYNCED
        self.work()
        self.assertEqual((self.found(song)[0], self.asked), (SYNCED, [("Song 1", "Artist", "Album"), ("Song 1", "Artist", "")]))

    def test_every_name_of_a_song_is_tried(self):
        song = self.song(1, artists=("Main", "Guest"), title="Streaming title", track_id=FIRST, mb_trackid="868917b2-5cd4-44d0-ac7d-7dec64c4775a")
        track_names.save_names(self.config, self.tracks[0], title="Other title", artist="")
        self.recording.side_effect = [{"title": "Entry", "artist": "Written"}]
        self.known["Entry", "Written", ""] = PLAIN
        self.work()
        self.assertEqual(self.asked, [
            ("Song 1", "Artist", "Album"), ("Song 1", "Artist", ""), ("Streaming title", "Main, Guest", "Album"), ("Streaming title", "Main, Guest", ""),
            ("Streaming title", "Main", ""), ("Other title", "Main, Guest", ""), ("Other title", "Main", ""), ("Entry", "Written", "")])
        self.assertEqual(self.found(song)[0], PLAIN)

    def test_only_synced_lyrics(self):
        self.keep(plain=False)
        first, second = self.song(1), self.song(2)
        self.known |= {("Song 1", "Artist", "Album"): PLAIN, ("Song 2", "Artist", "Album"): PLAIN, ("Song 2", "Artist", ""): SYNCED}
        self.work()
        self.assertEqual((self.found(first), self.found(second)), ((None, None), (SYNCED, None)))

    def test_synced_lyrics_go_before_plain_ones_of_the_same_song(self):
        song = self.song(1)
        self.known |= {("Song 1", "Artist", "Album"): PLAIN, ("Song 1", "Artist", ""): SYNCED}
        self.work()
        self.assertEqual(self.found(song)[0], SYNCED)

    def test_a_song_without_a_match_waits_longer_each_time(self):
        self.song(1)
        waits = []
        for _ in range(6):
            self.asked.clear()
            self.work()
            self.assertEqual(len(self.asked), 2)
            due = datetime.fromisoformat(lyrics_worker.load_searches()["1"]["next"])
            waits.append((due - self.time).days)
            self.time = due - timedelta(seconds=1)
            self.work()
            self.assertEqual(len(self.asked), 2)
            self.time = due
        self.assertEqual(waits, [7, 14, 28, 56, 90, 90])

    def test_an_instrumental_song_is_left_alone_for_long(self):
        self.song(1, artists=("Main", "Guest"))
        self.known["Song 1", "Artist", "Album"] = INSTRUMENTAL
        self.work()
        # Another release can have lyrics, but other names need no try.
        self.assertEqual(self.asked, [("Song 1", "Artist", "Album"), ("Song 1", "Artist", "")])
        row = lyrics_worker.load_searches()["1"]
        self.assertEqual((row["instrumental"], (datetime.fromisoformat(row["next"]) - self.time).days), (True, 90))
        self.assertTrue(song_edit_page.lyrics_response(self.config, "1")[1]["instrumental"])

        self.known["Song 1", "Artist", ""] = SYNCED
        self.time += timedelta(days=90)
        self.assertEqual(self.work(), 1)
        self.assertEqual((lyrics_worker.load_searches(), song_edit_page.lyrics_response(self.config, "1")[1]["instrumental"]), ({}, False))

    def test_new_names_or_a_new_choice_start_over(self):
        self.song(1)
        self.work()
        self.asked.clear()
        self.edit(1, title="Better title")
        self.work()
        self.assertEqual(self.asked[0], ("Better title", "Artist", "Album"))
        self.asked.clear()
        self.work()
        self.assertEqual(self.asked, [])
        self.keep(plain=False)
        self.work()
        self.assertTrue(self.asked)

    def test_a_connection_that_fails_is_no_missing_song(self):
        self.song(1), self.song(2)
        for number in range(3, 7):
            self.song(number)
        self.problem = Unavailable("unreachable")
        with self.assertLogs(lyrics_worker.LOG, "WARNING"):
            self.assertEqual(self.work(), 0)
        # After three songs without an answer, LRCLIB itself has the problem.
        self.assertEqual((len(self.asked), lyrics_worker.load_searches()), (3, {}))
        with self.assertNoLogs(lyrics_worker.LOG, "WARNING"):
            self.time += timedelta(hours=1)
            lyrics_worker.look_up(self.config)
        self.assertEqual(len(self.asked), 6)
        self.time += timedelta(hours=1)

        until = self.time + timedelta(minutes=30)
        self.problem = Unavailable("waiting", until.isoformat())
        lyrics_worker.publish(self.config)
        with self.assertLogs(lyrics_worker.LOG, "WARNING"):
            self.assertEqual(lyrics_worker.look_up(self.config), 30 * 60)

    def test_a_song_without_an_answer_does_not_hold_up_the_others(self):
        first, second = self.song(1), self.song(2)
        self.known |= {("Song 1", "Artist", "Album"): SYNCED, ("Song 2", "Artist", "Album"): PLAIN}
        for problem in (Unavailable("unreachable"), IndexError("a surprise")):
            with self.subTest(problem=problem):
                second.with_suffix(".txt").unlink(missing_ok=True)
                lyrics_worker.unanswered.clear()

                def ask(title, *names):
                    if title == "Song 1":
                        self.asked.append(title)
                        raise problem
                    return self.find(title, *names)
                with patch.object(lyrics_worker.lrclib, "find", side_effect=ask), self.assertLogs(lyrics_worker.LOG, "WARNING"):
                    self.assertEqual((self.work(), self.found(second)[0]), (1, PLAIN))
                    self.asked.clear()
                    self.assertEqual((self.work(), self.asked), (0, []))
                    self.time += timedelta(hours=1)
                    self.work()
                self.assertEqual(self.asked, ["Song 1"])
                self.time += timedelta(hours=1)
        self.work()
        self.assertEqual(self.found(first)[0], SYNCED)

    def test_removed_or_chosen_lyrics_are_final(self):
        first, second = self.song(1), self.song(2)
        self.edit(1, lyrics="")
        self.edit(2, lyrics=PLAIN)
        second.with_suffix(".txt").unlink()
        self.known |= {("Song 1", "Artist", "Album"): SYNCED, ("Song 2", "Artist", "Album"): SYNCED}
        self.work()
        self.assertEqual((self.found(first), self.found(second), self.asked), ((None, None), (None, None), []))

    def test_very_long_songs_and_songs_without_names_are_left_out(self):
        self.song(1)
        self.song(2, playlist=False, artist="")
        self.keep(songs="all")
        self.length = 3601.0
        self.work()
        self.assertEqual(self.asked, [])


class PlaceTests(WorkerCase):
    def test_into_the_file(self):
        self.keep("inside_only")
        song = self.song(1)
        before = song_edit_worker.sound(song)
        self.known["Song 1", "Artist", "Album"] = SYNCED
        self.assertEqual((self.work(), self.found(song), self.item(1, "lyrics")), (1, (None, SYNCED), SYNCED))
        self.assertEqual((song_edit_worker.sound(song), self.remembered(1)), (before, {}))
        self.assertEqual((self.work(), len(self.asked)), (0, 1))

    def test_both_places_are_filled_from_each_other(self):
        self.keep("both", look_up=False)
        beside, inside, neither = self.song(1), self.song(2), self.song(3)
        beside.with_suffix(".lrc").write_text(SYNCED)
        self.embed(inside, PLAIN)
        self.assertEqual(self.work(), 2)
        self.assertEqual([self.found(song) for song in (beside, inside, neither)], [(SYNCED, SYNCED), (PLAIN, PLAIN), (None, None)])
        self.assertEqual(self.asked, [])

    def test_lyrics_that_are_there_are_never_replaced(self):
        self.keep("both")
        song = self.song(1)
        self.embed(song, PLAIN)
        self.known["Song 1", "Artist", "Album"] = SYNCED
        self.work()
        self.assertEqual(self.found(song), (SYNCED, PLAIN))

    def test_the_usual_choice_does_not_touch_lyrics_inside_a_file(self):
        song = self.song(1)
        self.embed(song, PLAIN)
        before = song.read_bytes()
        self.work()
        self.assertEqual((self.found(song), song.read_bytes()), ((None, PLAIN), before))

    def test_lyrics_that_a_download_brought(self):
        self.keep("beside_only")
        song = self.song(1, track_id=FIRST)
        state_store._write_json(lyrics.downloads_file(), {FIRST: {"text": PLAIN, "at": NOW.isoformat()}})
        self.assertEqual((self.work(), self.found(song), lyrics.from_download(FIRST)), (1, (PLAIN, None), None))

    def test_better_ones_from_lrclib_go_first(self):
        self.keep("beside_only")
        song = self.song(1, track_id=FIRST)
        state_store._write_json(lyrics.downloads_file(), {FIRST: {"text": PLAIN, "at": NOW.isoformat()}})
        self.known["Song 1", "Artist", "Album"] = SYNCED
        self.work()
        self.assertEqual((self.found(song)[0], lyrics.from_download(FIRST)), (SYNCED, None))

    def test_synced_lyrics_of_a_download_go_before_plain_ones(self):
        self.keep("beside_only")
        song = self.song(1, track_id=FIRST)
        state_store._write_json(lyrics.downloads_file(), {FIRST: {"text": SYNCED, "at": NOW.isoformat()}})
        self.known["Song 1", "Artist", "Album"] = PLAIN
        self.work()
        self.assertEqual((self.found(song)[0], self.asked), (SYNCED, []))

    def test_an_empty_tag_is_filled_once(self):
        for number, keep in enumerate(("inside_only", "both"), 1):
            with self.subTest(keep=keep):
                self.keep(keep)
                song = self.song(number)
                audio = FLAC(song)
                audio["LYRICS"] = [" "]
                audio.save()
                self.known[f"Song {number}", "Artist", "Album"] = SYNCED
                self.work()
                self.assertEqual(self.found(song)[1], SYNCED)
                self.asked.clear()
                self.assertEqual((self.work(), self.asked), (0, []))

    def test_lyrics_that_cannot_be_read_or_belong_to_two_songs_are_not_copied(self):
        self.keep("both")
        odd, shared = self.song(1), self.song(2)
        odd.with_suffix(".lrc").write_bytes("[00:01.00] Žemė".encode("cp1257"))
        shared.with_suffix(".lrc").write_text(SYNCED)
        shared.with_suffix(".mp3").write_bytes(b"another song")
        self.assertEqual((self.work(), self.found(odd)[1], self.found(shared)[1]), (0, None, None))
        with patch.object(lyrics_worker, "save_lyrics") as save:
            self.assertEqual((self.work(), lyrics_worker.found), (0, {}))
        save.assert_not_called()

    def test_synced_lyrics_for_the_file_when_there_are_only_plain_ones_beside_it(self):
        self.keep("both", plain=False)
        song = self.song(1)
        song.with_suffix(".txt").write_text(PLAIN)
        self.known["Song 1", "Artist", "Album"] = SYNCED
        self.assertEqual((self.work(), self.found(song)), (1, (PLAIN, SYNCED)))

    def test_a_song_that_is_about_to_be_deleted_is_left_alone(self):
        self.keep("both", songs="all")
        song = self.song(1, playlist=False)
        self.known["Song 1", "Artist", "Album"] = SYNCED
        lyrics_worker.publish(self.config)
        lyrics_worker.look_up(self.config)
        song_deletion.request_deletion(1, state_store.load_library_songs()[1], permanent=True)
        self.assertEqual((lyrics_worker.save_found(self.config), self.found(song), lyrics_worker.found), (0, (None, None), {}))

    def test_a_format_without_metadata(self):
        song = self.song(1)
        self.known["Song 1", "Artist", "Album"] = SYNCED
        lyrics_worker.publish(self.config)
        report = state_store.load_track_file_report()
        del report[str(song)]["metadata"]
        state_store.save_track_file_report(report)
        with patch.object(lyrics_worker.lyrics, "read_length", return_value=200.0):
            lyrics_worker.look_up(self.config)
        self.assertEqual((lyrics_worker.save_found(self.config), self.found(song)[0]), (1, SYNCED))

    def test_a_song_that_changed_meanwhile_keeps_its_state(self):
        changes = (lambda song, _: song.with_suffix(".txt").write_text("Mine"), lambda _, number: self.edit(number, lyrics=""), lambda song, _: song.unlink())
        for number, change in enumerate(changes, 1):
            with self.subTest(number=number):
                song = self.song(number)
                self.known[f"Song {number}", "Artist", "Album"] = SYNCED
                lyrics_worker.publish(self.config)
                lyrics_worker.look_up(self.config)
                self.assertEqual(list(lyrics_worker.found), [number])
                change(song, number)
                self.assertEqual((lyrics_worker.save_found(self.config), song.with_suffix(".lrc").exists(), lyrics_worker.found), (0, False, {}))

    def test_a_file_in_review_is_changed_later(self):
        self.keep("both")
        song = self.song(1)
        self.known["Song 1", "Artist", "Album"] = SYNCED
        with patch.object(lyrics_worker, "reason_to_wait", return_value="review"):
            self.assertEqual((self.work(), self.found(song)), (0, (None, None)))
        self.assertEqual((lyrics_worker.save_found(self.config), self.found(song)), (1, (SYNCED, SYNCED)))

    def test_a_problem_with_one_file_does_not_stop_the_others(self):
        first, second = self.song(1), self.song(2)
        self.known |= {("Song 1", "Artist", "Album"): SYNCED, ("Song 2", "Artist", "Album"): SYNCED}
        write = lyrics.write_beside

        def fails(song, text):
            if song == first:
                raise PermissionError("read-only")
            return write(song, text)
        with patch.object(lyrics_worker.lyrics, "write_beside", side_effect=fails), self.assertLogs(lyrics_worker.LOG, "WARNING"):
            self.assertEqual(self.work(), 1)
        self.assertEqual((self.found(first)[0], self.found(second)[0]), (None, SYNCED))
        self.asked.clear()
        self.work()
        self.assertEqual(self.asked, [])

    def test_a_library_that_is_not_mounted_is_left_alone(self):
        self.song(1)
        self.known["Song 1", "Artist", "Album"] = SYNCED
        lyrics_worker.publish(self.config)
        lyrics_worker.look_up(self.config)
        with patch.object(lyrics_worker, "library_is_there", return_value=False):
            self.assertEqual((lyrics_worker.save_found(self.config), len(lyrics_worker.found)), (0, 1))


class RunOnceTests(WorkerCase):
    def test_a_single_run_finishes_the_lyrics(self):
        song, other = self.song(1), self.song(2)
        self.known |= {("Song 1", "Artist", "Album"): SYNCED, ("Song 2", "Artist", "Album"): SYNCED}
        with self.assertLogs(lyrics_worker.LOG, "INFO") as log:
            lyrics_worker.run_once(self.config, dry_run=True)
        self.assertEqual((self.found(song), len([line for line in log.output if "Would save" in line])), ((None, None), 2))
        lyrics_worker.run_once(self.config)
        self.assertEqual((self.found(song)[0], self.found(other)[0]), (SYNCED, SYNCED))

    def test_a_run_by_hand_waits_for_the_monitor(self):
        song = self.song(1)
        self.known["Song 1", "Artist", "Album"] = SYNCED
        save, busy = lyrics_worker.save_found, [state_store.ReconciliationBusy("busy")] * 2
        with patch.object(lyrics_worker, "save_found", side_effect=lambda config: self.raise_or(busy, save, config)), patch.object(lyrics_worker.time, "sleep") as sleep:
            lyrics_worker.run_once(self.config)
        self.assertEqual((self.found(song)[0], sleep.call_count), (SYNCED, 2))

        song.with_suffix(".lrc").unlink()
        with patch.object(lyrics_worker, "save_found", side_effect=state_store.ReconciliationBusy("busy")), patch.object(lyrics_worker.time, "sleep"), \
                self.assertLogs(lyrics_worker.LOG, "WARNING"):
            lyrics_worker.run_once(self.config)

    @staticmethod
    def raise_or(problems, action, *args):
        if problems:
            raise problems.pop()
        return action(*args)

    def test_a_run_for_one_playlist(self):
        self.song(1)
        lyrics_worker.run_once(self.config, playlist="another")
        self.assertEqual(self.asked, [])
        lyrics_worker.run_once(self.config, playlist="road")
        self.assertTrue(self.asked)


if __name__ == "__main__":
    unittest.main()
