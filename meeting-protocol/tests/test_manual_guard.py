"""Guard overlapping manual business values on newly selected CLI bases."""
from pathlib import Path
import tempfile
import unittest
from copy import deepcopy
import test_review as fixtures
from mp_io import put, load, META, INPUT, ITEMS, TEXT, digest, sha256
import meeting
import project_flow as flow
import review
import publication
import protocol_history as ph
import history_index as hi
from test_task_match_versions import renumber


class ManualGuard(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        first = fixtures.new_case(self.root)
        fixtures.decide_basic(self.root, first)
        publication.publish(self.root, first)
        self.current = self.root / ph.CURRENT_NAME
        self.row = 12
        self.task = ph.read_rows(self.current.read_bytes())[self.row]["B"]
        self.history = self.root / META / "history"
        first_run, = self.history.glob("run-*")
        self.assertEqual(3, load(first_run / "manifest.json")["history_version"])

    def manual(self, **fields):
        data, _ = ph.edit_workbook(self.current.read_bytes(), [
            dict(op="UPDATE", task_id=self.task, row=self.row, values=fields)])
        self.current.write_bytes(data)
        return data

    def start(self, text, *, cli=True):
        put(self.root / "Входящие/Текст.txt", text)
        args = {"sources": ["Входящие/Текст.txt"]}
        created = (meeting.execute(self.root, {"action": "start", **args}) if cli
                   else flow.start(self.root, manual_guard=True, **args))
        case = flow.meeting_path(self.root, created["case_id"])
        self.assertEqual(1, load(case / INPUT / "selection.json")["manual_guard_version"])
        self.assertEqual(1, load(case / "manifest.json")["manual_guard_version"])
        return case

    def prepare(self, case, *, values=None, delete=False):
        blind, draft = fixtures.basic_inputs(case)
        draft["operations"] = [dict(op="DELETE" if delete else "UPDATE", row=self.row,
                                    items=["T1"], reason="Проверено содержание", chronology="Проверено время",
                                    **({} if delete else {"values": values}))]
        review.independent(self.root, case, blind)
        ready = review.prepare(self.root, case, draft)
        bundle = load(case / ITEMS / "review-input.json")
        self.assertEqual(1, bundle["plan"]["manual_guard_version"])
        conflicts = bundle["plan"]["manual_conflicts"]
        self.assertEqual(conflicts, ready["manual_conflicts"])
        reports = {
            "completeness": {"agent": "B", "independent_sha256": digest(blind),
                             "matches": {item["id"]: ["T1"] for item in blind["items"]},
                             "checked": list(range(1, ready["paragraphs"]+1))},
            "grounding": {"agent": "G", "checked": ["T1"]},
            "matching": {"agent": "M", "checked": ["T1"], "rows": [self.row],
                         "book_sha256": draft["workbook_sha256"], "chronology": "Сверены даты книги и речи"},
        }
        for role, doc in reports.items():
            doc.update(version=ready["version"], findings=[], conclusion="Независимая проверка")
            if role != "matching":
                review.report(self.root, case, role, doc)
        return conflicts, reports["matching"], {"version": ready["version"], "adjudication": []}

    def allow(self, conflicts):
        return {entry["id"]: {"decision": "allow", "basis": "Цитата подтверждает новое решение",
                              "conflict": deepcopy(entry)} for entry in conflicts}

    def test_overlap_without_ack_fails_closed(self):
        manual = self.manual(C="Новый отдел", F=47500)
        case = self.start("Срок переносится на 1 марта.")
        conflicts, matching, decision = self.prepare(case, values={"F": 47543})
        self.assertEqual(["F"], [c["field"] for c in conflicts])
        self.assertEqual((None, "47500", "47543"),
                         (conflicts[0]["before"], conflicts[0]["manual"], conflicts[0]["proposed"]))
        self.assertTrue(conflicts[0]["field_evidence"])
        review.report(self.root, case, "matching", matching)
        before_runs = list(self.history.glob("run-*"))
        with self.assertRaisesRegex(ValueError, "Ручн|ручн"):
            review.decide(self.root, case, decision)
        self.assertEqual(before_runs, list(self.history.glob("run-*")))
        self.assertEqual(manual, self.current.read_bytes())

    def test_precise_ack_replays_and_cannot_downgrade(self):
        manual = self.manual(F=47500)
        case = self.start("Срок переносится на 1 марта.", cli=False)
        conflicts, matching, decision = self.prepare(case, values={"F": 47543})
        bad = deepcopy(matching)
        bad["manual_conflicts"] = self.allow(conflicts)
        bad["manual_conflicts"][conflicts[0]["id"]]["conflict"]["proposed"] = "47544"
        self.assertRaises(ValueError, review.report, self.root, case, "matching", bad)
        matching["manual_conflicts"] = self.allow(conflicts)
        review.report(self.root, case, "matching", matching)
        review.decide(self.root, case, decision)
        plan = review.verified_plan(self.root, case)
        self.assertEqual(conflicts, plan["manual_conflicts"])
        forged = deepcopy(plan)
        forged.pop("manual_guard_version")
        forged.pop("manual_conflicts")
        basis = self.root / load(case / "manifest.json")["workbook_copy"]
        with self.assertRaises(ValueError):
            ph.apply_run(basis, case / TEXT / "transcript.txt", forged, self.root, project=True,
                         expected_current_sha256=ph.sha256(manual))
        self.assertEqual(manual, self.current.read_bytes())
        result = publication.publish(self.root, case)
        archive = load(self.history / result["run"] / "manifest.json")
        self.assertEqual(1, archive["manual_guard_version"])
        self.assertEqual(4, archive["history_version"])
        self.assertEqual(result, publication.publish(self.root, case))
        self.assertEqual("47543", ph.read_rows(self.current.read_bytes())[self.row]["F"])

    def test_manual_provenance_survives_unrelated_meeting_and_noop_is_safe(self):
        self.manual(F=47500, C="Новая группа")
        intermediate = self.start("Поручение выполняется.")
        conflicts, matching, decision = self.prepare(intermediate, values={"I": "в работе", "F": 47500})
        self.assertEqual([], conflicts)
        review.report(self.root, intermediate, "matching", matching)
        review.decide(self.root, intermediate, decision)
        publication.publish(self.root, intermediate)
        case = self.start("Срок переносится позже.")
        conflicts, matching, decision = self.prepare(case, values={"F": 47543})
        self.assertEqual(["F"], [entry["field"] for entry in conflicts])
        self.assertEqual("47500", conflicts[0]["manual"])
        review.report(self.root, case, "matching", matching)
        self.assertRaises(ValueError, review.decide, self.root, case, decision)

    def test_conflict_can_be_resolved_by_explicit_exception(self):
        manual = self.manual(F=47500)
        case = self.start("Срок переносится на 1 марта.")
        conflicts, matching, decision = self.prepare(case, values={"F": 47543})
        self.assertEqual(1, len(conflicts))
        matching["manual_conflicts"] = self.allow(conflicts)
        matching["manual_conflicts"][conflicts[0]["id"]]["decision"] = "exception"
        matching["findings"] = [{"id": "M1", "item_ids": ["T1"],
                                 "finding": "Ручной срок конфликтует с новым сроком",
                                 "proposal": "Сохранить ручной срок и исключение",
                                 "evidence": [[1, "Срок переносится на 1 марта."]]}]
        review.report(self.root, case, "matching", matching)
        decision["adjudication"] = [{"finding_id": "M1", "decision": "EXCEPTION",
                                    "affected_items": ["T1"], "reason": "Ручной срок сохранён"}]
        decision["corrected"] = load(case / ITEMS / "review-input.json")["draft"]
        decision["corrected"]["operations"] = []
        decision["corrected"]["exceptions"] = [dict(id="T1", reason="Неясна актуальность срока",
                                                     risk="Ложный перенос", recommendation="Уточнить срок")]
        decision["recheck"] = {"T1": "Прежний срок сохранён до уточнения"}
        review.decide(self.root, case, decision)
        publication.publish(self.root, case)
        self.assertEqual(manual, self.current.read_bytes())

    def test_unresolved_identity_allows_current_update_but_not_delete(self):
        self.row = 9
        old_id = hi.task_ids(self.root, self.current.read_bytes())[self.row]
        current = renumber(self.current.read_bytes(), owner=True, date=True)
        self.current.write_bytes(current)
        new_id = hi.task_ids(self.root, current)[self.row]
        self.assertNotEqual(old_id, new_id)
        case = self.start("Учебный отчёт завершён.")
        conflicts, matching, decision = self.prepare(case, values={"I": "выполнено"})
        self.assertEqual([], conflicts)
        review.report(self.root, case, "matching", matching)
        review.decide(self.root, case, decision)
        publication.publish(self.root, case)
        case = self.start("Поручение отменено.")
        conflicts, matching, decision = self.prepare(case, delete=True)
        self.assertTrue(any(c["match"] == "unresolved" and c["task_id"] == new_id for c in conflicts))
        matching["manual_conflicts"] = self.allow(conflicts)
        review.report(self.root, case, "matching", matching)
        self.assertRaises(ValueError, review.decide, self.root, case, decision)

    def test_delete_protects_manual_fields(self):
        self.manual(C="Новая группа", F=47500)
        case = self.start("Поручение отменено.")
        conflicts, matching, decision = self.prepare(case, delete=True)
        self.assertEqual({"C", "F"}, {entry["field"] for entry in conflicts})
        self.assertTrue(all(entry["op"] == "DELETE" and entry["proposed"] is None for entry in conflicts))
        review.report(self.root, case, "matching", matching)
        self.assertRaises(ValueError, review.decide, self.root, case, decision)


if __name__ == "__main__":
    unittest.main()
