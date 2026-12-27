import importlib
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from stub_downloader import SILENCE_FLAC


APP_DIR = Path(__file__).resolve().parents[1] / "app"
PLAYLIST_ID = "fixture-playlist"


class StatusApiTests(unittest.TestCase):
    def setUp(self):
        stack = ExitStack()
        self.addCleanup(stack.close)
        root = Path(stack.enter_context(TemporaryDirectory()))
        stack.enter_context(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.api = importlib.import_module("status_api")
        self.state = importlib.import_module("state_store")
        stack.enter_context(patch.object(self.state, "STATE_DIR", root / "state" / "playlists"))
        self.config = root / "playlists.yaml"
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist}]")

    def get_playlist(self):
        code, result = self.api.status_response(self.config)
        self.assertEqual(code, 200)
        return result["playlists"][0]

    def test_playlist_status_reports_download_requests_only_while_sync_is_enabled(self):
        with patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.config.parent),
                                       "BEETLIST_LIBRARY_ONLY": "0"}):
            self.assertFalse(self.get_playlist()["missing_download_queued"])
            marker = self.config.parent / f"download-{PLAYLIST_ID}"
            marker.touch()
            self.assertTrue(self.get_playlist()["missing_download_queued"])
            marker.rename(marker.with_name(marker.name + ".running"))
            self.assertTrue(self.get_playlist()["missing_download_queued"])
            for mode in ("library_only: true", "enabled: false"):
                self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist, " + mode + "}]")
                self.assertFalse(self.get_playlist()["missing_download_queued"])

    def test_audio_queue_reads_saved_waits_manual_markers_and_active_work(self):
        queue = importlib.import_module("audio_queue")
        replacements = importlib.import_module("track_replacements")
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist}, "
                               "{name: Other, playlist_id: other, library_only: true}]")
        missing = {"spotify_track_id": "missing", "title": "Missing song"}
        original = Path("/private/incorrect.flac")
        wrong = {"spotify_track_id": "A" * 22, "title": "Wrong song", "path": str(original)}
        retry = "2099-01-01T00:00:00+00:00"
        self.state.save_playlist_state(PLAYLIST_ID, {
            "missing": [missing, missing], "resolved": [wrong],
            "failures": {"missing": {"next_retry_after": retry, "last_error": "private provider output"}},
        })
        self.state.save_playlist_state("other", {"missing": [missing], "resolved": [wrong]})
        directory = self.config.parent
        request = directory / f"replacement-{replacements.library_copy_id(original)}.json"
        request.write_text(json.dumps({"track_id": wrong["spotify_track_id"], "status": "staged", "review_file": "/private"}))
        with patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(directory)}):
            code, result = queue.audio_queue_response(self.config)
            self.assertEqual(code, 200)
            wait, paused, staged = result["tracks"]
            self.assertEqual((wait["status"], wait["retry_at"]), ("retry_wait", retry))
            self.assertEqual(paused["status"], "requires_sync")
            self.assertEqual((staged["status"], staged["playlists"]), ("staged", ["Fixture", "Other"]))
            self.assertEqual(staged["playlist_refs"], [
                {"id": PLAYLIST_ID, "name": "Fixture"}, {"id": "other", "name": "Other"},
            ])
            self.assertNotIn("review_file", staged)
            self.assertNotIn("last_error", wait)
            self.assertIsNone(result["upgrades_checked_at"])
            (directory / f"download-{PLAYLIST_ID}").touch()
            with self.state.reconciliation_lock(), self.state.active_audio("missing", missing):
                response = queue.audio_queue_response(self.config)[1]
                self.assertEqual(response["active"]["title"], "Missing song")
                self.assertEqual(response["tracks"][0]["status"], "queued")
            self.assertIsNone(queue.audio_queue_response(self.config)[1]["active"])
            for status in ("failed", "stale"):
                request.write_text(json.dumps({"track_id": wrong["spotify_track_id"], "status": status}))
                failure = queue.audio_queue_response(self.config)[1]["tracks"][-1]
                self.assertEqual(failure["status"], "failed")
                self.assertEqual(failure["retry_playlist_id"], PLAYLIST_ID)
            request.write_text(json.dumps({"track_id": wrong["spotify_track_id"], "status": "approved",
                                           "apply_retry_at": retry, "apply_error": "index_missing"}))
            replacement = queue.audio_queue_response(self.config)[1]["tracks"][-1]
            self.assertEqual(replacement["status"], "apply_wait")
            self.assertEqual(replacement["apply_error"], "index_missing")
            self.assertEqual(replacement["retry_playlist_id"], PLAYLIST_ID)
            self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist, library_only: true}]")
            paused_replacement = queue.audio_queue_response(self.config)[1]["tracks"][-1]
            self.assertTrue(paused_replacement["waits_for_sync"])
            self.assertEqual(paused_replacement["apply_error"], "index_missing")
            self.assertNotIn("retry_playlist_id", paused_replacement)

    def test_shared_fallback_approval_waits_only_when_no_missing_playlist_can_import(self):
        queue = importlib.import_module("audio_queue")
        track_id = "A" * 22
        track = {"spotify_track_id": track_id, "title": "Shared recording"}
        retry = "2099-01-01T00:00:00+00:00"
        decision = {"decision": "approve", "sha256": "digest", "retry_at": retry, "apply_error": "library_import"}
        self.state.save_playlist_state(PLAYLIST_ID, {"missing": [track]})
        self.state.save_playlist_state("other", {"missing": [track]})
        with (
            patch.object(queue, "review_candidate", return_value=self.config.parent / "candidate.opus"),
            patch.object(queue, "review_record", return_value={"sha256": "digest"}),
            patch.object(queue, "decision_for", return_value=decision),
        ):
            for mode in ("", ", library_only: true", ", enabled: false"):
                with self.subTest(other_playlist=mode or "sync enabled"):
                    self.config.write_text(
                        "playlists: [{name: Fixture, playlist_id: fixture-playlist, library_only: true}, "
                        f"{{name: Other, playlist_id: other{mode}}}]"
                    )
                    code, response = queue.audio_queue_response(self.config)
                    self.assertEqual(code, 200)
                    self.assertEqual(len(response["tracks"]), 2)
                    for row in response["tracks"]:
                        self.assertEqual(row.get("waits_for_sync", False), bool(mode))
                        self.assertEqual(row["apply_error"], "library_import")
                        self.assertEqual(row["retry_at"], retry)

    def soulseek_rows(self, **saved):
        queue = importlib.import_module("audio_queue")
        soulseek = importlib.import_module("soulseek_queue")
        state = Path(self.enterContext(TemporaryDirectory()))
        rows = [{"track_id": digit * 22, "copy_id": digit * 64, "title": digit, "artists": [], "kind": "upgrade", "playlists": ["P"],
                 "playlist_refs": [{"id": "p", "name": "P"}], "status": status, "retry_at": None}
                for digit, status in (("1", "retry_wait"), ("2", "next_pass"), ("3", "staged"))]
        config = state / "playlists.yaml"
        config.write_text("playlists: []")
        with patch.object(queue.state_store, "STATE_DIR", state), patch.dict(os.environ, {"BEETLIST_SNAPSHOT_REQUEST_DIR": ""}):
            (state / ".audio-upgrade-queue.json").write_text(json.dumps({"tracks": rows}))
            soulseek.save({**soulseek.load(), **saved})
            code, response = queue.audio_queue_response(config)
        self.assertEqual(code, 200)
        return {row["track_id"][0]: row.get("soulseek") for row in response["tracks"]}, json.dumps(response)

    def test_upgrades_show_their_soulseek_progress(self):
        def target(digit):
            return {"track_id": digit * 22, "copy_id": digit * 64}

        job = {**target("1"), "phase": "downloading", "bytes": 50, "pick": {"size": 100}}
        for changes, shown in (
            ({}, {"phase": "downloading", "percent": 50}), ({"bytes": 0}, {"phase": "downloading", "percent": None}),
            ({"phase": "arrived", "bytes": 100}, {"phase": "downloading", "percent": 100}),
            ({"phase": "searching", "bytes": None, "pick": None}, {"phase": "searching", "percent": None}),
            ({"phase": "reporting"}, None), ({"copy_id": "f" * 64}, None),
        ):
            with self.subTest(changes=changes):
                rows, _ = self.soulseek_rows(job={**job, **changes}, queue=[target("2"), target("3")])
                self.assertEqual(rows, {"1": shown, "2": {"phase": "queued", "percent": None}, "3": None})

    def test_soulseek_state_does_not_expose_peers(self):
        job = {"track_id": "1" * 22, "copy_id": "1" * 64, "phase": "downloading", "bytes": 1, "folder": "attempt-secret",
               "pick": {"size": 2, "username": "peer-name", "filename": "Music/file.flac"}, "picks": [{"username": "peer-two"}]}
        rows, text = self.soulseek_rows(job=job)
        self.assertEqual(rows["1"], {"phase": "downloading", "percent": 50})
        self.assertNotRegex(text, "peer-|file.flac|attempt-")

    def test_audio_queue_reads_approval_retry_from_a_legacy_upgrade_report(self):
        queue = importlib.import_module("audio_queue")
        track_id = "A" * 22
        retry = "2099-01-01T00:00:00+00:00"
        self.state._write_json(self.state.STATE_DIR / ".audio-upgrade-queue.json", {"tracks": [{
            "track_id": track_id, "kind": "upgrade", "status": "staged", "playlists": ["Fixture"],
        }]})
        with patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.config.parent)}):
            approval = self.config.parent / f"approve-upgrade-{track_id}.json"
            self.state._write_json(approval, {"track_id": track_id, "apply_retry_at": retry, "original_path": "/private"})
            code, result = queue.audio_queue_response(self.config)
            self.assertEqual(code, 200)
            [track] = result["tracks"]
            self.assertEqual((track["status"], track["retry_at"], track["playlists"]), ("apply_wait", retry, ["Fixture"]))
            self.assertEqual(track["apply_error"], "unknown")
            self.assertNotIn("original_path", track)
            self.state._write_json(approval, {"track_id": track_id})
            [track] = queue.audio_queue_response(self.config)[1]["tracks"]
            self.assertEqual((track["status"], track["retry_at"]), ("approved", None))

    def test_track_browser_keeps_playlist_order_duplicates_and_saved_outcomes(self):
        missing = {"spotify_track_id": "missing", "title": "Missing song"}
        resolved = {"spotify_track_id": "shared", "title": "Resolved song", "artists": ["Artist"]}
        self.state.save_playlist_state(PLAYLIST_ID, {
            "tracks": [missing, *[resolved] * 51],
            "missing": [missing],
            "resolved": [{**resolved, "path": "/private/media.flac"}],
        })
        code, first = self.api.tracks_response(self.config, PLAYLIST_ID)
        self.assertEqual(code, 200)
        self.assertEqual(first["total"], 52)
        self.assertEqual(first["tracks"][0]["status"], "missing")
        self.assertEqual(first["tracks"][1]["status"], "resolved")
        self.assertNotIn("path", first["tracks"][1])
        self.assertEqual(len(first["tracks"]), first["page_size"])
        code, second = self.api.tracks_response(self.config, PLAYLIST_ID, offset="50")
        self.assertEqual(code, 200)
        self.assertEqual([row["position"] for row in second["tracks"]], [51, 52])
        for limit in (10, 20, 50, 100):
            code, page = self.api.tracks_response(self.config, PLAYLIST_ID, offset="10", limit=str(limit))
            self.assertEqual(code, 200)
            self.assertEqual(page["page_size"], limit)
            self.assertEqual(len(page["tracks"]), min(limit, 42))
            self.assertEqual(page["tracks"][0]["position"], 11)
        self.assertEqual(self.api.tracks_response(self.config, limit="1000")[0], 400)

    def test_track_search_matches_album_and_artist_and_groups_membership(self):
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist}, "
                               "{name: Other, playlist_id: other, enabled: false}]")
        song = {"spotify_track_id": "shared", "title": "A song", "artists": ["Björk"], "album": "Debut"}
        self.state.save_playlist_state(PLAYLIST_ID, {"tracks": [song], "resolved": [song], "name": "First list"})
        self.state.save_playlist_state("other", {"missing": [song]})
        code, result = self.api.tracks_response(self.config, query="bjork DEBUT")
        self.assertEqual(code, 200)
        [row] = result["tracks"]
        self.assertEqual(row["title"], "A song")
        self.assertEqual(row["status"], "mixed")
        self.assertEqual(row["playlists"], [{"id": PLAYLIST_ID, "name": "First list"}, {"id": "other", "name": "Other"}])
        self.assertEqual(self.api.tracks_response(self.config, "other")[1]["tracks"][0]["status"], "missing")
        self.assertEqual(self.api.tracks_response(self.config, query="unrelated")[1]["total"], 0)

    def test_track_browser_reports_local_file_format_and_lyrics_sidecars(self):
        track_files = importlib.import_module("track_files")
        lyrics_sidecar = importlib.import_module("lyrics_sidecar")
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist}, "
                               "{name: Other, playlist_id: other, enabled: false}]")
        root = self.config.parent / "media"
        root.mkdir()
        flac = root / "Song.v2.flac"
        for path in (flac, root / "Song.lrc", root / "Other copy.mp3"):
            path.touch()
        self.assertFalse(lyrics_sidecar.has_sidecar(flac))
        lrc = lyrics_sidecar.write_sidecar(flac, {"syncedLyrics": "[00:01] Fixture"})
        txt = lyrics_sidecar.write_sidecar(flac, {"plainLyrics": "Fixture"})
        self.assertEqual((lrc, txt), (root / "Song.v2.lrc", root / "Song.v2.txt"))
        song = {"spotify_track_id": "shared", "title": "Shared song"}
        missing = {"spotify_track_id": "missing", "title": "Missing song"}
        self.state.save_playlist_state(PLAYLIST_ID, {
            "tracks": [song, missing], "resolved": [{**song, "path": str(flac)}], "missing": [missing],
        })
        self.state.save_playlist_state("other", {"resolved": [{**song, "path": "Other copy.mp3"}]})

        before, _ = self.api.tracks_response(self.config, PLAYLIST_ID)[1]["tracks"]
        self.assertEqual(before["files"], [])
        with patch.object(track_files, "MEDIA_DIR", root):
            track_files.publish_track_files(self.config)
        first, second = self.api.tracks_response(self.config, PLAYLIST_ID)[1]["tracks"]
        self.assertEqual(first["files"], [{"format": "FLAC", "lyrics": ["lrc", "txt"], "library_path": flac.name}])
        self.assertEqual(second["files"], [])
        [merged] = self.api.tracks_response(self.config, query="shared")[1]["tracks"]
        self.assertEqual(merged["files"], [*first["files"], {"format": "MP3", "lyrics": [], "library_path": "Other copy.mp3", "lossy": True}])
        self.assertNotIn(str(root), json.dumps(merged))

        lrc.unlink()
        with patch.object(track_files, "MEDIA_DIR", root):
            track_files.publish_track_files(self.config)
        first, _ = self.api.tracks_response(self.config, PLAYLIST_ID)[1]["tracks"]
        self.assertEqual(first["files"], [{"format": "FLAC", "lyrics": ["txt"], "library_path": flac.name}])

    def test_missing_track_search_reads_fallback_status_only_for_the_requested_page(self):
        tracks = [{"spotify_track_id": f"{number:022}", "title": f"Track {number:02}"} for number in range(15)]
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist, library_only: true}, "
                               "{name: Other, playlist_id: other}]")
        for identifier in (PLAYLIST_ID, "other"):
            self.state.save_playlist_state(identifier, {"tracks": tracks, "missing": tracks})
        with (
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.config.parent)}),
            patch.object(self.api, "missing_fallback_status", return_value={"status": "queued"}) as fallback,
        ):
            code, result = self.api.tracks_response(self.config, offset="10", limit="10", status="missing")
        self.assertEqual((code, result["total"]), (200, 15))
        self.assertEqual([call.args[0] for call in fallback.call_args_list],
                         [track["spotify_track_id"] for track in tracks[10:]])
        for row in result["tracks"]:
            self.assertEqual(row["fallback_source"], {"status": "queued"})
            self.assertEqual(row["fallback_playlist_id"], "other")
            self.assertEqual([entry["id"] for entry in row["playlists"]], [PLAYLIST_ID, "other"])

    def test_track_filters_combine_before_paging_and_keep_playlist_copies_separate(self):
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist}, "
                               "{name: Other, playlist_id: other, enabled: false}]")
        song = {"spotify_track_id": "shared", "title": "First song",
                "artists": ["Björk", "Other Artist"], "album": "Début Deluxe"}
        unrelated = {"spotify_track_id": "unrelated", "title": "Another song",
                     "artists": ["Début"], "album": "Björk"}
        flac = {**song, "path": "/media/song.flac"}
        mp3 = {**song, "path": "/media/song.mp3"}
        self.state.save_playlist_state(PLAYLIST_ID, {
            "tracks": [unrelated, song, song], "resolved": [flac],
        })
        self.state.save_playlist_state("other", {"tracks": [song], "resolved": [mp3]})
        self.state.save_track_file_report({
            flac["path"]: {"format": "FLAC", "lyrics": [], "library_path": "song.flac"},
            mp3["path"]: {"format": "MP3", "lyrics": [], "library_path": "song.mp3", "lossy": True},
        })

        code, result = self.api.tracks_response(
            self.config, query="first", artist="BJORK", album="debut deluxe", playlist="other", file_format=".mp3",
        )
        self.assertEqual(code, 200)
        [row] = result["tracks"]
        self.assertEqual((row["playlists"], row["files"]), (
            [{"id": "other", "name": "Other"}], [{"format": "MP3", "lyrics": [], "library_path": "song.mp3", "lossy": True}],
        ))
        self.assertEqual(self.api.tracks_response(self.config, playlist="other", file_format="flac")[1]["total"], 0)
        self.assertEqual(self.api.tracks_response(self.config, artist="deluxe")[1]["total"], 0)
        self.assertEqual(self.api.tracks_response(self.config, album="first")[1]["total"], 0)
        self.assertEqual(self.api.tracks_response(self.config, artist="bjork other")[1]["total"], 0)
        _, page = self.api.tracks_response(self.config, PLAYLIST_ID, offset="1", limit="10", file_format="flac")
        self.assertEqual((page["total"], page["page_size"], [row["position"] for row in page["tracks"]]), (2, 10, [3]))
        self.assertEqual(self.api.tracks_response(self.config, playlist="../other")[0], 400)

    def test_track_rows_use_saved_codec_to_distinguish_m4a_audio_quality(self):
        tracks = [
            {"spotify_track_id": format.lower(), "title": format, "path": format + ".m4a"}
            for format in ("AAC", "ALAC", "Unknown")
        ]
        self.state.save_playlist_state(PLAYLIST_ID, {"tracks": tracks, "resolved": tracks})
        self.state.save_track_file_report({
            track["path"]: {
                "format": "M4A", "lyrics": [], "library_path": track["path"],
                **({"metadata": {"codec": track["title"]}} if track["title"] != "Unknown" else {}),
            }
            for track in tracks
        })
        _, result = self.api.tracks_response(self.config, PLAYLIST_ID)
        self.assertEqual([row["status"] for row in result["tracks"]], ["resolved"] * 3)
        self.assertEqual([row["files"][0].get("lossy") for row in result["tracks"]], [True, None, None])

    def test_file_details_cache_audio_metadata_and_follow_retagging(self):
        from mediafile import MediaFile
        from stub_downloader import SILENCE_FLAC

        track_files = importlib.import_module("track_files")
        media = self.config.parent / "media"
        media.mkdir()
        path = media / "saved.flac"
        path.write_bytes(SILENCE_FLAC)
        # An empty library would look like a disk that isn't there.
        (media / "other.flac").touch()
        tags = MediaFile(path)
        tags.title, tags.albumartist, tags.comments = "Original title", "Fixture artist", "Private comment"
        tags.save()
        self.state.save_playlist_state(PLAYLIST_ID, {
            "tracks": [{"title": "Expected title"}], "resolved": [{"title": "Expected title", "path": str(path)}],
        })
        with (
            patch.object(track_files, "MEDIA_DIR", media),
            patch.object(track_files, "audio_metadata", wraps=track_files.audio_metadata) as inspect,
        ):
            track_files.publish_track_files(self.config)
            track_files.publish_track_files(self.config)
            inspect.assert_called_once_with(path)
            code, result = self.api.track_file_details_response(path.name)
            self.assertEqual(code, 200)
            metadata = result["metadata"]
            self.assertEqual((metadata["codec"], metadata["artwork"]), ("FLAC", "none"))
            self.assertEqual(metadata["tags"]["title"], "Original title")
            self.assertEqual(metadata["tags"]["albumartist"], "Fixture artist")
            self.assertGreater(metadata["sample_rate_hz"], 0)
            self.assertGreater(metadata["duration_seconds"], 0)
            self.assertEqual(result["size_bytes"], path.stat().st_size)
            self.assertNotIn("Private comment", json.dumps(result))
            self.assertNotIn(str(media), json.dumps(result))
            self.assertNotIn("fingerprint", result)
            before = path.stat()
            tags = MediaFile(path)
            tags.title = "Renamed title"
            tags.save()
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns + 1_000_000_000))
            track_files.publish_track_files(self.config)
            self.assertEqual(inspect.call_count, 2)
            self.assertEqual(self.api.track_file_details_response(path.name)[1]["metadata"]["tags"]["title"], "Renamed title")
            path.unlink()
            track_files.publish_track_files(self.config)
            self.assertEqual(self.api.track_file_details_response(path.name)[0], 404)

        self.assertEqual(self.api.track_file_details_response(str(path))[0], 400)
        self.assertEqual(self.api.track_file_details_response("../saved.flac")[0], 400)

    def test_file_details_cover_library_songs_outside_the_playlists(self):
        from stub_downloader import SILENCE_FLAC

        track_files = importlib.import_module("track_files")
        media = self.config.parent / "media"
        media.mkdir()
        used, first, second = (media / name for name in ("used.flac", "first.flac", "second.flac"))
        for path in (used, first, second):
            path.write_bytes(SILENCE_FLAC)
        # The playlist and beets can write the same path differently.
        self.state.save_playlist_state(PLAYLIST_ID, {"resolved": [{"path": used.name}]})
        self.state.save_library_songs({number: {"path": str(path), "title": path.stem, "artist": "", "album": ""}
                                       for number, path in enumerate((used, first, second), 1)})
        clock = iter(range(0, 10_000, track_files.LIBRARY_READ_SECONDS))
        with (
            patch.object(track_files, "MEDIA_DIR", media),
            patch.object(track_files.time, "monotonic", side_effect=lambda: next(clock)),
            patch.object(track_files, "audio_metadata", wraps=track_files.audio_metadata) as inspect,
        ):
            # A large library takes several rounds, and the playlists' own files don't wait for it.
            track_files.publish_track_files(self.config)
            details = [self.api.track_file_details_response(path.name) for path in (used, first, second)]
            self.assertEqual([code for code, _ in details], [200] * 3)
            self.assertIsNotNone(details[0][1]["metadata"])
            self.assertIn(None, [row["metadata"] for _, row in details])
            for _ in range(3):
                track_files.publish_track_files(self.config)
            self.assertEqual(sorted(call.args[0].name for call in inspect.call_args_list), ["first.flac", "second.flac", "used.flac"])
        self.assertEqual(len(self.state.load_track_file_report()), 3)
        for path in (first, second):
            self.assertEqual(self.api.track_file_details_response(path.name)[1]["metadata"]["codec"], "FLAC")

    def test_file_details_say_where_songs_from_earlier_versions_came_from(self):
        from mediafile import MediaFile
        from stub_downloader import SILENCE_FLAC

        track_files, song_source, history = (importlib.import_module(name) for name in ("track_files", "song_source", "download_history"))
        media = self.config.parent / "media"
        media.mkdir()
        names = ("tagged", "lossless", "own", "unknown", "two-a", "two-b")
        ids = {name: str(number) * 22 for number, name in enumerate(names)}
        ids["two-b"] = ids["two-a"]
        for name in names:
            (media / f"{name}.flac").write_bytes(SILENCE_FLAC)
        song_source.write_source(media / "tagged.flac", "Soulseek")
        self.state.save_playlist_state(PLAYLIST_ID, {"resolved": [
            {"path": f"{name}.flac", "spotify_track_id": ids[name], "title": name} for name in names]})

        def entry(name, kind, hour, *providers):
            return history.success_entry(kind, f"{name}{hour}", {"spotify_track_id": ids[name]}, f"2026-12-20T{hour}:00:00+00:00",
                                         [{"provider": provider, "outcome": "downloaded"} for provider in providers])
        history.record_audio_successes([
            entry("tagged", "missing", 10, "ext:tidal-web"), entry("lossless", "missing", 10, "ext:tidal-web"),
            entry("lossless", "upgrade", 11, "ext:qobuz-web"), entry("own", "missing", 10, "ext:tidal-web"), entry("own", "own_music", 11),
            entry("unknown", "missing", 10, "ext:tidal-web"), entry("unknown", "replacement", 11), entry("two-a", "missing", 10, "ext:deezer"),
        ], self.config)

        def sources():
            track_files.publish_track_files(self.config)
            return [(self.api.track_file_details_response(f"{name}.flac")[1]["metadata"].get("source") or {}).get("name") for name in names]
        expected = ["Soulseek", "Qobuz", "Your own file", None, None, None]
        with patch.object(track_files, "MEDIA_DIR", media):
            self.assertEqual(sources(), expected)
            self.assertEqual(self.api.track_file_details_response("lossless.flac")[1]["metadata"]["source"],
                             {"name": "Qobuz", "date": "2026-12-20T11:00:00+00:00"})
            # The histories are short. A song that was edited afterwards still says where it came from.
            history.trim_success_history(0)
            audio = MediaFile(media / "lossless.flac")
            audio.title = "Renamed"
            audio.save()
            self.assertEqual(sources(), expected)

    def test_the_history_only_describes_the_file_it_is_about(self):
        from stub_downloader import SILENCE_FLAC

        track_files, song_source, history = (importlib.import_module(name) for name in ("track_files", "song_source", "download_history"))
        media = self.config.parent / "media"
        media.mkdir()
        self.enterContext(patch.object(track_files, "MEDIA_DIR", media))
        self.enterContext(patch.object(history, "MEDIA_DIR", media))
        track_id, file = "1" * 22, media / "song.flac"
        file.write_bytes(SILENCE_FLAC)
        self.state.save_playlist_state(PLAYLIST_ID, {"resolved": [{"path": "song.flac", "spotify_track_id": track_id, "title": "Song"}]})

        def record(hour, provider, **options):
            history.record_audio_successes([history.success_entry(
                "upgrade", f"event{hour}", {"spotify_track_id": track_id}, f"2026-12-20T{hour}:00:00+00:00",
                [{"provider": provider, "outcome": "downloaded"}], **options)], self.config)

        def source():
            track_files.publish_track_files(self.config)
            shown = (self.api.track_file_details_response("song.flac")[1]["metadata"].get("source") or {}).get("name")
            self.assertEqual((self.api.file_sources().get("song.flac") or {}).get("name"), shown)
            return shown
        self.assertIsNone(source())
        # The history knows the download a moment after the file was read.
        record(10, "ext:qobuz-web")
        self.assertEqual(source(), "Qobuz")
        # YTPTube only delivers Opus files, so the next one is about another file.
        record(11, "ytptube:soundcloud")
        self.assertIsNone(source())
        record(12, "ext:deezer")
        self.assertEqual(source(), "Deezer")
        # What was guessed from the history never outlives a file of its own.
        tagged = media / "tagged.flac"
        tagged.write_bytes(SILENCE_FLAC)
        song_source.write_source(tagged, "TIDAL")
        record(13, "ext:tidal-web", library_path=tagged)
        self.assertIsNone(source())
        song_source.write_source(file, "Soulseek")
        self.assertEqual(source(), "Soulseek")

    def test_the_newest_known_source_of_a_shared_file_stays(self):
        from stub_downloader import SILENCE_FLAC

        track_files, history = importlib.import_module("track_files"), importlib.import_module("download_history")
        media = self.config.parent / "media"
        media.mkdir()
        self.enterContext(patch.object(track_files, "MEDIA_DIR", media))
        (media / "song.flac").write_bytes(SILENCE_FLAC)
        first, second = ({"path": "song.flac", "spotify_track_id": letter * 22, "title": "Song"} for letter in "12")
        history.record_audio_successes([history.success_entry(
            "missing", f"event{month}", track, f"2026-{month}-01T10:00:00+00:00", [{"provider": provider, "outcome": "downloaded"}])
            for track, month, provider in ((first, 12, "ext:qobuz-web"), (second, 10, "ext:tidal-web"))], self.config)
        for tracks in ([first, second], [second]):
            self.state.save_playlist_state(PLAYLIST_ID, {"resolved": tracks})
            track_files.publish_track_files(self.config)
            self.assertEqual(self.api.file_sources(), {"song.flac": {"name": "Qobuz", "date": "2026-12-01T10:00:00+00:00"}})

    def test_a_pass_that_cannot_read_a_file_does_not_forget_its_source(self):
        from stub_downloader import SILENCE_FLAC

        track_files = importlib.import_module("track_files")
        media, away = self.config.parent / "media", self.config.parent / "away"
        media.mkdir()
        self.enterContext(patch.object(track_files, "MEDIA_DIR", media))
        song, source = media / "song.flac", {"name": "Qobuz", "date": "2026-12-01T10:00:00+00:00"}
        song.write_bytes(SILENCE_FLAC)
        self.state.save_playlist_state(PLAYLIST_ID, {"resolved": [{"path": "song.flac"}]})
        track_files.publish_track_files(self.config)
        report = self.state.load_track_file_report()
        report["song.flac"]["history_source"] = source
        self.state.save_track_file_report(report)

        os.utime(song, (1, 1))
        with patch.object(track_files, "audio_metadata", return_value=None):
            for _ in range(2):
                track_files.publish_track_files(self.config)
                self.assertEqual(self.api.file_sources(), {"song.flac": source})
        track_files.publish_track_files(self.config)
        self.assertEqual((self.api.file_sources(), self.state.load_track_file_report()["song.flac"]["metadata"]["codec"]), ({"song.flac": source}, "FLAC"))
        # The disk with the music isn't there for a while.
        media.rename(away)
        for _ in range(2):
            track_files.publish_track_files(self.config)
            media.mkdir(exist_ok=True)
        self.assertEqual(self.api.file_sources(), {"song.flac": source})
        media.rmdir()
        away.rename(media)
        # Another recording that took its place has another length.
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "lavfi", "-i", "sine=duration=3", str(song)], check=True)
        with patch.object(track_files, "audio_metadata", return_value=None):
            track_files.publish_track_files(self.config)
        track_files.publish_track_files(self.config)
        self.assertEqual(self.api.file_sources(), {})

    def test_the_history_knows_more_than_the_oldest_tag_of_ytptube(self):
        track_files, song_source = importlib.import_module("track_files"), importlib.import_module("song_source")
        delivery = {"name": "Bandcamp", "date": "2026-12-20T10:00:00+00:00", "opus": True}
        old, exact = {"name": "YTPTube"}, {"name": "SoundCloud", "date": "2026-12-01T10:00:00+00:00"}
        found = track_files.history_source(delivery, ".opus")
        self.assertEqual(song_source.source_of({"metadata": {"source": old}, "history_source": found})["name"], "Bandcamp")
        self.assertEqual(song_source.source_of({"metadata": {"source": old}}), old)
        self.assertEqual(song_source.source_of({"metadata": {"source": exact}, "history_source": found}), exact)

    def test_the_lossless_providers_do_not_deliver_mp3_files(self):
        track_files = importlib.import_module("track_files")
        delivery = {"name": "TIDAL", "date": "2026-12-20T10:00:00+00:00", "opus": False}
        self.assertEqual([bool(track_files.history_source(delivery, suffix)) for suffix in (".flac", ".FLAC", ".mp3", ".m4a", ".opus")],
                         [True, True, False, False, False])
        # Nobody knows which files the others are.
        self.assertTrue(track_files.history_source({**delivery, "opus": None}, ".mp3"))

    def test_a_damaged_history_row_hides_only_itself(self):
        history = importlib.import_module("download_history")
        good = {"track_id": "1" * 22, "kind": "missing", "completed_at": "2026-12-20T12:00:00+02:00", "providers": ["ext:deezer"]}
        self.state._write_json(self.state.STATE_DIR / ".audio-success-history.json", {"entries": [
            None, 5, {}, {**good, "completed_at": "yesterday"}, {**good, "completed_at": "2026-12-21T12:00:00"}, {**good, "track_id": ["x"]},
            {**good, "track_id": "2" * 22, "providers": [["x"]]}, {**good, "track_id": "3" * 22, "providers": 5}, good]})
        self.assertEqual(history.delivered_sources()["1" * 22], {"name": "Deezer", "date": "2026-12-20T10:00:00+00:00", "opus": False})

    def test_damaged_sources_in_the_report_are_left_out(self):
        def row(name, source):
            return {"library_path": name, "metadata": {"codec": "FLAC", "source": source}}
        self.state.save_track_file_report({"a": row("a.flac", {"name": "TIDAL"}), "b": row(["b"], {"name": "TIDAL"}), "c": row("c.flac", "TIDAL"),
                                           "d": row("d.flac", {"name": 5}), "e": {"library_path": "e.flac", "metadata": None}})
        self.assertEqual(self.api.file_sources(), {"a.flac": {"name": "TIDAL"}})

    def test_files_without_a_saved_source_are_read_again_bit_by_bit(self):
        from stub_downloader import SILENCE_FLAC

        track_files, song_source = importlib.import_module("track_files"), importlib.import_module("song_source")
        media = self.config.parent / "media"
        media.mkdir()
        paths = [media / f"{number}.flac" for number in range(3)]
        for path in paths:
            path.write_bytes(SILENCE_FLAC)
            song_source.write_source(path, "Qobuz")
        self.state.save_playlist_state(PLAYLIST_ID, {"resolved": [{"path": path.name} for path in paths]})

        def known():
            report = self.state.load_track_file_report()
            self.assertEqual({row["metadata"]["codec"] for row in report.values()}, {"FLAC"})
            return sum("source" in row["metadata"] for row in report.values())
        with patch.object(track_files, "MEDIA_DIR", media):
            track_files.publish_track_files(self.config)
            self.assertEqual(known(), 3)
            report = self.state.load_track_file_report()
            for row in report.values():
                del row["metadata"]["source"]
            self.state.save_track_file_report(report)
            clock = iter(range(0, 10_000, track_files.LIBRARY_READ_SECONDS))
            with patch.object(track_files.time, "monotonic", side_effect=lambda: next(clock)):
                counts = []
                for _ in range(4):
                    track_files.publish_track_files(self.config)
                    counts.append(known())
            self.assertEqual(counts, [1, 2, 3, 3])

    def test_file_details_share_and_prune_bounded_artwork_previews(self):
        from io import BytesIO

        from mediafile import Image, ImageType, MediaFile
        from PIL import Image as PillowImage
        from stub_downloader import SILENCE_FLAC

        track_files = importlib.import_module("track_files")
        media = self.config.parent / "media"
        media.mkdir()
        front = BytesIO()
        PillowImage.new("RGB", (800, 600), "blue").save(front, format="PNG")
        paths = [media / "first.flac", media / "second.flac"]
        for path in paths:
            path.write_bytes(SILENCE_FLAC)
            audio = MediaFile(path)
            audio.images = [Image(front.getvalue(), type=ImageType.front)]
            audio.save()

        def save_paths(paths):
            self.state.save_playlist_state(PLAYLIST_ID, {"resolved": [{"path": str(path)} for path in paths]})
            track_files.publish_track_files(self.config)

        with patch.object(track_files, "MEDIA_DIR", media):
            save_paths(paths)
            preview = self.api.track_file_details_response(paths[0].name)[1]["metadata"]["artwork_preview"]
            second = self.api.track_file_details_response(paths[1].name)[1]["metadata"]["artwork_preview"]
            self.assertEqual(preview, second)
            with PillowImage.open(BytesIO(track_files.track_artwork_preview(preview))) as image:
                self.assertEqual((image.format, image.size), ("JPEG", (320, 240)))

            save_paths(paths[1:])
            self.assertIsNotNone(track_files.track_artwork_preview(preview))
            save_paths([])
            self.assertIsNone(track_files.track_artwork_preview(preview))
        self.assertIsNone(track_files.track_artwork_preview("../unrelated.jpg"))

    def test_track_paths_keep_distinct_copies_and_skip_outside_files(self):
        track_files = importlib.import_module("track_files")
        root = self.config.parent / "media"
        outside = self.config.parent / "Outside.flac"
        outside.touch()
        for directory in (root / "Disc 1", root / "Disc 2"):
            directory.mkdir(parents=True)
            (directory / "Song.flac").touch()
        (root / "Link.flac").symlink_to(outside)
        song = {"spotify_track_id": "shared", "title": "Shared song"}
        self.state.save_playlist_state(PLAYLIST_ID, {"tracks": [song], "resolved": [
            {**song, "path": path} for path in ("Disc 1/Song.flac", "Disc 2/Song.flac", "Link.flac", str(outside))
        ]})
        with patch.object(track_files, "MEDIA_DIR", root):
            track_files.publish_track_files(self.config)
        [result] = self.api.tracks_response(self.config, PLAYLIST_ID)[1]["tracks"]
        self.assertEqual([file["library_path"] for file in result["files"]], ["Disc 1/Song.flac", "Disc 2/Song.flac"])

        report = self.state.load_track_file_report()
        report["Disc 1/Song.flac"]["library_path"] = str(outside)
        report["Disc 2/Song.flac"]["library_path"] = "../Outside.flac"
        self.state.save_track_file_report(report)
        [result] = self.api.tracks_response(self.config, PLAYLIST_ID)[1]["tracks"]
        self.assertEqual(result["files"], [{"format": "FLAC", "lyrics": []}])

    def test_incorrect_reports_follow_the_current_track_and_copy(self):
        from track_replacements import library_copy_id

        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist}, "
                               "{name: Other, playlist_id: other}]")
        directory = self.config.parent
        source = "A" * 22
        original = Path("/media/a.flac")
        song = {"spotify_track_id": source, "title": "Shared song", "path": str(original)}
        different_id = {**song, "spotify_track_id": "B" * 22, "title": "Other recording"}
        correct_copy = {**song, "path": "/media/b.flac"}
        self.state.save_playlist_state(PLAYLIST_ID, {
            "tracks": [song, different_id], "resolved": [song, different_id], "missing": [],
        })
        self.state.save_playlist_state("other", {"tracks": [correct_copy], "resolved": [correct_copy], "missing": []})
        request = directory / f"replacement-{library_copy_id(original)}.json"

        with patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(directory)}):
            for status in ("queued", "staged", "failed"):
                request.write_text(json.dumps({"track_id": source, "status": status}))
                playlist = self.get_playlist()
                self.assertEqual(playlist["incorrect_tracks"], 1)
                self.assertEqual(playlist["track_counts"], {"resolved": 1, "missing": 0, "incorrect": 1})
                self.assertEqual(playlist["saved_result"], {"resolved": 2, "missing": 0})
                report = self.api.tracks_response(self.config, PLAYLIST_ID, status="incorrect")[1]
                self.assertEqual([row["status"] for row in report["tracks"]], ["incorrect"])

            [merged] = self.api.tracks_response(self.config, query="shared", status="incorrect")[1]["tracks"]
            self.assertEqual(merged["reported_in"], [PLAYLIST_ID])
            self.assertEqual([entry["id"] for entry in merged["playlists"]], [PLAYLIST_ID, "other"])
            self.assertEqual(self.api.tracks_response(self.config, "other")[1]["tracks"][0]["status"], "resolved")
            self.assertEqual(self.api.missing_tracks_response(self.config, PLAYLIST_ID)[1]["tracks"], [])

            self.state.save_playlist_state(PLAYLIST_ID, {
                "tracks": [song], "resolved": [correct_copy], "missing": [],
            })
            self.assertEqual(self.get_playlist()["incorrect_tracks"], 0)
            self.assertEqual(self.api.tracks_response(self.config, PLAYLIST_ID)[1]["tracks"][0]["status"], "resolved")

    def test_exposes_only_active_spotify_quota_deadline(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        retry = now + timedelta(hours=13)
        self.state.save_spotify_backoff(retry, "QUOTA_EXCEEDED")
        with patch.object(self.api, "now_utc", return_value=now) as clock:
            code, status = self.api.status_response(self.config)
            self.assertEqual(code, 200)
            self.assertEqual(status["spotify_backoff"], {
                "retry_until": retry.isoformat(), "reason": "QUOTA_EXCEEDED",
            })
            clock.return_value = retry
            self.assertNotIn("spotify_backoff", self.api.status_response(self.config)[1])

    def test_spotify_usage_counts_only_the_rolling_window(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        stamp = int(now.timestamp())
        with patch.object(self.api, "now_utc", return_value=now):
            self.assertNotIn("spotify_request_usage", self.api.status_response(self.config)[1])
            self.state.record_spotify_request(stamp - 86400)
            self.state.record_spotify_request(stamp - 86399)
            with ThreadPoolExecutor(max_workers=4) as writers:
                list(writers.map(self.state.record_spotify_request, [stamp] * 8))
            usage = self.api.status_response(self.config)[1]["spotify_request_usage"]
            self.assertEqual(usage, {
                "count": 9, "started_at": (now - timedelta(days=1)).isoformat(),
            })

        with patch.object(self.api, "now_utc", return_value=now + timedelta(days=1)):
            self.assertEqual(self.api.status_response(self.config)[1]["spotify_request_usage"]["count"], 0)

    def test_playlist_usage_preserves_aggregate_only_history(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        stamp = int(now.timestamp())
        previous = stamp - 1800
        self.state.STATE_DIR.mkdir(parents=True)
        (self.state.STATE_DIR / ".spotify-requests.json").write_text(json.dumps({
            "started_at": previous, "requests": [previous, previous],
        }))
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist}, "
                               "{name: Other, playlist_id: other}]")
        with patch.object(self.api, "now_utc", return_value=now):
            old = self.api.status_response(self.config)[1]
            self.assertEqual(old["spotify_request_usage"]["count"], 2)
            self.assertNotIn("spotify_request_usage", old["playlists"][0])

            self.state.record_spotify_request(stamp, playlist_id=PLAYLIST_ID)
            self.state.record_spotify_request(stamp, playlist_id=PLAYLIST_ID)
            self.state.record_spotify_request(stamp)
            updated = self.api.status_response(self.config)[1]
            self.assertEqual(updated["spotify_request_usage"], {
                "count": 5, "started_at": (now - timedelta(minutes=30)).isoformat(),
            })
            self.assertEqual(updated["playlists"][0]["spotify_request_usage"], {
                "count": 2, "started_at": now.isoformat(),
            })
            self.assertEqual(updated["playlists"][1]["spotify_request_usage"], {
                "count": 0, "started_at": now.isoformat(),
            })

    def test_playlist_cover_expires_and_rejects_non_spotify_urls(self):
        now = datetime(2026, 12, 8, tzinfo=timezone.utc)
        image = "https://image-cdn-fa.spotifycdn.com/image/fixture"
        expires = now + timedelta(hours=12)
        reference = {"url": image, "expires_at": expires.isoformat()}
        self.state.save_playlist_state(PLAYLIST_ID, {"spotify_artwork": reference})
        with patch.object(self.api, "now_utc", return_value=now) as clock:
            self.assertEqual(self.get_playlist()["cover_url"], image)
            clock.return_value = expires
            self.assertNotIn("cover_url", self.get_playlist())
            clock.return_value = now
            for invalid in ("https://example.test/cover", "http://mosaic.scdn.co/640/fixture",
                            r"https://example.test\@mosaic.scdn.co/640/fixture"):
                self.state.save_playlist_state(PLAYLIST_ID, {"spotify_artwork": dict(reference, url=invalid)})
                self.assertNotIn("cover_url", self.get_playlist())

    def test_full_refresh_estimate_uses_playlist_total_and_reports_a_queued_batch(self):
        self.state.save_playlist_state(PLAYLIST_ID, {"spotify_track_total": 101, "tracks": [{}]})
        with patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.config.parent)}):
            (self.config.parent / "refresh-spotify").touch()
            row = self.get_playlist()
            self.assertEqual(row["full_refresh_request_estimate"], 4)
            self.assertTrue(row["spotify_check"]["full_refresh_queued"])

    def test_next_check_uses_configured_interval_and_saved_monitor_default(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        checked = now - timedelta(minutes=5)
        self.state.save_playlist_checks({PLAYLIST_ID: checked.timestamp()})
        self.state.save_playlist_poll_default(3600)

        with patch.object(self.api, "now_utc", return_value=now):
            self.assertEqual(self.get_playlist()["spotify_check"], {
                "interval_seconds": 3600, "queued": False, "last_attempt_at": checked.isoformat(),
                "next_at": (checked + timedelta(hours=1)).isoformat(),
            })
            self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist, poll_interval_seconds: 86400}]")
            self.assertEqual(self.get_playlist()["spotify_check"]["next_at"],
                             (checked + timedelta(days=1)).isoformat())

    def test_next_check_accounts_for_manual_requests_and_spotify_backoff(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        cooldown = now + timedelta(hours=2)
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist, poll_interval_seconds: 0}]")
        self.state.save_playlist_checks({PLAYLIST_ID: now.timestamp()})
        self.state.save_spotify_backoff(cooldown, "QUOTA_EXCEEDED")

        with (
            patch.object(self.api, "now_utc", return_value=now),
            patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.config.parent)}),
        ):
            self.assertEqual(self.get_playlist()["spotify_check"], {
                "interval_seconds": 0, "queued": False, "last_attempt_at": now.isoformat(), "next_at": None,
            })
            (self.config.parent / f"check-spotify-{PLAYLIST_ID}.running").touch()
            self.assertEqual(self.get_playlist()["spotify_check"], {
                "interval_seconds": 0, "queued": True, "last_attempt_at": now.isoformat(),
                "next_at": cooldown.isoformat(),
            })
            self.state.save_spotify_backoff(now, "QUOTA_EXCEEDED")
            self.assertEqual(self.get_playlist()["spotify_check"]["next_at"],
                             (now + timedelta(minutes=5)).isoformat())

    def test_check_result_does_not_change_next_check_or_invent_legacy_outcomes(self):
        now = datetime(2026, 12, 7, tzinfo=timezone.utc)
        checked = now - timedelta(minutes=5)
        self.state.save_playlist_checks({PLAYLIST_ID: checked.timestamp()})
        with patch.object(self.api, "now_utc", return_value=now):
            legacy = self.get_playlist()["spotify_check"]
            self.assertNotIn("last_outcome", legacy)
            self.state.save_spotify_check_outcomes({
                PLAYLIST_ID: {"at": now.timestamp(), "outcome": "rate_limited"},
            })
            current = self.get_playlist()["spotify_check"]
        self.assertEqual(current["last_attempt_at"], now.isoformat())
        self.assertEqual(current["last_outcome"], "rate_limited")
        self.assertEqual(current["next_at"], legacy["next_at"])

    def test_run_operation_is_optional_for_existing_records(self):
        self.assertNotIn("operation", self.api.public_run({"status": "completed"}))
        self.assertNotIn("operation", self.api.public_run({"status": "completed", "operation": "other"}))
        run = self.api.public_run({"status": "completed", "operation": "missing_downloads"})
        self.assertEqual(run["operation"], "missing_downloads")

    def test_transfer_phase_and_provider_are_independent(self):
        run = self.api.public_run({
            "status": "running",
            "download": {"phase": "receiving", "provider": "Fixture connector", "progress": None},
        })
        self.assertEqual(run["download"]["phase"], "receiving")
        self.assertEqual(run["download"]["provider"], "Fixture connector")
        self.assertIsNone(run["download"]["progress"])

    def test_active_audio_reports_the_current_action_without_internal_details(self):
        track = {"title": "Fixture track", "artists": ["Fixture artist"], "spotify_track_id": "fixture"}
        with self.state.reconciliation_lock(), self.state.active_audio("upgrade", track):
            code, result = self.api.status_response(self.config)
            self.assertEqual(code, 200)
            self.assertEqual(result["active_audio"], {
                "kind": "upgrade", "track_id": "fixture", "title": "Fixture track", "artists": ["Fixture artist"],
            })
        self.assertNotIn("active_audio", self.api.status_response(self.config)[1])

    def shown_audio(self):
        return self.api.status_response(self.config)[1].get("active_audio")

    def run_downloader(self, report, *, fails):
        """Run one lossless download whose stand-in downloader writes this progress, and return what the API showed."""
        downloader = importlib.import_module("spotiflac_download")
        outcomes = importlib.import_module("provider_outcomes")
        shown, results = [], []

        def run(command, **_options):
            attempt = Path(command[-1])
            shown.append(self.shown_audio())
            (attempt / self.state.PROGRESS_FILENAME).write_text(json.dumps(report))
            shown.append(self.shown_audio())
            (attempt / outcomes.OUTCOMES_FILENAME).write_text(json.dumps(report["results"]))
            if fails:
                raise subprocess.CalledProcessError(1, command)
            (attempt / "track.flac").write_bytes(SILENCE_FLAC)

        staging = self.config.parent / "staging"
        with (
            patch.object(downloader, "HOST_DOWNLOAD_DIR", staging), patch.object(self.state, "DOWNLOAD_DIR", staging),
            patch.object(downloader, "download_command", side_effect=lambda url, attempt: ["fixture", str(attempt)]),
            patch.object(downloader.subprocess, "run", side_effect=run),
            patch.object(downloader, "validate_audio", side_effect=lambda *_args: shown.append(self.shown_audio())),
        ):
            try:
                downloader.download_track("fixture", provider_outcomes=results)
            except subprocess.CalledProcessError:
                pass
        return shown, results

    def test_upgrade_reports_its_provider(self):
        track = {"title": "Fixture track", "artists": ["Fixture artist"], "spotify_track_id": "fixture"}
        missed = {"provider": "ext:tidal-web", "outcome": "not_found"}
        report = {"stage": "downloading", "provider": "ext:deezer", "position": 3, "count": 4, "stage_started_at": 100.0,
                  "limit_ends_at": 580.0, "results": [missed], "bytes_downloaded": 1, "total_bytes": 4,
                  "bytes_per_second": 2, "sampled_at": 101.0}
        with self.state.reconciliation_lock(), self.state.active_audio("upgrade", track):
            starting, downloading, verifying = self.run_downloader(report, fails=False)[0]
        self.assertEqual((starting["stage"], starting["results"]), ("starting", []))
        self.assertEqual(downloading, {
            "kind": "upgrade", "track_id": "fixture", "title": "Fixture track", "artists": ["Fixture artist"],
            "stage": "downloading", "provider": "ext:deezer", "position": 3, "count": 4, "stage_started_at": 100.0,
            "limit_ends_at": 580.0, "results": [missed],
            "progress": {"bytes_downloaded": 1, "total_bytes": 4, "bytes_per_second": 2, "sampled_at": 101.0},
        })
        self.assertEqual((verifying["stage"], verifying["results"]), ("verifying", [missed]))
        for key in ("progress", "position", "limit_ends_at"):
            self.assertNotIn(key, verifying)

    def test_replacement_reports_the_fallback_search(self):
        fallback = importlib.import_module("ytptube_fallback")
        track = {"title": "Fixture track", "artists": ["Fixture artist"], "spotify_track_id": "fixture"}
        missed = {"provider": "ext:tidal-web", "outcome": "not_found"}
        no_match = {"provider": "ytptube:bandcamp", "outcome": "no_search_match"}
        shown, phases = [], []

        def search(*_args):
            shown.append(self.shown_audio())

        def soundcloud(*_args):
            search()
            return "https://soundcloud.com/artist/track"

        def receive(_track, _source, *, on_status, **_options):
            fallback.report_stage(on_status, "receiving", None)
            fallback.report_stage(on_status, "receiving", {"bytes_downloaded": 1, "total_bytes": 4,
                                                           "bytes_per_second": 2, "sampled_at": 101.0})
            search()
            return Path("track.opus")

        with (
            self.state.reconciliation_lock(), self.state.active_audio("replacement", track),
            patch.dict("os.environ", {"BEETLIST_YTPTUBE_URL": "http://fixture", "BEETLIST_YTPTUBE_API_KEY_FILE": "/fixture"}),
            patch.object(fallback, "discover_bandcamp_source", side_effect=search),
            patch.object(fallback, "discover_soundcloud_source", side_effect=soundcloud),
            patch.object(fallback, "download_from_source", side_effect=receive),
        ):
            outcomes = self.run_downloader({"stage": "checking", "provider": "ext:tidal-web", "results": [missed]}, fails=True)[1]
            fallback.download_discovered_fallback(
                track, outcomes, excluded=set(), on_status=lambda phase, progress: phases.append(phase))
        bandcamp, soundcloud, receiving = shown
        self.assertEqual((bandcamp["kind"], bandcamp["stage"], bandcamp["provider"], bandcamp["results"]),
                         ("replacement", "searching", "ytptube:bandcamp", [missed]))
        self.assertEqual((soundcloud["stage"], soundcloud["provider"], soundcloud["results"]),
                         ("searching", "ytptube:soundcloud", [missed, no_match]))
        self.assertEqual((receiving["stage"], receiving["provider"], receiving["progress"]["bytes_downloaded"]),
                         ("receiving", "ytptube:soundcloud", 1))
        # The playlist's own run status is unchanged.
        self.assertEqual(phases, ["waiting", "waiting", "receiving", "receiving"])

    def test_stage_disappears_with_the_download(self):
        track = {"title": "Fixture track", "spotify_track_id": "fixture"}
        with self.state.reconciliation_lock():
            with self.state.active_audio("missing", track):
                self.state.set_active_stage("searching", provider="ytptube")
                self.assertEqual(self.shown_audio()["stage"], "searching")
            self.assertIsNone(self.shown_audio())
            self.state.set_active_stage("verifying")
            self.assertIsNone(self.shown_audio())
            # A monitor that was killed leaves the file but not the lock.
            self.state._write_json(self.state.STATE_DIR / ".active-audio.json", {"kind": "missing", "stage": "checking"})
            self.assertIsNotNone(self.shown_audio())
        self.assertIsNone(self.shown_audio())

    def test_unknown_progress_values_are_not_published(self):
        allowed = {"kind": "upgrade", "title": "Fixture track", "artists": []}
        with self.state.reconciliation_lock():
            for extra in (
                {"track_id": "../private", "stage": "private", "provider": "https://private.example", "position": "1",
                 "count": True, "stage_started_at": "now", "limit_ends_at": -1, "attempt": "../private",
                 "results": [{"provider": "ext:x", "outcome": "private"}], "progress": {"bytes_downloaded": "private"}},
                {"results": 4, "progress": 4, "provider": 4, "attempt": 4, "error": "private"},
            ):
                self.state._write_json(self.state.STATE_DIR / ".active-audio.json", {**allowed, **extra})
                self.assertEqual({key: value for key, value in self.shown_audio().items() if value != []},
                                 {key: value for key, value in allowed.items() if value != []})

    def test_uses_the_saved_spotify_title_without_changing_the_alias(self):
        self.state.save_playlist_state(PLAYLIST_ID, {"name": "Small BEETS Test"})
        playlist = self.get_playlist()
        self.assertEqual(playlist["display_name"], "Small BEETS Test")
        self.assertEqual(playlist["name"], "Fixture")

    def test_falls_back_to_the_alias_for_missing_or_blank_titles(self):
        self.assertEqual(self.get_playlist()["display_name"], "Fixture")
        self.state.save_playlist_state(PLAYLIST_ID, {"name": "  "})
        self.assertEqual(self.get_playlist()["display_name"], "Fixture")

    def test_counts_only_lossy_library_tracks_and_keeps_paths_private(self):
        code, result = self.api.status_response(self.config)
        self.assertEqual(code, 200)
        self.assertIsNone(result["lossy_tracks"])

        quality = importlib.import_module("audio_quality")
        database = self.config.with_name("library.db")
        media = self.config.parent / "media"
        media.mkdir()
        self.enterContext(patch.object(self.api, "MEDIA_DIR", media))
        self.enterContext(patch.object(quality, "MEDIA_DIR", media))
        mp3 = media / "private-song.mp3"
        mp3.touch()
        audio = media / "recording.opus"
        audio.touch()
        (media / "recording.flac").touch()
        (media / "recording.m4a").touch()
        with sqlite3.connect(database) as db:
            db.execute("CREATE TABLE items (id INTEGER, path BLOB, title TEXT, artist TEXT, format TEXT, bitdepth INTEGER, samplerate INTEGER)")
            db.executemany("INSERT INTO items VALUES (?, ?, ?, ?, ?, ?, ?)", [
                (1, str(mp3), "MP3 track", "Artist", "MP3", 0, 48000),
                (2, b"recording.opus", "Opus track", "Artist", "Opus", None, 48000),
                (3, b"recording.flac", "FLAC track", "Artist", "FLAC", 16, 44100),
                (4, b"recording.m4a", "ALAC track", "Artist", "ALAC", 24, 48000),
                (5, b"unavailable.mp3", "Unavailable track", "Artist", "MP3", 0, 48000),
                (6, None, "Track without a path", "Artist", "MP3", 0, 48000),
            ])
        original = database.read_bytes()
        report = quality.publish_audio_quality(database)
        self.assertEqual([track["id"] for track in report["tracks"]], [1, 2])
        self.assertEqual(report["tracks"][0]["sample_rate_hz"], 48000)
        self.assertEqual(database.read_bytes(), original)
        self.assertEqual(self.state.load_audio_quality_report(), report)
        code, result = self.api.status_response(self.config)
        self.assertEqual(code, 200)
        self.assertEqual(result["lossy_tracks"], 2)
        self.assertNotIn(str(mp3), str(result))
        _, library = self.api.lossy_tracks_response(self.config)
        self.assertEqual([track["title"] for track in library["tracks"]], ["MP3 track", "Opus track"])

        archived = media.parent / "archived.opus"
        audio.rename(archived)
        quality.publish_audio_quality(database)
        self.assertEqual(self.api.status_response(self.config)[1]["lossy_tracks"], 1)
        archived.rename(audio)
        quality.publish_audio_quality(database)
        self.assertEqual(self.api.status_response(self.config)[1]["lossy_tracks"], 2)
        self.assertEqual(database.read_bytes(), original)

    def test_lossy_lists_join_saved_paths_and_keep_unmatched_tracks_library_only(self):
        media = self.api.MEDIA_DIR
        self.state.save_audio_quality_report({
            "generated_at": "2026-12-06T16:00:00+00:00",
            "tracks": [
                {"id": 1, "path": "album/first.mp3", "title": "First", "artist": "Artist", "format": "MP3",
                 "bit_depth": 0, "sample_rate_hz": 48000},
                {"id": 2, "path": str(media / "album/second.opus"), "title": "Second", "format": "Opus"},
            ],
        })
        self.assertIsNone(self.get_playlist()["lossy_tracks"])
        self.assertEqual(self.api.lossy_tracks_response(self.config, PLAYLIST_ID)[0], 404)

        self.state.save_playlist_state(PLAYLIST_ID, {
            "resolved": [
                {"path": str(media / "album/first.mp3")},
                {"path": str(media / "album/first.mp3")},
                {"path": str(media / "album/third.flac")},
            ],
            "missing": [],
        })
        self.assertEqual(self.get_playlist()["lossy_tracks"], 1)
        code, library = self.api.lossy_tracks_response(self.config)
        self.assertEqual(code, 200)
        self.assertEqual(library["tracks"], [
            {"title": "First", "artist": "Artist", "format": "MP3", "bit_depth": None, "sample_rate_hz": 48000},
            {"title": "Second", "artist": "", "format": "Opus", "bit_depth": None, "sample_rate_hz": None},
        ])
        code, playlist = self.api.lossy_tracks_response(self.config, PLAYLIST_ID)
        self.assertEqual(code, 200)
        self.assertEqual(playlist["tracks"], library["tracks"][:1])
        self.assertEqual(self.api.lossy_tracks_response(self.config, "other-playlist")[0], 404)

        self.state.save_playlist_state(PLAYLIST_ID, {"resolved": [], "missing": []})
        self.assertEqual(self.get_playlist()["lossy_tracks"], 0)

    def test_reads_older_counts_without_inventing_a_run(self):
        self.state.save_playlist_state(PLAYLIST_ID, {
            "resolved": [{"path": "/private/audio.flac"}],
            "missing": [{"title": "Missing track"}],
        })
        playlist = self.get_playlist()
        self.assertIsNone(playlist["latest_run"])
        self.assertEqual(playlist["saved_result"], {"resolved": 1, "missing": 1})
        self.assertFalse((self.state.STATE_DIR.parent / "runs").exists())

    def test_uses_saved_counts_while_a_run_is_active(self):
        self.state.save_playlist_state(PLAYLIST_ID, {"resolved": [], "missing": []})
        with self.state.reconciliation_lock():
            run = self.state.start_run_status(PLAYLIST_ID, dry_run=False, library_only=False)
            playlist = self.get_playlist()
            self.assertEqual(playlist["latest_run"]["status"], "running")
            self.assertEqual(playlist["saved_result"], {"resolved": 0, "missing": 0})
            self.state.finish_run_status(run, "completed", resolved=2, missing=1)
        playlist = self.get_playlist()
        self.assertEqual(playlist["latest_run"]["resolved"], 2)
        self.assertIsNone(playlist["saved_result"])

    def test_ignores_invalid_optional_saved_state(self):
        self.state.save_playlist_state(PLAYLIST_ID, {"resolved": 1, "missing": []})
        self.assertIsNone(self.get_playlist()["saved_result"])
        self.state.state_file_for_playlist(PLAYLIST_ID).write_text("{")
        self.assertIsNone(self.get_playlist()["saved_result"])

    def test_missing_tracks_share_only_display_metadata(self):
        self.state.save_playlist_state(PLAYLIST_ID, {
            "missing": [{
                "title": "Missing Song",
                "artists": ["Fixture Artist"],
                "album": "Original Album",
                "path": "/private/audio.flac",
                "failure": "Private error",
            }],
        })
        code, result = self.api.missing_tracks_response(self.config, PLAYLIST_ID)
        self.assertEqual(code, 200)
        self.assertEqual(result["tracks"], [{
            "title": "Missing Song",
            "artists": ["Fixture Artist"],
            "album": "Original Album",
            "retry": None,
        }])
        self.assertFalse(result["library_only"])

    def test_missing_tracks_distinguish_empty_missing_and_disabled_playlists(self):
        self.assertEqual(self.api.missing_tracks_response(self.config, PLAYLIST_ID)[0], 404)
        self.state.save_playlist_state(PLAYLIST_ID, {"missing": []})
        self.assertEqual(self.api.missing_tracks_response(self.config, PLAYLIST_ID), (200, {"library_only": False, "tracks": []}))
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist, enabled: false}]")
        self.assertEqual(self.api.missing_tracks_response(self.config, PLAYLIST_ID),
                         (200, {"library_only": False, "disabled": True, "tracks": []}))
        with patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(self.config.parent)}):
            (self.config.parent / f"refresh-spotify-{PLAYLIST_ID}").touch()
            row = self.get_playlist()
        self.assertFalse(row["enabled"])
        self.assertIsNone(row["full_refresh_request_estimate"])
        self.assertIsNone(row["spotify_check"]["next_at"])
        self.assertFalse(row["spotify_check"]["queued"])

    def test_provider_pauses_are_public_while_they_last(self):
        queue = importlib.import_module("audio_queue")
        file = self.state.STATE_DIR / ".provider-cooldowns.json"
        now = datetime.now(timezone.utc)
        first, later, past = (now + timedelta(minutes=20)).isoformat(), (now + timedelta(hours=1)).isoformat(), now.isoformat()
        tidal, qobuz = {"ext:tidal-web": {"until": first}}, {"ext:qobuz-web": {"until": later}}
        shown = {"ext:tidal-web": {"provider": "ext:tidal-web", "until": first},
                 "ext:qobuz-web": {"provider": "ext:qobuz-web", "until": later}}
        self.state.save_playlist_state(PLAYLIST_ID, {"missing": []})
        for name, saved, expected in (
            ("none", None, None),
            ("ended", {"providers": {"ext:tidal-web": {"until": past}}, "all_paused_until": past}, None),
            ("damaged", [], None),
            ("private name", {"providers": {"https://private.example": {"until": first}}, "all_paused_until": None}, None),
            ("one", {"providers": tidal, "all_paused_until": None},
             {"providers": [shown["ext:tidal-web"]], "all_paused_until": None, "upgrades_wait": True}),
            ("all", {"providers": {**qobuz, **tidal}, "all_paused_until": first},
             {"providers": [shown["ext:tidal-web"], shown["ext:qobuz-web"]], "all_paused_until": first, "upgrades_wait": True}),
        ):
            with self.subTest(name):
                if saved is not None:
                    self.state._write_json(file, saved)
                code, status = self.api.status_response(self.config)
                self.assertEqual((code, status.get("provider_cooldowns")), (200, expected))
                code, audio = queue.audio_queue_response(self.config)
                self.assertEqual((code, audio.get("providers_paused_until")),
                                 (200, expected and expected["all_paused_until"]))
        file.write_text("{")
        self.assertEqual(self.api.status_response(self.config)[0], 200)
        self.assertEqual(queue.audio_queue_response(self.config)[0], 200)

    def test_the_queue_shows_which_tracks_wait_for_providers(self):
        queue = importlib.import_module("audio_queue")
        copy_id = importlib.import_module("track_replacements").library_copy_id
        until = (datetime.now(timezone.utc) + timedelta(minutes=20)).isoformat()
        tracks = {name: {"spotify_track_id": name[0].upper() * 22, "title": name, "path": f"/private/{name}.opus"}
                  for name in ("replacement", "linked", "upgrade", "manual", "staged")}
        missing = {"spotify_track_id": "missing", "title": "missing"}
        self.state.save_playlist_state(PLAYLIST_ID, {
            "resolved": list(tracks.values()), "missing": [missing],
            "failures": {"missing": {"next_retry_after": until, "waiting_for_provider": True}},
        })
        self.state._write_json(self.state.STATE_DIR / ".audio-upgrade-queue.json", {"tracks": [
            {**queue.describe_work(tracks[name], "upgrade", {PLAYLIST_ID: "Fixture"}, status),
             "copy_id": copy_id(Path(tracks[name]["path"]))}
            for name, status in (("upgrade", "next_pass"), ("manual", "manual_only"), ("staged", "staged"))
        ]})
        requests = self.config.parent
        for name, extra in (("replacement", {}), ("linked", {"source_url": "https://artist.bandcamp.com/track/x"})):
            (requests / f"replacement-{copy_id(Path(tracks[name]['path']))}.json").write_text(json.dumps({
                "track_id": tracks[name]["spotify_track_id"], "status": "queued", "provider_retry_at": until, **extra}))
        with patch.dict("os.environ", {"BEETLIST_SNAPSHOT_REQUEST_DIR": str(requests)}):
            for paused in (True, False):
                self.state._write_json(self.state.STATE_DIR / ".provider-cooldowns.json", {
                    "providers": {"ext:tidal-web": {"until": until}}, "all_paused_until": until if paused else None})
                rows = queue.audio_queue_response(self.config)[1]["tracks"]
                waiting = {row["title"]: row["retry_at"] for row in rows if row.get("waits_for_providers")}
                self.assertEqual(waiting, {"missing": until, "replacement": until, **({"upgrade": until} if paused else {})})

    def test_a_shorter_retry_limit_moves_the_shown_times(self):
        audio_settings = importlib.import_module("audio_settings")
        database = self.config.with_suffix(".sqlite3")
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist, m3u_name: fixture.m3u8}]")
        importlib.import_module("playlist_config").import_playlist_settings(self.config, database)
        audio_settings.save_audio_settings(database, {
            "interval_seconds": 1800, "download_history_limit": 100, "replacement_history_limit": 10,
            "retry_limit_days": 2,
        })
        failed = datetime.now(timezone.utc)
        eligible = (failed + timedelta(days=2)).isoformat()
        self.state.save_playlist_state(PLAYLIST_ID, {
            "missing": [{"title": "Failed track", "spotify_track_id": "FailedTrack"}],
            "failures": {"FailedTrack": {"count": 3, "last_attempt": failed.isoformat(),
                                         "next_retry_after": (failed + timedelta(days=7)).isoformat()}},
        })
        [shown] = self.api.missing_tracks_response(database, PLAYLIST_ID)[1]["tracks"]
        self.assertEqual(shown["retry"]["next_retry_after"], eligible)
        [queued] = importlib.import_module("audio_queue").audio_queue_response(database)[1]["tracks"]
        self.assertEqual((queued["status"], queued["retry_at"]), ("retry_wait", eligible))

    def test_missing_tracks_include_retry_timing_without_raw_errors(self):
        self.config.write_text("playlists: [{name: Fixture, playlist_id: fixture-playlist, library_only: true}]")
        self.state.save_playlist_state(PLAYLIST_ID, {
            "missing": [
                {"title": "Failed track", "spotify_track_id": "FailedTrack"},
                {"title": "Old record", "spotify_track_id": "OldTrack"},
                {"title": "No attempt"},
            ],
            "failures": {
                "FailedTrack": {
                    "count": 3,
                    "last_attempt": "2026-12-01T10:00:00+00:00",
                    "next_retry_after": "2026-12-08T10:00:00+00:00",
                    "last_error": "Private provider detail",
                },
                "OldTrack": {"count": 1, "last_attempt": "invalid", "next_retry_after": "2026-12-02"},
            },
        })
        completed = "2026-12-01T10:01:00+00:00"
        self.state._write_json(self.state.STATE_DIR / ".download-history.json", {"attempts": [
            {"kind": "replacement", "track_id": "FailedTrack", "status": "staged", "finished_at": completed},
            {"kind": "missing", "track_id": "FailedTrack", "status": "unexpected", "finished_at": completed},
            {"kind": "missing", "track_id": "FailedTrack", "status": "failed", "finished_at": completed,
             "last_error": "Private provider detail", "providers": [
                 {"provider": "example", "outcome": "http_error", "http_status": 503, "url": "private URL"},
                 {"provider": "invalid provider", "outcome": "failed"},
             ]},
            {"kind": "missing", "track_id": "FailedTrack", "status": "downloaded", "finished_at": completed},
            {"kind": "missing", "track_id": "OldTrack", "status": "failed", "finished_at": "invalid"},
        ]})
        code, result = self.api.missing_tracks_response(self.config, PLAYLIST_ID)
        self.assertEqual(code, 200)
        self.assertTrue(result["library_only"])
        self.assertEqual(result["tracks"][0]["track_id"], "FailedTrack")
        self.assertEqual(result["tracks"][0]["download_attempt"], {
            "status": "failed", "started_at": None, "finished_at": completed,
            "providers": [{"provider": "example", "outcome": "http_error", "http_status": 503}],
        })
        self.assertTrue(all("download_attempt" not in row for row in result["tracks"][1:]))
        self.assertEqual([track["retry"] for track in result["tracks"]], [
            {"failed_attempts": 3, "last_attempt": "2026-12-01T10:00:00+00:00",
             "next_retry_after": "2026-12-08T10:00:00+00:00"},
            {"failed_attempts": 1, "last_attempt": None, "next_retry_after": None},
            None,
        ])
