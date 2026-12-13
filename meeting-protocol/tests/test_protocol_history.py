import importlib.util
import json
from pathlib import Path
import tempfile
import unittest
import subprocess
import sys
from zipfile import ZipFile
from unittest.mock import patch
from types import SimpleNamespace
import errno
from io import BytesIO


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "protocol_history.py"


def load_tool():
    spec = importlib.util.spec_from_file_location("protocol_history", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class ProtocolHistoryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.book = self.root / "input.xlsx"
        self.source = self.root / "source.txt"
        self.source.write_text("Проверить поставку.\n\nОбновить статус.", encoding="utf-8")
        sheet = '''<?xml version="1.0" encoding="UTF-8"?>
<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><dimension ref="B1:K10"/><sheetData><row r="1"><c r="I1"><f>COUNTIF(I9:I700,"в работе")</f><v>1</v></c></row><row r="7"><c r="D7" t="inlineStr"><is><t>Поручение</t></is></c></row><row r="9" ht="42"><c r="C9" t="inlineStr"><is><t>Иванов</t></is></c><c r="D9" t="inlineStr"><is><t>Старая задача</t></is></c><c r="I9" t="inlineStr"><is><t>постоянно</t></is></c><c r="J9" t="inlineStr"><is><t>Прежний комментарий</t></is></c></row></sheetData><autoFilter ref="B8:J9"/></worksheet>'''
        headers = ['№', 'Ответственный', 'Поручение', 'Дата поручения', 'Срок выполнения',
                   'Прогноз выполнения', 'Остаток дней', 'Статус', 'Комментарии по выполнению', 'Планерка']
        header = '<row r="7">' + ''.join(
            f'<c r="{col}7" t="inlineStr"><is><t>{text}</t></is></c>'
            for col, text in zip('BCDEFGHIJK', headers)) + '</row>'
        sheet = sheet.replace('<row r="7"><c r="D7" t="inlineStr"><is><t>Поручение</t></is></c></row>', header)
        with ZipFile(self.book, "w") as z:
            z.writestr("xl/worksheets/sheet1.xml", sheet)
            z.writestr("xl/workbook.xml", '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="Планерка" sheetId="1" r:id="rId1"/></sheets><definedNames><definedName name="_xlnm._FilterDatabase">Планерка!$B$8:$J$9</definedName></definedNames><calcPr calcId="1"/></workbook>')
            z.writestr('xl/_rels/workbook.xml.rels', '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/></Relationships>')
            z.writestr("unchanged.bin", b"opaque-original-data")

    def decisions(self, module, book=None, operations=None):
        return {
            "workbook_sha256": module.sha256((book or self.book).read_bytes()),
            "source_sha256": module.sha256(self.source.read_bytes()),
            "meeting_date": None,
            "dispositions": [{"item": "T001", "result": "APPLIED", "task_id": "MP-test", "operation": "ADD"}],
            "exceptions": [], "context": [], "constraints": [],
            "operations": operations or [{
                "op": "ADD", "task_id": "MP-test", "items": ["T001"],
                "values": {"C": "Не установлен", "D": "Проверить поставку", "I": "-", "J": "Срок: завтра; дата встречи неизвестна"},
                "evidence": [{"paragraph": 1, "quote": "Проверить поставку."}],
            }],
        }

    def test_archive_is_complete_and_replay_does_not_duplicate(self):
        m = load_tool()
        original = self.book.read_bytes()
        plan = self.decisions(m)
        run = m.apply_run(self.book, self.source, plan, self.root / "output")
        self.assertEqual(original, self.book.read_bytes())
        latest = self.root / "output" / "Протокол Совещания.xlsx"
        first = latest.read_bytes()
        self.assertEqual(run, m.apply_run(latest, self.source, plan, self.root / "output"))
        self.assertEqual(first, latest.read_bytes())
        self.assertEqual(1, len(list((self.root / "output" / "history").glob("run-*"))))
        self.assertEqual(original, (run / "before.xlsx").read_bytes())
        self.assertEqual(first, (run / "after.xlsx").read_bytes())
        self.assertEqual(self.source.read_bytes(), (run / "source.txt").read_bytes())
        record = json.loads((run / "changes.jsonl").read_text(encoding="utf-8").splitlines()[0])
        self.assertEqual("ADD", record["op"])
        self.assertEqual("Проверить поставку", record["after"]["D"])
        with ZipFile(latest) as z:
            self.assertEqual(b"opaque-original-data", z.read("unchanged.bin"))
            xml = z.read("xl/worksheets/sheet1.xml").decode()
            self.assertIn('<f>COUNTIF(I9:I700,"в работе")</f><v>1</v>', xml)
            self.assertIn('autoFilter ref="B8:J10"', xml)

    def test_update_keeps_old_comment_and_history_chains(self):
        m = load_tool()
        output = self.root / "output"
        run1 = m.apply_run(self.book, self.source, self.decisions(m), output)
        current = output / "Протокол Совещания.xlsx"
        self.source.write_text("Обновить статус.", encoding="utf-8")
        op = {"op": "UPDATE", "task_id": "legacy-9", "row": 9, "items": ["T002"],
              "append_comment": "Запрошено обновление", "values": {},
              "evidence": [{"paragraph": 1, "quote": "Обновить статус."}]}
        run2 = m.apply_run(current, self.source, self.decisions(m, current, [op]), output)
        self.assertEqual((run1 / "after.xlsx").read_bytes(), (run2 / "before.xlsx").read_bytes())
        log = json.loads((run2 / "changes.jsonl").read_text(encoding="utf-8"))
        self.assertEqual("постоянно", log["after"]["I"])
        self.assertIn("Прежний комментарий", log["after"]["J"])
        self.assertIn("Запрошено обновление", log["after"]["J"])

    def test_changed_basis_and_bad_evidence_leave_output_untouched(self):
        m = load_tool()
        plan = self.decisions(m)
        plan["workbook_sha256"] = "0" * 64
        with self.assertRaises(ValueError):
            m.apply_run(self.book, self.source, plan, self.root / "output")
        self.assertFalse((self.root / "output").exists())
        plan = self.decisions(m)
        plan["operations"][0]["evidence"][0]["quote"] = "Несуществующая цитата"
        with self.assertRaises(ValueError):
            m.apply_run(self.book, self.source, plan, self.root / "output")
        self.assertFalse((self.root / "output").exists())

    def test_delete_requires_explicit_reason_and_records_tombstone(self):
        m = load_tool()
        op = {"op": "DELETE", "task_id": "legacy-9", "row": 9, "items": ["T002"],
              "values": {}, "evidence": [{"paragraph": 2, "quote": "Обновить статус."}]}
        plan = self.decisions(m, operations=[op])
        with self.assertRaises(ValueError):
            m.apply_run(self.book, self.source, plan, self.root / "output")
        op["reason"] = "Явное решение об удалении, проверенное агентом"
        run = m.apply_run(self.book, self.source, plan, self.root / "output")
        record = json.loads((run / "changes.jsonl").read_text(encoding="utf-8"))
        self.assertEqual("Старая задача", record["before"]["D"])
        self.assertNotIn("D", record["after"])
        self.assertEqual("legacy-9", record["task_id"])

    def test_corrections_keep_each_version_and_old_replay_cannot_rollback(self):
        m = load_tool()
        output = self.root / "output"
        first_plan = self.decisions(m)
        run = m.apply_run(self.book, self.source, first_plan, output)
        current = output / "Протокол Совещания.xlsx"
        for message in ["Первое уточнение", "Второе уточнение"]:
            op = {"op": "UPDATE", "task_id": "legacy-9", "row": 9, "items": ["T002"],
                  "append_comment": message, "values": {},
                  "evidence": [{"paragraph": 2, "quote": "Обновить статус."}]}
            correction = self.decisions(m, current, [op])
            correction["corrects_run"] = run.name
            run = m.apply_run(current, self.source, correction, output)
        self.assertEqual(3, len(list((output / "history").glob("run-*"))))
        latest = current.read_bytes()
        self.assertEqual(run, m.apply_run(current, self.source, correction, output))
        with self.assertRaises(ValueError):
            m.apply_run(self.book, self.source, first_plan, output)
        self.assertEqual(latest, current.read_bytes())

    def test_history_tampering_and_simultaneous_writer_are_rejected(self):
        m = load_tool()
        output = self.root / "output"
        plan = self.decisions(m)
        with m.output_lock(output):
            with self.assertRaises(ValueError):
                m.apply_run(self.book, self.source, plan, output)
        run = m.apply_run(self.book, self.source, plan, output)
        latest = (output / "Протокол Совещания.xlsx").read_bytes()
        (run / "source.txt").write_text("Изменено", encoding="utf-8")
        with self.assertRaises(ValueError):
            m.apply_run(self.book, self.source, plan, output)
        self.assertEqual(latest, (output / "Протокол Совещания.xlsx").read_bytes())

    def test_failed_publication_recovers_from_archive_without_duplicate(self):
        m = load_tool()
        output = self.root / "output"
        plan = self.decisions(m)
        with patch.object(m, "atomic_write", side_effect=OSError("publication interrupted")):
            with self.assertRaises(OSError):
                m.apply_run(self.book, self.source, plan, output)
        self.assertFalse((output / "Протокол Совещания.xlsx").exists())
        run = m.apply_run(self.book, self.source, plan, output)
        self.assertEqual(1, len(list((output / "history").glob("run-*"))))
        self.assertEqual((run / "after.xlsx").read_bytes(), (output / "Протокол Совещания.xlsx").read_bytes())


    def test_add_refuses_to_overwrite_uncached_formula_outside_register(self):
        m = load_tool()
        with ZipFile(self.book) as archive:
            parts = {name: archive.read(name) for name in archive.namelist()}
        name = "xl/worksheets/sheet1.xml"
        parts[name] = parts[name].replace(b"</sheetData>", b'<row r="10"><c r="L10"><f>SUM(L1:L9)</f></c></row></sheetData>')
        with ZipFile(self.book, "w") as archive:
            for name, data in parts.items():
                archive.writestr(name, data)
        original = self.book.read_bytes()
        with self.assertRaises(ValueError):
            m.apply_run(self.book, self.source, self.decisions(m), self.root / "output")
        self.assertEqual(original, self.book.read_bytes())
        self.assertFalse((self.root / "output" / "Протокол Совещания.xlsx").exists())

    def test_deleted_task_id_cannot_be_reused(self):
        m = load_tool()
        output = self.root / "output"
        m.apply_run(self.book, self.source, self.decisions(m), output)
        current = output / "Протокол Совещания.xlsx"
        self.source.write_text("Удалить задачу.", encoding="utf-8")
        deletion = {"op": "DELETE", "task_id": "MP-test", "row": 10, "items": ["T002"],
                    "values": {}, "reason": "Явное удаление", "evidence": [{"paragraph": 1, "quote": "Удалить задачу."}]}
        m.apply_run(current, self.source, self.decisions(m, current, [deletion]), output)
        before = current.read_bytes()
        self.source.write_text("Проверить поставку.\n\nДругая встреча.", encoding="utf-8")
        with self.assertRaises(ValueError):
            m.apply_run(current, self.source, self.decisions(m, current), output)
        self.assertEqual(before, current.read_bytes())

    def test_contract_rejects_analysis_in_working_cells(self):
        m = load_tool()
        plan = self.decisions(m)
        plan['protocol_contract'] = '1'
        task_id = 'MP-' + plan['source_sha256'][:12] + '-001'
        plan['operations'][0]['task_id'] = task_id
        plan['dispositions'][0]['task_id'] = task_id
        plan['operations'][0]['values']['K'] = 'Дата не установлена'
        plan['operations'][0]['values']['J'] = 'Срок: завтра.\nКонтроль: назначение проверить по P034.'
        with self.assertRaises(ValueError):
            m.validate_plan(plan, self.source.read_bytes())
        plan['operations'][0]['values']['J'] = 'Срок: завтра.\nКонтроль: уточнить ответственного.'
        m.validate_plan(plan, self.source.read_bytes())

    def test_contract_checks_dates_status_and_comment_shape(self):
        m = load_tool()
        for bad_values in [
            {'I': 'поручено'}, {'F': 'завтра'}, {'H': 3}, {'B': 'новый ID'},
            {'C': 'Иванов — по P034'}, {'J': 'Подробное рассуждение без формата'},
            {'J': 'Контроль: уточнить.\nСрок: завтра.'}, {'K': 'source.txt; P001'},
        ]:
            with self.subTest(bad_values=bad_values):
                plan = self.decisions(m)
                plan['protocol_contract'] = '1'
                task_id = 'MP-' + plan['source_sha256'][:12] + '-001'
                plan['operations'][0]['task_id'] = task_id
                plan['dispositions'][0]['task_id'] = task_id
                plan['operations'][0]['values'].update({'J': 'Срок: завтра.', 'K': 'Дата не установлена'})
                plan['operations'][0]['values'].update(bad_values)
                with self.assertRaises(ValueError):
                    m.validate_plan(plan, self.source.read_bytes())

    def test_contract_requires_explicit_meeting_date_and_dispositions(self):
        m = load_tool()
        plan = self.decisions(m)
        plan['protocol_contract'] = '1'
        task_id = 'MP-' + plan['source_sha256'][:12] + '-001'
        plan['operations'][0]['task_id'] = task_id
        plan['dispositions'][0]['task_id'] = task_id
        plan['operations'][0]['values'].update({'J': 'Срок: завтра.', 'K': 'Дата не установлена'})
        del plan['meeting_date']
        with self.assertRaises(ValueError):
            m.validate_plan(plan, self.source.read_bytes())
        plan['meeting_date'] = None
        plan['dispositions'] = []
        with self.assertRaises(ValueError):
            m.validate_plan(plan, self.source.read_bytes())

    def test_cli_refuses_new_unversioned_decisions(self):
        m = load_tool()
        path = self.root / 'decisions.json'
        path.write_text(json.dumps(self.decisions(m)), encoding='utf-8')
        output = self.root / 'output'
        result = subprocess.run([sys.executable, str(SCRIPT), '--workbook', str(self.book),
                                 '--transcript', str(self.source), '--decisions', str(path),
                                 '--output', str(output)], capture_output=True, text=True)
        self.assertEqual(2, result.returncode)
        self.assertFalse(output.exists())

    def test_windows_lock_uses_same_first_byte_and_releases_it(self):
        m = load_tool()
        calls = []
        def locking(fd, mode, length):
            import os
            calls.append((mode, length, os.lseek(fd, 0, os.SEEK_CUR)))
        backend = SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking)
        with patch.object(m, "fcntl", None), patch.object(m, "msvcrt", backend):
            with m.output_lock(self.root / "output"):
                self.assertEqual([(1, 1, 0)], calls)
        self.assertEqual([(1, 1, 0), (2, 1, 0)], calls)

    def test_crlf_transcript_keeps_paragraph_numbers_and_original_bytes(self):
        m = load_tool()
        self.source.write_bytes("Проверить поставку.\r\n\r\nОбновить статус.\r\nДоложить результат.".encode('utf-8'))
        plan = self.decisions(m)
        plan['operations'][0]['evidence'] = [{'paragraph': 2, 'quote': 'Обновить статус.\nДоложить результат.'}]
        run = m.apply_run(self.book, self.source, plan, self.root / 'output')
        self.assertEqual(self.source.read_bytes(), (run / 'source.txt').read_bytes())

    def test_windows_lock_contention_does_not_enter_or_unlock(self):
        m = load_tool()
        calls = []
        def locking(fd, mode, length):
            calls.append(mode)
            raise OSError(errno.EACCES, "Locked by another process")
        backend = SimpleNamespace(LK_NBLCK=1, LK_UNLCK=2, locking=locking)
        with patch.object(m, "fcntl", None), patch.object(m, "msvcrt", backend):
            with self.assertRaisesRegex(ValueError, "Another process"):
                with m.output_lock(self.root / "output"):
                    self.fail("Lock contention must prevent entry")
        self.assertEqual([1], calls)

    def test_profile_rejects_changed_columns_without_creating_output(self):
        m = load_tool()
        data, _ = m.edit_workbook(self.book.read_bytes(), [
            {'op': 'UPDATE', 'row': 9, 'task_id': 'legacy-9', 'values': {'C': 'Новый отдел'}}])
        with ZipFile(BytesIO(data)) as z:
            parts = {n: z.read(n) for n in z.namelist()}
        parts[m.SHEET] = parts[m.SHEET].replace('Ответственный'.encode(), 'Стоимость'.encode())
        with ZipFile(self.book, 'w') as z:
            for name, content in parts.items():
                z.writestr(name, content)
        with self.assertRaisesRegex(ValueError, 'profile'):
            m.apply_run(self.book, self.source, self.decisions(m), self.root / 'output')
        self.assertFalse((self.root / 'output').exists())

    def test_profile_rejects_wrong_sheet_mapping(self):
        m = load_tool()
        with ZipFile(self.book) as z:
            parts = {n: z.read(n) for n in z.namelist()}
        parts['xl/_rels/workbook.xml.rels'] = parts['xl/_rels/workbook.xml.rels'].replace(b'sheet1.xml', b'sheet2.xml')
        with ZipFile(self.book, 'w') as z:
            for name, content in parts.items():
                z.writestr(name, content)
        with self.assertRaisesRegex(ValueError, 'profile'):
            m.apply_run(self.book, self.source, self.decisions(m), self.root / 'output')

    def test_external_revision_preserves_customer_changes_and_previous_output(self):
        m = load_tool()
        output = self.root / 'output'
        first = self.decisions(m)
        run1 = m.apply_run(self.book, self.source, first, output)
        current = output / m.CURRENT_NAME
        previous = current.read_bytes()
        data, _ = m.edit_workbook(previous, [{'op': 'UPDATE', 'row': 9, 'task_id': 'legacy-9',
                                             'values': {'C': 'Новый отдел', 'F': 47000, 'D': 'Новая редакция заказчика'}}])
        external = self.root / 'customer-latest.xlsx'
        external.write_bytes(data)
        self.source.write_text('Проверить поставку.\n\nНовая встреча.', encoding='utf-8')
        plan = self.decisions(m, external)
        plan['operations'][0]['task_id'] = 'MP-new-meeting'
        with self.assertRaises(ValueError):
            m.apply_run(external, self.source, plan, output)
        plan['external_basis'] = {'previous_output_sha256': m.sha256(previous), 'reason': 'Заказчик передал актуальную редакцию'}
        run2 = m.apply_run(external, self.source, plan, output)
        self.assertEqual(previous, (run2 / 'previous-current.xlsx').read_bytes())
        self.assertEqual(data, (run2 / 'before.xlsx').read_bytes())
        self.assertEqual(previous, (run1 / 'after.xlsx').read_bytes())
        row = m.read_rows(current.read_bytes())[9]
        self.assertEqual(('Новый отдел', '47000', 'Новая редакция заказчика'), (row['C'], row['F'], row['D']))
        after = current.read_bytes()
        self.assertEqual(run2, m.apply_run(current, self.source, plan, output))
        self.assertEqual(after, current.read_bytes())
        old_source = self.root / 'old-source.txt'
        old_source.write_bytes((run1 / 'source.txt').read_bytes())
        with self.assertRaises(ValueError):
            m.apply_run(self.book, old_source, first, output)
        self.assertEqual(after, current.read_bytes())

    def test_external_revision_publication_failure_recovers_from_previous_current(self):
        m = load_tool()
        output = self.root / 'output'
        m.apply_run(self.book, self.source, self.decisions(m), output)
        current = output / m.CURRENT_NAME
        previous = current.read_bytes()
        data, _ = m.edit_workbook(previous, [{'op': 'UPDATE', 'row': 9, 'task_id': 'legacy-9', 'values': {'C': 'Новый отдел'}}])
        external = self.root / 'fresh.xlsx'
        external.write_bytes(data)
        self.source.write_text('Проверить поставку.\n\nСледующая встреча.', encoding='utf-8')
        plan = self.decisions(m, external)
        plan['operations'][0]['task_id'] = 'MP-recovery'
        plan['external_basis'] = {'previous_output_sha256': m.sha256(previous), 'reason': 'Актуальная книга заказчика'}
        with patch.object(m, 'atomic_write', side_effect=OSError('interrupted')):
            with self.assertRaises(OSError):
                m.apply_run(external, self.source, plan, output)
        self.assertEqual(previous, current.read_bytes())
        run = m.apply_run(external, self.source, plan, output)
        self.assertEqual((run / 'after.xlsx').read_bytes(), current.read_bytes())
        self.assertEqual(2, len(list((output / 'history').glob('run-*'))))


if __name__ == "__main__":
    unittest.main()
