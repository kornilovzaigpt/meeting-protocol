"""Read-only planning views, exercised through the real CLI on disposable books."""
from datetime import date
from pathlib import Path
import json
from io import BytesIO
from zipfile import ZipFile
import xml.etree.ElementTree as ET
import subprocess
import sys
import tempfile
import unittest

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import protocol_history as ph
import history_index as hi


def serial(value):
    return (date.fromisoformat(value) - date(1899, 12, 30)).days


class NextTools(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.base = self.root / "input.xlsx"
        self.base.write_bytes((SKILL / "assets/demo/input.xlsx").read_bytes())
        self.current = self.root / ph.CURRENT_NAME
        self.source = self.root / "source.txt"
        self.task = hi.task_ids(self.root, self.base.read_bytes())[9]

    def publish(self, n, day, *, fields=None, exception=False, corrects=None):
        book = self.current if self.current.exists() else self.base
        text = f"Учебная встреча {n}. {day}. <script>![x](https://bad.example)"
        self.source.write_text(text, encoding="utf-8")
        evidence = [{"paragraph": 1, "quote": text}]
        plan = dict(protocol_contract="1", meeting_id=f"M-{n:06d}", meeting_date=day,
                    workbook_sha256=ph.sha256(book.read_bytes()),
                    source_sha256=ph.sha256(self.source.read_bytes()), operations=[],
                    dispositions=[], exceptions=[], context=[], constraints=[])
        if fields is not None:
            plan["operations"] = [dict(op="UPDATE", task_id=self.task, row=9,
                values={**fields, "K": date.fromisoformat(day).strftime("%d.%m.%Y")},
                items=["T1"], evidence=evidence)]
            plan["dispositions"] = [dict(item="T1", result="APPLIED", task_id=self.task, operation="UPDATE")]
        if exception:
            plan["exceptions"] = [dict(id="T2", reason="Уточнить", evidence=evidence)]
            plan["dispositions"].append(dict(item="T2", result="EXCEPTION"))
        if corrects:
            plan["corrects_run"] = corrects.name
        return ph.apply_run(book, self.source, plan, self.root, project=True,
                            expected_current_sha256=ph.sha256(book.read_bytes()) if self.current.exists() else None)

    def cli(self, cmd, *args, rc=0):
        before = {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()}
        proc = subprocess.run([sys.executable, "-B", "-X", "utf8", str(SKILL / "scripts/meeting.py"),
            "--project", str(self.root), cmd, "--as-of", "2026-02-10", *args],
            capture_output=True, encoding="utf-8")
        self.assertEqual(rc, proc.returncode, proc.stderr)
        self.assertEqual(before, {p.relative_to(self.root): p.read_bytes() for p in self.root.rglob("*") if p.is_file()})
        return proc.stdout if "--format" in args else json.loads(proc.stdout) if rc == 0 else proc.stderr

    def test_views_and_pending_current(self):
        self.publish(1, "2026-01-21", fields={"F": serial("2026-02-09")})
        self.publish(2, "2026-01-22", fields={"F": serial("2026-02-11")})
        self.publish(3, "2026-01-23", exception=True)
        data, _ = ph.edit_workbook(self.current.read_bytes(), [
            dict(op="UPDATE", task_id=self.task, row=9, values={"C":"Новый отдел", "F":serial("2026-02-09")}),
            dict(op="UPDATE", task_id=hi.task_ids(self.root,self.current.read_bytes())[10], row=10,
                 values={"C":"А, Б", "F":serial("2026-02-17")}),
            dict(op="UPDATE", task_id=hi.task_ids(self.root,self.current.read_bytes())[11], row=11,
                 values={"I":"выполнено"})])
        self.current.write_bytes(data)
        result = self.cli("agenda", "--stale-meetings", "1")
        self.assertEqual("external_pending", result["snapshot"]["state"])
        tasks = {t["row"]:t for g in result["groups"] for t in g["tasks"]}
        self.assertEqual({9,10}, set(tasks))
        self.assertEqual(("Новый отдел","overdue",2,1), (tasks[9]["owner"], tasks[9]["due_kind"],
                         len(tasks[9]["meeting_transfers"]), tasks[9]["stale_meetings"]))
        self.assertEqual("near", tasks[10]["due_kind"])
        self.assertEqual("M-000003", result["exceptions"][0]["meeting_id"])
        self.assertEqual({"joint","exact"}, {g["owner_kind"] for g in result["groups"]})
        self.assertEqual({9,10}, {t["row"] for g in self.cli("assignments")["groups"] for t in g["tasks"]})
        md = self.cli("agenda", "--format", "markdown")
        self.assertNotIn("<script>", md)
        self.assertNotIn("![x](", md)
        self.assertIn("&#60;script&#62;", md)

    def test_comment_provenance_matches_actual_current_value(self):
        self.publish(1, "2026-01-21", fields={"J":"Условия: письменное согласование."})
        result = self.cli("agenda")
        task = next(t for g in result["groups"] for t in g["tasks"] if t["row"] == 9)
        self.assertEqual("meeting", task["comment_evidence"]["kind"])
        self.assertTrue(task["comment_evidence"]["evidence"])
        data, _ = ph.edit_workbook(self.current.read_bytes(), [dict(op="UPDATE",
            task_id=self.task, row=9, values={"J":"Условия: ручное уточнение."})])
        self.current.write_bytes(data)
        result = self.cli("agenda")
        task = next(t for g in result["groups"] for t in g["tasks"] if t["row"] == 9)
        self.assertEqual("external_pending", task["comment_evidence"]["kind"])
        self.assertEqual([], task["comment_evidence"]["evidence"])
        self.assertIsNone(task["comment_evidence"]["source"])

    def test_formula_caches_are_not_confirmed_values(self):
        self.publish(1, "2026-01-21")
        original = self.current.read_bytes()
        destination = BytesIO()
        with ZipFile(BytesIO(original)) as src, ZipFile(destination, "w") as out:
            for name in src.namelist():
                value = src.read(name)
                if name == ph.SHEET:
                    sheet = ET.fromstring(value)
                    ns = ph.NS["m"]
                    for addr, typ, cached in [("F9", "n", str(serial("2026-02-01"))),
                                               ("I10", "str", "выполнено")]:
                        cell = sheet.find(f".//m:c[@r='{addr}']", ph.NS)
                        for child in list(cell):
                            cell.remove(child)
                        cell.set("t", typ)
                        ET.SubElement(cell, f"{{{ns}}}f").text = "1+1"
                        ET.SubElement(cell, f"{{{ns}}}v").text = cached
                    value = ET.tostring(sheet, encoding="utf-8")
                out.writestr(name, value)
        self.current.write_bytes(destination.getvalue())
        result = self.cli("assignments")
        known = {t["row"]: t for g in result["groups"] for t in g["tasks"]}
        self.assertIsNone(known[9]["due"])
        self.assertEqual("unknown", known[9]["due_kind"])
        self.assertNotIn(10, known)
        uncertain = next(t for t in result["uncertain_tasks"] if t["row"] == 10)
        self.assertIsNone(uncertain["status"])
        for task, field in [(known[9], "F"), (uncertain, "I")]:
            event = next(e for e in task["other_changes"] if e["field"] == field)
            self.assertIn("after", event["formula_sides"])
            self.assertIsNone(event["after_date"])
            self.assertIsNone(event["after"])

    def test_archive_fallback_and_pending_refusal(self):
        self.publish(1, "2026-01-21")
        self.current.unlink()
        self.assertEqual("missing", self.cli("assignments")["snapshot"]["state"])
        pending = self.root / ".meeting-protocol/recovery/pending-publications/M-000001.json"
        pending.parent.mkdir(parents=True, exist_ok=True)
        pending.write_text("{}", encoding="utf-8")
        self.cli("agenda", rc=2)

if __name__ == "__main__":
    unittest.main()
