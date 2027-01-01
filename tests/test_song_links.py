"""Links to the entries of a song on Spotify and MusicBrainz."""

import json
import os
import shutil
import subprocess
import unittest
from unittest.mock import patch

from mediafile import MediaFile
from mutagen import File as MutagenFile
from mutagen.flac import FLAC
from mutagen.id3 import ID3

from own_music_case import FIRST, SECOND, write_song
from song_edit_case import EditCase
from test_own_music_import import ImportCase

import own_music
import own_music_page
import own_music_prepare
import replacement_apply
import song_edit_page
import song_edit_worker
import song_links
import state_store
import status_api
import track_files
import track_ids


SPOTIFY, OTHER = "0VR6D8voTii804KGuO3nQR", "4cOdK2wGLETKBW3PvgPWqT"
RECORDING, EARLIER = "868917b2-5cd4-44d0-ac7d-7dec64c4775a", "11111111-2222-4333-8444-555555555555"
LINK = f"https://open.spotify.com/track/{SPOTIFY}"


class LinkRuleTests(unittest.TestCase):
    def test_only_entries_of_known_services_can_be_chosen(self):
        self.assertEqual(song_links.chosen([f"spotify:{SPOTIFY}", f"musicbrainz:{RECORDING}"]), {"spotify": SPOTIFY, "musicbrainz": RECORDING})
        self.assertEqual(song_links.chosen([]), {})
        for entries in (None, "spotify:x", [5], ["spotify:short"], [f"youtube:{SPOTIFY}"], [f"spotify:{SPOTIFY}/../x"], [f"musicbrainz:{SPOTIFY}"],
                        [f"spotify:{SPOTIFY}\n"], [f"spotify:{SPOTIFY}", f"spotify:{OTHER}"]):
            with self.subTest(entries=entries), self.assertRaises(ValueError):
                song_links.chosen(entries)

    def test_a_result_of_an_unknown_service_has_no_link(self):
        self.assertEqual((song_links.of_result(f"spotify:{SPOTIFY}"), song_links.of_result("other:1"), song_links.of_result(None)), ({"spotify": SPOTIFY}, {}, {}))


class LinkTagTests(EditCase):
    def test_links_are_kept_in_every_format(self):
        flac = write_song(self.root / "a.flac", title="A")
        files = [flac]
        for suffix in ("mp3", "m4a", "opus", "wav") if shutil.which("ffmpeg") else ():
            files.append(self.root / f"a.{suffix}")
            subprocess.run(["ffmpeg", "-v", "error", "-i", flac, files[-1]], check=True, timeout=20)
        for path in files:
            title = MediaFile(path).title
            song_links.write(path, {"spotify": SPOTIFY, "musicbrainz": RECORDING})
            self.assertEqual(song_links.read(path), {"spotify": SPOTIFY, "musicbrainz": RECORDING})
            self.assertEqual((track_ids.tag_values(MutagenFile(path).tags, song_links.TAG), MediaFile(path).mb_trackid, MediaFile(path).title), ([LINK], RECORDING, title), path.suffix)
        # Editors of ID3v2.3 tags join several values.
        tags = ID3()
        self.assertEqual(song_links.links_in(tags), {})
        tags.add(track_ids.TXXX(encoding=3, desc=song_links.TAG, text=[f"https://example.com/x/{LINK}/{LINK.replace(SPOTIFY, OTHER)}"]))
        self.assertEqual(song_links.links_in(tags), {"spotify": SPOTIFY})

    def test_the_ids_of_playlist_tracks_are_left_alone(self):
        path = write_song(self.root / "a.flac", title="A", spotify_track_id=FIRST)
        song_links.write(path, {"spotify": SPOTIFY})
        self.assertEqual(track_ids.read_ids(path)[0], [FIRST])

    def test_another_recording_has_another_place_on_its_release(self):
        path = write_song(self.root / "a.flac", title="A", musicbrainz_trackid=EARLIER, musicbrainz_releasetrackid=EARLIER)
        song_links.write(path, {"spotify": SPOTIFY})
        self.assertEqual((MediaFile(path).mb_trackid, MediaFile(path).mb_releasetrackid), (EARLIER, EARLIER))
        song_links.write(path, {"musicbrainz": RECORDING})
        self.assertEqual((MediaFile(path).mb_trackid, MediaFile(path).mb_releasetrackid), (RECORDING, None))


