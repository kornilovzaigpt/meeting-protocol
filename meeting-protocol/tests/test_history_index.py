"""Synthetic, disposable projects. No customer data or network required."""
from datetime import date
from io import BytesIO
import json
from pathlib import Path
import re
import shutil
import stat
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
import xml.etree.ElementTree as ET
from zipfile import ZipFile

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import history_index as hi
import protocol_history as ph


def modify_sheet(data, transform):
    dest = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(dest, "w") as archive:
        for name in original.namelist():
            part = original.read(name)
            if name == ph.SHEET:
                part = transform(part.decode()).encode()
            archive.writestr(name, part)
    return dest.getvalue()


def serial(value):
    return (date.fromisoformat(value) - date(1899, 12, 30)).days


class IndexTests(unittest.TestCase):
    def setUp(self):
        project = tempfile.TemporaryDirectory()
        self.addCleanup(project.cleanup)
        self.root = Path(project.name)
        self.state = self.root / ".meeting-protocol"
        self.history = self.state / "history"
        self.indexes = self.state / "indexes"
        self.current = self.root / ph.CURRENT_NAME
        self.input = self.root / "Основание.xlsx"
        self.base = (SKILL / "assets/demo/input.xlsx").read_bytes()
        self.input.write_bytes(self.base)
        self.source = self.root / "Обсуждение.txt"
        self.task = hi.task_ids(self.root, self.base)[9]

    def run_change(self, *, number=1, values=None, day="2026-01-15",
                   text="Обсудили отчёт.\r\n\r\nПеренести срок на 25 января.",
                   quote="Перенести срок на 25 января.", corrects=None,
                   external=None, row=9, task_id=None, extra=None, basis=None):
        book = basis or (self.current if self.current.exists() else self.input)
        self.source.write_bytes(text.encode())
        fields = dict(values if values is not None else {"F": serial("2026-01-25")})
        fields["K"] = date.fromisoformat(day).strftime("%d.%m.%Y") if day else "Дата не установлена"
        event = {"paragraph": 2, "quote": quote, "speaker": "Роль",
                 "time_start": 6300, "time_end": 8400, "original": "запись.m4a"}
        plan = dict(
            protocol_contract="1", meeting_id=f"M-{number:06d}", meeting_date=day,
            workbook_sha256=ph.sha256(book.read_bytes()),
            source_sha256=ph.sha256(self.source.read_bytes()),
            operations=[dict(op="UPDATE", task_id=task_id or self.task, row=row,
                             values=fields, evidence=[event], items=["T001"])],
            dispositions=[dict(item="T001", result="APPLIED", task_id=task_id or self.task,
                               operation="UPDATE")], exceptions=[], context=[], constraints=[])
        if corrects:
            plan["corrects_run"] = corrects
        if external:
            plan["external_basis"] = dict(previous_output_sha256=ph.sha256(external),
                                          reason="Подтверждена текущая редакция.")
        if extra:
            extra(plan)
        expected = ph.sha256(self.current.read_bytes()) if self.current.exists() else None
        return ph.apply_run(book, self.source, plan, self.root,
                            project=True, expected_current_sha256=expected)

    def test_baseline_dates_quotes_and_rebuild(self):
        run = self.run_change()
        original = self.current.read_bytes()
        report = hi.build(self.root)
        self.assertEqual((1, "match", "ok"), (report["runs"], report["current_state"], report["indexes"]))
        rows = hi.search(self.root, task_id=self.task, field="срок")
        self.assertEqual(["baseline", "meeting"], [r["kind"] for r in rows])
        self.assertEqual((None, []), (rows[0]["meeting_date"], rows[0]["evidence"]))
        event = rows[1]
        self.assertEqual((str(serial("2026-01-20")), str(serial("2026-01-25"))),
                         (event["before"], event["after"]))
        self.assertEqual(("2026-01-20", "2026-01-25"),
                         (event["before_date"], event["after_date"]))
        self.assertEqual("M-000001", event["meeting_id"])
        self.assertEqual(run.name, event["run"])
        self.assertEqual(self.base, (self.root / event["before_snapshot"]).read_bytes())
        self.assertEqual(original, (self.root / event["after_snapshot"]).read_bytes())
        item = event["evidence"][0]
        self.assertEqual(["Роль", 6300, 8400, "запись.m4a"],
                         [item[k] for k in ("speaker", "time_start", "time_end", "original")])
        self.assertIn(item["quote"], (self.root / event["source"]).read_text(encoding="utf-8").split("\n\n")[1])
        self.assertEqual([event], hi.search(self.root, since="2026-01-15", until="2026-01-15",
                                            field="F", query="ПЕРЕНЕСТИ"))
        self.assertEqual([], hi.search(self.root, since="2026-01-16"))
        self.assertEqual(1, hi.verify(self.root)["runs"])
        old = {p.name: p.read_bytes() for p in self.indexes.glob("*.json")}
        shutil.rmtree(self.indexes)
        self.assertEqual("absent", hi.verify(self.root)["indexes"])
        hi.build(self.root)
        self.assertEqual(old, {p.name: p.read_bytes() for p in self.indexes.glob("*.json")})
        self.assertEqual(original, self.current.read_bytes())
        self.assertNotIn(str(self.root), b"".join(old.values()).decode())

    def test_unknown_date_correction_legacy_alias_and_decisions(self):
        def append_context(plan):
            plan["context"].append({"id": "T002", "reason": "Ремарка о подготовке отчёта",
                                    "evidence": [{"paragraph": 1, "quote": "Обсудили отчёт."}]})
            plan["dispositions"].append({"item": "T002", "result": "CONTEXT"})
        first = self.run_change(day=None, extra=append_context)
        self.run_change(day=None, values={"C": "Учебная группа"}, corrects=first.name)
        report = hi.build(self.root)
        self.assertEqual(2, report["runs"])
        self.assertEqual([], hi.search(self.root, since="2020-01-01"))
        rows = hi.search(self.root, field="owner", kind="correction")
        self.assertEqual(1, len(rows))
        self.assertEqual((first.name, self.task), (rows[0]["corrects_run"], rows[0]["task_id"]))
        self.assertEqual("Учебная группа", rows[0]["after"])
        decisions = hi.search(self.root, kind="decision", query="Ремарка")
        self.assertEqual(["CONTEXT"], [d["result"] for d in decisions])

    def test_pending_and_archived_manual_changes_are_separate(self):
        self.run_change()
        previous = self.current.read_bytes()
        manual, _ = ph.edit_workbook(previous, [{"op": "UPDATE", "task_id": self.task, "row": 9,
                                                "values": {"C": "Новая группа", "F": serial("2026-01-27")}}])
        self.current.write_bytes(manual)
        self.assertEqual("modified", hi.verify(self.root)["current_state"])
        pending = hi.search(self.root, kind="external_pending", field="C")
        self.assertEqual(["Новая группа"], [e["after"] for e in pending])
        self.assertFalse((self.history / "external-edits").exists())
        self.run_change(number=2, day="2026-01-19", values={"I": "выполнено"},
                        text="Итоги.\n\nРабота выполнена.", quote="Работа выполнена.", external=previous)
        report = hi.build(self.root)
        self.assertEqual(1, report["external_edits"])
        rows = hi.search(self.root, kind="external", task_id=self.task, field="C")
        self.assertEqual(1, len(rows))
        edit = rows[0]
        self.assertEqual(("Учебный отдел", "Новая группа"), (edit["before"], edit["after"]))
        self.assertIsNone(edit["meeting_date"])
        self.assertIsNone(edit["meeting_id"])
        self.assertIsNone(edit["author"])
        self.assertEqual([], edit["evidence"])
        self.assertEqual(previous, (self.root / edit["before_snapshot"]).read_bytes())
        self.assertEqual(manual, (self.root / edit["after_snapshot"]).read_bytes())
        self.assertEqual([], hi.search(self.root, kind="external_pending"))
        self.assertEqual([], hi.search(self.root, overdue_on="2030-01-01"))
        hi.build(self.root)
        dirs = list((self.history / "external-edits").glob("E-*"))
        self.assertEqual(1, len(dirs))
        (dirs[0] / "external.xlsx").write_bytes(b"damage")
        with self.assertRaises(ValueError):
            hi.verify(self.root)
        with self.assertRaises(ValueError):
            hi.build(self.root)

    def test_legacy_reorder_manual_renumbering_and_ambiguous_title(self):
        self.run_change()
        previous = self.current.read_bytes()
        def reorder(xml):
            first, second = re.search(r'(<row r="9".*?</row>)(<row r="10".*?</row>)', xml, re.S).groups()
            return xml.replace(first + second, second.replace('10"', '9"') +
                               first.replace('9"', '10"').replace(">1</t>", ">5</t>"))
        reordered = modify_sheet(previous, reorder)
        self.assertEqual(self.task, hi.task_ids(self.root, reordered)[10])
        deltas = hi.compare(previous, reordered)
        self.assertTrue(any(d["change"] == "move" for d in deltas))
        self.assertFalse(any(d.get("field") == "D" for d in deltas))
        renamed, _ = ph.edit_workbook(previous, [{"op": "UPDATE", "task_id": self.task, "row": 9,
                                                 "values": {"D": "Проверить учебную поставку"}}])
        self.assertNotEqual(self.task, hi.task_ids(self.root, renamed)[9])
        self.assertTrue(any(d.get("match") == "unresolved" for d in hi.compare(previous, renamed)))

    def test_recalculation_is_not_an_owner_or_deadline_edit(self):
        with_formula = modify_sheet(self.base, lambda x: x.replace('<c r="H9" s="0"/>',
                                    '<c r="H9" s="0"><f>F9-1</f><v>46041</v></c>'))
        recalculated = modify_sheet(with_formula, lambda x: x.replace(">46041<", ">46040<"))
        changes = hi.compare(with_formula, recalculated)
        self.assertTrue(any(c["change"] == "cache" for c in changes))
        self.assertFalse(any(c["change"] == "cell" for c in changes))
        changed_formula = modify_sheet(with_formula, lambda x: x.replace("F9-1", "F9-2"))
        self.assertTrue(any(c["change"] == "formula" for c in hi.compare(with_formula, changed_formula)))

    def test_duplicate_legacy_rows_not_matched_by_position(self):
        self.run_change()
        previous = self.current.read_bytes()
        copy = modify_sheet(previous, lambda x: x.replace("Проверить учебную поставку",
                                                         "Подготовить учебный отчёт")
                           .replace(">2</t>", ">1</t>").replace(">46047<", ">46049<"))
        ids = hi.task_ids(self.root, copy)
        self.assertEqual(3, len(set(ids.values())))
        self.assertNotIn(self.task, ids.values())

    def test_analytical_exports_are_valid_and_do_not_destroy_user_files(self):
        self.run_change(values={"C": "=1+2", "F": serial("2026-01-25")})
        self.assertEqual([], hi.search(self.root, overdue_on="2026-01-25"))
        overdue = hi.search(self.root, overdue_on="2026-01-26")
        self.assertEqual([(self.task, 1)], [(r["task_id"], r["days_overdue"]) for r in overdue])
        with self.assertRaises(ValueError):
            hi.analytics(self.root, "сегодня")
        area = self.root / "Аналитика"
        area.mkdir()
        saved = area / "История поручений.xlsx"
        saved.write_bytes(b"human data")
        files = hi.analytics(self.root, "2026-01-26")
        self.assertEqual(5, len(files))
        self.assertEqual(b"human data", saved.read_bytes())
        self.assertEqual(files, hi.analytics(self.root, "2026-01-26"))
        saw_input_text = False
        for filename in files:
            self.assertFalse(Path(filename).is_absolute())
            with ZipFile(self.root / filename) as archive:
                self.assertIsNone(archive.testzip())
                for part in archive.namelist():
                    tree = ET.fromstring(archive.read(part))
                    if part.startswith("xl/worksheets/"):
                        self.assertEqual([], tree.findall(".//m:f", ph.NS))
                        saw_input_text |= "=1+2" in "".join(tree.itertext())
        self.assertTrue(saw_input_text)

    def test_tampered_archives_never_rebuild_as_truth(self):
        run = self.run_change()
        hi.build(self.root)
        target = self.indexes / "task-history.json"
        old = target.read_bytes()
        target.write_bytes(b"[]")
        with self.assertRaises(ValueError):
            hi.verify(self.root)
        hi.build(self.root)
        self.assertEqual(old, target.read_bytes())
        (run / "source.txt").write_bytes(b"bad")
        for fn in (hi.build, hi.verify, hi.search):
            with self.subTest(fn=fn.__name__), self.assertRaises(ValueError):
                fn(self.root)
        self.assertEqual(old, target.read_bytes())

    def test_period_validation_and_unambiguous_decision_search(self):
        self.run_change()
        with self.assertRaises(ValueError):
            hi.search(self.root, since="2026-03-01", until="2026-02-01")
        with self.assertRaises(ValueError):
            hi.search(self.root, overdue_on="2026-02-30")
        rows = hi.search(self.root, task_id=self.task, kind="decision")
        self.assertEqual(["APPLIED"], [r["result"] for r in rows])
        self.assertEqual("T001", rows[0]["item"])

    def test_new_and_deleted_task_keep_the_same_identity(self):
        def make_add(plan):
            task = "MP-" + plan["source_sha256"][:12] + "-001"
            op = plan["operations"][0]
            op.pop("row")
            op.update(task_id=task, op="ADD")
            plan["dispositions"][0].update(task_id=task, operation="ADD")
        self.run_change(values={"C": "Группа", "D": "Перенести срок", "I": "-"}, extra=make_add)
        task = hi.task_ids(self.root, self.current.read_bytes())[12]
        self.assertTrue(task.startswith("MP-"))
        def make_delete(plan):
            plan["operations"][0].update(op="DELETE", reason="Удалить задачу", values={})
            plan["dispositions"][0].update(operation="DELETE")
        self.run_change(number=2, text="Задача.\n\nУдалить задачу.", quote="Удалить задачу.",
                        row=12, task_id=task, extra=make_delete)
        hi.build(self.root)
        self.assertNotIn(12, hi.task_ids(self.root, self.current.read_bytes()))
        title_changes = hi.search(self.root, task_id=task, field="D")
        self.assertEqual(["ADD", "DELETE"], [row["op"] for row in title_changes])
        self.assertEqual("Перенести срок", title_changes[1]["before"])
        self.assertIsNone(title_changes[1]["after"])

    def test_delete_preserves_cached_shared_formula(self):
        data = modify_sheet(self.base, lambda x: x.replace('<c r="H9" s="0"/>',
                            '<c r="H9" s="0"><f>F9-1</f><v>46041</v></c>'))
        self.input.write_bytes(data)
        task = hi.task_ids(self.root, data)[9]
        def delete(plan):
            plan["operations"][0].update(op="DELETE", reason="Удалить задачу", values={})
            plan["dispositions"][0].update(operation="DELETE")
        self.run_change(text="Задача.\n\nУдалить задачу.", quote="Удалить задачу.",
                        task_id=task, extra=delete)
        self.assertEqual(2, hi.build(self.root)["tasks"])
        self.assertEqual("46041", ph.read_rows(self.current.read_bytes())[9]["H"])

    def test_selected_basis_retains_unselected_first_workbook(self):
        other, _ = ph.edit_workbook(self.base, [
            {"op": "UPDATE", "task_id": self.task, "row": 9, "values": {"C": "Другая редакция"}}])
        self.current.write_bytes(other)
        self.run_change(basis=self.input)
        self.assertEqual(1, hi.build(self.root)["external_edits"])
        event, = hi.search(self.root, kind="external", field="C")
        self.assertFalse(event["selected"])
        self.assertEqual(other, (self.root / event["after_snapshot"]).read_bytes())
        self.assertEqual(self.base, (self.root / event["before_snapshot"]).read_bytes())
        self.assertEqual("Учебный отдел", ph.read_rows(self.current.read_bytes())[9]["C"])

    def test_pending_publication_is_not_a_manual_change(self):
        run = self.run_change()
        self.current.write_bytes(self.base)
        folder = self.state / "recovery/pending-publications"
        folder.mkdir(parents=True)
        (folder / "test.json").write_text(json.dumps({"run": run.name}), encoding="utf-8")
        self.assertEqual("pending", hi.verify(self.root)["current_state"])
        with self.assertRaisesRegex(ValueError, "публикацию"):
            hi.search(self.root, kind="external_pending")
        self.current.write_bytes((run / "after.xlsx").read_bytes())
        self.assertEqual([], hi.search(self.root, kind="external_pending"))

    def test_legacy_in_place_edit_without_author_or_external_basis(self):
        # Old output/history could accept edits to the working file in place.
        original = ph.apply_run
        def legacy(book, source, plan, root, **kwargs):
            result = original(book, source, plan, self.state)
            shutil.copyfile(self.state / ph.CURRENT_NAME, self.current)
            return result
        with patch.object(ph, "apply_run", legacy):
            self.run_change()
            manual, _ = ph.edit_workbook(self.current.read_bytes(), [
                {"op": "UPDATE", "task_id": self.task, "row": 9, "values": {"C": "Старый отдел"}}])
            self.current.write_bytes(manual)
            (self.state / ph.CURRENT_NAME).write_bytes(manual)
            self.run_change(number=2, day="2026-01-19", values={"I": "выполнено"},
                            text="Итоги.\n\nРабота выполнена.", quote="Работа выполнена.")
        self.assertEqual(1, hi.build(self.root)["external_edits"])
        event, = hi.search(self.root, kind="external", field="C")
        self.assertIsNone(event["meeting_date"])
        self.assertIsNone(event["author"])
        self.assertEqual("Старый отдел", event["after"])

    def test_original_digest_survives_transfer_and_detects_damage(self):
        original = self.root / "материал.txt"
        original.write_bytes("Учебное вложение".encode())
        def attach(plan):
            plan["operations"][0]["evidence"][0].update(
                original=original.name, original_sha256=ph.sha256(original.read_bytes()))
        self.run_change(extra=attach)
        hi.build(self.root)
        with tempfile.TemporaryDirectory() as destination:
            copy = Path(destination) / "Перенос"
            shutil.copytree(self.root, copy)
            self.assertEqual(hi.verify(self.root), hi.verify(copy))
            (copy / original.name).write_bytes(b"damage")
            with self.assertRaisesRegex(ValueError, "первоисточником"):
                hi.verify(copy)

    def test_no_archive_works_read_only_and_linked_output_is_rejected(self):
        self.assertEqual(0, hi.verify(self.root)["runs"])
        self.assertEqual([], hi.search(self.root))
        self.assertFalse(self.state.exists())
        self.run_change()
        destination = self.root / "чужие материалы"
        destination.mkdir()
        try:
            self.indexes.symlink_to(destination, target_is_directory=True)
        except OSError:
            # Windows accounts without the symlink privilege still need the
            # reparse-point rejection path, including junctions, exercised.
            actual_lstat = Path.lstat
            def reparse(path):
                if path == self.indexes:
                    return SimpleNamespace(st_mode=stat.S_IFDIR, st_file_attributes=stat.FILE_ATTRIBUTE_REPARSE_POINT)
                return actual_lstat(path)
            with patch.object(Path, "lstat", reparse), self.assertRaises(ValueError):
                hi.build(self.root)
        else:
            with self.assertRaises(ValueError):
                hi.build(self.root)
        self.assertFalse(list(destination.iterdir()))


if __name__ == "__main__":
    unittest.main()
