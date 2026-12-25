import contextlib
import io
import json
import os
import sys
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit


sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import ytptube_setup


KEY = "ytp_fixture-key"


class FakeYTPTube:
    """Answers like the preset API of YTPTube 2.8.6."""

    def __init__(self, *presets):
        self.presets = [{"id": number, "name": f"built_in_{number}", "cli": "", "template": ""} for number in range(3)]
        self.presets += presets
        self.created = []
        self.refuse_new = False

    def __enter__(self):
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def reply(self, code, payload):
                data = json.dumps(payload).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def handle_any(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                url = urlsplit(self.path)
                if self.headers.get("Authorization") != f"Bearer {KEY}":
                    return self.reply(401, {"error": "Unauthorized"})
                if url.path != "/api/presets/":
                    return self.reply(404, {"error": "Not found"})
                if self.command == "POST":
                    if fake.refuse_new:
                        return self.reply(400, {"error": "Failed to validate preset."})
                    fake.created.append(json.loads(body))
                    return self.reply(200, fake.created[-1])
                # Small pages, so that the preset isn't on the first one.
                page, pages = int(parse_qs(url.query).get("page", ["1"])[0]), (len(fake.presets) + 1) // 2
                self.reply(200, {"items": fake.presets[page * 2 - 2:page * 2], "pagination": {
                    "page": page, "per_page": 2, "total": len(fake.presets), "total_pages": pages}})

            do_GET = do_POST = do_PUT = do_PATCH = do_DELETE = handle_any

            def log_message(self, *_args):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        threading.Thread(target=self.server.serve_forever, args=(0.01,), daemon=True).start()
        return self

    def __exit__(self, *_args):
        self.server.shutdown()
        self.server.server_close()


class YTPTubeSetupTests(unittest.TestCase):
    def setUp(self):
        self.key_file = Path(self.enterContext(TemporaryDirectory())) / "key"
        self.key_file.write_text(KEY + "\n")

    def run_setup(self, url, **environment):
        output = io.StringIO()
        with (
            patch.dict(os.environ, {"BEETLIST_YTPTUBE_URL": url, "BEETLIST_YTPTUBE_API_KEY_FILE": str(self.key_file), **environment}),
            contextlib.redirect_stdout(output), contextlib.redirect_stderr(output),
        ):
            code = ytptube_setup.main()
        self.assertNotIn(KEY, output.getvalue())
        return code, output.getvalue()

    def existing(self, **changes):
        return {"id": 9, **ytptube_setup.suggested_preset("beetlist-opus"), **changes}

    def test_a_new_preset_makes_one_opus_file_with_a_unique_name(self):
        with FakeYTPTube() as server:
            code, output = self.run_setup(server.url)
        self.assertEqual(code, 0)
        [created] = server.created
        self.assertEqual(created["name"], "beetlist-opus")
        self.assertIn("--extract-audio --audio-format opus", created["cli"])
        self.assertIn("%(id)s", created["template"])
        self.assertIn("Created the preset beetlist-opus", output)

    def test_the_configured_name_is_used(self):
        with FakeYTPTube() as server:
            self.assertEqual(self.run_setup(server.url, BEETLIST_YTPTUBE_PRESET="music")[0], 0)
        self.assertEqual(server.created[0]["name"], "music")

    def test_an_equal_preset_is_left_alone(self):
        with FakeYTPTube(self.existing()) as server:
            code, output = self.run_setup(server.url)
        self.assertEqual((code, server.created), (0, []))
        self.assertIn("is ready", output)

    def test_another_preset_that_makes_opus_is_kept_and_compared(self):
        cli = "-x --audio-format=opus --proxy http://user:secret@proxy:1 --embed-thumbnail"
        with FakeYTPTube(self.existing(cli=cli, template="%(title)s.%(ext)s")) as server:
            code, output = self.run_setup(server.url)
        self.assertEqual((code, server.created), (0, []))
        for expected in ("didn't change it", "--format", "--proxy", "--embed-thumbnail", "template"):
            self.assertIn(expected, output)
        self.assertNotIn("--extract-audio", output)
        self.assertNotIn("secret", output)

    def test_an_archive_is_refused_only_where_finished_downloads_are_deleted(self):
        archive = self.existing(cli=f"{ytptube_setup.CLI} --download-archive /config/private.log")
        with FakeYTPTube(archive) as server:
            self.assertEqual(self.run_setup(server.url)[0], 0)
            code, output = self.run_setup(server.url, BEETLIST_YTPTUBE_REMOVE_FINISHED="1")
        self.assertEqual((code, server.created), (1, []))
        self.assertIn("Use the preset without --download-archive", output)
        self.assertNotIn("private", output)

    def test_a_preset_that_makes_no_opus_files_is_refused(self):
        for cli in ("", "--extract-audio --audio-format mp3", "--audio-format opus", "--extract-audio 'open"):
            with self.subTest(cli=cli), FakeYTPTube(self.existing(cli=cli)) as server:
                code, output = self.run_setup(server.url)
                self.assertEqual((code, server.created), (1, []))
                self.assertIn("can't use it", output)

    def test_problems_are_explained(self):
        with FakeYTPTube() as server:
            self.key_file.write_text("wrong")
            code, output = self.run_setup(server.url)
            self.assertEqual(code, 1)
            self.assertIn("refused the API key", output)
            self.key_file.write_text(KEY)
            server.refuse_new = True
            code, output = self.run_setup(server.url)
            self.assertEqual(code, 1)
            self.assertIn("HTTP 400", output)
        code, output = self.run_setup(server.url)
        self.assertEqual(code, 1)
        self.assertIn("can't reach YTPTube", output)
        self.key_file.unlink()
        self.assertEqual(self.run_setup(server.url)[0], 1)
        self.assertEqual(self.run_setup("")[0], 1)


if __name__ == "__main__":
    unittest.main()
