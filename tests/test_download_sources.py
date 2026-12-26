import importlib
import os
import sqlite3
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch


APP_DIR = Path(__file__).resolve().parents[1] / "app"
CONNECTED = {
    "BEETLIST_DOWNLOADER_EXECUTABLE": "/downloader", "BEETLIST_YTPTUBE_URL": "http://ytptube.example",
    "BEETLIST_YTPTUBE_API_KEY_FILE": "/run/key", "BEETLIST_SLSKD_URL": "http://slskd.example",
    "BEETLIST_SLSKD_API_KEY_FILE": "/run/key", "BEETLIST_SLSKD_DOWNLOAD_DIR": "/downloads",
}
# The settings code of v0.7.0 reads these tables after a rollback.
OLD_TABLES = """
    CREATE TABLE fallback_settings (id INTEGER PRIMARY KEY CHECK (id = 1), search_enabled INTEGER NOT NULL, auto_import INTEGER NOT NULL);
    CREATE TABLE replacement_fallback_settings (id INTEGER PRIMARY KEY CHECK (id = 1), search_enabled INTEGER NOT NULL);
"""


class DownloadSourcesTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.object(sys, "path", [str(APP_DIR), *sys.path]))
        self.sources = importlib.import_module("download_sources")
        clean = {key: value for key, value in os.environ.items()
                 if key not in CONNECTED and key != "BEETLIST_STAGE_LOSSLESS_UPGRADES"}
        self.enterContext(patch.dict(os.environ, clean, clear=True))
        yaml = self.root / "playlists.yaml"
        yaml.write_text("playlists:\n  - {name: One, playlist_id: one, m3u_name: One.m3u8}\n")
        self.yaml, self.config = yaml, self.root / "settings.sqlite3"
        importlib.import_module("playlist_config").import_playlist_settings(yaml, self.config)

    def form(self, *, missing="lossless soulseek web", upgrade="lossless soulseek", incorrect="lossless soulseek web",
             upgrades="automatic", import_web=False, review_soulseek=True, review_soulseek_upgrades=True,
             keep_slskd_history=False):
        """A leading minus turns a source off."""
        return {"steps": {kind: [{"source": name.removeprefix("-"), "enabled": not name.startswith("-")} for name in steps.split()]
                          for kind, steps in (("missing", missing), ("upgrade", upgrade), ("incorrect", incorrect))},
                "upgrades": upgrades, "import_web": import_web,
                "review_soulseek": review_soulseek, "review_soulseek_upgrades": review_soulseek_upgrades,
                "keep_slskd_history": keep_slskd_history}

    def sql(self, script):
        with sqlite3.connect(self.config) as db:
            db.executescript(script)
        db.close()

    def old_choices(self):
        with sqlite3.connect(self.config) as db:
            rows = (*db.execute("SELECT search_enabled, auto_import FROM fallback_settings").fetchone(),
                    *db.execute("SELECT search_enabled FROM replacement_fallback_settings").fetchone())
        db.close()
        return tuple(map(bool, rows))

    def test_an_installation_without_choices_keeps_todays_order(self):
        for config in (self.config, self.yaml):
            with self.subTest(config.suffix):
                self.assertEqual(self.sources.load_settings(config).public(), self.form(incorrect="lossless soulseek -web", upgrades="ask"))
        with patch.dict(os.environ, {"BEETLIST_STAGE_LOSSLESS_UPGRADES": "1"}):
            self.assertEqual(self.sources.load_settings(self.config).upgrades, "automatic")
            self.assertEqual(self.sources.load_settings(self.yaml).upgrades, "automatic")
            # The dashboard doesn't have the variable. It passes on what the monitor reported.
            self.assertEqual(self.sources.load_settings(self.config, automatic=False).upgrades, "ask")

    def test_the_old_fallback_choices_are_kept(self):
        self.sql(OLD_TABLES)
        for search, automatic, replacement in ((1, 0, 0), (1, 1, 1), (0, 0, 1), (0, 1, 0)):
            with self.subTest(search=search, automatic=automatic, replacement=replacement):
                self.sql(f"REPLACE INTO fallback_settings VALUES (1, {search}, {automatic});"
                         f"REPLACE INTO replacement_fallback_settings VALUES (1, {replacement});")
                settings = self.sources.load_settings(self.config)
                self.assertEqual("web" in settings.enabled("missing"), bool(search))
                self.assertEqual("web" in settings.enabled("incorrect"), bool(replacement))
                self.assertEqual(settings.import_web, bool(search and automatic))

    def test_saved_choices_come_back(self):
        form = self.form(missing="web -soulseek lossless", upgrade="-lossless soulseek", incorrect="web lossless -soulseek",
                         upgrades="never", import_web=True)
        self.assertEqual(self.sources.save_settings(self.config, form).public(), form)
        settings = self.sources.load_settings(self.config, automatic=True)
        self.assertEqual(settings.public(), form)
        self.assertEqual(settings.enabled("missing"), ("web", "lossless"))
        self.assertEqual(self.sources.save_settings(self.config, self.form()).public(), self.form())

    def test_a_rollback_keeps_the_ytptube_choices(self):
        self.sources.save_settings(self.config, self.form(missing="web lossless soulseek", import_web=True))
        self.assertEqual(self.old_choices(), (True, True, True))
        self.sources.save_settings(self.config, self.form(missing="lossless soulseek -web", incorrect="lossless soulseek -web"))
        self.assertEqual(self.old_choices(), (False, False, False))

    def test_import_without_review_needs_the_search(self):
        self.assertFalse(self.sources.save_settings(self.config, self.form(missing="lossless soulseek -web", import_web=True)).import_web)

    def test_the_soulseek_reviews_are_saved(self):
        for reviews in ({"review_soulseek": False}, {"review_soulseek_upgrades": False}):
            form = self.form(**reviews)
            self.assertEqual(self.sources.save_settings(self.config, form).public(), form)
            self.assertEqual(self.sources.load_settings(self.config, automatic=True).public(), form)
        # A page from before an update doesn't name them. Files wait for review then.
        old = {key: value for key, value in self.form().items() if not key.startswith("review")}
        self.assertEqual(self.sources.save_settings(self.config, old).public(), self.form())

    def test_the_slskd_history_choice_is_saved(self):
        form = self.form(keep_slskd_history=True)
        self.assertEqual(self.sources.save_settings(self.config, form).public(), form)
        self.assertEqual(self.sources.load_settings(self.config, automatic=True).public(), form)
        # The version before this one replaces its row in this table by position after a rollback.
        self.sql("INSERT OR REPLACE INTO soulseek_review VALUES (1, 0, 0)")
        # A page from before the update doesn't know the choice, so it can't change it.
        old = {key: value for key, value in self.form().items() if key != "keep_slskd_history"}
        self.assertTrue(self.sources.save_settings(self.config, old).keep_slskd_history)
        self.assertFalse(self.sources.save_settings(self.config, self.form()).keep_slskd_history)

    def test_import_without_review_needs_soulseek(self):
        off = self.form(missing="lossless -soulseek web", upgrade="lossless -soulseek", review_soulseek=False, review_soulseek_upgrades=False)
        settings = self.sources.save_settings(self.config, off)
        self.assertTrue(settings.review_soulseek and settings.review_soulseek_upgrades)

    def test_invalid_choices_are_refused_and_change_nothing(self):
        self.sources.save_settings(self.config, self.form(upgrades="never"))
        form = self.form()
        invalid = [None, [], {}, {**form, "more": True}, {**form, "upgrades": "sometimes"}, {**form, "upgrades": ["ask"]},
                   {**form, "import_web": 1}, {**form, "review_soulseek": 1}, {**form, "keep_slskd_history": 0}, {**form, "review_soulseek_upgrades": None}, {**form, "steps": []}, {**form, "steps": {"missing": form["steps"]["missing"]}},
                   self.form(missing="lossless soulseek"), self.form(missing="lossless soulseek web web"),
                   self.form(missing="lossless soulseek radio"), self.form(upgrade="soulseek lossless"),
                   self.form(incorrect="lossless soulseek"), self.form(incorrect="lossless web")]
        for step in ("web", {"source": "web"}, {"source": "web", "enabled": 1}, {"source": ["web"], "enabled": True},
                     {"source": "web", "enabled": True, "position": 1}):
            invalid.append({**form, "steps": {**form["steps"], "missing": [*form["steps"]["missing"][:2], step]}})
        for values in invalid:
            with self.subTest(values), self.assertRaises(ValueError):
                self.sources.save_settings(self.config, values)
        self.assertEqual(self.sources.load_settings(self.config).public(), self.form(upgrades="never"))

    def test_a_source_without_a_saved_choice_gets_its_default(self):
        self.sources.save_settings(self.config, self.form(missing="web lossless -soulseek", upgrades="never"))
        self.sql("DELETE FROM download_sources WHERE kind='missing' AND source='lossless';"
                 "INSERT INTO download_sources VALUES ('missing', 'radio', 0, 1), ('party', 'web', 0, 1);"
                 "DELETE FROM upgrade_settings;")
        settings = self.sources.load_settings(self.config, automatic=True)
        self.assertEqual(settings.steps["missing"], (("web", True), ("soulseek", False), ("lossless", True)))
        self.assertEqual(settings.upgrades, "automatic")

    def test_soulseek_joins_older_choices_for_incorrect_tracks(self):
        for saved, order in (("lossless soulseek -web", "lossless soulseek -web"), ("web soulseek -lossless", "web -lossless soulseek")):
            with self.subTest(saved):
                self.sources.save_settings(self.config, self.form(incorrect=saved))
                # Before this version, Soulseek had no place there.
                self.sql("DELETE FROM download_sources WHERE kind='incorrect' AND source='soulseek'")
                self.assertEqual(self.sources.load_settings(self.config).public()["steps"], self.form(incorrect=order)["steps"])

    def test_the_plan_has_the_enabled_and_connected_sources(self):
        self.sources.save_settings(self.config, self.form(missing="web lossless -soulseek"))
        self.assertEqual(self.sources.plan(self.config, "missing"), ())
        with patch.dict(os.environ, CONNECTED):
            self.assertEqual(self.sources.connected(), {"lossless", "soulseek", "web"})
            self.assertEqual(self.sources.plan(self.config, "missing"), ("web", "lossless"))
            self.assertEqual(self.sources.plan(self.config, "upgrade"), ("lossless", "soulseek"))
            os.environ.pop("BEETLIST_DOWNLOADER_EXECUTABLE")
            self.assertEqual(self.sources.plan(self.config, "missing"), ("web",))
            self.assertEqual(self.sources.plan(self.config, "upgrade"), ("soulseek",))
            os.environ["BEETLIST_DOWNLOADER_EXECUTABLE"] = " "
            self.assertNotIn("lossless", self.sources.connected())

    def test_no_upgrades_means_an_empty_plan(self):
        with patch.dict(os.environ, CONNECTED):
            for mode, expected in (("automatic", ("lossless", "soulseek")), ("ask", ("lossless", "soulseek")), ("never", ())):
                self.sources.save_settings(self.config, self.form(upgrades=mode))
                self.assertEqual(self.sources.plan(self.config, "upgrade"), expected)

    def test_the_sources_after_soulseek(self):
        with patch.dict(os.environ, CONNECTED):
            for missing, before, after in (("lossless soulseek web", ("lossless",), ("web",)),
                                           ("web soulseek lossless", ("web",), ("lossless",)),
                                           ("soulseek -lossless web", (), ("web",)),
                                           ("web lossless soulseek", ("web", "lossless"), ()),
                                           # Someone turned it off while it had its turn. The others still get theirs once.
                                           ("lossless -soulseek web", ("lossless",), ("web",))):
                with self.subTest(missing):
                    self.sources.save_settings(self.config, self.form(missing=missing))
                    self.assertEqual(self.sources.around_soulseek(self.config), (before, after))


if __name__ == "__main__":
    unittest.main()
