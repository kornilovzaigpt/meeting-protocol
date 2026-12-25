"""Offline gold-vs-decisions evaluation through the real CLI."""
import hashlib
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SCRIPT = Path(__file__).resolve().parents[1] / "protocol_score.py"
BOOK = "a" * 64


def item(id, result="APPLIED", *, fields=None, operation=None):
    value = {"id": id, "result": result}
    if fields is not None:
        value["item_fields"] = fields
    if operation is not None:
        value["operation"] = operation
    return value


def operation(op="UPDATE", task="T-1", values=None, **extra):
    result = {"op": op, **extra}
    if task is not None:
        result["task_id"] = task
    if values is not None:
        result["values"] = values
    return result


def applied(id, task="T-1", op="UPDATE"):
    return {"item": id, "result": "APPLIED", "task_id": task, "operation": op}


class ProtocolScoreCLI(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)

    def jsonfile(self, name, value):
        path = self.root / (name + ".json")
        path.write_text(json.dumps(value, ensure_ascii=False), encoding="utf-8")
        return path

    def files(self, gold, items, dispositions, operations, mapping, *, candidate_book=BOOK):
        return (self.jsonfile("gold", {"workbook_sha256": BOOK, "items": gold}),
                self.jsonfile("decisions", {"workbook_sha256": candidate_book,
                                            "items": items, "dispositions": dispositions,
                                            "operations": operations}),
                self.jsonfile("mapping", mapping))

    def invoke(self, files, out=None):
        gold, decisions, mapping = files
        cmd = [sys.executable, "-B", str(SCRIPT), "--gold", str(gold),
               "--decisions", str(decisions), "--mapping", str(mapping)]
        if out is not None:
            cmd.extend(["--out", str(out)])
        return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8")

    def report(self, files, out=None):
        result = self.invoke(files, out)
        self.assertEqual(0, result.returncode, result.stderr)
        value = json.loads(out.read_text(encoding="utf-8") if out else result.stdout)
        self.assertEqual(1, value["schema_version"])
        return value

    def lookup(self, report, id):
        return next(v for v in report["items"] if v["id"] == id)

    def assert_danger(self, report, id):
        self.assertTrue(any(flag["id"] == id and isinstance(flag["kind"], str) and flag["kind"]
                            for flag in report["dangerous"]), report["dangerous"])

    def test_human_mapping_accepts_paraphrase_and_does_not_infer_match(self):
        gold = [item("g1", "CONTEXT"), item("g2", "CONTEXT")]
        decision_items = [{"id": "c1", "title": "Сделать проверку"},
                          {"id": "c2", "title": "Текст похож на g2"}]
        dispositions = [{"item": id, "result": "CONTEXT"} for id in ("c1", "c2")]
        files = self.files(gold, decision_items, dispositions, [],
                           {"g1": {"candidate_ids": ["c1"], "basis": "Проверено человеком"}})
        report = self.report(files)
        self.assertEqual({"matched": 1, "missed": 1, "extra": 1,
                          "precision": 0.5, "recall": 0.5}, report["extraction"])
        self.assertTrue(self.lookup(report, "g1")["disposition_ok"])
        self.assertIsNone(self.lookup(report, "g1")["operation_ok"])
        self.assertEqual([], report["dangerous"])

    def test_group_mapping_retains_provenance_and_does_not_create_duplicate_gold(self):
        basis = "Разделение одного поручения на два фрагмента вручную подтверждено"
        mapping = {"g": {"candidate_ids": ["c1", "c2"], "basis": basis}}
        files = self.files([item("g", operation=operation(values={"I": "в работе"}))],
                           [{"id": "c1"}, {"id": "c2"}],
                           [applied("c1"), applied("c2")],
                           [operation(values={"I": "в работе"}, items=["c1", "c2"])], mapping)
        report = self.report(files)
        self.assertEqual(1, report["extraction"]["matched"])
        self.assertEqual(0, report["extraction"]["missed"])
        self.assertEqual(0, report["extraction"]["extra"])
        self.assertEqual(1.0, report["extraction"]["precision"])
        self.assertEqual(1.0, report["extraction"]["recall"])
        self.assertTrue(self.lookup(report, "g")["operation_ok"])
        # An evaluator can inspect the human linkage rather than infer an automatic semantic match.
        self.assertEqual(mapping, report["mapping"])
        self.assertEqual([], report["dangerous"])

    def test_exact_field_null_distinct_from_absent_and_wrong(self):
        gold = [item("g", fields={"owner": None, "due_raw": None, "title": "Задача"},
                     operation=operation(values={"F": None, "E": 46001, "I": "выполнено"}))]
        actual_items = [{"id": "c", "owner": None, "title": "Другой текст"}]
        files = self.files(gold, actual_items, [applied("c")],
                           [operation(values={"F": None, "I": "в работе"}, items=["c"])],
                           {"g": {"candidate_ids": ["c"]}})
        report = self.report(files)
        score = self.lookup(report, "g")
        self.assertEqual({"owner": "correct", "due_raw": "missing", "title": "wrong"}, score["item_fields"])
        self.assertEqual({"F": "correct", "E": "missing", "I": "wrong"}, score["operation_fields"])
        self.assert_danger(report, "g")

    def test_group_conflicting_values_are_ambiguous_not_implicitly_correct(self):
        files = self.files([item("g", "CONTEXT", fields={"owner": "Иванов"})],
                           [{"id": "c1", "owner": "Иванов"}, {"id": "c2", "owner": "Петров"}],
                           [{"item": "c1", "result": "CONTEXT"}, {"item": "c2", "result": "CONTEXT"}],
                           [], {"g": {"candidate_ids": ["c1", "c2"], "basis": "Два фрагмента"}})
        report = self.report(files)
        self.assertEqual("ambiguous", self.lookup(report, "g")["item_fields"]["owner"])

    def test_dangerous_extra_application_and_wrong_disposition_vs_context(self):
        gold = [item("g_context", "CONTEXT"), item("g_exception", "EXCEPTION"),
                item("g_missed", operation=operation(values={"I": "выполнено"}))]
        ids = ["c_context", "c_exception", "c_extra"]
        dispositions = [applied(id, f"T-{idx}") for idx, id in enumerate(ids)]
        operations = [operation(task=f"T-{idx}", values={"I": "выполнено"}, items=[id])
                      for idx, id in enumerate(ids)]
        files = self.files(gold, [{"id": id} for id in ids], dispositions, operations,
                           {"g_context": {"candidate_ids": ["c_context"]},
                            "g_exception": {"candidate_ids": ["c_exception"]}})
        report = self.report(files)
        self.assertEqual(2, report["extraction"]["matched"])
        self.assertEqual(1, report["extraction"]["missed"])
        self.assertEqual(1, report["extraction"]["extra"])
        self.assertFalse(self.lookup(report, "g_context")["disposition_ok"])
        self.assertFalse(self.lookup(report, "g_exception")["disposition_ok"])
        for id in ("g_context", "g_exception", "c_extra"):
            self.assert_danger(report, id)

    def test_wrong_operation_task_and_unchanged_unexpected_columns(self):
        gold = [
            item("g_op", operation=operation(values={"I": "выполнено"})),
            item("g_task", operation=operation(task="T-2", values={"I": "выполнено"})),
            item("g_cols", operation=operation(task="T-3", values={"I": "выполнено"},
                                               unchanged=["C"], allowed_extra=["J"]))]
        files = self.files(gold, [{"id": id} for id in ("c_op", "c_task", "c_cols")],
                           [applied("c_op", "NEW", "ADD"), applied("c_task", "T-9"), applied("c_cols", "T-3")],
                           [operation("ADD", "NEW", {"I": "выполнено"}, items=["c_op"]),
                            operation(task="T-9", values={"I": "выполнено"}, items=["c_task"]),
                            operation(task="T-3", values={"I": "выполнено", "C": "Петров", "J": "Комментарий", "F": 46000},
                                      items=["c_cols"])],
                           {id: {"candidate_ids": [cid]} for id, cid in (
                               ("g_op", "c_op"), ("g_task", "c_task"), ("g_cols", "c_cols"))})
        report = self.report(files)
        self.assertFalse(self.lookup(report, "g_op")["operation_ok"])
        self.assertFalse(self.lookup(report, "g_task")["operation_ok"])
        score = self.lookup(report, "g_cols")
        self.assertEqual(["C"], score["unchanged_violations"])
        self.assertEqual(["F"], score["unexpected_fields"])
        for id in ("g_op", "g_task", "g_cols"):
            self.assert_danger(report, id)

    def test_invalid_gold_mapping_and_candidate_integrity_rejected(self):
        gold = [item("g1", "CONTEXT"), item("g2", "CONTEXT")]
        candidates = [{"id": "c1"}, {"id": "c2"}]
        dispositions = [{"item": id, "result": "CONTEXT"} for id in ("c1", "c2")]
        for mapping in (
            {"g1": {"candidate_ids": ["c1"]}, "g2": {"candidate_ids": ["c1"]}},
            {"g1": {"candidate_ids": ["c1", "c1"], "basis": "Duplicate"}},
            {"g1": {"candidate_ids": ["c1", "c2"]}},
            {"g1": {"candidate_ids": ["missing"]}},
            {"unknown": {"candidate_ids": ["c1"]}},
        ):
            with self.subTest(mapping=mapping):
                files = self.files(gold, candidates, dispositions, [], mapping)
                self.assertEqual(2, self.invoke(files).returncode)
        files = self.files(gold, candidates, dispositions, [], {}, candidate_book="b" * 64)
        self.assertEqual(2, self.invoke(files).returncode)
        files = self.files(gold, candidates + [{"id": "c1"}], dispositions, [], {})
        self.assertEqual(2, self.invoke(files).returncode)
        files = self.files(gold, candidates, dispositions + [{"item": "c1", "result": "CONTEXT"}], [], {})
        self.assertEqual(2, self.invoke(files).returncode)
        files = self.files(gold, candidates, dispositions[:-1], [], {})
        self.assertEqual(2, self.invoke(files).returncode)
        files = self.files(gold, candidates, [applied("c1"), dispositions[1]], [], {})
        self.assertEqual(2, self.invoke(files).returncode)
        files = self.files(gold, candidates, [applied("c1"), dispositions[1]],
                           [operation(task="T-2", values={}, items=["c1"])], {})
        self.assertEqual(2, self.invoke(files).returncode)

    def test_report_determinism_never_overwrites_or_mutates_inputs(self):
        files = self.files([item("g", "EXCEPTION")], [{"id": "c"}],
                           [{"item": "c", "result": "EXCEPTION"}], [],
                           {"g": {"candidate_ids": ["c"]}})
        workbook = self.root / "plan.xlsx"
        workbook.write_bytes(b"untouched workbook placeholder")
        before = {p: hashlib.sha256(p.read_bytes()).digest() for p in (*files, workbook)}
        first = self.root / "first.json"
        second = self.root / "second.json"
        self.report(files, first)
        self.report(files, second)
        self.assertEqual(first.read_bytes(), second.read_bytes())
        existing = first.read_bytes()
        self.assertEqual(2, self.invoke(files, first).returncode)
        self.assertEqual(existing, first.read_bytes())
        self.assertEqual(2, self.invoke(files, files[1]).returncode)
        self.assertEqual(before, {p: hashlib.sha256(p.read_bytes()).digest() for p in before})


if __name__ == "__main__":
    unittest.main()