class EditLinkTests(EditCase):
    def setUp(self):
        super().setUp()
        self.song = self.library_song(1, "Artist/Song 1.flac", album="Album", mb_trackid=EARLIER)
        track_files.publish_track_files(self.config)

    def save(self, *links, songs=None, **options):
        code, answer = song_edit_page.save_edits(self.config, {"songs": songs or {"1": {}}, "links": list(links), **options})
        self.assertEqual(code, 200, answer)
        self.assertEqual(song_edit_worker.process_edits(self.config), 1)

    def links(self):
        return song_links.read(self.song)

    def test_a_chosen_result_is_saved_even_if_its_names_are_the_same(self):
        self.save(f"spotify:{SPOTIFY}")
        self.assertEqual((self.links(), self.remembered(1)["links"]), ({"spotify": SPOTIFY, "musicbrainz": EARLIER}, {"spotify": SPOTIFY}))
        self.assertEqual(self.tags(self.song, "title", "album"), ("Song 1", "Album"))

    def test_beets_learns_the_recording(self):
        self.save(f"musicbrainz:{RECORDING}", songs={"1": {"title": "New"}})
        self.assertEqual((self.item(1, "mb_trackid", "title"), self.links()), ((RECORDING, "New"), {"musicbrainz": RECORDING}))

    def test_the_links_stay_when_names_change_by_hand(self):
        self.save(f"spotify:{SPOTIFY}", f"musicbrainz:{RECORDING}")
        self.edit(1, title="By hand")
        self.assertEqual(self.links(), {"spotify": SPOTIFY, "musicbrainz": RECORDING})
        self.assertEqual(self.remembered(1)["links"], {"spotify": SPOTIFY, "musicbrainz": RECORDING})
        # Only the last change is taken back.
        self.edit(1, restore=True)
        self.assertEqual((self.links(), self.tags(self.song, "title")), ({"spotify": SPOTIFY, "musicbrainz": RECORDING}, "Song 1"))

    def test_restoring_takes_the_links_back_too(self):
        self.save(f"spotify:{SPOTIFY}")
        self.save(f"spotify:{OTHER}", f"musicbrainz:{RECORDING}", songs={"1": {"title": "New"}})
        self.assertEqual(self.links(), {"spotify": OTHER, "musicbrainz": RECORDING})
        self.edit(1, restore=True)
        self.assertEqual((self.links(), self.item(1, "mb_trackid", "title"), self.remembered(1)["links"]),
                         ({"spotify": SPOTIFY, "musicbrainz": EARLIER}, (EARLIER, "Song 1"), {"spotify": SPOTIFY}))

    def test_a_song_without_links_gets_rid_of_them_again(self):
        plain = self.library_song(2, "Artist/Song 2.flac")
        track_files.publish_track_files(self.config)
        self.assertEqual(song_edit_page.save_edits(self.config, {"songs": {"2": {}}, "links": [f"spotify:{SPOTIFY}", f"musicbrainz:{RECORDING}"]})[0], 200)
        song_edit_worker.process_edits(self.config)
        self.edit(2, restore=True)
        self.assertEqual((song_links.read(plain), "links" in self.remembered(2), song_links.TAG in FLAC(plain), self.item(2, "mb_trackid")), ({}, False, False, ""))

    def test_a_better_copy_gets_the_links(self):
        self.save(f"spotify:{SPOTIFY}", f"musicbrainz:{RECORDING}")
        write_song(self.song, title="Song 1", artist="Artist", musicbrainz_trackid=EARLIER)
        with replacement_apply.open_library() as db:
            replacement_apply.start_over(db, 1)
        song_edit_worker.process_edits(self.config)
        self.assertEqual((self.links(), self.item(1, "mb_trackid")), ({"spotify": SPOTIFY, "musicbrainz": RECORDING}, RECORDING))

    def test_a_spotify_link_leaves_the_recording_alone(self):
        later = "22222222-2222-4333-8444-555555555555"
        self.save(f"musicbrainz:{RECORDING}")
        # Another program corrects the file, and beets knows an ID that the file doesn't have.
        audio = MediaFile(self.song)
        audio.mb_trackid, audio.mb_releasetrackid = later, later
        audio.save()
        self.save(f"spotify:{SPOTIFY}")
        self.assertEqual((MediaFile(self.song).mb_trackid, MediaFile(self.song).mb_releasetrackid, self.item(1, "mb_trackid")), (later, later, RECORDING))
        self.edit(1, restore=True)
        self.assertEqual((MediaFile(self.song).mb_trackid, self.item(1, "mb_trackid"), self.links()), (later, RECORDING, {"musicbrainz": later}))

    def test_restoring_a_spotify_link_keeps_a_recording_that_came_later(self):
        plain = self.library_song(2, "Artist/Song 2.flac")
        track_files.publish_track_files(self.config)
        self.assertEqual(song_edit_page.save_edits(self.config, {"songs": {"2": {}}, "links": [f"spotify:{SPOTIFY}"]})[0], 200)
        song_edit_worker.process_edits(self.config)
        audio = MediaFile(plain)
        audio.mb_trackid = RECORDING
        audio.save()
        self.edit(2, restore=True)
        self.assertEqual(song_links.read(plain), {"musicbrainz": RECORDING})

    def test_a_better_copy_without_a_recording_leaves_what_beets_knows(self):
        self.save(f"spotify:{SPOTIFY}")
        write_song(self.song, title="Song 1", artist="Artist")
        with replacement_apply.open_library() as db:
            replacement_apply.start_over(db, 1)
        song_edit_worker.process_edits(self.config)
        self.assertEqual((self.links(), self.item(1, "mb_trackid")), ({"spotify": SPOTIFY}, EARLIER))

    def test_choosing_the_same_result_again_keeps_the_way_back(self):
        self.save(f"spotify:{SPOTIFY}", songs={"1": {"title": "Wrong"}})
        self.save(f"spotify:{SPOTIFY}")
        self.assertTrue(state_store.load_library_songs()[1]["restorable"])
        self.edit(1, restore=True)
        self.assertEqual((self.links(), self.tags(self.song, "title")), ({"musicbrainz": EARLIER}, "Song 1"))

    def test_restoring_another_change_does_not_forget_a_link_that_the_file_had(self):
        self.edit(1, title="Typo")
        self.save(f"musicbrainz:{EARLIER}", songs={"1": {"album": "Album"}})
        self.edit(1, restore=True)
        remembered = self.remembered(1)
        self.assertEqual((self.tags(self.song, "title"), remembered["links"], remembered["tags"]), ("Song 1", {"musicbrainz": EARLIER}, {"album": "Album"}))
        # What the earlier change itself set is taken back, also if it was chosen once more.
        self.save(f"spotify:{SPOTIFY}", songs={"1": {"title": "Wrong"}})
        self.save(f"spotify:{SPOTIFY}", songs={"1": {"title": "Wrong"}})
        self.edit(1, restore=True)
        remembered = self.remembered(1)
        self.assertEqual((self.links(), remembered["links"], remembered["tags"]), ({"musicbrainz": EARLIER}, {"musicbrainz": EARLIER}, {"album": "Album"}))

    def test_a_restart_in_the_middle_goes_on(self):
        with patch.object(song_edit_worker, "update_library", side_effect=OSError):
            song_edit_page.save_edits(self.config, {"songs": {"1": {}}, "links": [f"musicbrainz:{RECORDING}"]})
            song_edit_worker.process_edits(self.config)
        self.assertEqual(song_edit_worker.process_edits(self.config), 1)
        self.assertEqual((self.links(), self.item(1, "mb_trackid")), ({"musicbrainz": RECORDING}, RECORDING))
        self.edit(1, restore=True)
        self.assertEqual(self.links(), {"musicbrainz": EARLIER})

    def test_what_is_refused(self):
        self.library_song(2, "Artist/Song 2.flac")
        for body in ({"songs": {"1": {}, "2": {}}, "links": [f"spotify:{SPOTIFY}"]}, {"songs": {"1": {}}, "links": ["spotify:x"]}, {"songs": {"1": {}}, "links": "x"},
                     {"songs": {"1": {}}, "links": [f"spotify:{SPOTIFY}"], "restore": True}, {"songs": {"1": {}}, "links": []}, {"songs": {"1": {}}}):
            with self.subTest(body=body):
                self.assertEqual(song_edit_page.save_edits(self.config, body)[0], 400)

    def test_a_damaged_request_is_ignored(self):
        self.ask(1, title="New")
        file = song_edit_worker.request_file(1)
        request = json.loads(file.read_text())
        for links in ({"spotify": "x"}, ["spotify"], {"other": SPOTIFY}, "x"):
            file.write_text(json.dumps({**request, "links": links}))
            self.assertEqual(song_edit_worker.saved_requests(), {})


