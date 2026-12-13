"""Regression tests for the shipped XLSX writer. No project data is used."""

import importlib.util
from io import BytesIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile
from xml.etree import ElementTree as ET


SKILL = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("workbook_tool", SKILL / "scripts/protocol_history.py")
tool = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(tool)
DEMO = (SKILL / "assets/demo/input.xlsx").read_bytes()
UNKNOWN = "Дата не установлена"
BOOK_XML = "xl/workbook.xml"


def modify(data, part, old, new, *, comment=None):
    dest = BytesIO()
    with ZipFile(BytesIO(data)) as original, ZipFile(dest, "w") as archive:
        archive.comment = original.comment if comment is None else comment
        for info in original.infolist():
            contents = original.read(info)
            if info.filename == part:
                assert old.encode() in contents, old
                contents = contents.replace(old.encode(), new.encode(), 1)
            archive.writestr(info, contents)
    return dest.getvalue()


def part_xml(data, part=tool.SHEET):
    with ZipFile(BytesIO(data)) as archive:
        return ET.fromstring(archive.read(part))


def cell(sheet, ref):
    return sheet.find(f'.//m:c[@r="{ref}"]', tool.NS)


def op(kind="ADD", row=None, task_id="MP-123456789abc-001", **values):
    change = {"op": kind, "task_id": task_id, "values": values,
              "items": ["T001"], "evidence": [{"paragraph": 1, "quote": "Проверить"}]}
    if kind == "ADD":
        change["values"] = {"C": "Не установлен", "D": "Проверить комплектность",
                            "I": "-", "K": UNKNOWN, **values}
    else:
        change["row"] = row
        if kind == "DELETE":
            change["reason"] = "Явное решение удалить"
        else:
            change["values"].setdefault("K", UNKNOWN)
    return change


