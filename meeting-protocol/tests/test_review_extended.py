"""Synthetic contracts for review. No speech recognition or model calls."""
from copy import deepcopy
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SKILL = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(SKILL / "scripts"))
import review
from mp_io import DECISIONS, INPUT, ITEMS, REVIEWS, TEXT, VALIDATION, digest, load, put, sha256
from test_review import new_case, basic_inputs, submit


class ReviewContracts(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def test_range_cannot_hide_uncited_middle_or_end(self):
        citations = {"T1": {"evidence": [{"paragraph": 1}, {"paragraph": 3}]}}
        rows = [{}, {}, {}]
        self.assertRaises(ValueError, review._coverage, [{"first": 1, "last": 3, "items": ["T1"]}],
                          citations, rows)
        valid = [{"first": 1, "last": 1, "items": ["T1"]},
                 {"first": 2, "last": 2, "reason": "Проверка связи без поручений"},
                 {"first": 3, "last": 3, "items": ["T1"]}]
        self.assertIn("| 2 | Проверка связи", review._coverage(valid, citations, rows))
        valid[-1] = {"first": 3, "last": 3, "reason": "Приветствие"}
        self.assertRaises(ValueError, review._coverage, valid, citations, rows)

    def test_legacy_text_condition_contributes_to_comment(self):
        case = new_case(self.root)
        blind, draft = basic_inputs(case)
        doc = submit(self.root, case, blind, draft)
        review.decide(self.root, case, doc)
        op = review.verified_plan(self.root, case)["operations"][0]
        self.assertEqual([1], [c["paragraph"] for c in op["field_evidence"]["D"]])
        self.assertEqual([1, 2], [c["paragraph"] for c in op["field_evidence"]["J"]])
        self.assertEqual({"C", "D", "I", "J"}, set(op["field_evidence"]))

    def test_multiple_quotes_and_late_deadline_override(self):
        case = new_case(self.root, "Проверить комплектность завтра.\n\nУточняю срок, только в пятницу.")
        blind, draft = basic_inputs(case)
        draft["constraints"][0].update(kind="уточнение", clarification={
            "fields": ["J"], "reason": "Первоначальный относительный срок заменён"})
        draft["items"][0].update(due_raw="в пятницу", conditions=[])
        op = draft["operations"][0]
        op["values"]["J"] = "Срок: в пятницу."
        review.independent(self.root, case, blind)
        self.assertRaises(ValueError, review.prepare, self.root, case, draft)
        earlier, later = draft["items"][0]["evidence"], draft["constraints"][0]["evidence"]
        op["field_evidence"] = {"C": earlier, "D": later, "I": earlier, "J": earlier}
        self.assertRaises(ValueError, review.prepare, self.root, case, draft)
        op["field_evidence"].update(D=earlier, J=earlier + later)
        swapped = deepcopy(draft)
        swapped["items"][0]["evidence"] = later
        swapped["constraints"][0]["evidence"] = earlier
        self.assertRaises(ValueError, review.prepare, self.root, case, swapped)
        review.prepare(self.root, case, draft)
        result = load(case / ITEMS / "task-matching.json")[0]
        self.assertEqual([1, 2], [e["paragraph"] for e in result["field_evidence"]["J"]])
        self.assertEqual("Срок: в пятницу.", result["values"]["J"])

    def test_unclear_clause_does_not_discard_proven_action(self):
        text = "Проверить комплектность. Исполнитель [неразборчиво]."
        case = new_case(self.root, text)
        blind, draft = basic_inputs(case)
        clear = [1, "Проверить комплектность."]
        unclear = [1, "Исполнитель [неразборчиво]."]
        draft["items"][0].update(evidence=[clear], due_raw=None, conditions=[])
        draft["items"].append({**draft["items"][0], "title": "Уточнить исполнителя", "id": "T2",
                               "kind": "назначение", "evidence": [unclear]})
        draft["coverage"][0]["items"].append("T2")
        draft["exceptions"].append({"id": "T2", "reason": "Имя неразборчиво", "risk": "Ошибочное назначение",
                                    "recommendation": "Уточнить исполнителя"})
        draft["operations"][0]["values"]["J"] = "Контроль: уточнить исполнителя."
        review.independent(self.root, case, blind)
        bad = deepcopy(draft)
        bad["items"][0]["evidence"] = [[1, text]]
        self.assertRaises(ValueError, review.prepare, self.root, case, bad)
        doc = submit(self.root, case, blind, draft)
        self.assertEqual({"APPLIED": 1, "EXCEPTION": 1}, review.decide(self.root, case, doc)["outcomes"])
        plan = review.verified_plan(self.root, case)
        self.assertEqual(clear[1], plan["operations"][0]["evidence"][0]["quote"])
        self.assertEqual(unclear[1], plan["exceptions"][0]["evidence"][0]["quote"])

    def test_exception_keeps_supporting_constraint_and_quote(self):
        case = new_case(self.root)
        blind, draft = basic_inputs(case)
        draft["operations"] = []
        draft["exceptions"] = [{"id": "T1", "reason": "Требование не сопоставлено с объектом",
                                "risk": "Повтор задачи", "recommendation": "Установить объект проверки"}]
        doc = submit(self.root, case, blind, draft)
        review.decide(self.root, case, doc)
        proofs = load(case / DECISIONS / "exceptions.json")[0]["evidence"]
        self.assertEqual([1, 2], [e["paragraph"] for e in proofs])

    def test_repeated_quote_needs_context_and_multiple_assignees_survive(self):
        case = new_case(self.root, "Срок завтра? Да, срок завтра. Проверить образцы поручаю группам А и Б.")
        blind, draft = basic_inputs(case)
        review.independent(self.root, case, blind)
        item = draft["items"][0]
        item.update(evidence=[[1, "завтра"]], owner=["Группа А", "Группа Б"], owner_basis="Названы обе группы")
        op = draft["operations"][0]
        op["values"].update(C="Группа А, Группа Б", D="Проверить образцы", J="Срок: завтра.")
        self.assertRaises(ValueError, review.prepare, self.root, case, draft)
        item["evidence"] = [[1, "Да, срок завтра. Проверить образцы поручаю группам А и Б."]]
        review.prepare(self.root, case, draft)
        self.assertEqual(["Группа А", "Группа Б"], load(case / ITEMS / "items.json")[0]["owner"])

    def test_blind_matches_need_actual_overlapping_evidence(self):
        case = new_case(self.root, "Проверить комплектность. Уточнить расход.")
        blind, draft = basic_inputs(case)
        blind["items"][0].update(title="Расход", evidence=[[1, "Уточнить расход."]])
        draft["items"][0]["evidence"] = [[1, "Проверить комплектность."]]
        result = review.independent(self.root, case, blind)
        version = review.prepare(self.root, case, draft)["version"]
        doc = {"agent": "B", "version": version, "checked": [1], "conclusion": "Есть пропуск",
               "matches": {"N1": ["T1"]}, "independent_sha256": result["independent_sha256"], "findings": []}
        self.assertRaises(ValueError, review.report, self.root, case, "completeness", doc)
        doc["matches"] = {"N1": ["F1"]}
        doc["findings"].append({"id": "F1", "item_ids": [], "finding": "Не рассмотрен расход",
                                "proposal": "Зафиксировать контекст", "evidence": [[1, "расход."]]})
        self.assertEqual(1, review.report(self.root, case, "completeness", doc)["findings"])

    def test_review_checkpoint_rejects_replaced_report_and_different_draft(self):
        case = new_case(self.root)
        blind, draft = basic_inputs(case)
        doc = submit(self.root, case, blind, draft)
        reports = review.verify_progress(case)["reports"]
        review.prepare(self.root, case, draft)
        self.assertEqual(reports, review.verify_progress(case)["reports"])
        self.assertRaises(ValueError, review.prepare, self.root, case, dict(draft, summary="Коррекция"))
        path = case / REVIEWS / "review-grounding.json"
        before = load(path)
        put(path, {**before, "conclusion": "Подмена"})
        self.assertRaises(ValueError, review.decide, self.root, case, doc)
        self.assertRaises(ValueError, review.report, self.root, case, "grounding", before)
        put(path, before)
        put(case / INPUT / "rows.json", [])
        self.assertRaises(ValueError, review.verify_progress, case)

    def test_report_identities_duplicate_findings_and_boolean_paragraph(self):
        case = new_case(self.root)
        blind, draft = basic_inputs(case)
        review.independent(self.root, case, blind)
        version = review.prepare(self.root, case, draft)["version"]
        doc = {"version": version, "agent": " AUTHOR ", "checked": ["T1"], "conclusion": "Разобрано",
               "findings": [{"id": "X1", "item_ids": ["T1"], "finding": "Проверить срок",
                             "proposal": "Указать срок дословно", "evidence": [[1, "завтра"]]}]}
        self.assertRaises(ValueError, review.report, self.root, case, "grounding", doc)
        doc["agent"] = "G"
        review.report(self.root, case, "grounding", doc)
        other = dict(doc, agent="M", book_sha256=draft["workbook_sha256"], chronology="Сверено", rows=[])
        self.assertRaises(ValueError, review.report, self.root, case, "matching", other)
        complete = dict(doc, agent="B", checked=[True, 2], matches={"N1": ["T1"]},
                        independent_sha256=digest(blind), findings=[])
        self.assertRaises(ValueError, review.report, self.root, case, "completeness", complete)

    def test_legacy_reopen_can_archive_but_cannot_accept_unsealed_reports(self):
        case = new_case(self.root)
        blind, draft = basic_inputs(case)
        doc = submit(self.root, case, blind, draft)
        put(case / "processing-state.json", {"stage": "review", "version": doc["version"]})
        self.assertTrue(review.verify_progress(case, allow_legacy=True)["legacy"])
        self.assertRaises(ValueError, review.verify_progress, case)
        self.assertRaises(ValueError, review.decide, self.root, case, doc)

    def test_unrelated_new_item_cannot_be_smuggled_under_existing_finding(self):
        case = new_case(self.root)
        blind, draft = basic_inputs(case)
        finding = {"id": "G1", "item_ids": ["T1"], "finding": "Уточнить запрет", "proposal": "Записать запрет",
                   "evidence": [[2, "Без согласования не начинать."]]}
        doc = submit(self.root, case, blind, draft, findings=[finding])
        doc["adjudication"] = [{"finding_id": "G1", "decision": "ACCEPT", "reason": "Якобы уточнено",
                                "affected_items": ["T1"]}]
        self.assertRaises(ValueError, review.decide, self.root, case, doc)
        corrected = deepcopy(draft)
        corrected["items"].append({**corrected["items"][0], "id": "T2", "title": "Другой результат"})
        corrected["coverage"][0]["items"].append("T2")
        corrected["context"].append({"id": "T2", "reason": "Новая запись"})
        doc["corrected"] = corrected
        doc["adjudication"][0]["affected_items"].append("T2")
        doc["recheck"] = {"T2": "Добавлен результат"}
        self.assertRaises(ValueError, review.decide, self.root, case, doc)

    def test_recover_decision_write_without_overwriting_accepted_result(self):
        case = new_case(self.root)
        blind, draft = basic_inputs(case)
        doc = submit(self.root, case, blind, draft)
        with patch.object(review, "checkpoint", side_effect=OSError("interrupted")):
            self.assertRaises(OSError, review.decide, self.root, case, doc)
        before = sha256(case / DECISIONS / "decisions.json")
        changed = dict(doc, critical_fields=[])
        self.assertRaises(ValueError, review.decide, self.root, case, changed)
        self.assertEqual(before, sha256(case / DECISIONS / "decisions.json"))
        review.decide(self.root, case, doc)
        counter = case / VALIDATION / "coverage-validation.json"
        put(counter, dict(load(counter), findings=99))
        self.assertRaises(ValueError, review.verified_plan, self.root, case)

    def test_new_source_correction_uses_new_hash_and_carries_previous_hash(self):
        case = new_case(self.root, "Проверить комплектность.")
        _, draft = basic_inputs(case)
        info = load(case / "manifest.json")
        info.update(case_id="C-000001", corrects_run="run-" + "a" * 20,
                    previous_source_sha256="b" * 64, correction_reason="Повторно разобрано по оригиналу")
        rows = load(case / TEXT / "merged-transcript.json")
        with patch.object(review.ph, "_check_meeting"):
            plan, _ = review._compile(self.root, case, info, rows, draft)
        self.assertEqual(info["previous_source_sha256"], plan["previous_source_sha256"])
        self.assertEqual(f"MP-{info['source_sha256'][:12]}-001", plan["operations"][0]["task_id"])

    def test_date_only_change_requires_explicit_correction(self):
        case = new_case(self.root, "Проверить комплектность.")
        _, draft = basic_inputs(case)
        info = load(case / "manifest.json")
        rows = load(case / TEXT / "merged-transcript.json")
        draft["operations"] = [{"op": "UPDATE", "row": 9, "items": ["T1"], "reason": "Метка даты",
                                "chronology": "Сопоставлена исходная дата", "values": {"K": "Дата не установлена"}}]
        self.assertRaises(ValueError, review._compile, self.root, case, info, rows, draft)
        info.update(case_id="C-000001", corrects_run="run-" + "c" * 20, correction_reason="Неверная дата",
                    previous_source_sha256=info["source_sha256"], previous_meeting_date="2026-03-01",
                    date_basis="Заказчик опроверг первоначальную дату")
        with patch.object(review.ph, "_check_meeting"), patch.object(review.ph, "_check_chronology"):
            plan, _ = review._compile(self.root, case, info, rows, draft)
        self.assertEqual("2026-03-01", plan["previous_meeting_date"])
        self.assertEqual({"K"}, set(plan["operations"][0]["field_evidence"]))


class CriticalAudioContracts(unittest.TestCase):
    def setUp(self):
        self.root = Path("synthetic")
        self.source = self.root / "M-000001"
        self.rows = [{"paragraph": 1, "text": "Подготовить отчёт. Срок завтра.",
                      "start_ms": 1500, "end_ms": 8000, "source_sha256": "a" * 64}]
        first = {"paragraph": 1, "quote": "Подготовить отчёт."}
        second = {"paragraph": 1, "quote": "Срок завтра."}
        self.op = {"task_id": "task", "op": "UPDATE", "values": {"D": "Подготовить отчёт", "J": "Срок: завтра."},
                   "evidence": [first, second], "field_evidence": {"D": [first], "J": [second]}}
        self.check = {"task_id": "task", "fields": ["D", "J"], "agent": "audio", "confirmed": True,
                      "conclusion": "Технический тест двух ссылок", "proofs": [
                          {**first, "fields": ["D"], "clips": ["a.wav"]},
                          {**second, "fields": ["J"], "clips": ["a.wav"]}]}

    def proofs(self, check, unresolved=(), h="a"):
        meta = {"source_sha256": h * 64, "path": "a.wav"}
        with patch.object(review.listening, "clip_proofs", return_value=[meta]):
            return review._proofs(self.root, self.source, self.op, check, self.rows, unresolved)

    def test_distinct_quotes_in_same_paragraph_cannot_share_a_single_proof(self):
        checked = self.proofs(self.check)
        self.assertEqual(2, len(checked["proofs"]))
        self.assertEqual(1, len(checked["files"]))
        bad = deepcopy(self.check)
        bad["proofs"].pop()
        self.assertRaises(ValueError, self.proofs, bad)
        bad = deepcopy(self.check)
        bad["proofs"][1] = bad["proofs"][0]
        self.assertRaises(ValueError, self.proofs, bad)
        bad = deepcopy(self.check)
        bad["proofs"][1]["fields"] = ["D"]
        self.assertRaises(ValueError, self.proofs, bad)
        self.assertRaises(ValueError, self.proofs, self.check, (), "b")

    def test_uncertain_middle_requires_separate_clear_intervals_on_correct_side(self):
        first, second = [e["quote"] for e in self.op["evidence"]]
        marker = "[неразборчиво]"
        self.rows[0]["text"] = f"{first} {marker} {second}"
        left = len(first) + 1
        question = {"paragraph": 1, "uncertain_quote": marker, "span": [left, left + len(marker)],
                    "start_ms": 4500, "end_ms": 5500}
        self.assertRaises(ValueError, self.proofs, self.check, [question])
        self.check["proofs"][0].update(interval=[1500, 4500], basis="Действие до помех")
        self.check["proofs"][1].update(interval=[5500, 8000], basis="Срок после помех")
        self.assertEqual(2, len(self.proofs(self.check, [question])["proofs"]))
        self.check["proofs"][0]["interval"] = [5500, 8000]
        self.assertRaises(ValueError, self.proofs, self.check, [question])

    def test_short_interval_requires_quote_fields_and_basis(self):
        for key in ("quote", "fields", "basis"):
            with self.subTest(key=key):
                bad = deepcopy(self.check)
                bad["proofs"][0].update(interval=[1500, 3000], basis="Начальная фраза")
                bad["proofs"][0].pop(key)
                self.assertRaises(ValueError, self.proofs, bad)
