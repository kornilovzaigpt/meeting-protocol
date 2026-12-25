"""Owner-only projections and identity, real CLI on disposable synthetic data."""
from io import BytesIO
from pathlib import Path
import json
import subprocess
import sys
import tempfile
import unittest
import uuid
import xml.etree.ElementTree as ET
from zipfile import ZipFile

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import protocol_history as ph
import history_index as hi


class OwnerExport(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.current = self.root / ph.CURRENT_NAME
        self.current.write_bytes((SKILL / "assets/demo/input.xlsx").read_bytes())

    def call(self, cmd, *args, rc=0):
        before = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SKILL / "scripts/meeting.py"),
            "--project", str(self.root), cmd, "--as-of", "2026-02-10", *args],
            capture_output=True, encoding="utf-8")
        self.assertEqual(rc, proc.returncode, proc.stderr)
        self.assertEqual(before, {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        if rc:
            self.assertEqual("", proc.stdout)
            return proc.stderr
        return proc.stdout if "markdown" in args else json.loads(proc.stdout)

    def update(self, row, **fields):
        data = self.current.read_bytes()
        new, _ = ph.edit_workbook(data, [dict(op="UPDATE", row=row, task_id=hi.task_ids(self.root, data)[row], values=fields)])
        self.current.write_bytes(new)

    def formula(self, addr, cached=None):
        output = BytesIO()
        with ZipFile(self.current) as src, ZipFile(output, "w") as out:
            for name in src.namelist():
                value = src.read(name)
                if name == ph.SHEET:
                    sheet = ET.fromstring(value)
                    ns = ph.NS["m"]
                    cell = sheet.find(f".//m:c[@r='{addr}']", ph.NS)
                    for child in list(cell):
                        cell.remove(child)
                    cell.set("t", "str")
                    ET.SubElement(cell, f"{{{ns}}}f").text = '"cache"'
                    if cached is not None:
                        ET.SubElement(cell, f"{{{ns}}}v").text = cached
                    value = ET.tostring(sheet, encoding="utf-8")
                out.writestr(name, value)
        self.current.write_bytes(output.getvalue())

    def test_exact_owner_isolation_and_no_history(self):
        self.update(9, C="А, Б", J="Условия: <script>![x](https://bad.example)")
        self.update(10, C="Другой СЕКРЕТ", D="Чужой СЕКРЕТ")
        self.update(11, C="А, Б", J="Контроль: проверка")
        self.formula("I11", "выполнено-КЭШ")
        result = self.call("assignments", "--owner", "А, Б")
        self.assertEqual("owner_export", result["distribution"])
        self.assertEqual({"owner":"А, Б", "owner_kind":"joint"}, result["owner_filter"])
        self.assertEqual([9], [t["row"] for g in result["groups"] for t in g["tasks"]])
        self.assertEqual([11], [t["row"] for t in result["uncertain_tasks"]])
        self.assertIsNone(result["uncertain_tasks"][0]["status"])
        raw = json.dumps(result, ensure_ascii=False)
        for word in ("СЕКРЕТ", "выполнено-КЭШ", "other_changes", "comment_evidence", "meeting_transfers", "counts"):
            self.assertNotIn(word, raw)
        md = self.call("assignments", "--owner", "А, Б", "--format", "markdown")
        self.assertNotIn("СЕКРЕТ", md)
        self.assertNotIn("<script>", md)
        self.assertIn("&#60;script&#62;", md)
        self.assertIn("совместное", md)
        for owner in ("А", "Б", "а, б", "А, Б ", "", "Не установлен", "не установлен", "Другой"):
            self.call("assignments", "--owner", owner, rc=2)
        self.assertEqual("internal", self.call("assignments")["distribution"])
        self.assertIn("не предназначен для рассылки", self.call("assignments", "--format", "markdown"))

    def test_unknown_formula_c_and_uncertain_own_formula_d(self):
        self.update(9, C="Личный")
        self.update(10, C="Личный")
        self.formula("C9", "КЭШ-ВЛАДЕЛЕЦ")
        self.formula("D10", None)
        self.call("assignments", "--owner", "КЭШ-ВЛАДЕЛЕЦ", rc=2)
        result = self.call("assignments", "--owner", "Личный")
        self.assertEqual([10], [t["row"] for t in result["uncertain_tasks"]])
        self.assertIsNone(result["uncertain_tasks"][0]["title"])
        self.assertNotIn("КЭШ-ВЛАДЕЛЕЦ", json.dumps(result, ensure_ascii=False))

    def test_excel_errors_are_not_owner_names_or_confirmed_fields(self):
        self.update(9, C="Группа")
        self.update(10, C="Группа")
        self.update(11, C="Группа")
        text = self.root / "source.txt"
        text.write_text("Учебный текст.", encoding="utf-8")
        data = self.current.read_bytes()
        plan = dict(protocol_contract="1", meeting_id="M-000001", meeting_date="2026-02-01",
                    workbook_sha256=ph.sha256(data), source_sha256=ph.sha256(text.read_bytes()),
                    operations=[], dispositions=[], exceptions=[], context=[], constraints=[])
        ph.apply_run(self.current, text, plan, self.root, project=True, expected_current_sha256=ph.sha256(data))
        dest = BytesIO()
        with ZipFile(self.current) as src, ZipFile(dest, "w") as out:
            for name in src.namelist():
                value = src.read(name)
                if name == ph.SHEET:
                    sheet = ET.fromstring(value)
                    ns = ph.NS["m"]
                    for addr in ("C9", "B10", "D10", "F10", "I10", "J10"):
                        cell = sheet.find(f".//m:c[@r='{addr}']", ph.NS)
                        if cell is None:
                            row = sheet.find(f".//m:row[@r='{addr[1:]}']", ph.NS)
                            cell = ET.Element(f"{{{ns}}}c", {"r":addr})
                            cells = list(row)
                            position = next((i for i, c in enumerate(cells) if c.get("r", "Z")[0] > addr[0]), len(cells))
                            row.insert(position, cell)
                        for child in list(cell):
                            cell.remove(child)
                        cell.set("t", "e")
                        ET.SubElement(cell, f"{{{ns}}}v").text = "#REF!"
                    value = ET.tostring(sheet, encoding="utf-8")
                out.writestr(name, value)
        self.current.write_bytes(dest.getvalue())
        self.call("assignments", "--owner", "#REF!", rc=2)
        selected = self.call("assignments", "--owner", "Группа")
        item = next(t for t in selected["uncertain_tasks"] if t["row"] == 10)
        self.assertEqual(["B","D","F","I","J"], item["error_fields"])
        for key in ("task_id", "title", "due", "status", "comment"):
            self.assertIsNone(item[key])
        self.assertNotIn("#REF!", json.dumps(selected, ensure_ascii=False))
        internal = self.call("agenda")
        self.assertNotIn("#REF!", json.dumps(internal, ensure_ascii=False))

    def test_closed_owner_empty_and_archive_only_refusal(self):
        self.update(9, C="Только закрыто", I="выполнено")
        self.update(10, C="Другой")
        self.update(11, C="Другой")
        result = self.call("assignments", "--owner", "Только закрыто")
        self.assertEqual([], result["groups"][0]["tasks"])
        self.assertEqual([], result["uncertain_tasks"])
        text = self.root / "source.txt"
        text.write_text("Учебный текст.", encoding="utf-8")
        data = self.current.read_bytes()
        plan = dict(protocol_contract="1", meeting_id="M-000001", meeting_date="2026-02-01",
                    workbook_sha256=ph.sha256(data), source_sha256=ph.sha256(text.read_bytes()),
                    operations=[], dispositions=[], exceptions=[], context=[], constraints=[])
        ph.apply_run(self.current, text, plan, self.root, project=True, expected_current_sha256=ph.sha256(data))
        self.current.unlink()
        self.assertEqual("missing", self.call("assignments")["snapshot"]["state"])
        self.call("assignments", "--owner", "Другой", rc=2)

    def test_object_identity_existing_and_absent_no_init(self):
        for command in ("agenda", "assignments"):
            absent = self.call(command)
            self.assertEqual({"project_id":None, "state":"unidentified", "local_label":self.root.name}, absent["object"])
            self.assertNotIn(str(self.root), json.dumps(absent, ensure_ascii=False))
        self.assertFalse((self.root / ".meeting-protocol").exists())
        project = self.root / ".meeting-protocol/project.json"
        project.parent.mkdir()
        identity = str(uuid.uuid4())
        metadata = dict(schema=3, project_id=identity, version="2.1.0", created_utc="2026-02-10T00:00:00Z", current=ph.CURRENT_NAME)
        project.write_text(json.dumps(metadata), encoding="utf-8")
        for command in ("agenda", "assignments"):
            self.assertEqual({"project_id":identity,"state":"identified","local_label":self.root.name}, self.call(command)["object"])
        metadata["project_id"] = "не UUID"
        project.write_text(json.dumps(metadata), encoding="utf-8")
        self.call("assignments", rc=2)

if __name__ == "__main__":
    unittest.main()
