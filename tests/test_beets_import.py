import os
import pty
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "app"))

import beets_import


class BeetsOutputTests(TestCase):
    def run_import(self, code):
        file = Path(self.enterContext(TemporaryDirectory())) / "song.flac"
        file.touch()
        with patch.object(beets_import, "IMPORT", [sys.executable, "-c", code]), patch.object(beets_import, "reuse_library_cover"):
            beets_import.import_downloads([file])

    def test_a_failed_import_keeps_the_output_of_beets(self):
        with self.assertLogs("beets_import", "ERROR") as logged, self.assertRaises(subprocess.CalledProcessError):
            self.run_import("import sys; print('first'); print('no permission', file=sys.stderr); sys.exit(3)")
        self.assertEqual(logged.records[0].getMessage(), "Beets could not import the files (exit code 3).")
        self.assertIn("first", logged.records[0].details)
        self.assertIn("no permission", logged.records[0].details)

    def test_a_question_of_beets_can_be_answered_in_a_terminal(self):
        main, terminal = pty.openpty()
        self.addCleanup(os.close, main)
        with open(terminal, "r+b", buffering=0) as window, patch.object(sys, "stdin", window), patch.object(beets_import.subprocess, "run") as run:
            self.run_import("")
        self.assertEqual(run.call_args.kwargs, {"check": True})

    def test_a_question_without_a_terminal_ends_the_import(self):
        with self.assertLogs("beets_import", "ERROR") as logged, self.assertRaises(subprocess.CalledProcessError):
            self.run_import("input('Keep all? ')")
        self.assertIn("Keep all?", logged.records[0].details)

    def test_a_successful_import_is_a_routine_line(self):
        with self.assertLogs("beets_import", "DEBUG") as logged:
            self.run_import(r"import sys; sys.stdout.buffer.write(b'imported \xff')")
        self.assertEqual([record.levelname for record in logged.records], ["DEBUG"])
        self.assertIn("imported", logged.records[0].details)
