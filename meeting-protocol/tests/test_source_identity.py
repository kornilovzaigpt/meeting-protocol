"""Conservative source identity: equal words are not proof of the same event."""
from pathlib import Path
import tempfile
import shutil
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import project_flow as flow

class SourceIdentityTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        shutil.copyfile(SCRIPTS.parent / "assets/demo/input.xlsx", self.root / "План.xlsx")

    def srt(self, name, begin, end, *, bom=False):
        text = f"1\n00:00:{begin},000 --> 00:00:{end},000\nA: Проверить.\n"
        (self.root / name).write_bytes((b"\xef\xbb\xbf" if bom else b"") + text.encode())

    def start(self, name, day=None):
        return flow.start(self.root, sources=[name], meeting_date=day,
                          date_basis="Явно указана владельцем" if day else None)

    def test_equal_words_different_srt_times_are_not_silent_repeat(self):
        self.srt("first.srt", "01", "02")
        first = self.start("first.srt", "2026-12-01")
        self.srt("second.srt", "31", "32")
        result = self.start("second.srt", "2026-12-02")
        self.assertEqual("clarify", result["action"])
        self.assertEqual(1, len(list(flow.all_cases(self.root))))
        self.assertEqual(first["case_id"], list(flow.all_cases(self.root))[0][0].name)

    def test_inspect_ambiguous_subtitle_without_date(self):
        self.srt("first.srt", "01", "02")
        self.start("first.srt")
        self.srt("second.srt", "31", "32")
        result = flow.selection(self.root, sources=["second.srt"])
        self.assertTrue(result["questions"])
        self.assertEqual("clarify", self.start("second.srt")["action"])

    def test_same_srt_export_with_bom_is_repeat_or_resume(self):
        self.srt("first.srt", "01", "02")
        first = self.start("first.srt", "2026-12-01")
        self.srt("copy.srt", "01", "02", bom=True)
        result = self.start("copy.srt", "2026-12-01")
        self.assertEqual("resume", result["action"])
        self.assertEqual(first["case_id"], result["case_id"])

    def test_exact_same_source_conflicting_date_requires_clarification(self):
        self.srt("first.srt", "01", "02")
        first = self.start("first.srt", "2026-12-01")
        result = self.start("first.srt", "2026-12-02")
        self.assertEqual("clarify", result["action"])
        self.assertEqual(1, len(list(flow.all_cases(self.root))))

    def test_confirmed_alias_of_timed_export_remains_known(self):
        self.srt("first.srt", "01", "02")
        first = self.start("first.srt", "2026-12-01")
        self.srt("copy.srt", "31", "32")
        flow.alias(self.root, first["case_id"], "copy.srt", "Проверена связь с той же записью")
        result = self.start("copy.srt", "2026-12-01")
        self.assertEqual("resume", result["action"])
        self.assertEqual(first["case_id"], result["case_id"])
