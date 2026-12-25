"""Regression: an unrelated damaged export must not block a valid input."""
from pathlib import Path
import tempfile
import shutil
import subprocess
import json
import sys
import unittest
from zipfile import ZipFile

SKILL = Path(__file__).resolve().parents[1]
SCRIPT = SKILL / "scripts/meeting.py"

class SelectionReadErrorTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", self.root / "План.xlsx")
        (self.root / "valid.txt").write_text("Проверить документы.", encoding="utf-8")

    def invoke(self, *args):
        return subprocess.run([sys.executable, "-B", "-X", "utf8", str(SCRIPT),
                               "--project", str(self.root), *args],
                              capture_output=True, text=True, encoding="utf-8")

    def assert_isolated(self):
        report = self.invoke("inspect", "--source", "valid.txt")
        self.assertEqual(0, report.returncode, report.stderr)
        payload = json.loads(report.stdout)
        self.assertEqual(["valid.txt"], payload["sources"])
        bad = next(x for x in payload["new"] if "bad.docx" in x["paths"])
        self.assertTrue(bad["read_error"])
        invalid = self.invoke("start", "--source", "bad.docx")
        self.assertEqual(2, invalid.returncode, invalid.stderr)
        self.assertTrue(json.loads(invalid.stderr)["error"])
        valid = self.invoke("start", "--source", "valid.txt")
        self.assertEqual(0, valid.returncode, valid.stderr)
        self.assertEqual("transcript_ready", json.loads(valid.stdout)["stage"])

    def test_bad_zip_does_not_block_explicit_good_text(self):
        (self.root / "bad.docx").write_bytes(b"not a zip")
        self.assert_isolated()

    def test_bad_xml_returns_structured_error_and_valid_text_still_works(self):
        with ZipFile(self.root / "bad.docx", "w") as archive:
            archive.writestr("word/document.xml", b"<broken")
        self.assert_isolated()

    def test_incomplete_docx_reports_error_and_valid_text_still_works(self):
        with ZipFile(self.root / "bad.docx", "w") as archive:
            archive.writestr("other.xml", b"<other/>")
        self.assert_isolated()
