import json
import sqlite3
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import playlist_order
import state_store
import status_api
from playlist_config import import_playlist_settings, load_playlists, open_settings


class PlaylistOrderTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.yaml, self.config = self.root / "playlists.yaml", self.root / "settings.sqlite3"
        self.yaml.write_text("playlists:\n" + "".join(
            f"  - {{name: {name}, playlist_id: {name}-id, m3u_name: {name}.m3u8}}\n" for name in ("beta", "alpha", "delta", "gamma")))
        import_playlist_settings(self.yaml, self.config)
        self.enterContext(patch.object(state_store, "STATE_DIR", self.root / "state"))

    def shown(self, config=None):
        code, payload = status_api.status_response(config or self.config)
        self.assertEqual(code, 200, payload)
        return " ".join(row["playlist_id"].removesuffix("-id") for row in payload["playlists"])

    def save(self, sort, *names, code=200):
        body = {"sort": sort, **({"order": [name + "-id" for name in names]} if names else {})}
        answer, result = playlist_order.change_order(self.config, body)
        self.assertEqual(answer, code, result)
        return result

    def add(self, name):
        with open_settings(self.config, mode="rw") as db, db:
            db.execute("INSERT INTO playlists (spotify_id, config) VALUES (?, ?)",
                       (name + "-id", json.dumps({"name": name, "playlist_id": name + "-id", "m3u_name": name + ".m3u8"})))

    def test_the_present_order_stays_without_a_choice(self):
        self.assertEqual(self.shown(), "beta alpha delta gamma")
        self.assertEqual(self.shown(self.yaml), "beta alpha delta gamma")
        payload = status_api.status_response(self.config)[1]
        self.assertEqual(payload["playlist_order"], {"sort": "oldest", "custom": False})

    def test_every_order(self):
        self.save("newest")
        self.assertEqual(self.shown(), "gamma delta alpha beta")
        state_store.save_playlist_state("beta-id", {"name": "Élan", "tracks": []})
        self.save("name")
        self.assertEqual(self.shown(), "alpha delta beta gamma")
        result = self.save("custom", "delta", "beta", "gamma", "alpha")
        self.assertEqual(result, {"sort": "custom", "custom": True, "order": ["delta-id", "beta-id", "gamma-id", "alpha-id"]})
        self.assertEqual(self.shown(), "delta beta gamma alpha")
        # Another choice keeps the operator's order for later.
        self.assertEqual(self.save("oldest")["custom"], True)
        self.assertEqual(self.save("custom")["order"][0], "delta-id")

    def test_the_monitor_keeps_its_own_order(self):
        self.save("custom", "gamma", "delta", "alpha", "beta")
        self.assertEqual([row["name"] for row in load_playlists(self.config)], ["beta", "alpha", "delta", "gamma"])

    def test_new_and_removed_playlists(self):
        self.save("custom", "gamma", "delta", "alpha", "beta")
        self.add("new")
        self.add("newer")
        self.assertEqual(self.shown(), "newer new gamma delta alpha beta")
        with open_settings(self.config, mode="rw") as db, db:
            db.execute("DELETE FROM playlists WHERE spotify_id = 'delta-id'")
        self.assertEqual(self.shown(), "newer new gamma alpha beta")
        # A page that was opened earlier still names the removed playlist and doesn't know the new ones.
        self.save("custom", "delta", "beta", "alpha", "gamma")
        self.assertEqual(self.shown(), "newer new beta alpha gamma")
        self.add("delta")
        self.assertEqual(self.shown(), "delta newer new beta alpha gamma")

    def test_a_list_without_a_saved_order_starts_with_the_newest(self):
        self.save("custom")
        self.assertEqual(self.shown(), "gamma delta alpha beta")

    def test_wrong_requests_change_nothing(self):
        self.save("name")
        for body in (None, [], {}, {"sort": "size"}, {"sort": ["name"]}, {"sort": "custom", "order": "x"}, {"sort": "custom", "order": [1]},
                     {"sort": "custom", "order": ["beta-id", "beta-id"]}, {"sort": "custom", "order": ["x"] * 20000}, {"sort": "name", "more": 1}):
            with self.subTest(body=str(body)[:60]):
                self.assertEqual(playlist_order.change_order(self.config, body)[0], 400)
        self.assertEqual(self.shown(), "alpha beta delta gamma")
        self.assertEqual(playlist_order.change_order(self.yaml, {"sort": "name"})[0], 503)

    def test_a_damaged_choice_falls_back_to_the_present_order(self):
        self.save("custom", "gamma", "delta", "alpha", "beta")
        for sort, order in (("size", "[]"), ("custom", "damaged"), ("custom", '{"a": 1}')):
            db = sqlite3.connect(self.config)
            with db:
                db.execute("UPDATE playlist_order SET sort = ?, custom = ?", (sort, order))
            db.close()
            self.assertIn(self.shown(), ("beta alpha delta gamma", "gamma delta alpha beta"))


if __name__ == "__main__":
    unittest.main()
