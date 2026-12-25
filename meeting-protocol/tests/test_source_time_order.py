"""Chronological order is required for new timed transcript imports, not legacy replay."""
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import patch

from test_review import basic_inputs, submit
from mp_io import META, TEXT, load, put, sha256
import project_flow as flow
import publication
import review
import source_text


SKILL = Path(__file__).resolve().parents[1]
OUT_OF_ORDER = ("1\n00:00:30,000 --> 00:00:31,000\nПроверить комплектность завтра.\n\n"
                "2\n00:00:10,000 --> 00:00:11,000\nУточняю срок, только в пятницу.\n")


class SourceTimeOrder(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def inputs(self, folder, name, text):
        folder.mkdir(exist_ok=True)
        book = folder / "План.xlsx"
        shutil.copyfile(SKILL / "assets/demo/input.xlsx", book)
        source = folder / name
        put(source, text)
        return book, source

    def test_out_of_order_srt_vtt_txt_rejected_before_committing_case(self):
        samples = {
            "bad.srt": OUT_OF_ORDER,
            "bad.vtt": "WEBVTT\n\n" + OUT_OF_ORDER.replace(",", "."),
            "bad.txt": "[00:30] Проверить комплектность завтра.\n\n"
                       "Комментарий без таймкода.\n\n"
                       "[00:10] Уточняю срок, только в пятницу."
        }
        for name, content in samples.items():
            with self.subTest(name=name):
                root = self.root / name
                book, source = self.inputs(root, name, content)
                before = {p: sha256(p) for p in (book, source)}
                with self.assertRaises(ValueError):
                    flow.start(root, sources=[name])
                self.assertEqual([], list(flow.all_cases(root)))
                self.assertFalse((root / flow.ph.CURRENT_NAME).exists())
                self.assertEqual(before, {p: sha256(p) for p in before})

    def test_equal_starts_and_overlaps_do_not_invent_new_order(self):
        samples = {
            "same.srt": "1\n00:00:01,000 --> 00:00:04,000\nA: Да.\n\n"
                        "2\n00:00:01,000 --> 00:00:03,000\nB: Проверить.\n\n"
                        "3\n00:00:02,000 --> 00:00:05,000\nA: Нет.",
            "mixed.txt": "[00:10] Проверить.\n\nБез времени.\n\n[00:10] Сверить."
        }
        for name, content in samples.items():
            with self.subTest(name=name):
                root = self.root / name
                _, source = self.inputs(root, name, content)
                value = flow.start(root, sources=[name])
                self.assertEqual("transcript_ready", value["stage"])
                case = flow.meeting_path(root, value["case_id"])
                entries = load(case / TEXT / "merged-transcript.json")
                expected = [1000, 1000, 2000] if name.endswith(".srt") else [10000, None, 10000]
                self.assertEqual(expected, [e["start_ms"] for e in entries])

    def test_new_alias_with_bad_timing_rejected(self):
        book, source = self.inputs(self.root, "normal.txt", "Проверить.")
        first = flow.start(self.root, sources=[source.name])
        alias = self.root / "bad.srt"
        put(alias, OUT_OF_ORDER)
        before = sha256(alias)
        with self.assertRaises(ValueError):
            flow.alias(self.root, first["case_id"], alias.name, "Подтверждена копия")
        self.assertEqual(before, sha256(alias))
        self.assertFalse((self.root / META / "registry/aliases.json").exists())

    def test_existing_legacy_archive_keeps_original_map_and_verifies(self):
        _, source = self.inputs(self.root, "legacy.srt", OUT_OF_ORDER)
        # Reproduce the old import before the new order constraint existed.
        with patch.object(source_text, "require_chronological_order", create=True):
            started = flow.start(self.root, sources=[source.name])
        case = flow.meeting_path(self.root, started["case_id"])
        blind, draft = basic_inputs(case)
        draft["constraints"][0].update(kind="уточнение", clarification={
            "fields": ["J"], "reason": "Первоначальный относительный срок заменён"})
        draft["items"][0].update(due_raw="в пятницу", conditions=[])
        op = draft["operations"][0]
        op["values"]["J"] = "Срок: в пятницу."
        earlier, later = draft["items"][0]["evidence"], draft["constraints"][0]["evidence"]
        op["field_evidence"] = {"C": earlier, "D": earlier, "I": earlier, "J": earlier + later}
        judgment = submit(self.root, case, blind, draft)
        review.decide(self.root, case, judgment)
        publication.publish(self.root, case)
        before = {p: sha256(p) for p in (case / TEXT).rglob("*") if p.is_file()}
        self.assertEqual("match", publication.verify_project(self.root)["history"]["current_state"])
        self.assertEqual(before, {p: sha256(p) for p in before})
        repeat = flow.start(self.root, sources=[source.name])
        self.assertEqual("repeat", repeat["action"])
        self.assertEqual(case.name, repeat["case_id"])


if __name__ == "__main__":
    unittest.main()