class ShownLinkTests(EditCase):
    def shown(self, name="Artist/Song 1.flac"):
        # Two changes within one tick of the clock would look like none.
        self.ticks = getattr(self, "ticks", 0) + 1
        os.utime(self.media / name, (self.ticks, self.ticks))
        track_files.publish_track_files(self.config)
        code, data = status_api.track_file_details_response(name)
        self.assertEqual(code, 200)
        return [(link["name"], link["url"].rsplit("/", 1)[-1], link["album"], link["chosen"]) for link in data["links"]]

    def test_file_details_have_every_known_entry(self):
        song = self.library_song(1, "Artist/Song 1.flac", mb_trackid=RECORDING)
        self.assertEqual(self.shown(), [("MusicBrainz", RECORDING, "", False)])
        self.saved(tracks=[(FIRST, "Song 1"), (SECOND, "Song 1")], files={FIRST: song, SECOND: song})
        track_ids.write_track_ids(song, [FIRST, OTHER])
        song_links.write(song, {"spotify": SPOTIFY})
        self.assertEqual(self.shown(), [("Spotify", FIRST, "Album", False), ("Spotify", SECOND, "Album", False), ("Spotify", OTHER, "", False),
                                        ("Spotify", SPOTIFY, "", True), ("MusicBrainz", RECORDING, "", False)])

    def test_an_entry_is_listed_once(self):
        song = self.library_song(1, "Artist/Song 1.flac")
        self.saved(tracks=[(SPOTIFY, "Song 1")], files={SPOTIFY: song})
        song_links.write(song, {"spotify": SPOTIFY})
        self.assertEqual(self.shown(), [("Spotify", SPOTIFY, "Album", False)])

    def test_tags_from_elsewhere_make_no_links(self):
        song = self.library_song(1, "Artist/Song 1.flac", mb_trackid="javascript:alert(1)")
        audio = FLAC(song)
        audio[song_links.TAG], audio["SPOTIFY_TRACK_ID"] = ["javascript:alert(1)", "https://example.com/track/" + SPOTIFY], ["../x"]
        audio.save()
        self.assertEqual(self.shown(), [])

    def test_details_from_an_earlier_version_show_what_they_know(self):
        song = self.library_song(1, "Artist/Song 1.flac", mb_trackid=RECORDING)
        self.saved(tracks=[(FIRST, "Song 1")], files={FIRST: song})
        track_files.publish_track_files(self.config)
        report = state_store.load_track_file_report()
        for details in report.values():
            del details["metadata"]["links"]
        state_store.save_track_file_report(report)
        code, data = status_api.track_file_details_response("Artist/Song 1.flac")
        self.assertEqual([link["name"] for link in data["links"]], ["Spotify", "MusicBrainz"])
        # The next report reads them again.
        track_files.publish_track_files(self.config)
        self.assertEqual({"tracks", "chosen"}, set(next(iter(state_store.load_track_file_report().values()))["metadata"]["links"]))

    def test_a_damaged_report_shows_what_is_left(self):
        for links in ({"tracks": None}, {"tracks": [5], "chosen": {"spotify": 5}}, {"chosen": ["x"]}, {"chosen": {"other": SPOTIFY}}, "x"):
            with self.subTest(links=links):
                self.assertEqual([link["name"] for link in song_links.shown({"links": links, "tags": {"mb_trackid": RECORDING}}, {FIRST: {"album": 5}})], ["Spotify", "MusicBrainz"])

    def test_a_changed_file_goes_before_details_that_only_lack_something(self):
        for number in (1, 2, 3):
            self.library_song(number, f"Artist/Song {number}.flac")
        track_files.publish_track_files(self.config)
        report = state_store.load_track_file_report()
        for details in report.values():
            del details["metadata"]["links"]
        state_store.save_track_file_report(report)
        os.utime(self.media / "Artist/Song 3.flac", (5, 5))
        with patch.object(track_files, "LIBRARY_READ_SECONDS", 0):
            track_files.publish_track_files(self.config)
        found = {details["library_path"]: details.get("metadata") for details in state_store.load_track_file_report().values()}
        self.assertTrue(all(found.values()))
        self.assertIn("links", found["Artist/Song 3.flac"])

    def test_a_damaged_playlist_only_takes_its_links_away(self):
        self.library_song(1, "Artist/Song 1.flac", mb_trackid=RECORDING)
        track_files.publish_track_files(self.config)
        (state_store.STATE_DIR / "road.json").write_text("{")
        code, data = status_api.track_file_details_response("Artist/Song 1.flac")
        self.assertEqual((code, [link["name"] for link in data["links"]]), (200, ["MusicBrainz"]))


