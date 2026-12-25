"""Regression cases for exported text and subtitle provenance."""
from pathlib import Path
import tempfile
import sys
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import source_text

class SourceExportSafetyTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def convert(self, name, text):
        path = self.root / name
        path.write_text(text, encoding="utf-8")
        return source_text.canonical_export(path)

    def test_inverted_text_interval_is_rejected(self):
        with self.assertRaises(ValueError):
            self.convert("text.txt", "[00:20 - 00:10] A: Ошибка.")

    def test_standard_webvtt_labels_are_reported_without_rewriting_text(self):
        data, rows = self.convert("clip.vtt", "WEBVTT\n\n"
             "00:00:00.000 --> 00:00:01.000\n<v Иванов>Проверить.</v>\n\n"
             "00:00:01.000 --> 00:00:02.000\n<v Петров>Согласовать.</v>\n")
        self.assertIn(b"<v ", data)
        self.assertEqual(["Иванов", "Петров"], [r["speaker"] for r in rows])
        self.assertEqual(["reported", "reported"], [r["speaker_status"] for r in rows])

    def test_multiple_voice_tags_not_guessed_as_one_speaker(self):
        _, rows = self.convert("clip.vtt", "WEBVTT\n\n"
             "00:00:00.000 --> 00:00:01.000\n<v Иванов>Да.</v>\n<v Петров>Нет.</v>\n")
        self.assertIsNone(rows[0]["speaker"])
        self.assertEqual("unknown", rows[0]["speaker_status"])

    def test_point_timestamp_and_overlapping_subtitles_remain_valid(self):
        _, rows = self.convert("text.txt", "[00:20] A: Проверить.")
        self.assertEqual(20000, rows[0]["start_ms"])
        self.assertIsNone(rows[0]["end_ms"])
        _, rows = self.convert("two.srt", "1\n00:00:01,000 --> 00:00:03,000\nA: Да.\n\n"
                             "2\n00:00:02,000 --> 00:00:04,000\nB: Нет.\n")
        self.assertEqual([1000, 2000], [r["start_ms"] for r in rows])
