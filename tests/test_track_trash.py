from track_manager_case import TrackManagerCase

import state_store
import track_manager


class TrashFilterTests(TrackManagerCase):
    """The songs that leave the library and the files in the trash, from the report of the monitor."""

    def setUp(self):
        super().setUp()
        songs = {number: {"path": str(self.media / f"{name}.flac"), "title": name, "artist": "Band", "album": "", "added": number}
                 for number, name in enumerate(("due", "later", "own", "kept"), 1)}
        state_store.save_library_songs(songs)
        self.save("one", self.track("K", "kept.flac"))

    def publish(self, *tracks, automatic=True):
        state_store.save_orphan_report({"generated_at": "2026-12-27T12:00:00+00:00", "grace_days": 14, "maintenance_enabled": automatic, "retention": {},
                                        "tracks": list(tracks)})

    def leaves(self, name, day, **extra):
        return {"file": f"{name}.flac", "title": f"Saved {name}", "artists": ["Band"], "playlists": ["Road"], "status": "waiting",
                "orphaned_at": "2026-12-20T00:00:00+00:00", "eligible_at": f"2027-01-{day:02}T00:00:00+00:00", **extra}

    def trashed(self, name, reason, **extra):
        return {"file": f"orphaned/x/{name}.flac", "title": name, "artists": ["Gone"], "playlists": ["Road"], "status": "in_trash", "archive_reason": reason,
                "storage_location": "library_trash", "size_bytes": 1000, "archived_at": "2026-12-01T00:00:00+00:00", "orphaned_at": None, "eligible_at": None, **extra}

    def test_songs_that_leave_the_library(self):
        # The song that is in a playlist again returned after the report was saved.
        self.publish(self.leaves("later", 10), self.leaves("due", 2, status="eligible"), self.leaves("kept", 1), self.leaves("unlisted", 20))
        report = self.ask(library="leaving", sort="leaving")
        self.assertEqual([row["title"] for row in report["tracks"]], ["due", "later", "Saved unlisted"])
        self.assertEqual(report["tracks"][0]["leaves"], {"at": "2027-01-02T00:00:00+00:00", "automatic": True})
        self.assertEqual(report["tracks"][0]["flags"], ["unused", "leaving"])
        self.assertEqual((report["counts"]["library"]["leaving"], report["counts"]["library"]["unused"], self.ask()["total"]), (3, 4, 5))
        self.assertNotIn("leaves", self.rows()["own"])
        self.assertEqual(self.titles(library="unused", sort="leaving"), ["due", "later", "Saved unlisted", "own"])
        self.publish(self.leaves("due", 2), automatic=False)
        self.assertEqual(self.rows(library="leaving")["due"]["leaves"]["automatic"], False)

    def test_nothing_is_said_to_leave_while_a_playlist_cannot_be_read(self):
        self.publish(self.leaves("kept", 1), self.leaves("due", 2), self.trashed("orphan", "orphan_trash"))
        (state_store.STATE_DIR / "one.json").write_text("damaged")
        report = self.ask()
        self.assertEqual((report["counts"]["library"]["leaving"], report["counts"]["trash"]), (None, 1))
        self.assertFalse(any("leaves" in row or "leaving" in row["flags"] for row in report["tracks"]))

    def test_files_that_stay_come_after_those_that_are_deleted(self):
        self.publish(self.trashed("kept", "orphan_trash", delete_at="2026-12-01T00:00:00+00:00", deletion_blocked="replacement_unavailable"),
                     self.trashed("next", "orphan_trash", delete_at="2027-01-05T00:00:00+00:00"))
        self.assertEqual(self.titles(show="trash", sort="leaving"), ["next", "kept"])

    def test_files_in_the_trash_are_a_list_of_their_own(self):
        self.publish(
            self.trashed("orphan", "orphan_trash", delete_at="2027-02-03T00:00:00+00:00", deletion_blocked="orphan_restored_or_unconfirmed"),
            self.trashed("deleted", "deleted_by_user", delete_at="2027-01-03T02:00:00+02:00"),
            self.trashed("better", "superseded_by_upgrade", archived_format="MP3", file="upgraded-lossy/better.mp3", replacement_file="Band/better.flac"),
            self.trashed("wrong", "superseded_by_replacement", status="archived", storage_location="beetlist_state"),
            self.trashed("mine", "superseded_by_own_music"), self.trashed("backup", "replacement_backup"),
            {"file": "loose.flac", "title": "loose", "artists": [], "playlists": [], "status": "in_trash", "size_bytes": 5}, self.leaves("due", 2))
        self.assertNotIn("orphan", self.rows())
        report = self.ask(show="trash", sort="leaving")
        self.assertEqual([row["title"] for row in report["tracks"]], ["deleted", "backup", "better", "loose", "mine", "orphan", "wrong"])
        self.assertEqual((report["counts"]["trash"], self.ask()["total"], report["total"], report["size_bytes"]), (7, 4, 7, 6005))
        self.assertEqual(report["counts"]["reason"], {"orphan": 1, "deleted": 1, "replaced": 3, "upgraded": 1, "converted": 0, "unknown": 1})
        rows = {row["title"]: row for row in report["tracks"]}
        self.assertEqual(rows["orphan"]["trash"], {
            "reason": "orphan_trash", "moved_at": "2026-12-01T00:00:00+00:00", "delete_at": "2027-02-03T00:00:00+00:00", "blocked": "orphan_restored_or_unconfirmed",
            "automatic": True, "size_bytes": 1000, "format": "FLAC", "file": "orphaned/x/orphan.flac", "location": "library_trash", "replacement_file": None, "playlists": ["Road"],
            "restores": None, "pending": None, "failed": None})
        self.assertEqual((rows["better"]["trash"]["format"], rows["better"]["trash"]["replacement_file"]), ("MP3", "Band/better.flac"))
        self.assertEqual((rows["loose"]["trash"]["reason"], rows["loose"]["trash"]["delete_at"]), (None, None))
        self.assertEqual([(row["status"], row["actions"], row["files"], row["playlists"], row["flags"]) for row in rows.values()], [("trash", [], [], [], ["trash"])] * 7)
        self.assertEqual(len({row["id"] for row in rows.values()}), 7)

    def test_the_trash_can_be_searched_by_text_reason_and_format(self):
        self.publish(self.trashed("orphan", "orphan_trash"), self.trashed("better", "superseded_by_upgrade", file="better.mp3"),
                     self.trashed("mine", "superseded_by_own_music"))
        self.assertEqual(self.titles(show="trash", reason="upgraded"), ["better"])
        self.assertEqual(self.titles(show="trash", q="gone orphan"), ["orphan"])
        self.assertEqual(self.titles(show="trash", format="mp3"), ["better"])
        self.assertEqual(self.titles(show="trash", reason="upgraded,orphan"), ["better", "orphan"])
        self.assertEqual(self.ask(show="trash", reason="orphan")["counts"]["format"], {"FLAC": 1, "MP3": 0})
        self.assertEqual(self.titles(show="trash", artist="gone", offset="1"), ["mine", "orphan"])
        report = self.ask(show="trash", q="mine", reason="orphan")
        # The other reasons keep their numbers, so the choice says what each of them would show.
        self.assertEqual((report["tracks"], report["counts"]["trash"], report["counts"]["reason"]["replaced"], report["size_bytes"]), ([], 1, 1, 0))
        # The library's own filters end in the trash, so its number leaves them out too.
        self.assertEqual(self.ask(playlist="one", status="missing", new="1")["counts"]["trash"], 3)
        self.assertEqual(self.ask(format="mp3", q="better")["counts"]["trash"], 1)
        self.assertEqual(track_manager.manager_response(self.config, {"show": "trash", "reason": "other"})[0], 400)

    def test_rows_in_the_trash_are_refreshed_but_never_changed(self):
        self.publish(self.trashed("orphan", "orphan_trash"))
        [row] = self.ask(show="trash")["tracks"]
        self.assertEqual([found["title"] for found in self.ask(show="trash", ids=row["id"])["tracks"]], ["orphan"])
        self.assertEqual(self.ask(show="trash", ids_only="1")["actions"], {})
        code, result = track_manager.manager_action(self.config, "delete", [row["id"]], delete="trash")
        self.assertEqual((code, result["done"], list(result["skipped"])), (200, 0, [row["id"]]))

    def test_without_a_usable_report(self):
        counts = self.ask()["counts"]
        self.assertFalse("trash" in counts or "leaving" in counts["library"])
        state_store.save_orphan_report({"tracks": [None, 5, {"file": 5, "status": "in_trash"}, {"file": "a.flac", "status": "waiting"},
                                                   {"file": "b.flac", "status": "in_trash", "size_bytes": "x", "archived_at": 5, "artists": [5], "playlists": "x",
                                                    "archive_reason": ["x"]},
                                                   {"file": "../c.flac", "status": "waiting", "eligible_at": "2027-01-02T00:00:00+00:00"}]})
        self.assertEqual((self.titles(show="trash"), self.titles(library="leaving")), (["b"], []))
        self.assertIsNone(self.ask(show="trash")["size_bytes"])
        (state_store.STATE_DIR / ".orphan-report.json").write_text("damaged")
        counts = self.ask()["counts"]
        self.assertEqual((counts["library"]["leaving"], counts["trash"], self.ask()["total"]), (None, None, 4))

