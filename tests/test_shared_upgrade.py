import json
import os
import sqlite3
import sys
import unittest
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from mutagen.flac import FLAC
from mutagen.id3 import ID3, TSRC, TXXX

from stub_downloader import SILENCE_FLAC


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import beets_query
import lossless_upgrades
import playlist_config
import replacement_apply
import song_source
import state_store
import status_api
import upgrade_review
from rejected_audio import content_digest


FIRST, SECOND, THIRD = "1" * 22, "2" * 22, "3" * 22
COLUMNS = ("id INTEGER PRIMARY KEY, path BLOB, title TEXT, artist TEXT, album TEXT, albumartist TEXT, format TEXT, "
           "length REAL, bitrate INTEGER, bitdepth INTEGER, samplerate INTEGER, channels INTEGER, mtime REAL, added REAL")


class SharedUpgradeTests(unittest.TestCase):
    """Two songs of a playlist use one library file, and a better copy waits for the first one."""

    suffix = ".mp3"

    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.state, self.media, self.exports, self.requests, self.trash = (
            root / name for name in ("state", "media", "exports", "requests", "trash"))
        for folder in (self.media, self.exports, self.requests):
            folder.mkdir()
        self.original = self.media / f"track{self.suffix}"
        self.write_original(SECOND, "OLD")
        yaml = root / "playlists.yaml"
        yaml.write_text("playlists: [{name: Example, playlist_id: example, m3u_name: example.m3u8}]")
        self.config = root / "settings.sqlite3"
        playlist_config.import_playlist_settings(yaml, self.config)
        self.database = root / "library.db"
        with closing(sqlite3.connect(self.database)) as db, db:
            db.execute(f"CREATE TABLE items ({COLUMNS})")
            db.execute("INSERT INTO items (id, path, title, artist, album, format) VALUES (7, ?, 'Track', 'Artist', 'Album', ?)",
                       (os.fsencode(self.original), "MP3" if self.suffix == ".mp3" else "FLAC"))
        self.enterContext(patch.object(state_store, "STATE_DIR", self.state / "playlists"))
        self.enterContext(patch.multiple(replacement_apply, MEDIA_DIR=self.media, PLAYLIST_DIR=self.exports))
        self.enterContext(patch.multiple(lossless_upgrades, STATE_ROOT=self.state, MEDIA_DIR=self.media, TRASH_DIR=self.trash))
        for module in (upgrade_review, status_api):
            self.enterContext(patch.object(module, "MEDIA_DIR", self.media))
        self.enterContext(patch.dict(os.environ, {
            "BEETLIST_BEETS_DB": str(self.database), "BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.requests),
            "BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader"}))
        self.first = self.track(FIRST, "Album", "NEW")
        self.second = self.track(SECOND, "Reds", "OLD")
        self.save_playlist(self.second, self.first, self.second)
        self.folder = self.state / "lossless-upgrades" / FIRST
        self.request = self.requests / f"approve-upgrade-{FIRST}.json"
        self.separate = self.media / f"track [{FIRST}].flac"

    def track(self, track_id, album, isrc, **values):
        return {"spotify_track_id": track_id, "title": "Track", "artists": ["Artist"], "album": album, "isrc": isrc,
                "duration_ms": 200000, **values}

    def write_original(self, track_id, isrc):
        tags = ID3()
        tags.add(TSRC(encoding=3, text=[isrc]))
        if track_id:
            tags.add(TXXX(encoding=3, desc="SPOTIFY_TRACK_ID", text=[track_id]))
        # An MPEG header is enough for mutagen to read the tags.
        self.original.write_bytes((b"\xff\xfb\x90\x64" + bytes(413)) * 20)
        tags.save(self.original)

    def save_playlist(self, *tracks, own=()):
        export = self.exports / "example.m3u8"
        export.write_text("#EXTM3U\n" + f"../media/{self.original.name}\n" * (len(tracks) + len(own)))
        state_store.save_playlist_state("example", {
            "tracks": list(tracks), "resolved": [{**track, "path": str(self.original)} for track in tracks],
            "local_tracks": [{"id": "own", "beets_id": 7, "path": str(self.original), "title": "track"} for _ in own],
            "m3u_path": str(export)})

    def stage(self, track=None, **record):
        track = track or self.first
        folder = self.state / "lossless-upgrades" / track["spotify_track_id"]
        folder.mkdir(parents=True)
        candidate = folder / "candidate.flac"
        candidate.write_bytes(SILENCE_FLAC)
        tags = FLAC(candidate)
        tags.update({"title": ["Track"], "artist": ["Artist"], "album": [track["album"]], "isrc": [track["isrc"]],
                     "spotify_track_id": [track["spotify_track_id"]]})
        tags.save()
        state_store._write_json(folder / "retry.json", {
            **lossless_upgrades.original_details(self.original), "spotify_track_id": track["spotify_track_id"],
            "current_path": str(self.original), "status": "staged", "candidate": candidate.name,
            "providers": [{"provider": "ext:tidal-web", "outcome": "downloaded"}], **record})
        return candidate

    def approve(self, scope=None, **options):
        return upgrade_review.approve_lossless_upgrade(self.config, FIRST, scope=scope, **options)

    def apply(self):
        with patch.object(lossless_upgrades, "indexed_lossy_paths", return_value={self.original}):
            return lossless_upgrades.apply_queued_upgrade(self.config)

    def retry_now(self):
        state_store._write_json(self.request, {**json.loads(self.request.read_text()), "apply_retry_at": None})

    def paths(self):
        return [Path(row["path"]).name for row in state_store.load_playlist_state("example")["resolved"]]

    def exported(self):
        return [Path(line).name for line in (self.exports / "example.m3u8").read_text().splitlines()[1:]]

    def items(self):
        with closing(sqlite3.connect(self.database)) as db:
            return [(number, Path(os.fsdecode(path)).name, kind) for number, path, kind in db.execute("SELECT id, path, format FROM items ORDER BY id")]

    def matched(self, track):
        """Match a song like the next check of the playlist does."""
        items = []
        with closing(sqlite3.connect(self.database)) as db:
            for path, title, artist, album in db.execute("SELECT path, title, artist, album FROM items"):
                extra = beets_query.read_extra_ids_from_file(os.fsdecode(path))
                items.append({"path": os.fsdecode(path), "title": title, "artist": artist, "albumartist": artist, "album": album, **extra})
        with patch.object(beets_query, "load_library_items", return_value=items):
            index = beets_query.build_library_index()
        found = beets_query.find_track(index, "Artist", "Track", track["album"], track["isrc"], track["spotify_track_id"])
        return [Path(row["path"]).name for row in found]

    def review(self):
        [row] = status_api.review_queue_response(self.config)[1]["tracks"]
        return row

    def test_the_review_shows_where_the_current_copy_came_from(self):
        self.stage()
        self.assertIsNone(self.review()["current_source"])
        self.assertIsNone(self.review()["new_source"])
        song_source.write_source(self.folder / "candidate.flac", "Qobuz")
        self.assertEqual(self.review()["new_source"]["name"], "Qobuz")
        source = {"name": "SoundCloud", "url": "https://soundcloud.com/artist/track"}
        state_store.save_track_file_report({str(self.original): {"library_path": self.original.name, "metadata": {"source": source}}})
        self.assertEqual(self.review()["current_source"], source)
        # A report from an earlier version has no sources, and a damaged one doesn't hide the review.
        for report in ({str(self.original): {"library_path": self.original.name, "metadata": None}}, {"x": 5}, []):
            state_store.save_track_file_report(report)
            self.assertIsNone(self.review()["current_source"])

    def test_the_new_file_can_serve_every_song(self):
        self.stage()
        self.assertTrue(self.approve("all"))
        self.assertTrue(self.apply())
        new = self.original.with_suffix(".flac")
        self.assertEqual((self.paths(), self.exported()), ([new.name] * 3, [new.name] * 3))
        self.assertEqual(self.items(), [(7, new.name, "FLAC")])
        [archived] = [path for path in self.trash.rglob("*") if path.suffix == self.original.suffix]
        self.assertTrue(archived.is_file())
        # Every song still finds the file by what the old one carried.
        self.assertEqual(beets_query.read_extra_ids_from_file(new), {"spotify_track_id": SECOND, "isrc": "OLD"})
        for track in (self.first, self.second):
            self.assertEqual(self.matched(track), [new.name])
        self.assertFalse(self.request.exists())
        self.assertEqual(json.loads((self.folder / "retry.json").read_text())["status"], "applied")

    def test_a_file_without_identity_takes_the_new_one(self):
        self.write_original(None, "OLD")
        self.stage()
        self.approve("all")
        self.assertTrue(self.apply())
        self.assertEqual(beets_query.read_extra_ids_from_file(self.original.with_suffix(".flac")), {"spotify_track_id": FIRST, "isrc": "OLD"})

    def test_an_interrupted_change_for_every_song_is_finished(self):
        self.stage()
        self.approve("all")
        actual = replacement_apply.save_playlists
        with patch.object(replacement_apply, "save_playlists", side_effect=OSError("interrupted")), self.assertLogs(lossless_upgrades.LOG, "ERROR"):
            self.assertFalse(self.apply())
        self.retry_now()

        def half(states, exports):
            actual({}, exports)
            raise OSError("interrupted")
        with patch.object(replacement_apply, "save_playlists", side_effect=half), self.assertLogs(lossless_upgrades.LOG, "ERROR"):
            self.assertFalse(self.apply())
        self.retry_now()
        self.assertTrue(self.apply())
        new = self.original.with_suffix(".flac").name
        self.assertEqual((self.paths(), self.exported(), self.items()), ([new] * 3, [new] * 3, [(7, new, "FLAC")]))
        self.assertEqual([path.name for path in self.media.iterdir()], [new])

    def test_only_one_song_can_get_the_new_file(self):
        self.stage()
        self.assertTrue(self.approve("one"))
        self.assertTrue(self.apply())
        old, new = self.original.name, self.separate.name
        self.assertEqual((self.paths(), self.exported()), ([old, new, old], [old, new, old]))
        self.assertEqual(self.items(), [(7, old, "MP3" if self.suffix == ".mp3" else "FLAC"), (8, new, "FLAC")])
        self.assertEqual((self.matched(self.first), self.matched(self.second)), ([new], [old]))
        self.assertFalse(self.trash.exists() and any(path.is_file() and path.suffix == self.original.suffix for path in self.trash.rglob("*")))
        # Nothing of the finished review may block a later search for this song.
        self.assertEqual([path.name for path in self.folder.iterdir()], ["retry.json"])
        self.assertEqual(json.loads((self.folder / "retry.json").read_text())["status"], "applied")
        [entry] = json.loads((state_store.STATE_DIR / ".audio-success-history.json").read_text())["entries"]
        self.assertEqual((entry["kind"], entry["track_id"], entry["providers"]), ("upgrade", FIRST, ["ext:tidal-web"]))

    def test_an_interrupted_change_for_one_song_is_finished(self):
        self.stage()
        self.approve("one")
        with patch.object(replacement_apply, "save_playlists", side_effect=OSError("interrupted")), self.assertLogs(lossless_upgrades.LOG, "ERROR"):
            self.assertFalse(self.apply())
        self.assertTrue(self.separate.exists())
        self.retry_now()
        self.assertTrue(self.apply())
        self.assertEqual(self.paths(), [self.original.name, self.separate.name, self.original.name])
        self.assertEqual(len(self.items()), 2)

    def test_a_shared_file_needs_a_choice(self):
        self.stage()
        for scope in (None, "some", 1):
            with self.subTest(scope), self.assertRaises(upgrade_review.ChoiceNeeded):
                self.approve(scope)
        self.assertFalse(self.approve(automatic=True))
        self.assertFalse(self.request.exists())

    def test_three_songs_on_one_file(self):
        self.save_playlist(self.first, self.second, self.track(THIRD, "Third", "OTHER"))
        self.stage()
        row = self.review()
        self.assertEqual((row["scopes"], len(row["shared_with"])), (["all"], 2))
        with self.assertRaises(upgrade_review.ChoiceNeeded):
            self.approve("one")
        self.assertTrue(self.approve("all"))
        self.assertTrue(self.apply())
        self.assertEqual(self.paths(), [self.original.with_suffix(".flac").name] * 3)

    def test_your_own_addition_follows_the_file(self):
        self.save_playlist(self.first, self.second, own=("own",))
        self.stage()
        # The addition is tied to the library entry, which can't belong to both files.
        self.assertEqual(self.review()["scopes"], ["all"])
        self.assertTrue(self.approve("all"))
        self.assertTrue(self.apply())
        saved = state_store.load_playlist_state("example")
        self.assertEqual({row["path"] for row in (*saved["resolved"], *saved["local_tracks"])}, {str(self.original.with_suffix(".flac"))})
        self.assertEqual(self.exported(), [self.original.with_suffix(".flac").name] * 3)

    def test_a_song_that_joins_after_the_approval_brings_the_question_back(self):
        self.save_playlist(self.first)
        self.stage(without_review=True)
        for automatic in (True, False):
            with self.subTest(automatic=automatic):
                self.save_playlist(self.first)
                self.assertTrue(self.approve(automatic=automatic))
                self.save_playlist(self.first, self.second)
                settings = lossless_upgrades.download_sources.load_settings(self.config)
                with patch.object(lossless_upgrades.download_sources, "load_settings",
                                  return_value=replace(settings, review_soulseek_upgrades=False)):
                    self.assertFalse(self.apply())
                self.assertFalse(self.request.exists())
                row = self.review()
                self.assertEqual((row["scopes"], row["waits_because"]), (["all", "one"], "another track uses your current copy too"))
        self.assertTrue(self.original.exists())

    def test_another_song_after_choosing_one_brings_the_question_back(self):
        self.stage()
        self.approve("one")
        self.save_playlist(self.first, self.second, self.track(THIRD, "Third", "OTHER"))
        self.assertFalse(self.apply())
        self.assertFalse(self.request.exists())
        self.assertEqual(self.review()["scopes"], ["all"])

    def test_the_question_goes_away_with_the_other_song(self):
        self.stage()
        self.approve("one")
        self.save_playlist(self.first)
        self.assertTrue(self.apply())
        self.assertEqual((self.paths(), len(self.items())), ([self.original.with_suffix(".flac").name], 1))

    def test_the_review_suggests_what_fits(self):
        self.stage()
        for changes, suggested in (({}, "all"), ({"title": "TRACK "}, "all"), ({"duration_ms": 202900}, "all"), ({"duration_ms": 204000}, "one"),
                                   ({"title": "Track (Live)"}, "one"), ({"artists": ["Other"]}, "one"), ({"duration_ms": None}, "one")):
            with self.subTest(changes):
                self.save_playlist(self.first, {**self.second, **changes})
                self.assertEqual(self.review()["suggested_scope"], suggested)
        self.save_playlist(self.first, self.second, self.track(THIRD, "Third", "OTHER", title="Else"))
        self.assertIsNone(self.review()["suggested_scope"])
        self.save_playlist(self.first)
        self.assertNotIn("scopes", self.review())

    def test_an_interrupted_change_is_finished_after_the_other_song_left(self):
        self.stage()
        self.approve("all")
        self.save_playlist(self.first)
        actual = replacement_apply.copy_audio

        def interrupted(source, destination, **options):
            actual(source, destination, **options)
            raise KeyboardInterrupt
        with patch.object(replacement_apply, "copy_audio", side_effect=interrupted), self.assertRaises(KeyboardInterrupt):
            self.apply()
        self.assertTrue(self.apply())
        new = self.original.with_suffix(".flac").name
        self.assertEqual((self.paths(), self.items()), ([new], [(7, new, "FLAC")]))

    def test_more_reviews_do_not_read_the_playlists_more_often(self):
        reads = []
        for count, track in enumerate((self.first, self.second), 1):
            self.stage(track)
            with patch.object(state_store, "_read_json", wraps=state_store._read_json) as read:
                self.assertEqual(len(status_api.review_queue_response(self.config)[1]["tracks"]), count)
            reads.append(sum(call.args[0].name == "example.json" for call in read.call_args_list))
        self.assertEqual(reads[0], reads[1])

    def test_a_second_review_of_the_same_file_ends(self):
        self.stage()
        self.stage(self.second)
        self.approve("all")
        self.assertTrue(self.apply())
        self.assertFalse((self.state / "lossless-upgrades" / SECOND / "candidate.flac").exists())
        self.assertEqual(status_api.review_queue_response(self.config)[1]["tracks"], [])


class SharedFlacUpgradeTests(SharedUpgradeTests):
    suffix = ".flac"

    def write_original(self, track_id, isrc):
        self.original.write_bytes(SILENCE_FLAC)
        tags = FLAC(self.original)
        tags.update({"title": ["Track"], "artist": ["Artist"], "isrc": [isrc], "comment": ["old audio"],
                     **({"spotify_track_id": [track_id]} if track_id else {})})
        tags.save()

    def test_keep_looking_marks_the_file_that_the_song_gets(self):
        import better_copies

        for scope, path in (("all", self.original), ("one", self.separate)):
            with self.subTest(scope):
                if not (self.folder / "candidate.flac").exists():
                    candidate = self.stage()
                self.assertTrue(self.approve(scope, keep_looking=True))
                self.assertEqual(better_copies.saved_marks(self.config)[FIRST], (path, content_digest(candidate)))
                self.request.unlink()


if __name__ == "__main__":
    unittest.main()