class WorkbookSafety(unittest.TestCase):
    def test_existing_formatting_formula_reference_and_other_filters_are_preserved(self):
        tagged = modify(DEMO, tool.SHEET, "</sheetData>",
                        '<row r="12" s="1" ht="30" customHeight="1" spans="2:15">'
                        '<c r="C12" s="1"/><c r="O12" s="1"/>'
                        '<extLst><ext uri="keep"/></extLst></row>'
                        '<row r="14"><c r="N14"><f>SUM(F8:F10)</f></c></row></sheetData>',
                        comment=b"keep original ZIP comment")
        tagged = modify(tagged, tool.SHEET, 'B7:K11"/></worksheet>',
                        'B7:K200"/><dataValidations count="2">'
                        '<dataValidation type="list" sqref="C9:C11"><formula1>"one,two"</formula1></dataValidation>'
                        '<dataValidation type="list" sqref="I9 I11"><formula1>"-,в работе"</formula1></dataValidation>'
                        '</dataValidations></worksheet>')
        tagged = modify(tagged, BOOK_XML, '<calcPr calcId="1"/>',
                        '<definedNames>'
                        '<definedName name="_xlnm._FilterDatabase">Другой!$B$7:$J$11</definedName>'
                        '<definedName name="_xlnm._FilterDatabase">Планерка!$B$7:$K$11</definedName>'
                        '<definedName name="wvu.FilterData">Планерка!$B$7:$K$11</definedName>'
                        '</definedNames><calcPr calcId="1" iterate="1" calcMode="manual"/>')
        after, log = tool.edit_workbook(tagged, [op()])
        sheet, book = part_xml(after), part_xml(after, BOOK_XML)
        new_row = sheet.find('.//m:row[@r="12"]', tool.NS)
        self.assertEqual("1", new_row.get("s"))
        self.assertEqual("90", new_row.get("ht"))
        self.assertIsNotNone(new_row.find('m:extLst/m:ext[@uri="keep"]', tool.NS))
        for ref in ("C12", "O12", "F12"):
            self.assertEqual("1", cell(sheet, ref).get("s"), ref)
        self.assertIn("ISNUMBER(F12)", cell(sheet, "H12").findtext("m:f", namespaces=tool.NS))
        self.assertEqual("SUM(F8:F10)", cell(sheet, "N14").findtext("m:f", namespaces=tool.NS))
        self.assertEqual("B7:K200", sheet.find("m:autoFilter", tool.NS).get("ref"))
        validations = sheet.findall("m:dataValidations/m:dataValidation", tool.NS)
        self.assertEqual("C9:C11", validations[0].get("sqref"))
        self.assertEqual("I9 I11 I12", validations[1].get("sqref"))
        self.assertEqual(["Другой!$B$7:$J$11", "Планерка!$B$7:$K$12", "Планерка!$B$7:$K$11"],
                         [name.text for name in book.findall("m:definedNames/m:definedName", tool.NS)])
        calc = book.find("m:calcPr", tool.NS)
        self.assertEqual(("1", "manual", "1"), (calc.get("iterate"), calc.get("calcMode"), calc.get("fullCalcOnLoad")))
        with ZipFile(BytesIO(after)) as archive:
            self.assertEqual(archive.comment, b"keep original ZIP comment")
        self.assertEqual(tool.verify_workbook_delta(tagged, after, log)["changed_rows"], [12])

    def test_noop_preserves_exact_bytes_and_does_not_inflate_validations(self):
        tagged = modify(DEMO, tool.SHEET, "</worksheet>",
                        '<dataValidations count="1"><dataValidation type="list" sqref="I9:I11"/>'
                        '</dataValidations></worksheet>')
        self.assertEqual((tagged, []), tool.edit_workbook(tagged, []))
        after, _ = tool.edit_workbook(tagged, [op("UPDATE", 10, "legacy-a", I="в работе")])
        validation = part_xml(after).find("m:dataValidations/m:dataValidation", tool.NS)
        self.assertEqual("I9:I11", validation.get("sqref"))

    def test_old_formula_and_style_survive_delete_and_update(self):
        data = modify(DEMO, tool.SHEET, '<c r="H9" s="0"/>',
                      '<c r="H9" s="0"><f t="shared" ref="H9:H11" si="1">F9-$J$1</f><v>5</v></c>')
        data = modify(data, tool.SHEET, '<c r="G10" s="1"/>',
                      '<c r="G10" s="1"><f>F10+1</f></c>')
        data = modify(data, tool.SHEET, '<c r="C10" s="0" ', '<c r="C10" ')
        result, _ = tool.edit_workbook(data, [op("DELETE", 9, "legacy-a"), op("UPDATE", 10, "legacy-b", C="Отдел")])
        sheet = part_xml(result)
        for ref in ("H9", "G10"):
            self.assertEqual(ET.tostring(cell(part_xml(data), ref)), ET.tostring(cell(sheet, ref)))
        self.assertIsNone(cell(sheet, "C10").get("s"))
        self.assertNotIn("D", tool.read_rows(result)[9])
        self.assertTrue(tool.read_rows(result)[9]["B"].startswith("MP-deleted-"))
        with self.assertRaisesRegex(ValueError, "formula"):
            tool.edit_workbook(data, [op("UPDATE", 10, "legacy-b", G=47000)])

    def test_refuse_to_modify_protected_merged_formulas_or_data_in_the_next_row(self):
        cases = [
            ("</worksheet>", '<mergeCells><mergeCell ref="B12:D12"/></mergeCells></worksheet>'),
            ("</sheetData>", '<row r="12"><c r="Q12"><f>F1+1</f></c></row></sheetData>'),
            ("</sheetData>", '<row r="12"><c r="Q12"><v>122</v></c></row></sheetData>'),
            ("</sheetData>", '</sheetData><sheetProtection sheet="1"/>'),
            ("</sheetData>", '<row r="10"><c r="Q10"><v>122</v></c></row></sheetData>'),
            ("</sheetData>", '<row r="12"><c r="Q13"><v>122</v></c></row></sheetData>'),
        ]
        for old, replacement in cases:
            with self.subTest(replacement=replacement), self.assertRaises(ValueError):
                tool.edit_workbook(modify(DEMO, tool.SHEET, old, replacement), [op()])

    def test_delta_verifier_rejects_non_target_changes(self):
        result, log = tool.edit_workbook(DEMO, [op()])
        for part, old, replacement in [
            (tool.SHEET, 'r="D9" s="0"', 'r="D9" s="1"'),
            (tool.SHEET, "Учебный отдел", "Неизвестный отдел"),
            (tool.SHEET, "ISNUMBER(F12)", "ISNUMBER(F13)"),
            (BOOK_XML, 'sheetId="1"', 'sheetId="2"'),
            ("xl/styles.xml", "</styleSheet>", "<extra/></styleSheet>"),
        ]:
            with self.subTest(part=part, old=old), self.assertRaises(ValueError):
                tool.verify_workbook_delta(DEMO, modify(result, part, old, replacement), log)

    def test_cannot_use_another_task_id_or_fake_an_update_to_a_new_row(self):
        after, _ = tool.edit_workbook(DEMO, [op()])
        with self.assertRaises(ValueError):
            tool.edit_workbook(after, [op("UPDATE", 12, "legacy-a", C="Другой")])
        with self.assertRaises(ValueError):
            tool.edit_workbook(after, [op("DELETE", 9, "MP-123456789abc-001")])
        with self.assertRaises(ValueError):
            tool.edit_workbook(DEMO, [op(), op("UPDATE", 12, "legacy-a", C="Другой")])

    def test_multiple_adds_before_following_data_and_self_closing_rows(self):
        tagged = modify(DEMO, tool.SHEET, "</sheetData>",
                        '<row r="12" s="1"/><row r="16"><c r="M16"><v>123</v></c></row></sheetData>')
        batch = [op(task_id=f"MP-123456789abc-{i:03d}", D="Проверить <состав> & расходы") for i in range(1, 5)]
        result, log = tool.edit_workbook(tagged, batch)
        self.assertEqual(list(range(12, 16)), [x["row"] for x in log])
        self.assertEqual("123", tool.read_rows(result)[16]["M"])
        self.assertEqual("Проверить <состав> & расходы", tool.read_rows(result)[14]["D"])
        self.assertEqual("B7:K15", part_xml(result).find("m:autoFilter", tool.NS).get("ref"))
        tagged = modify(DEMO, tool.SHEET, "</sheetData>",
                        '<row r="700"><c r="D700" t="inlineStr"><is><t>Задание</t></is></c></row></sheetData>')
        with self.assertRaisesRegex(ValueError, "capacity"):
            tool.edit_workbook(tagged, [op()])

    def test_unrelated_row_metadata_and_template_dates(self):
        tagged = modify(DEMO, tool.SHEET, '<row r="9" ht="42">', "<row r='9' ht='42' hidden='1'>")
        tagged = modify(tagged, tool.SHEET, '<c r="F9" s="1">', "<c r='F9' s='1'>")
        value = "=literal text\n&lt; A & B"
        result, _ = tool.edit_workbook(tagged, [op("UPDATE", 9, "legacy-x", F=47001, J=value)])
        self.assertEqual("1", cell(part_xml(result), "F9").get("s"))
        self.assertIsNone(cell(part_xml(result), "J9").find("m:f", tool.NS))
        self.assertEqual(value, tool.read_rows(result)[9]["J"])
        older = modify(DEMO, BOOK_XML, "<sheets>", '<workbookPr date1904="true"/><sheets>')
        with self.assertRaisesRegex(ValueError, "1900"):
            tool.validate_workbook_profile(older)