class ImportLinkTests(ImportCase):
    def test_a_result_chosen_before_the_import_stays_with_the_song(self):
        write_song(self.inbox / "Mine.flac", title="Mine", artist="Me")
        [record] = self.scan()
        number = record["songs"][0]["id"]
        request = own_music_page.checked_request(self.config, record, {"action": "tags", "songs": {str(number): {"title": "Better"}}, "links": {str(number): [f"spotify:{SPOTIFY}"]}})
        own_music_prepare.handle(record, request)
        own_music_prepare.handle(own_music.load_import(record["key"]), own_music_page.checked_request(
            self.config, record, {"action": "tags", "songs": {str(number): {}}, "links": {str(number): [f"musicbrainz:{RECORDING}"]}}))
        record = self.carry_out(self.ready_import())
        [(item, value)] = self.rows("SELECT entity_id, value FROM item_attributes WHERE key = 'beetlist_edits'")
        self.assertEqual((song_links.read(self.path_of(item)), json.loads(value)), ({"spotify": SPOTIFY, "musicbrainz": RECORDING}, {"links": {"spotify": SPOTIFY, "musicbrainz": RECORDING}}))
        self.assertFalse(state_store.load_library_songs()[item].get("restorable"))

    def test_invalid_links_are_refused(self):
        write_song(self.inbox / "Mine.flac", title="Mine", artist="Me")
        [record] = self.scan()
        number = str(record["songs"][0]["id"])
        for links in ({number: ["spotify:x"]}, {"99": [f"spotify:{SPOTIFY}"]}, [], "x"):
            with self.subTest(links=links), self.assertRaises(ValueError):
                own_music_page.checked_request(self.config, record, {"action": "tags", "songs": {number: {"title": "B"}}, "links": links})


if __name__ == "__main__":
    unittest.main()
