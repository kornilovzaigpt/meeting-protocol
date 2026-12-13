from pathlib import Path
import tempfile
import shutil
import unittest
from unittest.mock import patch
import sys
import json

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import test_review as fixtures
import publication as pub
import history_index
import review
import project_flow as flow
import protocol_history as ph
from mp_io import put, load, META, INPUT, TEXT, ITEMS, REVIEWS, DECISIONS, digest, sha256


class IntegratedTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "Проект"
        self.root.mkdir()
        self.current = self.root / ph.CURRENT_NAME
        self.case = fixtures.new_case(self.root)
        self.original = self.root / "План.xlsx"
        self.h = sha256(self.original)

    def test_move_second_meeting_edit_query_and_correction(self):
        fixtures.decide_basic(self.root, self.case)
        first = pub.publish(self.root, self.case)
        self.assertEqual(self.h, sha256(self.original))
        self.assertEqual("match", pub.verify_project(self.root)["history"]["current_state"])
        self.assertEqual(first, pub.publish(self.root, self.case))
        self.assertEqual("no_new_input", flow.start(self.root)["action"])
        row = ph.read_rows(self.current.read_bytes())[12]
        key = row["B"]
        self.assertEqual("Дата не установлена", row["K"])
        self.assertNotIn("F", row)
        edited, _ = ph.edit_workbook(self.current.read_bytes(), [
            {"op": "UPDATE", "task_id": key, "row": 12, "values": {"C": "Учебная группа", "F": 47500}}])
        self.current.write_bytes(edited)
        self.assertEqual("manual", next(g for g in flow.selection(self.root)["candidates"]
                                       if ph.CURRENT_NAME in g["paths"])["status"])
        self.assertEqual("modified", pub.verify_project(self.root)["history"]["current_state"])
        second = fixtures.new_case(self.root, "Срок проверки переносим на 1 марта 2030 года.")
        self.assertTrue(load(second / INPUT / "workbook-changes.json"))

        def update(draft):
            draft["operations"] = [{"op": "UPDATE", "row": 12, "items": ["T1"], "reason": "Тот же результат",
                                    "chronology": "Сопоставлена актуальная строка", "values": {"F": 47543}}]
        fixtures.decide_basic(self.root, second, update)
        latest = pub.publish(self.root, second)
        self.assertEqual(edited, (self.root / latest["archive"] / "Протокол до совещания.xlsx").read_bytes())
        self.assertEqual("Учебная группа", ph.read_rows(self.current.read_bytes())[12]["C"])
        self.assertTrue(history_index.search(self.root, task_id=key, field="C", kind="external"))
        deadlines = history_index.search(self.root, task_id=key, field="F", kind="meeting")
        self.assertTrue(any("переносим" in str(d.get("evidence")) for d in deadlines))
        self.assertEqual(5, len(history_index.analytics(self.root, as_of="2031-01-01")))
        corrected = flow.correction(self.root, self.case.name, "Уточнить условие")
        correction = flow.meeting_path(self.root, corrected["case_id"])
        self.assertEqual(first["run"], corrected["corrects_run"])
        def fix(draft):
            update(draft)
            draft["operations"][0]["values"] = {"J": "Условия: без согласования не начинать."}
        fixtures.decide_basic(self.root, correction, fix)
        third = pub.publish(self.root, correction)
        self.assertNotEqual(first["archive"], third["archive"])
        self.assertEqual(first, pub.verify_visible(self.root, self.case))
        dest = self.root.with_name("Перенос")
        self.root.rename(dest)
        result = pub.verify_project(dest)
        self.assertEqual(3, result["history"]["runs"])
        self.assertEqual([], result["unfinished"])
        self.assertTrue(history_index.search(dest, field="J", kind="correction"))
        self.assertEqual("match", history_index.build(dest)["current_state"])

    def test_interruption_after_root_before_output_and_after_history(self):
        fixtures.decide_basic(self.root, self.case)
        original_write = ph.atomic_write

        def reject(path, *args, **kwargs):
            if path == self.current:
                raise PermissionError("locked")
            return original_write(path, *args, **kwargs)
        with patch.object(ph, "atomic_write", side_effect=reject):
            self.assertRaises(PermissionError, pub.publish, self.root, self.case)
        self.assertFalse(self.current.exists())
        self.assertEqual("pending", history_index.verify(self.root)["current_state"])
        pending = pub.pending_file(self.root, self.case)
        self.assertTrue(pending.exists())
        with patch.object(pub, "_visible", side_effect=OSError("interrupted")):
            self.assertRaises(OSError, pub.publish, self.root, self.case)
        h = sha256(self.current)
        self.assertEqual("pending", load(self.case / "processing-state.json")["stage"])
        result = pub.publish(self.root, self.case)
        self.assertEqual(1, len(flow.history(self.root)))
        self.assertEqual(h, sha256(self.current))
        self.assertFalse(pending.exists())
        self.assertEqual(result, pub.publish(self.root, self.case))
        self.assertEqual(1, pub.verify_project(self.root)["history"]["runs"])

    def test_conflict_after_decision_rebase_without_transcribing_again(self):
        fixtures.decide_basic(self.root, self.case)
        marker = self.root / ("~$" + self.current.name)
        put(marker, "busy")
        self.assertRaises(PermissionError, pub.publish, self.root, self.case)
        marker.unlink()
        self.assertFalse(self.current.exists())
        old = sha256(self.case / TEXT / "transcript.txt")
        changed, _ = ph.edit_workbook(self.original.read_bytes(), [
            {"op": "UPDATE", "task_id": "legacy", "row": 9, "values": {"C": "Другой отдел"}}])
        self.original.write_bytes(changed)
        self.assertRaises(ValueError, pub.publish, self.root, self.case)
        self.assertEqual(changed, self.original.read_bytes())
        self.assertFalse(self.current.exists())
        self.assertEqual("review_new_basis", flow.refresh(self.root, self.case, "План.xlsx")["action"])
        self.assertEqual(old, sha256(self.case / TEXT / "transcript.txt"))
        self.assertFalse((self.case / REVIEWS / "adjudication.json").exists())
        fixtures.decide_basic(self.root, self.case)
        pub.publish(self.root, self.case)
        self.assertEqual("Другой отдел", ph.read_rows(self.current.read_bytes())[9]["C"])

    def test_unknown_date_exception_and_unchanged_book(self):
        def replace(draft):
            draft["operations"] = []
            draft["exceptions"] = [{"id": "T1", "reason": "Дата неизвестна, связи со строкой нет",
                                    "risk": "Двойная запись", "recommendation": "Уточнить объект"}]
        fixtures.decide_basic(self.root, self.case, replace)
        result = pub.publish(self.root, self.case)
        self.assertEqual(self.h, sha256(self.current))
        self.assertIn("Дата не установлена", result["archive"])
        file = self.root / result["archive"] / "Исключения.md"
        self.assertIn("завтра", file.read_text(encoding="utf-8"))
        self.assertEqual(1, pub.verify_project(self.root)["history"]["runs"])
        put(file, "посторонняя правка")
        self.assertRaises(ValueError, pub.verify_project, self.root)

    def test_duplicate_known_old_and_unknown_other_book(self):
        fixtures.decide_basic(self.root, self.case)
        pub.publish(self.root, self.case)
        shutil.copyfile(self.original, self.root / "Копия старой.xlsx")
        self.assertEqual(ph.CURRENT_NAME, flow.selection(self.root)["workbook"])
        extra = self.root / "Пользовательская.xlsx"
        data, _ = ph.edit_workbook(self.current.read_bytes(), [
            {"op": "UPDATE", "task_id": "legacy", "row": 9, "values": {"C": "Новая группа"}}])
        extra.write_bytes(data)
        self.assertTrue(flow.selection(self.root)["questions"])
        self.assertEqual(extra.name, flow.selection(self.root, workbook=extra.name)["workbook"])
        with self.assertRaises(ValueError):
            flow.selection(self.root, workbook="Нет.xlsx")

    def test_legacy_import_keeps_previous_outputs_and_history(self):
        fixtures.decide_basic(self.root, self.case)
        plan = load(self.case / DECISIONS / "decisions.json")
        for op in plan["operations"]:
            op["evidence"] = [{"paragraph": e["paragraph"], "quote": e["quote"]} for e in op["evidence"]]
        for x in plan["constraints"]:
            x["evidence"] = [{"paragraph": e["paragraph"], "quote": e["quote"]} for e in x["evidence"]]
        plan.pop("meeting_id")
        other = self.root.parent / "Старый проект"
        old = ph.apply_run(self.original, self.case / TEXT / "transcript.txt", plan, other / "output")
        before = sha256(old / "manifest.json")
        flow.initialize(other)
        self.assertEqual(before, sha256(old / "manifest.json"))
        self.assertEqual(before, sha256(other / META / "history" / old.name / "manifest.json"))
        self.assertEqual(sha256(other / ph.CURRENT_NAME), sha256(old / "after.xlsx"))
        shutil.copyfile(self.case / TEXT / "transcript.txt", other / "текст.txt")
        self.assertEqual("no_new_input", flow.start(other)["action"])
        self.assertEqual(1, history_index.build(other)["runs"])