class ProjectWriter(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.history = self.root / ".meeting-protocol" / "history"
        self.book = self.root / "старт.xlsx"
        self.book.write_bytes(DEMO)
        self.current = self.root / tool.CURRENT_NAME
        self.source = self.root / "текст.txt"
        self.source.write_bytes("Проверить комплектность".encode())

    def plan(self, book=None, number=1, operation=None, **extra):
        digest = tool.sha256(self.source.read_bytes())
        operation = operation or op(task_id=f"MP-{digest[:12]}-001")
        return {"protocol_contract": "1", "meeting_date": None, "meeting_id": f"M-{number:06d}",
                "source_sha256": digest, "workbook_sha256": tool.sha256((book or self.book).read_bytes()),
                "operations": [operation], "context": [], "constraints": [], "exceptions": [],
                "dispositions": [{"item": "T001", "result": "APPLIED", "operation": operation["op"],
                                  "task_id": operation["task_id"]}], **extra}

    def apply(self, plan, book=None, expected=None):
        return tool.apply_run(book or self.book, self.source, plan, self.root,
                              project=True, expected_current_sha256=expected)

    def test_root_first_run_replay_and_project_lock(self):
        self.current.write_bytes(DEMO)
        plan = self.plan(self.current)
        initial = tool.sha256(DEMO)
        with self.assertRaises(ValueError):
            self.apply(plan, self.current)
        with tool.output_lock(self.history), self.assertRaisesRegex(ValueError, "Another process"):
            self.apply(plan, self.current, initial)
        run = self.apply(plan, self.current, initial)
        self.assertEqual(self.history, run.parent)
        self.assertEqual(DEMO, (run / "before.xlsx").read_bytes())
        self.assertEqual((run / "after.xlsx").read_bytes(), self.current.read_bytes())
        self.assertFalse((self.root / "output").exists())
        self.assertFalse((self.root / "history").exists())
        self.assertEqual(run, self.apply(plan, self.current, initial))
        self.assertEqual(1, len(tool.verified_history(self.history)))

    def test_manually_edited_workbook_becomes_external_basis(self):
        first = self.apply(self.plan())
        previous = self.current.read_bytes()
        edited, _ = tool.edit_workbook(previous, [op("UPDATE", 9, "legacy-a", C="Группа")])
        self.current.write_bytes(edited)
        self.source.write_bytes("Проверить ещё раз".encode())
        second = self.plan(self.current, 2)
        with self.assertRaises(ValueError):
            self.apply(second, self.current, tool.sha256(edited))
        second["external_basis"] = {"previous_output_sha256": tool.sha256(previous), "reason": "Ручная редакция"}
        run = self.apply(second, self.current, tool.sha256(edited))
        self.assertEqual(previous, (run / "previous-current.xlsx").read_bytes())
        self.assertEqual(edited, (run / "before.xlsx").read_bytes())
        self.assertEqual("Группа", tool.read_rows(self.current.read_bytes())[9]["C"])
        chain = tool.verified_history(self.history)
        self.assertEqual([first, run], [path for path, _ in chain])
        self.assertEqual("M-000002", chain[-1][1]["meeting_id"])
        self.assertEqual(first.name, chain[-1][1]["previous_run"])
        self.assertEqual(tool.sha256((first / "manifest.json").read_bytes()), chain[-1][1]["previous_manifest_sha256"])

    def test_explicit_different_book_never_loses_local_changes(self):
        self.apply(self.plan())
        previous = self.current.read_bytes()
        edited, _ = tool.edit_workbook(previous, [op("UPDATE", 9, "legacy-a", C="Группа")])
        self.current.write_bytes(edited)
        self.source.write_bytes("Проверить последнюю редакцию".encode())
        external = {"previous_output_sha256": tool.sha256(previous), "reason": "Выбрана другая книга"}
        plan = self.plan(self.book, 2, external_basis=external)
        with self.assertRaises(ValueError):
            self.apply(plan, expected=tool.sha256(previous))
        self.assertEqual(edited, self.current.read_bytes())
        run = self.apply(plan, expected=tool.sha256(edited))
        self.assertEqual(previous, (run / "previous-current.xlsx").read_bytes())
        self.assertEqual(edited, (run / "displaced-current.xlsx").read_bytes())
        self.assertEqual(DEMO, (run / "before.xlsx").read_bytes())
        self.assertEqual(tool.sha256(edited), tool.verified_history(self.history)[-1][1]["displaced_current_sha256"])

    def test_manual_edit_during_publication_is_not_overwritten_or_replayed(self):
        self.current.write_bytes(DEMO)
        manual, _ = tool.edit_workbook(DEMO, [op("UPDATE", 9, "legacy-a", C="Вручную")])
        original_write = tool.atomic_write
        def intervene(path, data, **kwargs):
            if path == self.current:
                self.current.write_bytes(manual)
            original_write(path, data, **kwargs)
        plan = self.plan()
        with patch.object(tool, "atomic_write", side_effect=intervene), self.assertRaises(ValueError):
            self.apply(plan, expected=tool.sha256(DEMO))
        self.assertEqual(manual, self.current.read_bytes())
        for expected in [tool.sha256(manual), tool.sha256(DEMO)]:
            with self.assertRaises(ValueError):
                self.apply(plan, expected=expected)
        self.assertEqual(manual, self.current.read_bytes())
        self.current.write_bytes(DEMO)
        self.apply(plan, expected=tool.sha256(DEMO))
        self.assertEqual(1, len(tool.verified_history(self.history)))

    def test_office_lock_and_interrupted_replace_allow_recovery(self):
        self.current.write_bytes(DEMO)
        expected = tool.sha256(DEMO)
        lock = self.current.with_name("~$" + self.current.name)
        lock.write_bytes(b"opened")
        plan = self.plan()
        with self.assertRaises(PermissionError):
            self.apply(plan, expected=expected)
        self.assertEqual(DEMO, self.current.read_bytes())
        lock.unlink()
        with patch.object(tool, "atomic_write", side_effect=PermissionError("busy")), self.assertRaises(PermissionError):
            self.apply(plan, expected=expected)
        self.assertEqual(DEMO, self.current.read_bytes())
        run = self.apply(plan, expected=expected)
        self.assertEqual((run / "after.xlsx").read_bytes(), self.current.read_bytes())
        self.assertEqual(1, len(tool.verified_history(self.history)))

    def test_later_meeting_then_correction_and_rejection_of_stale_targets(self):
        plan = self.plan()
        initial_source = self.source.read_bytes()
        first = self.apply(plan)
        self.source.write_bytes("Проверить новый вопрос".encode())
        previous = tool.sha256(self.current.read_bytes())
        second = self.apply(self.plan(self.current, 2), self.current, previous)
        self.source.write_bytes(initial_source)
        operation = op("UPDATE", 12, plan["operations"][0]["task_id"], C="Учебный отдел")
        correction = self.plan(self.current, 1, operation, corrects_run=first.name)
        previous = tool.sha256(self.current.read_bytes())
        with self.assertRaises(ValueError):
            self.apply(dict(correction, meeting_id="M-000003"), self.current, previous)
        run = self.apply(correction, self.current, previous)
        last = tool.verified_history(self.history)[-1][1]
        self.assertEqual((second.name, first.name), (last["previous_run"], last["corrects_run"]))
        self.assertIn("D", tool.read_rows(self.current.read_bytes())[13])
        self.assertEqual("Учебный отдел", tool.read_rows(self.current.read_bytes())[12]["C"])
        previous = tool.sha256(self.current.read_bytes())
        for invalid in [self.plan(self.current, 1, operation, corrects_run=first.name), plan]:
            with self.assertRaises(ValueError):
                self.apply(invalid, self.current, previous)
        self.assertEqual((run / "after.xlsx").read_bytes(), self.current.read_bytes())

    def test_reuse_or_gap_in_new_identity_and_repeated_meeting_fail(self):
        plan = self.plan()
        digest = plan["source_sha256"][:12]
        with self.assertRaises(ValueError):
            self.apply(self.plan(operation=op(task_id=f"MP-{digest}-002")))
        run = self.apply(plan)
        previous = tool.sha256(self.current.read_bytes())
        with self.assertRaises(ValueError):
            self.apply(self.plan(self.current, corrects_run=run.name), self.current, previous)
        self.source.write_bytes("Проверить уточнённую запись".encode())
        with self.assertRaises(ValueError):
            self.apply(self.plan(self.current), self.current, previous)
        self.assertEqual(1, len(tool.verified_history(self.history)))

    def test_tampering_with_other_run_or_manifest_prevents_new_write(self):
        run = self.apply(self.plan())
        previous = tool.sha256(self.current.read_bytes())
        self.source.write_bytes("Проверить другой вопрос".encode())
        plan = self.plan(self.current, 2)
        manifest_path = run / "manifest.json"
        raw = manifest_path.read_bytes()
        for attack in ("after_sha256", "remove", "traversal"):
            manifest = json.loads(raw)
            if attack == "after_sha256":
                manifest["after_sha256"] = "0" * 64
            elif attack == "remove":
                del manifest["files"]["changes.jsonl"]
            else:
                manifest["files"]["../original.xlsx"] = previous
            manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
            with self.subTest(attack=attack), self.assertRaises(ValueError):
                self.apply(plan, self.current, previous)
        manifest_path.write_bytes(raw)
        (run / "changes.jsonl").write_bytes(b"")
        with self.assertRaises(ValueError):
            self.apply(plan, self.current, previous)
        self.assertEqual(previous, tool.sha256(self.current.read_bytes()))

    def test_reject_older_fact_and_non_literal_evidence(self):
        operation = op("UPDATE", 9, "legacy-a", I="выполнено", K="12.01.2026")
        self.book.write_bytes(tool.edit_workbook(DEMO, [op("UPDATE", 9, "legacy-a", K="01.02.2026")])[0])
        with self.assertRaises(ValueError):
            self.apply(self.plan(operation=operation, meeting_date="2026-01-12"))
        for bad in [{"paragraph": True, "quote": "Проверить"}, {"paragraph": 1, "quote": " "}]:
            plan = self.plan()
            plan["operations"][0]["evidence"] = [bad]
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.apply(plan)
        self.assertFalse(self.current.exists())

    def test_real_file_lock_without_office_marker_recovers(self):
        self.current.write_bytes(DEMO)
        initial = tool.sha256(DEMO)
        plan = self.plan()
        with self.current.open("rb") as held:
            if os.name != "nt":
                tool.fcntl.flock(held, tool.fcntl.LOCK_EX | tool.fcntl.LOCK_NB)
            with self.assertRaises(PermissionError):
                self.apply(plan, expected=initial)
            self.assertEqual(DEMO, held.read())
        pending = tool.verified_history(self.history)
        self.assertEqual(1, len(pending))
        self.assertEqual(pending[0][0], self.apply(plan, expected=initial))
        self.assertEqual((pending[0][0] / "after.xlsx").read_bytes(), self.current.read_bytes())

    def test_corrupted_staging_and_candidate_created_during_commit(self):
        write_new = tool._write_new
        def corrupt(path, data):
            write_new(path, b"damaged" if path.name == "before.xlsx" else data)
        with patch.object(tool, "_write_new", side_effect=corrupt), self.assertRaises(ValueError):
            self.apply(self.plan())
        self.assertFalse(self.current.exists())
        self.assertFalse(tool.verified_history(self.history))
        def concurrent(path, data):
            write_new(path, data)
            if path.parent == self.root and path.name.startswith("." + self.current.name):
                self.current.write_bytes(b"selected elsewhere")
        with patch.object(tool, "_write_new", side_effect=concurrent), self.assertRaises(ValueError):
            self.apply(self.plan())
        self.assertEqual(b"selected elsewhere", self.current.read_bytes())

    def test_first_explicit_replacement_and_noop_publication(self):
        current, _ = tool.edit_workbook(DEMO, [op("UPDATE", 9, "legacy-a", C="Архив")])
        self.current.write_bytes(current)
        plan = self.plan(operations=[], dispositions=[])
        run = self.apply(plan, expected=tool.sha256(current))
        self.assertEqual(current, (run / "displaced-current.xlsx").read_bytes())
        self.assertFalse((run / "previous-current.xlsx").exists())
        self.assertEqual(DEMO, self.current.read_bytes())
        self.assertEqual(b"", (run / "changes.jsonl").read_bytes())
        self.assertEqual(0, tool.verified_history(self.history)[-1][1]["operation_count"])

    def test_attach_project_mode_after_legacy_archive(self):
        legacy = self.root / "output"
        run = tool.apply_run(self.book, self.source, self.plan(), legacy)
        manifest_path = run / "manifest.json"
        manifest = json.loads(manifest_path.read_bytes())
        for field in ("project_mode", "sequence", "previous_run", "previous_manifest_sha256",
                      "current_at_start_sha256", "meeting_id"):
            del manifest[field]
        original = json.dumps(manifest).encode()
        manifest_path.write_bytes(original)
        self.history.parent.mkdir()
        (legacy / "history").rename(self.history)
        self.current.write_bytes((legacy / tool.CURRENT_NAME).read_bytes())
        self.source.write_bytes("Проверить новую встречу".encode())
        self.apply(self.plan(self.current, 2), self.current, tool.sha256(self.current.read_bytes()))
        runs = tool.verified_history(self.history)
        self.assertEqual(2, len(runs))
        self.assertEqual(original, (runs[0][0] / "manifest.json").read_bytes())
        self.assertEqual(run.name, runs[1][1]["previous_run"])
        self.assertEqual(2, runs[1][1]["sequence"])

    def test_invalid_non_operation_evidence_or_changed_original_must_block_publication(self):
        for section in ("context", "exceptions", "constraints"):
            plan = self.plan()
            plan[section].append({"id": "T002", "evidence": [{"paragraph": 1, "quote": "Выдумка"}]})
            if section != "constraints":
                plan["dispositions"].append({"item": "T002",
                                             "result": "CONTEXT" if section == "context" else "EXCEPTION"})
            with self.subTest(section=section), self.assertRaises(ValueError):
                self.apply(plan)
        plan = self.plan()
        plan["operations"][0]["evidence"][0].update(original=self.source.name, original_sha256="0" * 64)
        with self.assertRaises(ValueError):
            self.apply(plan)
        self.assertFalse(self.current.exists())

    def test_project_cli_requires_saved_hash_and_disallows_outside_inputs(self):
        plan = self.plan()
        saved = self.root / "решения.json"
        saved.write_text(json.dumps(plan), encoding="utf-8")
        prefix = [sys.executable, "-B", "-X", "utf8", str(SKILL / "scripts/protocol_history.py"),
                  "--workbook", str(self.book), "--transcript", str(self.source),
                  "--decisions", str(saved), "--project", str(self.root)]
        invalid = subprocess.run(prefix, capture_output=True)
        self.assertEqual(2, invalid.returncode)
        self.assertFalse(self.current.exists())
        with self.assertRaises(ValueError):
            self.apply(plan, SKILL / "assets/demo/input.xlsx")
        ok = subprocess.run(prefix + ["--expected-current", "missing"], capture_output=True)
        self.assertEqual(0, ok.returncode, ok.stderr.decode("utf-8", "replace"))
        self.assertEqual(1, len(tool.verified_history(self.history)))


if __name__ == "__main__":
    unittest.main()
